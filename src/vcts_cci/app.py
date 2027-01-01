"""GitHub side of the CI controller: App tokens, polling for new commits, check runs. Outbound requests only."""
import base64
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import diff, github, review
from .ci import SpecError, assets, parse_spec
from .model import ModelError, serve
from .store import GB, config_path, tree_size

API = "https://api.github.com"
b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
stamp = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


class App:
    """Authenticates as a GitHub App. The private key stays on the controller; tokens last an hour and are held in memory."""

    def __init__(self, app_id, key, api=API, uploads="https://uploads.github.com"):
        self.id, self.key, self.api, self.uploads = str(app_id), os.path.expanduser(key), api, uploads
        self.tokens, self.etags = {}, {}
        if os.stat(self.key).st_mode & 0o077:
            raise SystemExit(f"{self.key} is readable by others; chmod 600 it")

    def jwt(self):
        now = int(time.time())
        body = b64(b'{"alg":"RS256","typ":"JWT"}') + "." + b64(json.dumps({"iat": now - 60, "exp": now + 540, "iss": self.id}).encode())
        sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", self.key], input=body.encode(), capture_output=True, check=True).stdout
        return body + "." + b64(sig)

    def call(self, method, path, body=None, token=None, etag=False):
        """Parsed JSON, or None when an etag request says nothing changed (which does not count against the rate limit)."""
        req = urllib.request.Request(self.api + path, None if body is None else json.dumps(body).encode(), method=method, headers={
            "Authorization": f"Bearer {token or self.jwt()}", "Accept": "application/vnd.github+json", "User-Agent": "vcts-cci",
            "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json"})
        if etag and path in self.etags:
            req.add_header("If-None-Match", self.etags[path])
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                data = json.load(r)
                if etag and r.headers.get("ETag"):
                    self.etags[path] = r.headers["ETag"]
                return data
        except urllib.error.HTTPError as e:
            if e.code == 304:
                return None
            raise RuntimeError(f"{method} {path}: {e.code} {e.read()[:200].decode(errors='replace')}")

    def token(self, repo, contents="read", pulls=None):
        """A token for this one repository, with only what the controller uses. Only a release upload asks to write contents,
        and only a review comment asks for pull requests."""
        tok, until = self.tokens.get((repo, contents, pulls), ("", 0))
        if time.time() > until - 300:
            inst = self.call("GET", f"/repos/{repo}/installation")["id"]
            perms = {"checks": "write", "contents": contents, "metadata": "read"} | ({"pull_requests": pulls} if pulls else {})
            r = self.call("POST", f"/app/installations/{inst}/access_tokens", {"repositories": [repo.split("/")[1]], "permissions": perms})
            tok, until = r["token"], time.time() + 3600
            self.tokens[(repo, contents, pulls)] = (tok, until)
        return tok

    def release(self, row, artifact):
        """Attach a tag job's files to a draft release for the tag, making the draft if there is none. A person publishes it."""
        repo, tag = row["repo"], row["ref"].removeprefix("refs/tags/")
        try:
            tok = self.token(repo, "write")
        except RuntimeError as e:
            raise RuntimeError(f"the App needs Contents: read and write on {repo} ({str(e)[:80]})")
        rel = next((r for r in self.call("GET", f"/repos/{repo}/releases?per_page=30", token=tok) if r["tag_name"] == tag), None) \
            or self.call("POST", f"/repos/{repo}/releases", {"tag_name": tag, "name": tag, "draft": True}, tok)
        have, sent = {a["name"] for a in rel.get("assets", [])}, []
        for name, data in assets(artifact):
            if name in have:  # a second run does not replace what a person may already have checked
                continue
            req = urllib.request.Request(f"{self.uploads}/repos/{repo}/releases/{rel['id']}/assets?name={urllib.parse.quote(name)}", data, method="POST",
                                         headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/octet-stream", "User-Agent": "vcts-cci"})
            try:
                urllib.request.urlopen(req, timeout=900).close()
            except urllib.error.HTTPError as e:
                raise RuntimeError(f"{name}: {e.code} {e.read()[:120].decode(errors='replace')}")
            sent.append(name)
        return f"{len(sent)} file(s) added to {'draft ' if rel.get('draft') else ''}release {tag}" + (f", {len(have)} already there" if have else "")

    def annotate(self, repo, sha, name, title, summary, annotations):
        """A finished, neutral check run: it informs and never blocks."""
        return self.call("POST", f"/repos/{repo}/check-runs", {"name": name, "head_sha": sha, "status": "completed", "conclusion": "neutral",
                         "output": {"title": title[:200], "summary": summary[:60000], "annotations": annotations[:50]}}, self.token(repo))["id"]

    def comment(self, repo, sha, body):
        """Put `body` on every open pull request whose head is `sha`, as one comment that later pushes rewrite.
        Needs the App's "Pull requests: read and write"; without it this raises and the check run stands alone."""
        tok, mark = self.token(repo, pulls="write"), "<!-- cci review -->"
        for pr in self.call("GET", f"/repos/{repo}/commits/{sha}/pulls", token=tok):
            if pr["state"] != "open" or pr["head"]["sha"] != sha:
                continue
            path = f"/repos/{repo}/issues/{pr['number']}/comments"
            # shortcut: looks at the first 100 comments only, so a very long thread gets a second comment; page if that happens
            mine = [c["id"] for c in self.call("GET", path + "?per_page=100", token=tok) if mark in (c["body"] or "")]
            if mine:
                self.call("PATCH", f"/repos/{repo}/issues/comments/{mine[0]}", {"body": f"{mark}\n{body}"[:60000]}, tok)
            else:
                self.call("POST", path, {"body": f"{mark}\n{body}"[:60000]}, tok)

    def report(self, row, log):
        body = {"name": f"cci / {row['name']}", "head_sha": row["sha"], "external_id": str(row["id"]),
                "status": {"queued": "queued", "running": "in_progress", "done": "completed"}[row["state"]]}
        if row["started"]:
            body["started_at"] = stamp(row["started"])
        if row["state"] == "done":
            took = f" in {row['ended'] - row['started']:.0f} s" if row["started"] else ""
            body |= {"conclusion": row["conclusion"], "completed_at": stamp(row["ended"]),
                     "output": {"title": (row["conclusion"] + took)[:200], "summary": (row["note"] or "Finished" + took)[:1000], "text": log_text(log)}}
        path = f"/repos/{row['repo']}/check-runs"
        if row["check_id"]:
            return self.call("PATCH", f"{path}/{row['check_id']}", body, self.token(row["repo"]))["id"]
        return self.call("POST", path, body, self.token(row["repo"]))["id"]


def log_text(log, limit=60000):
    """The end of the log as a code block, inside GitHub's 65,535 character limit."""
    log = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]|[^\t\n\x20-\U0010ffff]", "", log)[-limit:]
    ticks = "`" * max(3, 1 + max((len(x) for x in re.findall(r"`+", log)), default=0))
    return f"{ticks}\n{log}\n{ticks}" if log.strip() else "No output."


