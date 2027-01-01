"""CI controller: a persistent queue, and jobs that run in throwaway containers on worker VMs.

The controller holds the credentials and fetches the source. A worker holds nothing: it gets one commit over ssh, runs it
in a container that is deleted afterwards, and hands back a log and an optional tar. Everything a worker returns is bytes
to store, never something to unpack or execute here.
"""
import base64
import fnmatch
import gzip
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tarfile
import tempfile
import threading
import time
import tomllib
from pathlib import Path

from .store import GB, config_path, pid_born, tree_size

MB = 10**6
# cpus, memory GB, disk GB, processes
PROFILES = {"small": (1, 2, 10, 512), "medium": (2, 6, 20, 1024), "large": (4, 12, 40, 2048), "xlarge": (8, 24, 80, 4096)}
LIMITS = {"log_mb": 20, "artifact_mb": 500, "cache_mb": 2000, "log_days": 30, "artifact_days": 7, "logs_gb": 1, "artifacts_gb": 10,
          "worker_cache_gb": 40, "worker_free_gb": 30, "prune_below_gb": 100, "max_timeout": 120}
SCHEMA = """
CREATE TABLE IF NOT EXISTS ci(id INTEGER PRIMARY KEY, repo TEXT, sha TEXT, ref TEXT, event TEXT, name TEXT, spec TEXT,
  trusted INTEGER, state TEXT, conclusion TEXT, note TEXT, worker TEXT, attempt INTEGER DEFAULT 0, check_id INTEGER, reported TEXT,
  queued REAL, started REAL, ended REAL, artifact TEXT, UNIQUE(repo, sha, event, name, queued));
CREATE INDEX IF NOT EXISTS ci_state ON ci(state);
CREATE TABLE IF NOT EXISTS ci_seen(repo TEXT, ref TEXT, sha TEXT, PRIMARY KEY(repo, ref));
"""
# Runs inside the container as root of its own user namespace. Variables come from the environment, never from interpolation.
ENTRY = r"""set -eu
export CI=true CCI=true GITHUB_WORKSPACE=/work RUNNER_TEMP=/tmp/runner DEBIAN_FRONTEND=noninteractive
export GITHUB_SHA="$CCI_SHA" GITHUB_REF="$CCI_REF" GITHUB_REPOSITORY="$CCI_REPO"
[ ! -f /in/cache.tar ] || tar xf /in/cache.tar -C / || echo "cci: cache unreadable, ignored"
[ ! -f /in/secrets.env ] || . /in/secrets.env
git config --system --add safe.directory '*'
git init -q /work && cd /work
git fetch -q --update-shallow /in/repo.git "$CCI_SHA" && git checkout -q "$CCI_SHA"
git remote add origin "https://github.com/$CCI_REPO.git"
mkdir -p "$RUNNER_TEMP"
as=""
if id runner >/dev/null 2>&1; then chown -R runner /work "$RUNNER_TEMP"
# the cache was unpacked as root, which made missing parents (~/.cargo for ~/.cargo/registry) root's: give them back
for p in $CCI_CACHE; do d=${p%/*}; while [ "${d#/home/runner/}" != "$d" ]; do [ ! -d "$d" ] || chown runner: "$d"; d=${d%/*}; done; done
as="setpriv --reuid=runner --regid=runner --init-groups env HOME=/home/runner"; fi
rc=0; $as bash -eo pipefail /in/job.sh </dev/null || rc=$?
cd /work; shopt -s nullglob globstar dotglob
IFS=$'\n'
set -- $CCI_ARTIFACTS; [ $# -eq 0 ] || tar cf /artifacts.tar -- "$@" || echo "cci: some artifacts were not found"
set -- $CCI_CACHE; [ $rc -ne 0 ] || [ $# -eq 0 ] || tar cPf /cache.tar --transform 's,^/,,' -- "$@" || rm -f /cache.tar
exit $rc
"""
# The same on a Windows worker, in Git Bash as the worker's account. No container: the job directory is the isolation,
# and it is removed afterwards. The checkout's parent holds repo.git, job.sh and, at the end, artifacts.tar.
WIN_ENTRY = r"""set -eu
d=$PWD
export CI=true CCI=true GITHUB_WORKSPACE="$d/work" RUNNER_TEMP="$d/tmp"
export GITHUB_SHA="$CCI_SHA" GITHUB_REF="$CCI_REF" GITHUB_REPOSITORY="$CCI_REPO"
git init -q work && cd work
git fetch -q --update-shallow ../repo.git "$CCI_SHA" && git checkout -q "$CCI_SHA"
git remote add origin "https://github.com/$CCI_REPO.git"
mkdir -p "$RUNNER_TEMP"
rc=0; bash -eo pipefail ../job.sh </dev/null || rc=$?
shopt -s nullglob globstar dotglob
IFS=$'\n'
set -- $CCI_ARTIFACTS; [ $# -eq 0 ] || tar cf "$d/artifacts.tar" -- "$@" || echo "cci: some artifacts were not found"
exit $rc
"""
OSES = ("linux", "windows")


