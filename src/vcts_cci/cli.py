import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from . import app, ci, context, diff, github, review
from .model import serve
from .store import GB, LABELS, Store, config_path, load_config, mem_available


def show(change, findings, stats, verbose):
    shown = [f for f in findings if f["state"] == "shown"]
    for f in shown:
        lines = f["line_start"] if f["line_start"] == f["line_end"] else f"{f['line_start']}-{f['line_end']}"
        print(f"\n[{f['id']}] {f['file']}:{lines}  {f['severity']} {f['category']}  confidence {f['confidence']:.2f}")
        print(f"  {f['issue']}\n  > {f['evidence'].strip()}\n  {f['failure']}")
        if f["suggestion"].strip():
            print("  fix: " + f["suggestion"].strip().replace("\n", "\n       "))
    held = {}
    for f in findings:
        if f["state"] != "shown":
            why = f.get("why", f["state"])
            held[why] = held.get(why, 0) + 1
            if verbose:
                print(f"\n  withheld ({why}): {f.get('file')}:{f.get('line_start')} {f.get('issue')}")
    print(f"\n{change.label}: {len(shown)} finding(s) in {len(change.files)} file(s)")
    if held:
        print("withheld: " + ", ".join(f"{n} {why}" for why, n in held.items()))
    if change.omitted:
        print("not reviewed:")
        for p, why in change.omitted[:None if verbose else 15]:
            print(f"  {p}: {why}")
        if len(change.omitted) > 15 and not verbose:
            print(f"  and {len(change.omitted) - 15} more (-v lists them)")
    if change.context_left_out:
        print(f"reference code left out: {len(change.context_left_out)} snippet(s)" + "".join(f"\n  {p}: {w}" for p, w in change.context_left_out if verbose))
    print(f"{stats['prompt_tokens']} prompt + {stats['completion_tokens']} output tokens, {stats['calls']} call(s), {stats['seconds']:.1f} s")
    if shown:
        print("label with: cci feedback ID " + "|".join(LABELS[:4]) + "|...")


def cmd_review(a, cfg, store):
    prof = cfg["models"].get(a.model)
    if not prof:
        raise SystemExit(f"no model '{a.model}' in {config_path()}; configured: {', '.join(cfg['models']) or 'none'}")
    prof = dict(prof)
    prof.setdefault("model", a.model)
    if a.cmd == "pr":
        repo, change = github.fetch(a.ref, store)
    else:
        if a.staged and a.range:
            raise SystemExit("--staged and a range are mutually exclusive")
        change = diff.load(a.repo, a.staged, a.range)
        repo = str(change.repo)
    rules = config_path().with_name("rules.md")
    findings, stats = [], {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "seconds": 0.0, "invalid_output": 0}
    if change.files:
        with store.job("review"), serve(prof, store) as (base, load):
            findings, stats = review.run(change, base, prof, a.context, rules.read_text() if rules.exists() else "",
                                         store.muted(repo), store.reported(repo, change) if a.cmd == "pr" else (), a.min_confidence)
            stats["load_seconds"] = load
    store.save_review(repo, change, a.model, a.context, stats, findings)
    shown = [f for f in findings if f["state"] == "shown"]
    if a.cmd == "pr" and not a.json:
        show(change, findings, stats, a.verbose)
        print("\ndry run, nothing was sent. Review payload:")
        print(json.dumps(github.payload(change, shown), indent=2, ensure_ascii=False))
    elif a.json:
        out = {"change": change.label, "findings": shown, "omitted": change.omitted,
               "context_left_out": change.context_left_out, "stats": stats}
        if a.cmd == "pr":
            out["github_payload"] = github.payload(change, shown)
        print(json.dumps(out, indent=2, ensure_ascii=False))
    else:
        show(change, findings, stats, a.verbose)
    return 2 if stats["invalid_output"] else 0


def cmd_feedback(a, cfg, store):
    if a.id is None:
        rows = store.db.execute("SELECT coalesce((SELECT label FROM feedback WHERE finding=f.id ORDER BY id DESC LIMIT 1),"
                                "'unlabeled') l, count(*) n FROM finding f WHERE state='shown' GROUP BY l ORDER BY n DESC").fetchall()
        print("\n".join(f"{r['l']:18} {r['n']}" for r in rows) or "no findings yet")
        return
    if not a.label:
        raise SystemExit("give a label: " + ", ".join(LABELS))
    store.add_feedback(a.id, a.label, a.note, a.fix)
    print(f"finding {a.id}: {a.label}")


