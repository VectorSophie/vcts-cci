"""Audit data/enriched.jsonl.  python3 data/audit.py [--sheet N OUT]  (OUT gets a random sample to label by hand)"""
import argparse
import difflib
import functools
import json
import random
import re
import sys
from collections import Counter
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parents[1] / "bench")]
from cases import CASES  # noqa: E402
from collect import CUTOFF, PERMISSIVE, ROOT, read  # noqa: E402


def shingles(s, k=5):
    w = re.findall(r"\w+", s.lower())
    return {tuple(w[i:i + k]) for i in range(max(1, len(w) - k + 1))} if w else set()


def near(a, b):
    return len(a & b) / len(a | b) if a and b else 0.0


@functools.cache
def eval_repos():
    """Repositories in any benchmark we may report on. Nothing from them may be trained on."""
    man = ROOT / "eval" / "ReviewBench" / "corpus" / "manifest.json"
    got = {p["nwo"].lower() for p in json.loads(man.read_text())} if man.exists() else set()
    return got | {"getsentry/sentry", "grafana/grafana", "calcom/cal.com", "discourse/discourse", "keycloak/keycloak"}


def duplicates(rows, limit=0.7):
    """Pairs of near-identical examples. A family must stay in one split."""
    sh = [(shingles(r["comment"], 3), shingles(r["hunk"])) for r in rows]
    # ponytail: all pairs, fine for hundreds; use MinHash buckets from about 20,000 rows
    return [(i, j) for i in range(len(rows)) for j in range(i) if near(sh[i][1], sh[j][1]) >= limit
            and (rows[i]["comment"] == rows[j]["comment"] or near(sh[i][0], sh[j][0]) >= limit)]


STEPS = [
    ("collected", lambda r: True),
    ("a human comment, not a negative row", lambda r: not r.get("negative") and not r.get("bot")),
    ("comment and file still on GitHub", lambda r: r["ok"]),
    ("written before the cutoff", lambda r: r.get("created_at", "9") < CUTOFF),
    ("permissive licence today", lambda r: r.get("licence") in PERMISSIVE),
    ("not the author's own comment", lambda r: not r.get("self")),
    ("hunk matches the file at that commit", lambda r: r.get("hunk_matches")),
    ("commented lines changed later", lambda r: r.get("fix")),
    ("more than 20 characters", lambda r: len(r["comment"]) > 20),
    ("repository not used for evaluation", lambda r: r["repo"].lower() not in eval_repos()),
]


def funnel(rows):
    out, left = [], rows
    for name, keep in STEPS:
        left = [r for r in left if keep(r)]
        out.append((name, len(left)))
    return out, left


def fix_diff(r, around=12):
    a, b = r["base_text"].split("\n"), r["fix_text"].split("\n")
    out = []
    for h in difflib.SequenceMatcher(None, a, b, autojunk=False).get_grouped_opcodes(3):
        if h[0][1] - around <= r["line"] <= h[-1][2] + around:
            for tag, i1, i2, j1, j2 in h:
                out += [" " + x for x in a[i1:i2]] if tag == "equal" else ["-" + x for x in a[i1:i2]] + ["+" + x for x in b[j1:j2]]
    return "\n".join(out)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--sheet", nargs=2, metavar=("N", "OUT"))
    a = p.parse_args()
    rows = read("enriched.jsonl")
    final = []
    for src in sorted({r["source"] for r in rows}):
        mine = [r for r in rows if r["source"] == src]
        steps, left = funnel(mine)
        final += left
        print(f"\n{src}")
        for name, n in steps:
            print(f"  {n:4}  {name}")
        live = [r for r in mine if r["ok"]]
        yrs = Counter(r["created_at"][:4] for r in live)
        print("  years", dict(sorted(yrs.items())), "| lost:", dict(Counter(r["why"] for r in mine if not r["ok"])))
        print("  licences", dict(Counter(r.get("licence") for r in mine).most_common(8)), "| repositories", len({r["repo"] for r in mine}))
        if src == "codereviewer":
            print("  published fix commit is the first one that touches the lines:", sum(r.get("fix") == r["fix_given"] for r in live), "of", len(live))
        size = [len(r["base_text"]) + len(r.get("fix_text") or "") + len(r["hunk_full"]) for r in left] or [0]
        print(f"  mean size of a usable record {sum(size) / len(size) / 1000:.1f} kB")
    dup = duplicates(rows)
    print(f"\nnear duplicates: {len(dup)} pairs,", sum(rows[i]["source"] != rows[j]["source"] for i, j in dup), "across sources")
    bench = [shingles("\n".join(c["files"].values())) for c in CASES]
    print("closest example to a planted case:", f"{max(near(shingles(r['hunk']), b) for r in rows for b in bench):.2f} (Jaccard, 5-token shingles)")
    print("usable in total:", len(final))
    if a.sheet:
        n, out = int(a.sheet[0]), Path(a.sheet[1])
        rng, by = random.Random(11), {}
        for r in final:
            by.setdefault(r["source"], []).append(r)
        pick = [r for rs in by.values() for r in rng.sample(rs, min(len(rs), n // len(by)))]
        out.write_text("\n".join(f"##### {r['id']} {r['path']}:{r['line']}\n{chr(10).join(r['hunk_full'].splitlines()[-14:])}\n>>> {r['comment']}\n--- later\n"
                                 f"{fix_diff(r)[:1300]}\n" for r in pick))
        print(f"{len(pick)} examples to label in {out}")


if __name__ == "__main__":
    main()