class SpecError(ValueError):
    pass


def parse_spec(text):
    """Jobs from .cci/ci.toml. The file comes from the commit under test, so every value is checked."""
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise SpecError(f"not valid TOML: {e}")
    jobs = raw.get("job")
    if not isinstance(jobs, dict) or not 1 <= len(jobs) <= 20:
        raise SpecError("needs between 1 and 20 [job.NAME] tables")
    out = {}
    known = {"run", "image", "profile", "timeout", "env", "artifacts", "cache", "branches", "tags", "os", "paths", "schedule", "secrets", "release"}
    for name, j in jobs.items():
        bad = lambda why: SpecError(f"job {name!r}: {why}")
        if not re.fullmatch(r"[A-Za-z0-9][\w.-]{0,40}", name) or not isinstance(j, dict):
            raise SpecError(f"bad job name {name!r}")
        if set(j) - known:
            raise bad(f"unknown key {sorted(set(j) - known)[0]!r}")
        if j.get("os", "linux") not in OSES:
            raise bad(f"os must be one of {', '.join(OSES)}")
        if j.get("os") == "windows" and {"image", "cache"} & set(j):
            raise bad("a windows job runs without a container: no image, and no cache (the worker's account keeps its own)")
        if j.get("os") == "windows" and j.get("secrets"):
            # the account outlives the job there, so an earlier untrusted job could leave something that reads a later job's secrets
            raise bad("a windows job gets no secrets: nothing separates it from what earlier jobs left in the worker's account")
        j = {"image": "localhost/cci-base", "profile": "medium", "timeout": 30, "env": {}, "artifacts": [], "cache": [], "branches": [], "tags": [], "os": "linux",
             "paths": [], "schedule": "", "secrets": [], "release": False} | j
        if not isinstance(j.get("run"), str) or not j["run"].strip():
            raise bad("needs a run script")
        if not isinstance(j["image"], str) or not re.fullmatch(r"[a-z0-9][\w./:@-]{0,200}", j["image"]):
            raise bad("bad image")
        if j["profile"] not in PROFILES:
            raise bad(f"profile must be one of {', '.join(PROFILES)}")
        if type(j["timeout"]) is not int or not 1 <= j["timeout"] <= LIMITS["max_timeout"]:
            raise bad(f"timeout must be 1 to {LIMITS['max_timeout']} minutes")
        if not isinstance(j["env"], dict) or not all(re.fullmatch(r"[A-Za-z_]\w*", k) and not k.startswith("CCI") and isinstance(v, str) and "\0" not in v for k, v in j["env"].items()):
            raise bad("env must map names to strings")
        for key in ("artifacts", "cache", "branches", "tags", "paths", "secrets"):
            if not isinstance(j[key], list) or not all(isinstance(x, str) and x and "\n" not in x and not x.startswith("-") for x in j[key]):
                raise bad(f"{key} must be a list of strings")
        if not all(x.startswith("/") and ".." not in x for x in j["cache"]):
            raise bad("cache paths must be absolute")
        if not all(re.fullmatch(r"[A-Za-z_]\w*", x) and not x.startswith("CCI") for x in j["secrets"]):
            raise bad("secrets must be a list of variable names")
        if not isinstance(j["schedule"], str) or j["schedule"] and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", j["schedule"]):
            raise bad("schedule must be a time of day like 03:30")
        if j["release"] not in (True, False) or j["release"] and not (j["artifacts"] and j["tags"]):
            raise bad("release must be true or false, and needs artifacts and tags")
        out[name] = j
    return out


