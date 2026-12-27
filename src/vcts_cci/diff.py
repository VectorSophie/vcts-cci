"""Turn a git change into files and numbered hunks. Every git call here is read-only."""
import fnmatch
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

ATTRS = Path(__file__).with_name("gitattributes")
# git 2.43 has no built-in JavaScript driver, so give -W something better than the default heuristic.
JS_FUNC = r"^[ \t]*((export |default |async |static |public |private |protected )*(function|class|interface)[ \t*].*|(export )?(const|let|var) [A-Za-z0-9_$]+ = (async )?(\(|function).*|(async )?[A-Za-z0-9_$]+\([^;]*\)[^;]*\{)$"
SKIP = {
    "secret file": [".env", ".env.*", "*.pem", "*.key", "id_rsa*", "id_ed25519*", "*.p12", "credentials.json"],
    "lockfile": ["*.lock", "package-lock.json", "pnpm-lock.yaml", "go.sum", "npm-shrinkwrap.json"],
    "generated, vendored or data": ["*.min.js", "*.min.css", "*.map", "*_pb2.py", "*.pb.go", "*.snap", "*.svg", "*.csv", "*.tsv", "*.jsonl",
                              "vendor/*", "node_modules/*", "*/vendor/*", "*/node_modules/*", "dist/*"],
}
SECRET = re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}|github_pat_\w{40,}|sk-[\w-]{24,}|AKIA[0-9A-Z]{16}|xox[abpr]-[\w-]{20,}"
                    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----[^-]*(?:-----END [A-Z ]*PRIVATE KEY-----)?")


def redact(text):
    return SECRET.sub("[REDACTED-SECRET]", text)


def git(repo, *args, check=True, attrs=False):
    cmd = ["git", "--literal-pathspecs", "-C", str(repo), "-c", "core.quotePath=false"]
    if attrs:
        cmd += ["-c", f"core.attributesFile={ATTRS}", "-c", f"diff.ccijs.xfuncname={JS_FUNC}"]
    p = subprocess.run(cmd + list(args), capture_output=True)
    if check and p.returncode:
        raise SystemExit(f"git {args[0]} failed: {p.stderr.decode(errors='replace').strip()}")
    return p.stdout.decode("utf-8", errors="replace")


@dataclass
class Hunk:
    lines: list  # (kind, new_line_number, text); kind is ' ', '+' or '-'. A '-' carries the line it sat before.

    @property
    def span(self):
        n = [no for _, no, _ in self.lines]
        return (min(n), max(n)) if n else (0, 0)

    def render(self):
        return "\n".join(f"{'' if k == '-' else no:>5} {k} {t}" for k, no, t in self.lines)


@dataclass
class File:
    path: str
    old: str
    status: str
    hunks: list = field(default_factory=list)

    @property
    def changed(self):
        return {no for h in self.hunks for k, no, _ in h.lines if k != " "}


@dataclass
class Change:
    """Where a change lives. `args` select the diff; `rev` reads the reviewed side ('' = index, None = worktree)."""
    repo: Path
    args: list
    rev: str | None
    base: str
    label: str
    files: list = field(default_factory=list)
    omitted: list = field(default_factory=list)  # (path, reason): changed code the model will not see
    context_left_out: list = field(default_factory=list)  # reference code that did not fit; the change itself was reviewed

    def read(self, path, rev="reviewed"):
        rev = self.rev if rev == "reviewed" else rev
        if rev is None:
            p = self.repo / path
            if p.is_symlink() or not p.is_file():
                return ""
            return redact(p.read_bytes().decode("utf-8", errors="replace"))
        return redact(git(self.repo, "show", f"{rev}:{path}", check=False))

    def hunks(self, f, *flags):
        out = git(self.repo, "diff", "--no-ext-diff", "--no-textconv", "--no-color", "-M", *flags, *self.args,
                  "--", *dict.fromkeys([f.old, f.path]), attrs=True)
        return parse_hunks(redact(out))


def parse_hunks(patch):
    hunks, cur, new, left = [], None, 0, [0, 0]
    # split('\n'), not splitlines(): form feeds and \x85 inside source lines are not line breaks to git
    for line in patch.split("\n"):
        if cur is None or left == [0, 0]:
            m = re.match(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", line)
            if m:
                cur, new = Hunk([]), int(m[2])
                left = [int(m[1] or 1), int(m[3] or 1)]
                hunks.append(cur)
            continue
        kind, text = line[:1] or " ", line[1:].removesuffix("\r")
        if kind == "\\":
            continue
        cur.lines.append((kind, new, text))
        if kind != "+":
            left[0] -= 1
        if kind != "-":
            left[1] -= 1
            new += 1
        left = [max(0, x) for x in left]
    return hunks


def skip_reason(path):
    name = path.rsplit("/", 1)[-1]
    for why, globs in SKIP.items():
        if any(fnmatch.fnmatch(path, g) or fnmatch.fnmatch(name, g) for g in globs):
            return why
    return None


def load(repo, staged=False, rev_range=None):
    repo = Path(git(repo, "rev-parse", "--show-toplevel").strip() or repo)
    head = git(repo, "rev-parse", "-q", "--verify", "HEAD", check=False).strip()
    base = "HEAD" if head else git(repo, "hash-object", "-t", "tree", "/dev/null").strip()
    if rev_range:
        return load_range(repo, rev_range)
    if staged:
        return collect(Change(repo, ["--cached", base], "", base, "staged changes"))
    c = collect(Change(repo, [base], None, base, "uncommitted changes"))
    for p in git(repo, "ls-files", "--others", "--exclude-standard", "-z").split("\0"):
        if p:
            c.omitted.append((p, "untracked (git add it to include it)"))
    return c


def load_range(repo, rev_range):
    a, dots, b = rev_range.partition("...") if "..." in rev_range else rev_range.partition("..")
    if not dots:
        raise SystemExit("range must look like A..B or A...B")
    a, b = (git(repo, "rev-parse", "--verify", "--end-of-options", f"{x or 'HEAD'}^{{commit}}").strip() for x in (a, b))
    if dots == "...":
        a = git(repo, "merge-base", a, b).strip()
    return collect(Change(Path(repo), [a, b], b, a, f"{a[:8]}..{b[:8]}"))


def collect(c):
    flat = git(c.repo, "diff", "--no-ext-diff", "--name-status", "-z", "-M", *c.args).split("\0")
    it = iter(flat)
    for status in it:
        if not status:
            continue
        old = next(it)
        path = next(it) if status[0] in "RC" else old
        f = File(path, old, status[0])
        why = skip_reason(path)
        if not why:
            f.hunks = c.hunks(f)
            if not f.hunks:
                why = "binary, mode-only or pure rename"
            elif status[0] == "D":
                why = "deleted file (listed, contents not reviewed)"
        if why:
            c.omitted.append((path, why))
        else:
            c.files.append(f)
    return c
