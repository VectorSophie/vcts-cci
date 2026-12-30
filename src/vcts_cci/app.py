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
import urllib.request

from .ci import SpecError, parse_spec
from .store import GB, config_path, tree_size

API = "https://api.github.com"
b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()
stamp = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))


class App:
    """Authenticates as a GitHub App. The private key stays on the controller; tokens last an hour and are held in memory."""

    def __init__(self, app_id, key, api=API):
        self.id, self.key, self.api = str(app_id), os.path.expanduser(key), api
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

    def token(self, repo):
        """A token for this one repository, with only what the controller uses."""
        tok, until = self.tokens.get(repo, ("", 0))
        if time.time() > until - 300:
            inst = self.call("GET", f"/repos/{repo}/installation")["id"]
            r = self.call("POST", f"/app/installations/{inst}/access_tokens",
                          {"repositories": [repo.split("/")[1]], "permissions": {"checks": "write", "contents": "read", "metadata": "read"}})
            tok, until = r["token"], time.time() + 3600
            self.tokens[repo] = (tok, until)
        return tok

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


def poller(app, source, repos):
    """Queue jobs for branch heads that moved and for new tags. A repository's first poll only records where its refs are.

    Pull requests from the same repository are covered by the push of their branch. Forks are never run automatically:
    their code is a stranger's, and `cci ci run` can start one by hand after a look at it.
    """
    default = {}

    def poll(c):
        for repo in repos:
            tok = app.token(repo)
            info = app.call("GET", f"/repos/{repo}", token=tok, etag=True)
            if info:
                default[repo] = info["default_branch"]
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
            try:
                queue(c, source, repo, refs, default.get(repo))
            except Exception:
                app.etags.pop(path, None)  # look again next time instead of losing this push
                app.etags.pop(tpath, None)
                raise
    return poll


def queue(c, source, repo, heads, default):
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
                if jobs:
                    # a tag can only be pushed by someone who could push the default branch too
                    c.submit(repo, sha, ref, "push", jobs, trusted=ref == f"refs/heads/{default}" or ref.startswith("refs/tags/"))
            except SpecError as e:
                c.q("INSERT INTO ci(repo,sha,ref,event,name,spec,trusted,state,conclusion,note,queued,ended) VALUES(?,?,?,'push','config','{}',0,'done','failure',?,?,?)",
                    repo, sha, ref, f".cci/ci.toml: {e}", time.time(), time.time())
        c.q("INSERT INTO ci_seen VALUES(?,?,?) ON CONFLICT(repo,ref) DO UPDATE SET sha=excluded.sha", repo, ref, sha)
    c.q("INSERT OR IGNORE INTO ci_seen VALUES(?,?,'')", repo, TAGS)
    for ref in seen.keys() - heads.keys() - {TAGS}:
        c.q("DELETE FROM ci_seen WHERE repo=? AND ref=?", repo, ref)