def wanted(spec, ref, changed=None):
    """Whether a pushed ref runs this job: a tag only runs jobs whose `tags` match it, a branch those it is not filtered from.

    `changed` lists the files the push touched, or is None when that is not known, which runs the job."""
    if ref.startswith("refs/tags/"):
        return any(fnmatch.fnmatchcase(ref.removeprefix("refs/tags/"), t) for t in spec.get("tags", []))
    if (spec.get("tags") or spec.get("schedule")) and not spec["branches"]:
        return False
    if spec.get("paths") and changed is not None and not any(fnmatch.fnmatchcase(f, p) for f in changed for p in spec["paths"]):
        return False
    return not spec["branches"] or ref.removeprefix("refs/heads/") in spec["branches"]


def fits(profile, worker, running, os_="linux"):
    """Whether a worker runs this system and has room, given the profiles already running on it."""
    if worker.get("os", "linux") != os_:
        return False
    want, used = PROFILES[profile], [PROFILES[p] for p in running]
    return (sum(p[0] for p in used) + want[0] <= worker["cpus"] and sum(p[1] for p in used) + want[1] <= worker["memory_gb"])


class Worker:
    def __init__(self, name, cfg):
        self.name, self.cfg = name, cfg
        self.windows = cfg.get("os", "linux") == "windows"
        # Git Bash paths: GNU tar reads C:/x as host C, path x
        self.root, self.bash = cfg.get("root", "/c/cci"), cfg.get("bash", r"C:\Program Files\Git\bin\bash.exe")
        self.ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
                    "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes"]
        if cfg.get("key"):
            key = os.path.expanduser(cfg["key"])
            self.ssh += ["-i", key, "-o", "IdentitiesOnly=yes", "-o", f"UserKnownHostsFile={Path(key).with_name('known_hosts')}"]
        self.opts = self.ssh[1:]
        self.ssh += [cfg["host"], "--"]

    def upload(self, local, remote):
        """A file to the worker over SFTP. Windows workers get the bundle this way: PowerShell, which Windows OpenSSH runs
        every command through, reads stdin too, and only part of it reaches bash (70 kB arrived as 34 kB)."""
        drive = re.sub(r"^/([A-Za-z])/", r"\1:/", remote)
        subprocess.run(["scp", "-q", *self.opts, str(local), f"{self.cfg['host']}:{drive}"], check=True, timeout=600, capture_output=True)

    def command(self, script):
        if not self.windows:
            return "bash -c " + shlex.quote(script)
        # Windows OpenSSH hands the command to PowerShell, whose quoting is not bash's and which drops double quotes on the way to a
        # program. Base64 needs no quoting; IFS and noglob keep the decoded script one word. stdout passes as bytes, stdin does
        # not (see upload), and PowerShell reports any failure as 1 unless told to pass the code on.
        b64 = base64.b64encode(("unset IFS; set +f\n" + script).encode()).decode()
        return f"& '{self.bash}' -c 'set -f;IFS=;eval $(echo {b64}|base64 -d)'; exit $LASTEXITCODE"

    def popen(self, script, **kw):
        return subprocess.Popen([*self.ssh, self.command(script)], **kw)

    def run(self, script, timeout=60, **kw):
        return subprocess.run([*self.ssh, self.command(script)], timeout=timeout, capture_output=True, **kw)

    def health(self):
        """None when the worker can take jobs, otherwise the reason."""
        disk = f"mkdir -p {self.root}/jobs && df -BG --output=avail {self.root}" if self.windows else "df -BG --output=avail /srv"
        try:
            r = self.run(f"{disk} | tail -1", 20)
        except subprocess.TimeoutExpired:
            return "ssh timed out"
        if r.returncode:
            return r.stderr.decode(errors="replace").strip()[-200:] or "ssh failed"
        free = int(re.sub(rb"\D", b"", r.stdout) or 0)
        return None if free >= LIMITS["worker_free_gb"] else f"only {free} GB free on {self.root if self.windows else '/srv'}"

    def sweep(self, keep):
        """Remove what a crashed controller left behind and hold the caches under their limit. `keep` lists live job ids."""
        ids = " ".join(f"cci-{i}" for i in keep)
        if self.windows:
            self.run(f"""keep=" {ids} "
for d in {self.root}/jobs/cci-*; do [ -e "$d" ] || continue; n=${{d##*/}}; case "$keep" in *" ${{n%.tar}} "*) ;; *) rm -rf -- "$d";; esac; done""", 300)
            return
        self.run(f"""keep=" {ids} "
for c in $(sudo podman ps -a --format '{{{{.Names}}}}' | grep '^cci-'); do case "$keep" in *" $c "*) ;; *) sudo podman rm -f -t 0 -v $c >/dev/null;; esac; done
for n in $(sudo podman network ls --format '{{{{.Name}}}}' | grep '^cci-'); do case "$keep" in *" $n "*) ;; *) sudo podman network rm -f $n >/dev/null;; esac; done
for d in /srv/jobs/cci-*; do [ -d "$d" ] || continue; case "$keep" in *" ${{d##*/}} "*) ;; *) rm -rf -- "$d";; esac; done
rm -f /srv/cache/*.part
total=0; ls -t /srv/cache/ | while read -r f; do s=$(stat -c %s "/srv/cache/$f"); total=$((total+s)); [ $total -le {LIMITS['worker_cache_gb'] * GB} ] || rm -f -- "/srv/cache/$f"; done
free=$(df -BG --output=avail /srv | tail -1 | tr -dc 0-9)
[ $free -ge {LIMITS['prune_below_gb']} ] || sudo podman image prune -a -f --filter label!=cci.keep >/dev/null""", 300)