class Source:
    """Bare repositories holding just the commits that were asked for."""

    def __init__(self, store, app=None):
        self.root, self.app, self.lock = store.root / "ci" / "repos", app, threading.Lock()
        self.cap = store.lim["repo_cache_gb"] * GB
        self.root.mkdir(parents=True, exist_ok=True)

    def __call__(self, repo, sha):
        if not re.fullmatch(r"[\w-][\w.-]*/[\w-][\w.-]*", repo) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError("need owner/repo and a full commit id")
        env = os.environ | {"GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1"}
        if self.app:  # through the environment, so the token never shows up in the process list
            auth = base64.b64encode(f"x-access-token:{self.app.token(repo)}".encode()).decode()
            env |= {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "http.https://github.com/.extraHeader", "GIT_CONFIG_VALUE_0": f"Authorization: Basic {auth}",
                    "GIT_CONFIG_KEY_1": "credential.helper", "GIT_CONFIG_VALUE_1": ""}
        else:
            env |= {"GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "",
                    "GIT_CONFIG_KEY_1": "credential.helper", "GIT_CONFIG_VALUE_1": "!gh auth git-credential"}
        d = self.root / (repo.replace("/", "__") + ".git")
        # ponytail: one lock for all repositories; fetches are short. Per-repo locks if queues ever wait on it.
        with self.lock:
            if d.exists() and tree_size(d) > self.cap:
                shutil.rmtree(d)
            if not d.exists():
                subprocess.run(["git", "init", "-q", "--bare", str(d)], check=True)
                subprocess.run(["git", "-C", str(d), "config", "uploadpack.allowAnySHA1InWant", "true"], check=True)
            if subprocess.run(["git", "-C", str(d), "cat-file", "-e", sha + "^{commit}"], capture_output=True).returncode:
                p = subprocess.run(["git", "-C", str(d), "fetch", "-q", "--depth=1", f"https://github.com/{repo}.git", sha], env=env, capture_output=True, text=True)
                if p.returncode:
                    raise RuntimeError(f"git fetch: {p.stderr.strip()[-200:]}")
        return d

    def spec(self, repo, sha):
        """The controller's own file for this repository wins, so a migration can be tried without touching the repository."""
        own = config_path().with_name("ci") / (repo.replace("/", "__") + ".toml")
        if own.exists():
            return parse_spec(own.read_text())
        p = subprocess.run(["git", "-C", str(self(repo, sha)), "show", f"{sha}:.cci/ci.toml"], capture_output=True, text=True, errors="replace")
        return parse_spec(p.stdout[:100_000]) if p.returncode == 0 else None


