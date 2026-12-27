"""Choose what the model sees. Everything left out is written to change.omitted."""
import re
import shutil
import subprocess

from .diff import Hunk, git

STRATEGIES = ["diff", "lines", "symbols", "cross", "static", "rules"]
FLAGS = {"diff": ["-U0"], "lines": ["-U8"]}
DEFN = r"\b(def|class|fn|func|function|struct|enum|trait|interface|type|const|let|var|static|int|void|char|bool)\b[^=;]*\b{}\b"
CALL = re.compile(r"\b([A-Za-z_]\w{2,})\s*(?:\(|::|!\()")
DEF = re.compile(r"\b(?:def|class|fn|func|function|struct|enum|trait|interface|type)\s+([A-Za-z_]\w*)")
IMPORT = re.compile(r"\s*(import\b|from\s+\S+\s+import\b|use\s+\S+;|#\s*include\b|(const|let|var)\s.*\brequire\()")
NOISE = set("if for while return print len str int range list dict set super self match switch assert sizeof String Some None Ok Err Vec".split())
# Only analyzers that never execute project code. clippy and tsc plugins run build scripts, so they belong in CI.
ANALYZERS = {".py": ["ruff", "check", "--isolated", "--quiet", "--output-format=concise", "--stdin-filename", "{path}", "-"],
             ".sh": ["shellcheck", "-f", "gcc", "-"]}


def tokens(text):
    # ponytail: characters / 3 overestimates Qwen on code; ask the server's /tokenize if budgets get tight
    return len(text) // 3 + 1


def render_file(f, hunks):
    head = f"FILE {f.path}" + (f" (renamed from {f.old})" if f.old != f.path else "") + (" (new file)" if f.status == "A" else "")
    return head + "\n" + "\n...\n".join(h.render() for h in hunks)


def windows(change, f, h, budget, overlap=12):
    """Cut a hunk that is larger than the budget (usually a new file) into overlapping pieces."""
    room, cur, size = budget - tokens(render_file(f, [])) - 1, [], 0
    for line in h.lines:
        n = tokens(Hunk([line]).render())
        if n > room // 2:
            change.omitted.append((f.path, f"line {line[1]} is too long ({len(line[2])} characters)"))
            continue
        if size + n > room:
            yield Hunk(cur)
            cur = cur[-overlap:] if sum(tokens(Hunk([x]).render()) for x in cur[-overlap:]) < room // 2 else []
            size = sum(tokens(Hunk([x]).render()) for x in cur)
        cur.append(line)
        size += n
    if cur:
        yield Hunk(cur)


def file_blocks(change, f, strategy, budget):
    """Rendered pieces of one file, each within budget. Falls back from whole symbols to plain hunks, then splits."""
    for flags in ([["-W"]] if strategy not in FLAGS else []) + [FLAGS.get(strategy, ["-U3"])]:
        hunks = change.hunks(f, *flags)
        text = render_file(f, hunks)
        if tokens(text) <= budget:
            return [text]
    out, cur = [], []
    for h in [w for h in hunks for w in (windows(change, f, h, budget) if tokens(render_file(f, [h])) > budget else [h])]:
        if cur and tokens(render_file(f, cur + [h])) > budget:
            out.append(render_file(f, cur))
            cur = [h]
        else:
            cur.append(h)
    return out + ([render_file(f, cur)] if cur else [])


