"""Review real bug fixes backwards: `fix..fix^` is a change that puts a real bug back.

  python3 bench/reverted_fixes.py MODEL REPO... [--per-repo 3] [-j 4]

Prints each fix's subject next to what the reviewer said on the reverted lines. Whether they mean the same
thing is for a person to decide; the script only counts "said something there".
"""
import argparse
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from vcts_cci import diff, review  # noqa: E402
from vcts_cci.model import serve  # noqa: E402
from vcts_cci.store import Store, load_config  # noqa: E402

CODE = re.compile(r"\.(py|rs|go|js|mjs|ts|tsx|jsx|c|h|cpp|cs|java|sh|ml)$")


def fixes(repo, want):
    out = []
    for line in diff.git(repo, "log", "--no-merges", "--format=%H %s", "-n", "600").splitlines():
        sha, _, subject = line.partition(" ")
        if not re.match(r"(fix|bugfix|hotfix)\b", subject, re.I) or re.search(r"typo|lint|format|docs?|ci\b|test", subject, re.I):
            continue
        stat = [x.split("\t") for x in diff.git(repo, "show", "--numstat", "--format=", sha).splitlines() if x]
        code = [x for x in stat if len(x) == 3 and CODE.search(x[2]) and "test" not in x[2] and x[0] != "-"]
        if code and len(stat) <= 6 and 2 <= sum(int(a) + int(d) for a, d, _ in code) <= 80:
            out.append((repo, sha, subject))
        if len(out) == want:
            break
    return out


p = argparse.ArgumentParser()
p.add_argument("model")
p.add_argument("repos", nargs="+")
p.add_argument("--per-repo", type=int, default=3)
p.add_argument("-j", type=int, default=4)
a = p.parse_args()
cfg = load_config()
prof = {"model": a.model} | cfg["models"][a.model]
todo = [f for r in a.repos for f in fixes(r, a.per_repo)]


def one(item):
    repo, sha, subject = item
    change = diff.load(repo, rev_range=f"{sha}..{sha}^")
    found, _ = review.run(change, BASE, prof, "cross")
    return item, found


with serve(prof, Store(cfg)) as (BASE, _), ThreadPoolExecutor(a.j) as ex:
    said = 0
    for (repo, sha, subject), found in ex.map(one, todo):
        shown = [f for f in found if f["state"] == "shown"]
        said += bool(shown)
        print(f"\n## {Path(repo).name} {sha[:8]} {subject[:140]}")
        for f in found:
            if f["state"] in ("shown", "refuted"):
                print(f"  {f['state']:8} {f['file']}:{f['line_start']} {f['issue'][:240]}")
    print(f"\n{said} of {len(todo)} reverted fixes drew a finding")
