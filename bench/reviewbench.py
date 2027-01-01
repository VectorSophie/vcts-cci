"""Run cci over ReviewBench's 25 test pull requests and match the findings to its golden set.

python3 bench/reviewbench.py fetch | review MODEL [-V] | match JUDGE FILE...   (this set must never reach training data)

Only the matching half of the official scoring is reproduced, with its prompt. Findings that match nothing are not
classified, so the precision printed here is a floor."""
import argparse
import json
import random
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from vcts_cci import diff, review  # noqa: E402
from vcts_cci.model import ModelError, chat, serve  # noqa: E402
from vcts_cci.store import Store, load_config  # noqa: E402

ROOT = load_config()["root"] / "data" / "eval"
SRC = ROOT / "ReviewBench"
MATCH = {"type": "object", "additionalProperties": False, "required": ["reasoning", "candidateFindings"], "properties": {
    "reasoning": {"type": "string"}, "candidateFindings": {"type": "array", "items": {
        "type": "object", "additionalProperties": False, "required": ["index", "matchedGoldenIndices"],
        "properties": {"index": {"type": "integer"}, "matchedGoldenIndices": {"type": "array", "items": {"type": "integer"}}}}}}}


def prs():
    for p in json.loads((SRC / "corpus/test/test.json").read_text()):
        yield f"{p['nwo'].replace('/', '_')}_{p['pr_number']}-{p['head'][:8]}", p


def golden(key):
    return [f for f in json.loads((SRC / "golden" / f"{key}.json").read_text())["findings"] if f["tp_fp"] == "tp"]


