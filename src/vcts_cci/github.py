"""Pull requests through the `gh` CLI. This module can build a review payload; it cannot send one."""
import json
import re
import subprocess

from .diff import git, load_range


def gh(path):
    p = subprocess.run(["gh", "api", path], capture_output=True, text=True)
    if p.returncode:
        raise SystemExit(f"gh api {path}: {p.stderr.strip()[:300]}")
    return json.loads(p.stdout)


def fetch(ref, store):
    m = re.fullmatch(r"([\w.-]+)/([\w.-]+)#(\d+)", ref) or re.fullmatch(r"https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)/?.*", ref)
    if not m or {m[1], m[2]} & {".", ".."}:
        raise SystemExit("pull request must look like owner/repo#12 or its URL")
    slug, num = f"{m[1]}/{m[2]}", int(m[3])
    pr = gh(f"repos/{slug}/pulls/{num}")
    path = f"repos/{m[1]}__{m[2]}.git"
    store.preflight(min(pr["base"]["repo"]["size"] * 1024, 10**9), f"cloning {slug}")
    dest = store.inside(path)
    auth = ["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential"]
    if not dest.exists():
        store.register(path, "repo", "partial", slug)
        # A blobless clone makes `git grep` fetch blobs one by one, so only use it where a full clone would hurt.
        lazy = ["--filter=blob:none"] if pr["base"]["repo"]["size"] > 100_000 else []
        subprocess.run(["git", *auth, "clone", "-q", "--bare", *lazy, f"https://github.com/{slug}.git", str(dest)], check=True)
    git(dest, "config", "credential.helper", "!gh auth git-credential")  # lazy blob fetches need it too
    git(dest, "fetch", "-q", "origin", f"+refs/pull/{num}/head:refs/cci/{num}", f"+refs/heads/{pr['base']['ref']}:refs/cci/{num}-base")
    store.register(path, "repo", "cached", slug)
    change = load_range(dest, f"{pr['base']['sha']}...{pr['head']['sha']}")
    change.label = f"{slug}#{num}"
    return slug, change


def clean(s):
    """Model text goes on a public page: no pings, no HTML, no issue cross-references."""
    s = s.replace("<", "&lt;")
    return re.sub(r"([@#])(?=\w)", "\\1\u200b", s)


def fence(code):
    ticks = "`" * max(3, 1 + max((len(x) for x in re.findall(r"`+", code)), default=0))
    return f"{ticks}\n{code}\n{ticks}"


def payload(change, findings):
    """The exact body for POST /repos/{slug}/pulls/{n}/reviews. GitHub only accepts lines inside the U3 diff."""
    inline, rest = [], []
    for f in findings:
        body = f"**{clean(f['issue'])}**\n\n{clean(f['failure'])}\n\n{f['severity']} {f['category']}, confidence {f['confidence']:.2f}"
        if f["suggestion"].strip():
            body += "\n\nPossible fix:\n" + fence(f["suggestion"])
        body += f"\n<!-- vcts-cci:{f['fp']} -->"
        target = next(x for x in change.files if x.path == f["file"])
        hunk = next((h for h in target.hunks if h.span[0] <= f["line_end"] <= h.span[1]
                     and any(k != "-" and no == f["line_end"] for k, no, _ in h.lines)), None)
        if hunk:
            c = {"path": f["file"], "side": "RIGHT", "line": f["line_end"], "body": body}
            if hunk.span[0] <= f["line_start"] < f["line_end"]:
                c |= {"start_line": f["line_start"], "start_side": "RIGHT"}
            inline.append(c)
        else:
            rest.append(f"{f['file']}:{f['line_start']}\n{body}")
    summary = f"{len(findings)} finding(s) on {len(change.files)} reviewed file(s). Advisory only."
    if change.omitted:
        summary += "\n\nNot reviewed:\n" + "\n".join(f"- `{p}`: {why}" for p, why in change.omitted[:30])
        summary += f"\n- and {len(change.omitted) - 30} more" if len(change.omitted) > 30 else ""
    return {"commit_id": change.rev, "event": "COMMENT", "body": "\n\n".join([summary, *rest]), "comments": inline}