def cache_key(repo, name, image, paths):
    return hashlib.sha256("\0".join([repo, name, image, *paths]).encode()).hexdigest()[:24]


def start_script(jid, spec, repo, sha, ref, w=None):
    cpus, mem, disk, pids = PROFILES[spec["profile"]]
    c, d = f"cci-{jid}", f"/srv/jobs/cci-{jid}"
    env = spec["env"] | {"CCI_REPO": repo, "CCI_SHA": sha, "CCI_REF": ref, "CCI_ARTIFACTS": "\n".join(spec["artifacts"]), "CCI_CACHE": "\n".join(spec["cache"])}
    if w and w.windows:
        # ponytail: no cgroups on Windows; the profile only decides how many jobs share the machine. timeout stops bash, and
        # OpenSSH ends the session's job object when the channel closes, which takes the programs the job started with it.
        d = f"{w.root}/jobs/{c}"
        exports = "\n".join(f"export {k}={shlex.quote(v)}" for k, v in env.items())
        return f"""set -e
rm -rf {d}; mkdir -p {d}; tar x -C {d} -f {d}.tar; rm -f {d}.tar; cd {d}
{exports}
exec timeout -k 30 {spec['timeout'] * 60} bash entry.sh 2>&1"""
    args = ["sudo", "podman", "run", "--name", c, "--network", c, "--dns", "1.1.1.1", "--dns", "8.8.8.8", "--userns=auto:size=65536",
            f"--cpus={cpus}", f"--memory={mem}g", f"--memory-swap={mem}g", f"--pids-limit={pids}", f"--storage-opt=size={disk}G",
            f"--shm-size={min(mem, 2)}g", f"--timeout={spec['timeout'] * 60}", "--init", "--pull=missing", "--volume", f"{d}:/in:ro",
            *(x for k, v in env.items() for x in ("--env", f"{k}={v}")), "--entrypoint", "bash", spec["image"], "/in/entry.sh"]
    cache = f"/srv/cache/{cache_key(repo, spec['name'], spec['image'], spec['cache'])}.tar" if spec["cache"] else ""
    # Podman's DNS helper drops lookups while networks come and go: 9 of 24 concurrent jobs lost one. Jobs ask public resolvers directly.
    return f"""set -e
mkdir {d}; tar x -C {d}
{f'if [ -f {cache} ]; then ln {cache} {d}/cache.tar; touch {cache}; fi' if cache else ':'}
sudo podman network create --disable-dns -o isolate=true {c} >/dev/null
exec {shlex.join(args)} 2>&1"""


def pack(repo_dir, sha, spec, out, entry=ENTRY, secrets=None):
    """A tar with a shallow bare repository holding one commit, the job script and the entry script, and the job's secrets if any."""
    with tempfile.TemporaryDirectory() as t:
        t = Path(t)
        subprocess.run(["git", "init", "-q", "--bare", str(t / "repo.git")], check=True)
        subprocess.run(["git", "-C", str(t / "repo.git"), "fetch", "-q", "--depth=1", f"file://{repo_dir}", f"{sha}:refs/heads/cci"], check=True)
        (t / "job.sh").write_text(spec["run"])
        (t / "entry.sh").write_text(entry)
        more = []
        if secrets:  # a file, not --env: the worker's process list shows a container's arguments
            (t / "secrets.env").write_text("".join(f"export {k}={shlex.quote(v)}\n" for k, v in secrets.items()))
            more = ["secrets.env"]
        subprocess.run(["tar", "cf", str(out), "-C", str(t), "--owner=0", "--group=0", "--mode=a+rX", "repo.git", "job.sh", "entry.sh", *more], check=True)