def related(change, files, budget):
    """Definitions of what the added lines call, and callers of what the change redefines."""
    added = "\n".join(t for f in files for h in f.hunks for k, _, t in h.lines if k == "+")
    touched = "\n".join(t for f in files for h in f.hunks for k, _, t in h.lines if k != " ")
    redefined = set(DEF.findall(touched))
    shown = {(f.path, no) for f in files for h in f.hunks for _, no, _ in h.lines}
    where = ["--cached"] if change.rev == "" else [change.rev] if change.rev else []
    out, used = [], 0
    for f in files:  # without these the model reports imported names as undefined
        have = {no for path, no in shown if path == f.path}
        imports = [t for n, t in enumerate(change.read(f.path).split("\n"), 1) if IMPORT.match(t) and n not in have][:40]
        if imports and used + tokens("\n".join(imports)) <= budget:
            out.append(f"existing imports of {f.path}\n" + "\n".join(imports))
            used += tokens(out[-1])
    for name, pattern, after, what in (
            [(n, DEFN.format(re.escape(n)), 14, "definition") for n in dict.fromkeys(CALL.findall(added)) if n not in NOISE | redefined]
            + [(n, rf"\b{re.escape(n)}\b", 2, "use") for n in sorted(redefined)]):
        hits = git(change.repo, "grep", "-nIP", "--no-color", "-z", "--max-count=3", "-e", pattern, *where, check=False)
        taken = 0
        for hit in hits.split("\n"):
            parts = hit.split("\0")
            if len(parts) != 3 or taken == 3:
                continue
            path, line = parts[0].split(":", 1)[-1] if change.rev else parts[0], int(parts[1])
            if (path, line) in shown or re.search(r"\.(md|txt|rst|json|lock)$", path):
                continue
            body = change.read(path).split("\n")[max(0, line - 1 - (after < 5)):line + after]
            text = f"{what} of {name} in {path}:{line}\n" + "\n".join(body)
            if used + tokens(text) > budget:
                change.context_left_out.append((path, f"{what} of {name} did not fit the related-code budget"))
                return out
            out.append(text)
            used += tokens(text)
            taken += 1
    return out


def static(change, files):
    out = []
    for f in files:
        cmd = next((c for ext, c in ANALYZERS.items() if f.path.endswith(ext)), None)
        if not cmd or not shutil.which(cmd[0]):
            continue
        p = subprocess.run([a.format(path=f.path) for a in cmd], input=change.read(f.path), capture_output=True, text=True, timeout=30)
        for line in p.stdout.splitlines():
            m = re.match(r"[^:]*:(\d+):", line)
            if m and int(m[1]) in f.changed:
                out.append(f"{f.path}:{line.split(':', 1)[1]}")
    return out


def rules(change, extra=""):
    # From the base side: a pull request must not be able to rewrite the rules it is judged by.
    return "\n".join(x for x in (extra.strip(), change.read(".cci/rules.md", change.base).strip()) if x)


def build(change, strategy, budget, max_chunks, personal=""):
    """List of (prompt_text, files) chunks. `cross`, `static` and `rules` each add one thing on top of `symbols`."""
    blocks = []
    for f in sorted(change.files, key=lambda f: (bool(re.search(r"(^|/)(tests?|docs?)/|\.(md|txt|json|ya?ml)$", f.path)), f.path)):
        blocks += [(f, b) for b in file_blocks(change, f, strategy, budget)]
    chunks, cur, used = [], [], 0
    for f, b in blocks:
        if cur and used + tokens(b) > budget:
            chunks.append(cur)
            cur, used = [], 0
        cur.append((f, b))
        used += tokens(b)
    chunks += [cur] if cur else []
    for c in chunks[max_chunks:]:
        change.omitted += [(p, f"over the limit of {max_chunks} model calls") for p in dict.fromkeys(f.path for f, _ in c)]
    change.omitted = list(dict.fromkeys(change.omitted))
    out = []
    for c in chunks[:max_chunks]:
        files = list({f.path: f for f, _ in c}.values())
        text = "\n\n".join(b for _, b in c)
        if strategy == "cross" and (rel := related(change, files, budget // 2)):
            text += "\n\nRELATED CODE (unchanged, for reference only)\n" + "\n\n".join(rel)
        if strategy == "static" and (st := static(change, files)):
            text += "\n\nSTATIC ANALYSIS\n" + "\n".join(st)
        out.append((text, files))
    return out, rules(change, personal) if strategy == "rules" else ""