TAGS = "refs/tags/"


def poller(app, source, repos, review=None):
    """Queue jobs for branch heads that moved and for new tags. A repository's first poll only records where its refs are.

    Pull requests from the same repository are covered by the push of their branch. Forks are never run automatically:
    their code is a stranger's, and `cci ci run` can start one by hand after a look at it.
    """
    default, head = {}, {}

    def compare(repo, old, new):
        """(files the push changed or None if too many to list, the commit both sides share)."""
        r = app.call("GET", f"/repos/{repo}/compare/{old}...{new}?per_page=100", token=app.token(repo))
        files = [f["filename"] for f in r.get("files", [])]
        return (files if len(files) < 300 else None), r["merge_base_commit"]["sha"]

    def poll(c):
        for repo in repos:
            tok = app.token(repo)
            info = app.call("GET", f"/repos/{repo}", token=tok, etag=True)
            if info:
                default[repo] = info["default_branch"]
            if head.get(repo):
                scheduled(c, source, repo, default[repo], head[repo])
            path = f"/repos/{repo}/branches?per_page=100"
            heads = app.call("GET", path, token=tok, etag=True)  # ponytail: first 100 branches and tags; paginate when a repo has more
            tpath = f"/repos/{repo}/tags?per_page=100"
            tags = app.call("GET", tpath, token=tok, etag=True)
            if heads is None and tags is None:
                continue
            # an unchanged list (304) comes back as None: ask again without the etag, so the other list's refs stay known
            heads = heads if heads is not None else app.call("GET", path, token=tok)
            tags = tags if tags is not None else app.call("GET", tpath, token=tok)
            refs = {f"refs/heads/{b['name']}": b["commit"]["sha"] for b in heads or []} | {f"refs/tags/{t['name']}": t["commit"]["sha"] for t in tags or []}
            head[repo] = refs.get(f"refs/heads/{default.get(repo)}")
            try:
                queue(c, source, repo, refs, default.get(repo), lambda old, new, repo=repo: compare(repo, old, new), review)
            except Exception:
                app.etags.pop(path, None)  # look again next time instead of losing this push
                app.etags.pop(tpath, None)
                raise
    return poll


def scheduled(c, source, repo, branch, sha, now=None):
    """Queue the default branch's jobs whose daily `schedule` time has passed today and that have not been queued since.
    A controller that was down at that time runs them when it is back."""
    now = now or time.time()
    try:
        jobs = source.spec(repo, sha) or {}
    except SpecError:
        return  # the push that brought the broken file already reported it
    for name, spec in jobs.items():
        if spec["schedule"]:
            h, m = map(int, spec["schedule"].split(":"))
            due = time.mktime((*time.localtime(now)[:3], h, m, 0, 0, 0, -1))
            if due <= now and not c.q("SELECT 1 FROM ci WHERE repo=? AND name=? AND event='schedule' AND queued>=?", repo, name, due):
                c.submit(repo, sha, f"refs/heads/{branch}", "schedule", {name: spec}, trusted=True)