def load_secrets(repo, names):
    """The named values from secrets.toml beside the config, under a ["owner/name"] table. Raises when one is missing."""
    p = config_path().with_name("secrets.toml")
    if not p.exists() or p.stat().st_mode & 0o077:
        raise SpecError(f"{p} is missing or readable by others; chmod 600 it")
    have = tomllib.loads(p.read_text()).get(repo, {})
    if missing := [n for n in names if not isinstance(have.get(n), str) or not have[n]]:
        raise SpecError(f"secret {missing[0]} is not set for {repo} in {p}")
    if short := [n for n in names if len(have[n]) < 6]:
        # mask() leaves shorter strings alone, because replacing them would shred the log; so they may not be secrets here
        raise SpecError(f"secret {short[0]} is shorter than 6 characters and could not be kept out of the log")
    return {n: have[n] for n in names}


def mask(log, secrets):
    """Replace secret values in a finished log, which is also what GitHub gets. Lines of a multi-line value count on their own."""
    # shortcut: only the literal value is masked, not an encoding of it (base64, URL); add those if a job ever prints one
    words = sorted({w.encode() for v in secrets.values() for w in [v, *v.splitlines()] if len(w) >= 6}, key=len, reverse=True)
    if words:
        data = log.read_bytes()
        for w in words:
            data = data.replace(w, b"***")
        log.write_bytes(data)


def assets(tar_gz, limit=30):
    """(name, bytes) for the regular files in an artifact tar, by base name. Reads members; never unpacks to disk or follows a link."""
    # shortcut: a file is held in memory while it is uploaded; stream it if artifacts grow past a few hundred MB
    with tarfile.open(tar_gz, "r:gz") as t:
        seen = set()
        for m in t:
            name = re.sub(r"[^\w.+-]", "_", m.name.rstrip("/").rsplit("/", 1)[-1])[:200]
            if m.isfile() and name.strip("._") and name not in seen and len(seen) < limit:
                seen.add(name)
                yield name, t.extractfile(m).read()


