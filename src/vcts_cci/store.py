"""Persistent state and disk hygiene: one SQLite file under a data root outside any repository."""
import json
import os
import shutil
import sqlite3
import time
import tomllib
from contextlib import contextmanager
from pathlib import Path

GB = 10**9
LABELS = ["accepted", "rejected", "false_positive", "irrelevant", "already_known", "partially_correct", "corrected"]
MUTE = ("rejected", "false_positive", "irrelevant", "already_known")
SCHEMA = """
CREATE TABLE IF NOT EXISTS review(id INTEGER PRIMARY KEY, at REAL, repo TEXT, label TEXT, head TEXT, model TEXT,
  strategy TEXT, stats TEXT, omitted TEXT);
CREATE TABLE IF NOT EXISTS finding(id INTEGER PRIMARY KEY, review INTEGER REFERENCES review(id), fp TEXT, state TEXT,
  body TEXT);
CREATE INDEX IF NOT EXISTS finding_fp ON finding(fp);
CREATE TABLE IF NOT EXISTS feedback(id INTEGER PRIMARY KEY, at REAL, finding INTEGER NOT NULL REFERENCES finding(id),
  label TEXT NOT NULL, note TEXT, fix_commit TEXT);
CREATE TABLE IF NOT EXISTS review_todo(repo TEXT, ref TEXT, base TEXT, sha TEXT, since REAL, PRIMARY KEY(repo, ref));
CREATE TABLE IF NOT EXISTS artifact(path TEXT PRIMARY KEY, kind TEXT, owner TEXT, source TEXT, bytes INTEGER,
  status TEXT, created REAL, used REAL);
CREATE TABLE IF NOT EXISTS job(id INTEGER PRIMARY KEY, kind TEXT, pid INTEGER, born TEXT, started REAL, ended REAL,
  outcome TEXT);
"""
DEFAULTS = {"max_gb": 8, "reserve_gb": 10, "repo_cache_gb": 1, "partial_days": 2}


def config_path():
    return Path(os.environ.get("CCI_CONFIG", "~/.config/vcts-cci/config.toml")).expanduser()


def load_config():
    p = config_path()
    cfg = tomllib.loads(p.read_text()) if p.exists() else {}
    cfg["limits"] = DEFAULTS | cfg.get("limits", {})
    root = os.environ.get("CCI_HOME") or cfg.get("root") or "~/.local/share/vcts-cci"
    cfg["root"] = Path(root).expanduser().resolve()
    cfg.setdefault("models", {})
    return cfg