def cmd_status(a, cfg, store):
    d = shutil.disk_usage(store.root)
    print(f"root     {store.root}\nused     {store.usage()/GB:.2f} of {store.lim['max_gb']} GB budget")
    print(f"disk     {d.free/GB:.1f} GB free, reserve {store.lim['reserve_gb']} GB\nmemory   {mem_available()/GB:.1f} GB available")
    for r in store.db.execute("SELECT * FROM artifact ORDER BY bytes DESC"):
        print(f"  {r['bytes']/GB:6.2f} GB  {r['kind']:6} {r['status']:9} {r['path']}  {r['source']}")
    for p in store.unmanaged():
        print(f"  unmanaged, never touched by gc: {p}")
    jobs = store.active()
    print(f"jobs     {len(jobs)} active")
    for j in jobs:
        print(f"  {j['id']} {j['kind']} pid {j['pid']} for {time.time()-j['started']:.0f} s")
    print("models   " + (", ".join(cfg["models"]) or f"none configured in {config_path()}"))


def cmd_gc(a, cfg, store):
    todo = store.garbage()
    for path, size, why in todo:
        print(f"{size/GB:6.2f} GB  {path}  ({why})")
    if not todo:
        print("nothing to clean")
    elif a.apply:
        print(f"freed {store.collect()/GB:.2f} GB")
    else:
        print("dry run; --apply removes these")


def cmd_fetch(a, cfg, store):
    """Resumable, size-checked before it starts, hash-checked before it is usable."""
    rel = f"models/{Path(a.url.split('?')[0]).name}"
    dest, part = store.inside(rel), store.inside(rel + ".part")
    if dest.exists():
        print(f"already there: {dest}")
        return
    dest.parent.mkdir(exist_ok=True)
    head = subprocess.run(["curl", "-fsSLI", a.url], capture_output=True, text=True)
    sizes = [int(x.split(":")[1]) for x in head.stdout.splitlines() if x.lower().startswith("content-length:")]
    if head.returncode or not sizes:
        raise SystemExit(f"cannot read the size of {a.url}: {head.stderr.strip()}")
    done = part.stat().st_size if part.exists() else 0
    store.preflight(sizes[-1] - done, f"downloading {dest.name}")
    with store.job("fetch"):
        store.register(rel + ".part", "model", "partial", a.url, size=sizes[-1])
        subprocess.run(["curl", "-fL", "-C", "-", "--retry", "5", "--speed-limit", "10000", "--speed-time", "60", "-sS", "-o", str(part), a.url], check=True)
        with open(part, "rb") as fh:
            got = hashlib.file_digest(fh, "sha256").hexdigest()
        if got != a.sha256.lower():
            raise SystemExit(f"sha256 is {got}, expected {a.sha256}; kept as {part.name}, gc will remove it")
        part.rename(dest)
        store.db.execute("DELETE FROM artifact WHERE path=?", (rel + ".part",))
        store.register(rel, "model", "protected", a.url)
    print(dest)


def cmd_ci(a, cfg, store):
    conf = cfg.get("ci", {})
    if a.do == "review":
        # the controller reads the file before each review, so this needs no restart; one in progress finishes
        app.OFF().unlink(missing_ok=True) if a.to == "on" else app.OFF().write_text(a.to)
        unload = cfg["models"].get(conf.get("review_model", "general"), {}).get("unload")
        if a.to != "on" and unload:  # give the GPU back now instead of when the model's server gets round to it
            try:
                urllib.request.urlopen(urllib.request.Request(unload, method="POST"), timeout=60).read()
                print("model unloaded")
            except OSError as e:
                print(f"could not unload the model: {e}")
        return print({"on": "reviews are on", "off": "reviews are off: pushes are not reviewed, and any that waited are dropped",
                      "halt": "reviews are halted: pushes wait for `cci ci review on`"}[a.to])
    gh = app.App(conf["app_id"], conf["app_key"]) if conf.get("app_id") else None
    source = app.Source(store, gh)
    c = ci.Controller(store, source, gh.report if gh else None, gh.release if gh else None)
    if a.do == "serve":
        if not gh:
            raise SystemExit("serve needs app_id and app_key under [ci]; see docs/operations.md")
        rev = None
        if conf.get("review"):  # true for every polled repository, or a list of them
            name = conf.get("review_model", "general")
            if name not in cfg["models"]:
                raise SystemExit(f"[ci] review needs [models.{name}] in {config_path()}")
            rev = app.reviewer(gh, source, store, c.dblock, {"model": name} | cfg["models"][name], name, conf["review"])
        c.loop(app.poller(gh, source, conf.get("repos", []), rev), conf.get("poll_seconds", 60))
    elif a.do == "work":
        c.loop(until_idle=True)
        a.id = None
        return ci_status(c, a)
    elif a.do == "run":
        if not c.workers:
            raise SystemExit(f"no [worker.NAME] in {config_path()}")
        head = github.gh(f"repos/{a.repo}/commits/{a.ref}")["sha"]
        jobs = source.spec(a.repo, head)
        if not jobs:
            raise SystemExit(f"{a.repo} has no .cci/ci.toml at {a.ref}, and there is none in {config_path().with_name('ci')}")
        ids = c.submit(a.repo, head, a.ref, "manual", jobs, trusted=a.trust, only=a.job)
        print(f"queued {', '.join(map(str, ids)) or 'nothing'} for {a.repo}@{head[:10]}")
    elif a.do == "logs":
        print(c.log(a.id))
    elif a.do == "cancel":
        c.cancel(a.id)
    else:
        return ci_status(c, a)