def fetch():
    """The change is base...head, so each checkout needs history back to the merge base."""
    def one(item):
        key, p = item
        d = ROOT / "repos" / key
        sh = lambda *a, ok=True: subprocess.run(["git", "-C", str(d), *a], check=ok, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        if not (d / ".git").exists():
            d.mkdir(parents=True)
            sh("init", "-q")
        url = "https://github.com/review-bench/" + p["nwo"].replace("/", "_")
        for depth in ("50", "2000", "1000000"):
            sh("fetch", "-q", "--no-tags", "--depth", depth, url, p["base"], p["head"])
            if mb := sh("merge-base", p["base"], p["head"], ok=False).stdout.strip():
                return key, mb == p["base"]
        return key, None
    with ThreadPoolExecutor(5) as ex:
        for key, same in ex.map(one, prs()):
            print(key, {True: "ok", False: "ok (base moved on)", None: "NO MERGE BASE"}[same])


def run(a, cfg):
    prof = {"model": a.model} | cfg["models"][a.model]
    prof |= {"verify": not a.V, "max_calls": 99}

    def one(item, base):
        key, p = item
        t = time.time()
        if a.skip and a.skip in key:
            return {"key": key, "error": "skipped"}
        try:
            change = diff.load_range(ROOT / "repos" / key, f"{p['base']}...{p['head']}")
            found, stats = review.run(change, base, prof, "cross")
        except (ModelError, subprocess.SubprocessError, OSError) as e:
            return {"key": key, "error": str(e)[:300]}
        return {"key": key, "seconds": time.time() - t, "stats": stats, "omitted": change.omitted, "findings": found}
    old = json.loads(Path(a.out).read_text()) if Path(a.out).exists() else []
    done = {r["key"]: r for r in old if "error" not in r}  # a rerun repeats only what failed
    with serve(prof, Store(cfg)) as (base, _), ThreadPoolExecutor(a.j) as ex:
        rows = list(ex.map(lambda i: done.get(i[0]) or one(i, base), prs()))
    Path(a.out).write_text(json.dumps(rows, indent=1))
    print(a.out, "shown", sum(f["state"] == "shown" for r in rows for f in r.get("findings", [])),
          "prompt tokens", sum(r["stats"]["prompt_tokens"] for r in rows if "stats" in r), "errors", [(r["key"], r["error"]) for r in rows if "error" in r])


def match(a, cfg):
    text = (SRC / "scripts/eval/matcher.ts").read_text()
    system = re.search(r"MATCHER_SYSTEM_PROMPT = `(.*?)`;", text, re.S)[1]
    guard = "".join(re.findall(r'"(.*?)"', re.search(r"FINDINGS_DATA_INSTRUCTION =(.*?);", (SRC / "scripts/eval/prompt-format.ts").read_text(), re.S)[1]))
    system += guard.replace("\\n", "\n")
    esc = lambda s: str(s).replace("&", "&amp;").replace("<", "&lt;")
    tag = lambda role, i, f: (f'<{role} index="{i}" file="{esc(f["file"])}" lines="{f["start_line"]}-{f["end_line"]}">{esc(f["message"])}</{role}>')
    prof = {"model": a.judge} | cfg["models"][a.judge]
    with serve(prof, Store(cfg)) as (base, _):
        for name in a.files:
            rows = json.loads(Path(name).read_text())

            def one(row):
                """Findings are compared only inside one file, in groups of ten, as the official matcher does."""
                gold, pairs = golden(row["key"]), []
                cand = [{"file": f["file"], "start_line": f["line_start"], "end_line": f["line_end"], "message": f"{f['issue']} {f['failure']}"}
                        for f in row.get("findings", []) if f["state"] == "shown"]
                for path in {c["file"] for c in cand}:
                    cs, gs = [i for i, c in enumerate(cand) if c["file"] == path], [i for i, g in enumerate(gold) if g["file"] == path]
                    for x in range(0, len(cs), 10):
                        for y in range(0, len(gs), 10):
                            cc, gg = cs[x:x + 10], gs[y:y + 10]
                            user = "## Candidate findings\n" + "\n".join(tag("candidate", i, cand[c]) for i, c in enumerate(cc))
                            user += "\n\n## Golden findings\n" + "\n".join(tag("golden", i, gold[g]) for i, g in enumerate(gg))
                            got = json.loads(chat(base, prof, system, user, MATCH, 3000)["text"])
                            pairs += [(cc[m["index"]], gg[j]) for m in got["candidateFindings"] if 0 <= m["index"] < len(cc)
                                      for j in m["matchedGoldenIndices"] if 0 <= j < len(gg)]
                return {"key": row["key"], "gold": gold, "cand": cand, "pairs": sorted(set(pairs))}
            with ThreadPoolExecutor(8) as ex:
                out = list(ex.map(one, rows))
            Path(name).with_suffix(".matched.json").write_text(json.dumps(out, indent=1))
            report(name, out)


def report(name, out):
    n, gold = sum(len(r["cand"]) for r in out), sum(len(r["gold"]) for r in out)
    hit = sum(len({c for c, _ in r["pairs"]}) for r in out)
    cov = lambda rs, sev=None: sum(sev in (None, r["gold"][g]["severity"]) for r in rs for g in {g for _, g in r["pairs"]})
    tot = lambda sev: sum(g["severity"] == sev for r in out for g in r["gold"])
    rng, boot = random.Random(7), []
    for _ in range(2000):  # resample pull requests, not findings: findings in one pull request are not independent
        s = rng.choices(out, k=len(out))
        boot.append(cov(s) / max(1, sum(len(r["gold"]) for r in s)))
    boot.sort()
    print(f"{Path(name).name}: {n} findings, {hit} match a golden one (precision floor {hit / max(1, n):.2f}); recall {cov(out)}/{gold} = {cov(out) / gold:.3f}"
          f" [{boot[50]:.3f}, {boot[1949]:.3f}]; " + ", ".join(f"{s} {cov(out, s)}/{tot(s)}" for s in ("high", "medium", "low"))
          + f"; pull requests with no finding {sum(not r['cand'] for r in out)}/{len(out)}")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    s = p.add_subparsers(dest="cmd", required=True)
    s.add_parser("fetch")
    r = s.add_parser("review")
    r.add_argument("model")
    r.add_argument("out")
    r.add_argument("-V", action="store_true", help="skip the second look")
    r.add_argument("-j", type=int, default=6)
    r.add_argument("--skip", help="leave out pull requests whose key contains this (one has 408 files)")
    m = s.add_parser("match")
    m.add_argument("judge")
    m.add_argument("files", nargs="+")
    a = p.parse_args()
    fetch() if a.cmd == "fetch" else {"review": run, "match": match}[a.cmd](a, load_config())


if __name__ == "__main__":
    main()