def queue(c, source, repo, heads, default, compare=None, review=None):
    """`compare(old, new)` tells what a push changed; without it every job runs. `review(repo, base, sha, ref)` takes branch pushes."""
    seen = {r["ref"]: r["sha"] for r in c.q("SELECT ref, sha FROM ci_seen WHERE repo=?", repo)}
    # The bare prefix marks that tags were polled before: a controller that only watched branches until now must not take every
    # old tag for a new one, and a repository's first tag still runs.
    tags_known = TAGS in seen
    for ref, sha in heads.items():
        if seen.get(ref) == sha:
            continue
        if seen and (tags_known or not ref.startswith(TAGS)):
            try:
                jobs = source.spec(repo, sha)
                changed = base = None
                old = seen.get(ref) or heads.get(f"refs/heads/{default}")  # a new branch is measured against the default one
                if compare and old and old != sha and not ref.startswith(TAGS) and (review or any(j["paths"] for j in (jobs or {}).values())):
                    try:
                        changed, base = compare(old, sha)
                    except Exception as e:  # not knowing is not a reason to skip a job
                        print(f"compare failed for {repo} {ref}: {str(e)[:150]}", flush=True)
                if jobs:
                    # a tag can only be pushed by someone who could push the default branch too
                    c.submit(repo, sha, ref, "push", jobs, trusted=ref == f"refs/heads/{default}" or ref.startswith("refs/tags/"), changed=changed)
                if review and base and base != sha:
                    review(repo, base, sha, ref)
            except SpecError as e:
                c.q("INSERT INTO ci(repo,sha,ref,event,name,spec,trusted,state,conclusion,note,queued,ended) VALUES(?,?,?,'push','config','{}',0,'done','failure',?,?,?)",
                    repo, sha, ref, f".cci/ci.toml: {e}", time.time(), time.time())
        c.q("INSERT INTO ci_seen VALUES(?,?,?) ON CONFLICT(repo,ref) DO UPDATE SET sha=excluded.sha", repo, ref, sha)
    c.q("INSERT OR IGNORE INTO ci_seen VALUES(?,?,'')", repo, TAGS)
    for ref in seen.keys() - heads.keys() - {TAGS}:
        c.q("DELETE FROM ci_seen WHERE repo=? AND ref=?", repo, ref)


def OFF():
    """`cci ci review off|halt|on` writes or removes this file; the reviewer reads it before each review."""
    return config_path().with_name("review.off")


def state():
    """"" when reviews run, "halt" when pushes wait for the next `on`, "off" when they are not reviewed at all."""
    return (OFF().read_text().strip() or "off") if OFF().exists() else ""