def pid_born(pid):
    """Start time from /proc, so a recycled pid is not mistaken for our job."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def mem_available():
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable"):
            return int(line.split()[1]) * 1024
    return 0


def tree_size(p):
    if p.is_symlink():
        return 0
    if p.is_file():
        return p.stat().st_blocks * 512
    return sum(os.lstat(os.path.join(d, f)).st_blocks * 512 for d, _, fs in os.walk(p) for f in fs)


class Store:
    def __init__(self, cfg):
        self.cfg, self.root, self.lim = cfg, cfg["root"], cfg["limits"]
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = sqlite3.connect(self.root / "state.sqlite", timeout=20, autocommit=True, check_same_thread=False)  # the CI controller serialises its own threads
        self.db.row_factory = sqlite3.Row
        self.db.executescript("PRAGMA journal_mode=WAL; PRAGMA foreign_keys=ON;" + SCHEMA)

    # reviews and feedback -------------------------------------------------
    def save_review(self, repo, change, model, strategy, stats, findings):
        self.db.execute("BEGIN IMMEDIATE")
        rid = self.db.execute("INSERT INTO review(at,repo,label,head,model,strategy,stats,omitted) VALUES(?,?,?,?,?,?,?,?)",
                              (time.time(), repo, change.label, change.rev or "", model, strategy, json.dumps(stats),
                               json.dumps(change.omitted))).lastrowid
        for f in findings:
            f["id"] = self.db.execute("INSERT INTO finding(review,fp,state,body) VALUES(?,?,?,?)",
                                      (rid, f["fp"], f["state"], json.dumps(f))).lastrowid
        self.db.execute("COMMIT")
        return rid

    def muted(self, repo):
        """Fingerprints whose latest label says the user does not want to see them again in this repo."""
        rows = self.db.execute("SELECT f.fp, b.label FROM feedback b JOIN finding f ON f.id=b.finding "
                               "JOIN review r ON r.id=f.review WHERE r.repo=? ORDER BY b.id", (repo,))
        return {fp for fp, label in dict(map(tuple, rows)).items() if label in MUTE}

    def reported(self, repo, change):
        """Shown on an earlier push of the same pull request."""
        return {r[0] for r in self.db.execute("SELECT fp FROM finding JOIN review r ON r.id=finding.review "
                                              "WHERE r.repo=? AND r.label=? AND r.head<>? AND state='shown'", (repo, change.label, change.rev))}

    def add_feedback(self, finding, label, note, fix):
        if label not in LABELS:
            raise SystemExit(f"label must be one of: {', '.join(LABELS)}")
        if not self.db.execute("SELECT 1 FROM finding WHERE id=?", (finding,)).fetchone():
            raise SystemExit(f"no finding {finding}")
        self.db.execute("INSERT INTO feedback(at,finding,label,note,fix_commit) VALUES(?,?,?,?,?)",
                        (time.time(), finding, label, note, fix))

    # disk -----------------------------------------------------------------
    def inside(self, path):
        """Resolve a managed path; refuse the root itself, anything outside it, and symlinks on the way."""
        p = Path(os.path.abspath(self.root / path))
        if p == self.root or not p.is_relative_to(self.root) or p.resolve() != p:
            raise SystemExit(f"refusing unmanaged path: {path}")
        return p

    def usage(self):
        return tree_size(self.root)

    def preflight(self, need, what):
        promised = sum(max(0, a["bytes"] - (tree_size(self.root / a["path"]) if (self.root / a["path"]).exists() else 0))
                       for a in self.db.execute("SELECT path, bytes FROM artifact WHERE status='partial'")) if self.active() else 0
        free, used = shutil.disk_usage(self.root).free - promised, self.usage() + promised
        if free - need < self.lim["reserve_gb"] * GB:
            raise SystemExit(f"{what} needs {need/GB:.2f} GB; {free/GB:.1f} GB free and the reserve is {self.lim['reserve_gb']} GB")
        if used + need > self.lim["max_gb"] * GB:
            raise SystemExit(f"{what} needs {need/GB:.2f} GB; {used/GB:.2f} of the {self.lim['max_gb']} GB budget is used")

    def register(self, path, kind, status, source="", owner="cci", size=None):
        p = self.inside(path)
        now = time.time()
        self.db.execute("INSERT INTO artifact VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET "
                        "bytes=excluded.bytes, status=excluded.status, used=excluded.used",
                        (str(p.relative_to(self.root)), kind, owner, source, size or (tree_size(p) if p.exists() else 0), status, now, now))

    def touch(self, path):
        self.db.execute("UPDATE artifact SET used=? WHERE path=?", (time.time(), str(path)))

    def garbage(self):
        """(path, bytes, reason) that gc may remove. Only manifest rows qualify; protected and in-use ones never do."""
        now, out = time.time(), []
        busy = {j["kind"] for j in self.active()}
        repos = []
        for a in self.db.execute("SELECT * FROM artifact ORDER BY used"):
            p = self.root / a["path"]
            size = tree_size(p) if p.exists() else 0
            if not p.exists() and not p.is_symlink():
                out.append((a["path"], 0, "missing on disk, drop the row"))
            elif a["status"] == "partial" and now - a["used"] > self.lim["partial_days"] * 86400 and "fetch" not in busy:
                out.append((a["path"], size, f"interrupted {a['kind']}, untouched for {self.lim['partial_days']} days"))
            elif a["status"] == "cached" and a["kind"] == "repo" and "review" not in busy:
                repos.append((a["path"], size))
        over = sum(s for _, s in repos) - self.lim["repo_cache_gb"] * GB
        for path, size in repos:  # least recently used first
            if over <= 0:
                break
            out.append((path, size, "repo cache over its limit"))
            over -= size
        return out

    def collect(self):
        freed = 0
        for path, size, _ in self.garbage():
            raw = self.root / path
            if raw.exists() or raw.is_symlink():
                p = self.inside(path)
                shutil.rmtree(p) if p.is_dir() else p.unlink()
            self.db.execute("DELETE FROM artifact WHERE path=?", (path,))
            freed += size
        return freed

    def unmanaged(self):
        known = {a["path"] for a in self.db.execute("SELECT path FROM artifact")}
        return [str(p.relative_to(self.root)) for d in ("models", "repos") if (self.root / d).is_dir()
                for p in (self.root / d).iterdir() if str(p.relative_to(self.root)) not in known]

    # jobs -----------------------------------------------------------------
    @contextmanager
    def job(self, kind):
        jid = self.db.execute("INSERT INTO job(kind,pid,born,started) VALUES(?,?,?,?)",
                              (kind, os.getpid(), pid_born(os.getpid()), time.time())).lastrowid
        outcome = "failed"
        try:
            yield jid
            outcome = "done"
        finally:
            self.db.execute("UPDATE job SET ended=?, outcome=? WHERE id=?", (time.time(), outcome, jid))

    def active(self):
        live = []
        for j in self.db.execute("SELECT * FROM job WHERE ended IS NULL").fetchall():
            if pid_born(j["pid"]) == j["born"]:
                live.append(j)
            else:
                self.db.execute("UPDATE job SET ended=?, outcome='interrupted' WHERE id=?", (time.time(), j["id"]))
        return live
