"""Score a configured model on bench/cases.py.  python3 bench/run.py MODEL [-c symbols,cross] [-j 4] [-k REGEX]"""
import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parents[1] / "src")]
from cases import CASES  # noqa: E402
from vcts_cci import context, diff, review  # noqa: E402
from vcts_cci.model import serve  # noqa: E402
from vcts_cci.store import Store, load_config  # noqa: E402


def make_repo(case, root, pad=()):
    d = Path(root) / case["id"]
    d.mkdir()
    sh = lambda *a: subprocess.run(["git", "-C", str(d), "-c", "user.name=b", "-c", "user.email=b@b", *a], check=True, capture_output=True)
    sh("init", "-q")
    for name, text in case["files"].items():
        (d / name).write_text(text)
    sh("add", ".")
    sh("commit", "-qm", "base")
    for name, edits in case["edits"].items():
        text = (d / name).read_text()
        for old, new in edits:
            assert text.count(old) == 1, (case["id"], old)
            text = text.replace(old, new)
        (d / name).write_text(text)
    for p in pad:  # unrelated new files that bury the planted bug; findings in them are not scored
        (d / "pad").mkdir(exist_ok=True)
        (d / "pad" / p.name).write_text(p.read_text())
    sh("add", ".")
    return d


def score(case, change, findings):
    """A finding is a hit when it is in the right file, within 2 lines of the fault, and its prose names the fault."""
    hits, wrong = set(), []
    for f in findings:
        if f["file"].startswith("pad/"):
            continue
        prose = " ".join([f["issue"], f["failure"], f["suggestion"]])
        for i, (path, text, kw) in enumerate(case["gold"]):
            at = [n for n, t in enumerate(change.read(path).split("\n"), 1) if text in t]
            assert at, (case["id"], text)
            near = any(f["line_start"] - 2 <= n <= f["line_end"] + 2 for n in at)
            if f["file"] == path and near and re.search(kw, prose, re.I | re.S):
                hits.add(i)
                break
        else:
            wrong.append(f)
    return len(hits), wrong


def bench(prof, base, strategy, cases, jobs, root):
    def one(case):
        change = diff.load(Path(root) / case["id"], staged=True)
        t = time.time()
        found, stats = review.run(change, base, prof, strategy)
        shown = [f for f in found if f["state"] == "shown"]
        hit, wrong = score(case, change, shown)
        return {"id": case["id"], "gold": len(case["gold"]), "hit": hit, "wrong": wrong, "seconds": time.time() - t,
                "invalid": [f.get("why") for f in found if f["state"] == "invalid"],
                "refuted_real": score(case, change, [f for f in found if f["state"] == "refuted"])[0], "stats": stats}
    with ThreadPoolExecutor(jobs) as ex:
        return list(ex.map(one, cases))


def summary(rows):
    tp, fp = sum(r["hit"] for r in rows), sum(len(r["wrong"]) for r in rows)
    gold, clean = sum(r["gold"] for r in rows), [r for r in rows if not r["gold"]]
    p, r = tp / (tp + fp) if tp + fp else 0.0, tp / gold if gold else 0.0
    f = lambda b: (1 + b * b) * p * r / (b * b * p + r) if p + r else 0.0
    lat = sorted(x["seconds"] for x in rows)
    return {"tp": tp, "fp": fp, "gold": gold, "precision": p, "recall": r, "f1": f(1), "f0.5": f(0.5),
            "clean_flagged": f"{sum(bool(x['wrong']) for x in clean)}/{len(clean)}",
            "bad_json": sum(x["stats"]["invalid_output"] for x in rows), "invalid": sum(len(x["invalid"]) for x in rows),
            "refuted_real": sum(x["refuted_real"] for x in rows),
            "prompt_tok": sum(x["stats"]["prompt_tokens"] for x in rows) // len(rows), "p50_s": lat[len(lat) // 2], "max_s": lat[-1]}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("model")
    p.add_argument("-c", default="symbols")
    p.add_argument("-j", type=int, default=1)
    p.add_argument("-k", default="")
    p.add_argument("-n", type=int, default=1, help="repeats")
    p.add_argument("-V", action="store_true", help="skip the second look")
    p.add_argument("--pad", nargs="*", type=Path, default=[], help="bury each case among these files")
    p.add_argument("--budget", type=int, help="override the per-call context budget")
    p.add_argument("--json", help="write every row here")
    a = p.parse_args()
    cfg = load_config()
    prof = {"model": a.model} | cfg["models"][a.model]
    prof["verify"] = not a.V
    if a.budget:
        prof |= {"budget": a.budget, "max_calls": 99}
    cases = [c for c in CASES if re.search(a.k, c["id"])]
    dump = {}
    with tempfile.TemporaryDirectory() as root, serve(prof, Store(cfg)) as (base, load):
        for c in cases:
            make_repo(c, root, a.pad)
        print(f"{a.model}: {len(cases)} cases, ready in {load:.1f} s")
        for strategy in a.c.split(",") if a.c != "all" else context.STRATEGIES:
            rows = [r for _ in range(a.n) for r in bench(prof, base, strategy, cases, a.j, root)]
            dump[strategy] = rows
            print(f"{strategy:8}", " ".join(f"{k}={v:.2f}" if isinstance(v, float) else f"{k}={v}" for k, v in summary(rows).items()))
            print("   missed:", ", ".join(r["id"] for r in rows if r["hit"] < r["gold"]) or "-", "| wrong:", ", ".join(r["id"] for r in rows if r["wrong"]) or "-")
    if a.json:
        Path(a.json).write_text(json.dumps(dump, indent=1))


if __name__ == "__main__":
    main()
