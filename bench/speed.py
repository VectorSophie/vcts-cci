"""One PR-sized request per profile, with the server's own timings.  python3 bench/speed.py PROFILE... [--tokens 1500]"""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from vcts_cci import context, diff, review  # noqa: E402
from vcts_cci.model import chat, serve  # noqa: E402
from vcts_cci.store import Store, load_config  # noqa: E402


def peak_mb(pid):
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith("VmHWM"):
            return int(line.split()[1]) // 1024


def temp():
    for z in Path("/sys/class/thermal").glob("thermal_zone*"):
        if (z / "type").read_text().strip() == "x86_pkg_temp":
            return int((z / "temp").read_text()) // 1000


p = argparse.ArgumentParser()
p.add_argument("profile", nargs="+")
p.add_argument("--tokens", type=int, default=1500, help="approximate prompt size")
p.add_argument("--repo", default=".")
p.add_argument("--range", required=True, help="a real commit range to take the prompt from")
a = p.parse_args()
cfg = load_config()
text = "\n\n".join(t for t, _ in context.build(diff.load(a.repo, rev_range=a.range), "symbols", 4000, 9)[0])[: a.tokens * 3]
print("profile   load_s  prompt  prefill_tok/s  first_token_s  gen_tok/s  total_s  warm_s  peak_rss_mb  temp_c")
for name in a.profile:
    prof = {"model": name} | cfg["models"][name]
    with serve(prof, Store(cfg)) as (base, load):
        s, u = review.messages(text, "")
        t = time.time()
        r = chat(base, prof, s, u, review.SCHEMA, 96)
        total = time.time() - t
        t = time.time()
        chat(base, prof, s, u, review.SCHEMA, 8)  # same prefix again: what the prompt cache saves
        warm, tm = time.time() - t, r["timings"] or {}
        print(f"{name:9} {load:6.1f} {r['prompt_tokens']:7} {tm.get('prompt_per_second', 0):14.1f} {tm.get('prompt_ms', 0)/1000:14.1f} "
              f"{tm.get('predicted_per_second', 0):10.1f} {total:8.1f} {warm:7.1f} {peak_mb(prof['_pid']) if '_pid' in prof else '-':>12} {temp():>7}", flush=True)