def ci_status(c, a):
    for r in reversed(c.q("SELECT * FROM ci ORDER BY id DESC LIMIT 20")):
        wait, took = (r["started"] or time.time()) - r["queued"], (r["ended"] or time.time()) - r["started"] if r["started"] else 0
        print(f"{r['id']:5} {r['repo']}@{r['sha'][:8]} {r['name']:18} {json.loads(r['spec']).get('profile', '-'):7} "
              f"{r['conclusion'] or r['state']:10} waited {wait:4.0f} s, ran {took:4.0f} s  {r['note'] or ''}{'  artifact ' + r['artifact'] if r['artifact'] else ''}")


def main(argv=None):
    p = argparse.ArgumentParser(prog="cci", description="Review a change with a local or self-hosted model.")
    s = p.add_subparsers(dest="cmd", required=True)
    for name, text in (("review", "review local changes (default: everything uncommitted)"), ("pr", "review a GitHub pull request; prints, never posts")):
        r = s.add_parser(name, help=text)
        r.set_defaults(fn=cmd_review)
        if name == "pr":
            r.add_argument("ref", help="owner/repo#12 or URL")
        else:
            r.add_argument("range", nargs="?", help="A..B or A...B")
            r.add_argument("--staged", action="store_true")
            r.add_argument("-C", dest="repo", default=".", help="repository path")
        r.add_argument("-m", "--model", default="general", help="general, reviewer-general, reviewer-personal, or any configured name")
        r.add_argument("-c", "--context", choices=context.STRATEGIES, default="cross")
        r.add_argument("--min-confidence", type=float, default=0.0)
        r.add_argument("--json", action="store_true")
        r.add_argument("-v", "--verbose", action="store_true")
    f = s.add_parser("feedback", help="label a finding; without arguments, count labels")
    f.set_defaults(fn=cmd_feedback)
    f.add_argument("id", nargs="?", type=int)
    f.add_argument("label", nargs="?")
    f.add_argument("--note")
    f.add_argument("--fix", metavar="COMMIT", help="commit that fixed it")
    s.add_parser("status", help="disk, memory, artifacts and running jobs").set_defaults(fn=cmd_status)
    g = s.add_parser("gc", help="list removable artifacts; --apply removes them")
    g.set_defaults(fn=cmd_gc)
    g.add_argument("--apply", action="store_true")
    m = s.add_parser("fetch", help="download a GGUF within the disk budget")
    m.set_defaults(fn=cmd_fetch)
    m.add_argument("url")
    m.add_argument("sha256")
    n = s.add_parser("ci", help="run repository jobs on worker VMs").add_subparsers(dest="do", required=True)
    n.add_parser("serve", help="poll GitHub, run jobs, publish check runs")
    n.add_parser("work", help="run what is queued, then exit; publishes nothing")
    n.add_parser("status", help="the last 20 jobs")
    n.add_parser("review", help="off: no reviews; halt: pushes wait for the next on. Both free the model's GPU when its profile has `unload`").add_argument("to", choices=["on", "off", "halt"])
    x = n.add_parser("run", help="queue jobs for a commit by hand")
    x.add_argument("repo", help="owner/name")
    x.add_argument("ref", nargs="?", default="HEAD")
    x.add_argument("--job")
    x.add_argument("--trust", action="store_true", help="let this run write the build cache")
    for name in ("logs", "cancel"):
        n.add_parser(name).add_argument("id", type=int)
    for q in n.choices.values():
        q.set_defaults(fn=cmd_ci)
    a = p.parse_args(argv)
    cfg = load_config()
    return a.fn(a, cfg, Store(cfg))


if __name__ == "__main__":
    sys.exit(main())