def reviewer(app, source, store, lock, prof, name, repos):
    """`review(repo, base, sha, ref)` for the poller: reviews each push in the background and publishes a neutral check run.

    One at a time, so the model serves one review. The waiting list is the `review_todo` table, one row a branch: a later push
    moves the row's head and keeps its base, so a branch that waited is reviewed once, up to its newest commit."""
    def db(sql, *a):
        with lock:  # the controller's threads share this connection
            return store.db.execute(sql, a).fetchall()

    def pr_base(repo, sha):
        """Where the open pull request headed by `sha` left its target branch, or None when there is no such pull request."""
        tok = app.token(repo, pulls="write")  # the token the comment uses
        for pr in app.call("GET", f"/repos/{repo}/commits/{sha}/pulls", token=tok):
            if pr["state"] == "open" and pr["head"]["sha"] == sha:
                return app.call("GET", f"/repos/{repo}/compare/{pr['base']['sha']}...{sha}?per_page=1", token=tok)["merge_base_commit"]["sha"]

    def one(repo, base, sha, ref):
        try:  # a pull request is reviewed whole on every push, so its comment always covers all of it
            whole = pr_base(repo, sha)
        except Exception as e:
            whole = print(f"reviewing only the push to {repo}@{sha[:8]}: {type(e).__name__}: {str(e)[:150]}", flush=True)
        base = whole or base
        d = source(repo, base)
        source(repo, sha)
        change = diff.collect(diff.Change(d, [base, sha], sha, base, f"{repo}@{ref.removeprefix('refs/heads/')}"))
        if not change.files:
            return
        with lock:
            muted, reported = store.muted(repo), () if whole else store.reported(repo, change)
        with serve(prof, store) as (url, _):
            findings, stats = review.run(change, url, prof, prof.get("context", "cross"), "", muted, reported)
        with lock:  # the controller's threads share this connection
            store.save_review(repo, change, name, prof.get("context", "cross"), stats, findings)
        shown = [f for f in findings if f["state"] == "shown"]
        notes = [{"path": f["file"], "start_line": f["line_start"], "end_line": f["line_end"],
                  "annotation_level": "warning" if f["severity"] == "high" else "notice", "title": github.clean(f["issue"])[:250],
                  "message": github.clean(f"{f['failure']}\n\n{f['severity']} {f['category']}. Label it: cci feedback {f['id']} accepted|false_positive|rejected"
                                          + (f"\n\nPossible fix:\n{f['suggestion']}" if f["suggestion"].strip() else ""))[:60000]} for f in shown]
        held = len(findings) - len(shown)
        summary = (f"{len(shown)} finding(s) in {len(change.files)} file(s) since `{base[:8]}`, by {prof['model']}. Advisory: it misses most problems, "
                   f"so no finding does not mean the change is fine.") + (f"\n\n{held} more were withheld by the checks or the second look." if held else "")
        if change.omitted:
            summary += "\n\nNot reviewed:\n" + "\n".join(f"- `{p}`: {why}" for p, why in change.omitted[:30])
        app.annotate(repo, sha, "cci / review", f"{len(shown)} finding(s)", summary, notes)
        body = f"**cci review of `{sha[:8]}`**: {summary}" + "".join(
            f"\n\n**`{f['file']}:{f['line_start']}`** ({f['severity']} {f['category']}) {github.clean(f['issue'])}\n\n{github.clean(f['failure'])}"
            f"\n\n`cci feedback {f['id']} accepted|false_positive|rejected`" for f in shown)
        try:
            app.comment(repo, sha, body)
        except Exception as e:  # the App may not have the permission; the check run is already up
            print(f"no review comment on {repo}@{sha[:8]}: {type(e).__name__}: {str(e)[:150]}", flush=True)

    def work():
        while True:
            mode = state()
            if mode == "off":
                db("DELETE FROM review_todo")
            elif mode == "halt":  # time spent halted does not count towards the wait for the model
                db("UPDATE review_todo SET since=?", time.time())
            row = None if mode else next(iter(db("SELECT repo, ref, base, sha, since FROM review_todo ORDER BY since LIMIT 1")), None)
            if not row:
                time.sleep(15)
                continue
            repo, ref, base, sha, since = row
            try:
                one(repo, base, sha, ref)
            except ModelError as e:  # cci never loads the model itself: wait for someone to, for half a day
                if time.time() - since < 12 * 3600:
                    time.sleep(300)
                    continue
                print(f"review of {repo}@{sha[:8]} dropped, the model never came: {str(e)[:150]}", flush=True)
            except (Exception, SystemExit) as e:  # a broken review must not stop CI; SystemExit is how git reports
                print(f"review of {repo}@{sha[:8]} skipped: {type(e).__name__}: {str(e)[:200]}", flush=True)
            db("DELETE FROM review_todo WHERE repo=? AND ref=? AND sha=?", repo, ref, sha)  # a push that came meanwhile stays

    def add(repo, base, sha, ref):
        if repos is True or repo in repos:
            db("INSERT INTO review_todo VALUES(?,?,?,?,?) ON CONFLICT(repo, ref) DO UPDATE SET sha=excluded.sha", repo, ref, base, sha, time.time())
    threading.Thread(target=work, daemon=True).start()
    return add