class Controller:
    def __init__(self, store, source, report=None, release=None):
        """`source(repo, sha)` returns a local repository that has the commit. `report(row)` publishes a state change.
        `release(row, artifact_path)` attaches a tag job's artifacts to a release and returns a note."""
        self.store, self.source, self.report, self.release = store, source, report, release
        # the limits are module-wide because the spec parser and the workers read them too; one controller per process
        LIMITS.update({k: v for k, v in store.cfg.get("ci", {}).get("limits", {}).items() if k in LIMITS and type(v) is int and v > 0})
        self.root = store.root / "ci"
        for d in ("logs", "artifacts", "tmp"):
            (self.root / d).mkdir(parents=True, exist_ok=True)
        store.db.executescript(SCHEMA)
        self.workers = {n: Worker(n, w) for n, w in store.cfg.get("worker", {}).items()}
        self.live, self.lock, self.cancelled, self.down = {}, threading.Lock(), set(), {}
        self.dblock = threading.RLock()
        self.stopping = False

    def q(self, sql, *a):
        with self.dblock:
            return self.store.db.execute(sql, a).fetchall()

    def set(self, jid, **kw):
        self.q(f"UPDATE ci SET {', '.join(k + '=?' for k in kw)} WHERE id=?", *kw.values(), jid)

    # queue ----------------------------------------------------------------
    def submit(self, repo, sha, ref, event, jobs, trusted, only=None, changed=None):
        ids, now = [], time.time()
        with self.dblock:
            for name, spec in jobs.items():
                if only and name != only or (event == "push" and not wanted(spec, ref, changed)):
                    continue
                self.q("INSERT INTO ci(repo,sha,ref,event,name,spec,trusted,state,queued) VALUES(?,?,?,?,?,?,?,'queued',?)",
                       repo, sha, ref, event, name, json.dumps(spec | {"name": name}), int(trusted), now)
                ids.append(self.q("SELECT last_insert_rowid() i")[0]["i"])
            if event != "manual":  # a newer push replaces older work on the same ref
                for r in self.q("SELECT id FROM ci WHERE repo=? AND ref=? AND event=? AND sha<>? AND state IN ('queued','running')", repo, ref, event, sha):
                    self.cancel(r["id"], "replaced by a newer commit")
        return ids

    def cancel(self, jid, why="cancelled"):
        self.q("UPDATE ci SET state='done', conclusion='cancelled', note=?, ended=? WHERE id=? AND state='queued'", why, time.time(), jid)
        self.q("UPDATE ci SET note=?, conclusion='cancelled' WHERE id=? AND state='running'", why, jid)

    def recover(self):
        """After a crash the containers of the old controller are orphans. Run those jobs once more, then give up."""
        for r in self.q("SELECT id, attempt FROM ci WHERE state='running'"):
            if r["attempt"] < 2:
                self.set(r["id"], state="queued", worker=None, note="controller restarted")
            else:
                self.set(r["id"], state="done", conclusion="failure", note="controller stopped twice during this job", ended=time.time())

    def dispatch(self):
        """Start every queued job that fits, oldest first. Smaller jobs may pass one that does not fit, but only for ten minutes."""
        for r in self.q("SELECT * FROM ci WHERE state='queued' ORDER BY id"):
            spec = json.loads(r["spec"])
            for w in self.workers.values():
                with self.lock:
                    running = [p for wn, p in self.live.values() if wn == w.name]
                    if w.name in self.down or not fits(spec["profile"], w.cfg, running, spec.get("os", "linux")):
                        continue
                    self.live[r["id"]] = (w.name, spec["profile"])
                self.set(r["id"], state="running", worker=w.name, attempt=r["attempt"] + 1, started=time.time(), conclusion=None, note=None)
                threading.Thread(target=self.execute, args=(r["id"], w), daemon=True).start()
                break
            else:
                os_ = spec.get("os", "linux")
                if self.workers and not any(fits(spec["profile"], w.cfg, [], os_) for w in self.workers.values()):
                    self.set(r["id"], state="done", conclusion="failure", note=f"no {os_} worker is big enough for profile {spec['profile']}", ended=time.time())
                elif time.time() - r["queued"] > 600:
                    break

    # one job ---------------------------------------------------------------
    def execute(self, jid, w):
        conclusion, note, art, again = "failure", "", None, False
        try:
            conclusion, note, art = self.attempt(jid, w)
            row = self.q("SELECT * FROM ci WHERE id=?", jid)[0]
            if conclusion == "success" and self.release and art and (self.root / "artifacts" / art).is_file() and json.loads(row["spec"]).get("release") \
                    and row["ref"].startswith("refs/tags/") and row["trusted"]:
                try:
                    note = self.release(row, self.root / "artifacts" / art)
                except Exception as e:  # the build is fine and kept; running it again would not help the upload
                    conclusion, note = "failure", f"built, but the release upload failed: {str(e)[:250]}"
        except Exception as e:  # a broken job must not take the scheduler down with it
            what = "the worker did not answer in time" if isinstance(e, subprocess.TimeoutExpired) else str(e)[:300]
            conclusion, note = "failure", f"cci: {type(e).__name__}: {what}"
            # the worker or the network let the job down, not its own commands: one more try, like after a controller restart
            again = not isinstance(e, SpecError) and self.q("SELECT attempt FROM ci WHERE id=?", jid)[0]["attempt"] < 2
        finally:
            try:
                w.run(f"rm -rf {w.root}/jobs/cci-{jid} {w.root}/jobs/cci-{jid}.tar" if w.windows else
                      f"sudo podman rm -f -t 0 -v cci-{jid}; sudo podman network rm -f cci-{jid}; rm -rf /srv/jobs/cci-{jid}", 90)
            except (subprocess.SubprocessError, OSError):
                pass  # sweep() removes it later
            row = self.q("SELECT conclusion, note FROM ci WHERE id=?", jid)[0]
            if row["conclusion"] == "cancelled":
                conclusion, note = "cancelled", row["note"]
            if again and conclusion != "cancelled" and not self.stopping:
                self.set(jid, state="queued", worker=None, conclusion=None, note=f"trying again after: {note}"[:300])
            elif not self.stopping:  # on shutdown the row stays 'running', and recover() queues it again
                self.set(jid, state="done", conclusion=conclusion, note=note, artifact=art, ended=time.time())
            with self.lock:
                self.live.pop(jid, None)

    def attempt(self, jid, w):
        r = self.q("SELECT * FROM ci WHERE id=?", jid)[0]
        spec = json.loads(r["spec"])
        bundle, log = self.root / "tmp" / f"{jid}.tar", self.root / "logs" / f"{jid}.log"
        # Only trusted commits get secrets: a branch anyone may push must not be able to print them. Others run without.
        secrets = load_secrets(r["repo"], spec["secrets"]) if spec.get("secrets") and r["trusted"] else {}
        try:
            pack(self.source(r["repo"], r["sha"]), r["sha"], spec, bundle, WIN_ENTRY if w.windows else ENTRY, secrets)
            if w.windows:
                w.upload(bundle, f"{w.root}/jobs/cci-{jid}.tar")
            with open(os.devnull if w.windows else bundle, "rb") as src, open(log, "wb") as out:
                p = w.popen(start_script(jid, spec, r["repo"], r["sha"], r["ref"], w), stdin=src, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                # The container also carries its own timeout; this one covers image pulls and a dead worker.
                why = self.pump(jid, p, out, time.time() + spec["timeout"] * 60 + 600)
        finally:
            bundle.unlink(missing_ok=True)
            if secrets and log.exists():
                mask(log, secrets)
        if why:
            return "failure", why, None
        if w.windows:
            art = self.collect(jid, w) if spec["artifacts"] else None
            if p.returncode == 124:
                return "timed_out", f"stopped after {spec['timeout']} minutes", art
            return ("success", "", art) if p.returncode == 0 else ("failure", f"exit code {p.returncode}", art)
        state = w.run(f"sudo podman inspect cci-{jid} --format '{{{{.State.OOMKilled}}}} {{{{.State.ExitCode}}}}'").stdout.decode().split()
        if len(state) != 2:
            return "failure", "the container did not start, see the log", None
        art = self.collect(jid, w) if spec["artifacts"] else None
        if spec["cache"] and p.returncode == 0 and r["trusted"]:
            # Only trusted pushes write the cache, so a pull request cannot poison what the default branch builds with.
            f = f"/srv/cache/{cache_key(r['repo'], spec['name'], spec['image'], spec['cache'])}.tar"
            w.run(f"sudo podman cp cci-{jid}:/cache.tar - | tar xO | head -c {LIMITS['cache_mb'] * MB + 1} > {f}.part; "
                  f"if [ $(stat -c %s {f}.part) -le {LIMITS['cache_mb'] * MB} ] && [ -s {f}.part ]; then mv {f}.part {f}; else rm -f {f}.part; fi", 300)
        if state[0] == "true":
            return "failure", f"killed: used more than the {PROFILES[spec['profile']][1]} GB of profile {spec['profile']}", art
        if p.returncode and time.time() - r["started"] >= spec["timeout"] * 60:
            return "timed_out", f"stopped after {spec['timeout']} minutes", art
        hint = f", which usually means it ran out of the {PROFILES[spec['profile']][1]} GB of profile {spec['profile']}" if p.returncode == 137 else ""
        return ("success", "", art) if p.returncode == 0 else ("failure", f"exit code {p.returncode}{hint}", art)

    def pump(self, jid, p, out, deadline):
        """Copy output to the log up to a limit, then only keep the tail. Returns why it stopped early, or None."""
        cap, size, tail = LIMITS["log_mb"] * MB, 0, b""
        done, why = threading.Event(), []

        def watch():
            while not done.wait(1):
                if time.time() > deadline or self.stopping or self.q("SELECT conclusion c FROM ci WHERE id=?", jid)[0]["c"] == "cancelled":
                    why.append("no answer from the worker before the deadline" if time.time() > deadline else "cancelled")
                    p.kill()
                    return
        threading.Thread(target=watch, daemon=True).start()
        while chunk := p.stdout.read1(65536):
            if size < cap:
                out.write(chunk[:cap - size])
                out.flush()
                tail = chunk[cap - size:]
            else:
                tail = (tail + chunk)[-65536:]
            size += len(chunk)
        if size > cap:
            out.write(b"\n\n[cci: log over %d MB, middle dropped]\n\n" % LIMITS["log_mb"] + tail[-65536:])
        p.wait()
        p.stdout.close()
        done.set()
        return why[0] if why else None

    def collect(self, jid, w):
        """Store the artifact tar as it is. Nothing here opens it: its names and links come from the job."""
        dest, cap = self.root / "artifacts" / f"{jid}.tar.gz", LIMITS["artifact_mb"] * MB
        with open(dest, "wb") as f:
            src = f"cat {w.root}/jobs/cci-{jid}/artifacts.tar 2>/dev/null" if w.windows else f"sudo podman cp cci-{jid}:/artifacts.tar - 2>/dev/null | tar xO"
            p = w.popen(f"{src} | gzip -1 | head -c {cap + 1}", stdout=f, stderr=subprocess.DEVNULL)
            p.wait(600)
        size = dest.stat().st_size
        if size <= 64 or size > cap:
            dest.unlink()
            return "none produced" if size <= 64 else f"dropped, over {LIMITS['artifact_mb']} MB"
        return dest.name

    # upkeep ------------------------------------------------------------------
    def tidy(self):
        """Compress finished logs, then drop old ones and the oldest above the size limit. Only touches its own directories."""
        done = {r["id"] for r in self.q("SELECT id FROM ci WHERE state='done'")}
        for f in (self.root / "logs").glob("*.log"):
            if f.stem.isdigit() and int(f.stem) in done:
                with open(f, "rb") as a, gzip.open(f"{f}.gz.part", "wb") as b:
                    shutil.copyfileobj(a, b)
                os.replace(f"{f}.gz.part", f"{f}.gz")
                f.unlink()
        for sub, days, gb in (("logs", LIMITS["log_days"], LIMITS["logs_gb"]), ("artifacts", LIMITS["artifact_days"], LIMITS["artifacts_gb"])):
            total = 0
            for f in sorted((f for f in (self.root / sub).iterdir() if f.is_file() and not f.is_symlink() and re.fullmatch(r"\d+\.(log|tar)\.gz", f.name)),
                            key=lambda f: -f.stat().st_mtime):
                total += f.stat().st_size
                if time.time() - f.stat().st_mtime > days * 86400 or total > gb * GB:
                    f.unlink()

    def publish(self):
        """Send every state change the outside has not seen. A failed send is retried on the next round."""
        if not self.report:
            return
        for r in self.q("SELECT * FROM ci WHERE event<>'manual' AND state || coalesce(conclusion,'') IS NOT coalesce(reported,'') ORDER BY id LIMIT 50"):
            check = self.report(r, self.log(r["id"], 60000) if r["state"] == "done" else "")
            if check:
                self.set(r["id"], check_id=check, reported=r["state"] + (r["conclusion"] or ""))

    def log(self, jid, last=None):
        base = self.root / "logs" / f"{jid}.log"
        data = base.read_bytes() if base.exists() else gzip.decompress(base.with_name(base.name + ".gz").read_bytes()) if base.with_name(base.name + ".gz").exists() else b""
        return data[-last:].decode(errors="replace") if last else data.decode(errors="replace")

    def loop(self, poll=None, every=60, until_idle=False):
        """One controller per data root. SIGTERM kills running jobs and leaves them to be queued again at the next start."""
        lock = self.root / "controller.lock"
        old = lock.read_text().split() if lock.exists() else []
        if len(old) == 2 and old[0].isdigit() and int(old[0]) != os.getpid() and pid_born(int(old[0])) == old[1]:
            raise SystemExit(f"a controller is already running, pid {old[0]}")
        lock.write_text(f"{os.getpid()} {pid_born(os.getpid())}")

        def stop(*_):
            self.stopping = True
        for s in (signal.SIGTERM, signal.SIGINT):
            signal.signal(s, stop)
        self.recover()
        next_poll = next_care = 0
        try:
            while not self.stopping:
                now = time.time()
                if now >= next_care:
                    self.down = {n: why for n, w in self.workers.items() if (why := w.health())}
                    for n, why in self.down.items():
                        print(f"worker {n} is unavailable: {why}", flush=True)
                    for n, w in self.workers.items():
                        if n not in self.down:
                            with self.lock:
                                keep = list(self.live)
                            w.sweep(keep)
                    self.tidy()
                    next_care = now + 600 if not self.down else now + 30
                if poll and now >= next_poll:
                    try:
                        poll(self)
                    except Exception as e:  # GitHub being down must not stop running jobs
                        print(f"poll failed: {type(e).__name__}: {str(e)[:200]}", flush=True)
                    next_poll = now + every
                self.dispatch()
                self.publish()
                if until_idle and not self.live and (self.down or not self.q("SELECT 1 FROM ci WHERE state='queued'")):
                    break
                time.sleep(0.5)
            for _ in range(200):
                if not self.live:
                    break
                time.sleep(0.1)
        finally:
            lock.unlink(missing_ok=True)
