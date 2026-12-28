"""Collect review-comment trajectories.  python3 data/collect.py codereviewer|hf|github|enrich|train-meta

Everything lands under the cci data root, never in the repository. Usernames are not stored: only whether the commenter
is a bot and whether they are the author of the pull request."""
import argparse
import hashlib
import io
import json
import random
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
from vcts_cci.store import load_config  # noqa: E402

ROOT = load_config()["root"] / "data"
ZENODO = "https://zenodo.org/api/records/6900648/files/Code_Refinement.zip/content"
HF = "ronantakizawa/github-codereview"
HF_SPLITS = {"train": 334323, "validation": 10471, "test": 11013}
CUTOFF = "2023-01-01"
PERMISSIVE = {"MIT", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "ISC", "0BSD", "Unlicense", "Zlib", "BSL-1.0", "CC0-1.0"}
REPOS = ["caddyserver/caddy", "etcd-io/etcd", "tokio-rs/tokio", "vitejs/vite", "babel/babel", "aio-libs/aiohttp",
         "psf/black", "square/okhttp", "envoyproxy/envoy", "libuv/libuv"]
CODE = re.compile(r"\.(py|pyi|go|rs|js|jsx|mjs|cjs|ts|tsx|java|kt|kts|c|h|cc|cpp|cxx|hpp|hh|cs|rb|php|swift|scala|sh|vue|ex|lua|zig)$")
calls = 0


def retry(fn, tries=6):
    for i in range(tries):
        try:
            return fn()
        except Exception as e:  # network errors come in many types; the last one is re-raised
            if i == tries - 1 or "HTTP Error 422" in str(e):
                raise
            time.sleep(30 if "429" in str(e) else 2 ** i)


class Remote(io.RawIOBase):
    """A seekable remote file. Reads run on one open-ended request, reopened after a seek or a dropped connection."""

    def __init__(self, url):
        self.url, self.pos, self.got, self.resp = url, 0, 0, None
        with retry(lambda: self.open(0, 0)) as r:
            self.size = int(r.headers["content-range"].split("/")[1])

    def open(self, a, b=""):
        r = urllib.request.urlopen(urllib.request.Request(self.url, headers={"Range": f"bytes={a}-{b}"}), timeout=60)
        if r.status != 206:
            raise OSError("server ignored the range request")
        return r

    def readable(self):
        return True

    seekable = readable

    def tell(self):
        return self.pos

    def seek(self, off, whence=0):
        new = [off, self.pos + off, self.size + off][whence]
        if new != self.pos and self.resp:
            self.resp.close()
            self.resp = None
        self.pos = new
        return new

    def readinto(self, buf):
        if self.pos >= self.size:
            return 0

        def once():
            try:
                self.resp = self.resp or self.open(self.pos)
                data = self.resp.read(len(buf))
                if not data:
                    raise OSError("connection ended early")
                return data
            except Exception:
                self.resp = None
                raise
        data = retry(once)
        buf[:len(data)] = data
        self.pos += len(data)
        self.got += len(data)
        return len(data)


def sha(s):
    return hashlib.sha256(s.encode()).hexdigest()[:16]


def write(name, rows):
    ROOT.mkdir(parents=True, exist_ok=True)
    (ROOT / name).write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))
    print(f"{name}: {len(rows)} records")


def read(name):
    return [json.loads(x) for x in (ROOT / name).read_text().splitlines()] if (ROOT / name).exists() else []


def codereviewer(part, keep, seed):
    """Every record's metadata, and a seeded reservoir of full records."""
    raw, rng, pool = Remote(ZENODO), random.Random(seed), []
    (ROOT / "raw").mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BufferedReader(raw, 1 << 20)).open(f"Code_Refinement/ref-{part}.jsonl") as h, \
            open(ROOT / "raw" / f"cr-{part}-meta.jsonl", "w") as meta:
        for n, line in enumerate(h, 1):
            d = json.loads(line)
            meta.write(json.dumps([d["repo"], d["ghid"], d["ids"], d["lang"], len(d["comment"]), sha(d["comment"]), sha(d["old"])]) + "\n")
            if len(pool) < keep:
                pool.append(line)
            elif (j := rng.randrange(n)) < keep:
                pool[j] = line
    rows = [{"id": f"cr-{part}-{d['ids'][0]}", "source": "codereviewer", "split": part, "repo": d["repo"], "pr": int(d["ghid"]),
             "comment": d["comment"], "hunk": d["hunk"], "commit": d["ids"][1], "fix_given": d["ids"][2], "old": d["old"], "new": d["new"]}
            for d in map(json.loads, pool)]
    write(f"cr-{part}.jsonl", rows)
    print(f"{n} records read, {raw.got / 1e6:.0f} MB fetched")


def hf(keep, seed):
    rng, total = random.Random(seed), sum(HF_SPLITS.values())

    def one(i):
        for split, n in HF_SPLITS.items():
            if i < n:
                break
            i -= n
        q = urllib.parse.urlencode({"dataset": HF, "config": "default", "split": split, "offset": i, "length": 1})
        r = retry(lambda: json.load(urllib.request.urlopen("https://datasets-server.huggingface.co/rows?" + q, timeout=60)))
        d = r["rows"][0]["row"]
        return {"id": f"hf-{split}-{i}", "source": "github-codereview", "split": split, "repo": d["repo_name"], "pr": d["pr_number"],
                "comment": d["reviewer_comment"], "hunk": d["diff_context"], "path": d["file_path"], "negative": d["is_negative"],
                "quality": d["quality_score"], "kind": d["comment_type"], "old": d["before_code"], "new": d["after_code"]}
    rows = []
    for i in sorted(rng.sample(range(total), keep)):  # one at a time: the row API answers 429 to anything faster
        try:
            rows.append(one(i))
        except urllib.error.HTTPError as e:
            print(f"row {i} skipped: {e}")
        time.sleep(0.6)
    write("hf.jsonl", rows)


def gh(*args):
    global calls
    calls += 1
    p = subprocess.run(["gh", "api", *args], capture_output=True, text=True, stdin=subprocess.DEVNULL)
    if p.returncode and not (p.stdout.startswith('{"data"') and "graphql" in args):  # GraphQL returns partial data with exit 1
        raise OSError(p.stderr[:200])
    return p.stdout


def github(per_repo, seed):
    """Random pages of a repository's review comments, limited to pages before the cutoff."""
    def repo_sample(repo):
        rng = random.Random(f"{seed}{repo}")
        page = lambda n: retry(lambda: json.loads(gh(f"repos/{repo}/pulls/comments?sort=created&direction=asc&per_page=100&page={n}")))
        head = retry(lambda: gh("-i", f"repos/{repo}/pulls/comments?per_page=100"))
        m = re.search(r'[?&]page=(\d+)>; rel="last"', head)
        lo, hi = 1, int(m[1]) if m else 1
        while lo < hi:  # last page that starts before the cutoff
            mid = (lo + hi + 1) // 2
            rows = page(mid)
            lo, hi = (mid, hi) if rows and rows[0]["created_at"] < CUTOFF else (lo, mid - 1)
        seen = [c for n in rng.sample(range(1, lo + 1), min(4, lo)) for c in page(n)]
        why = {"after_cutoff": 0, "bot": 0, "reply": 0, "not_code": 0}
        good = []
        for c in seen:
            u = c.get("user") or {}
            if c["created_at"] >= CUTOFF:
                why["after_cutoff"] += 1
            elif u.get("type") == "Bot" or re.search(r"bot$", u.get("login", ""), re.I):
                why["bot"] += 1
            elif c.get("in_reply_to_id"):
                why["reply"] += 1
            elif not CODE.search(c["path"]):
                why["not_code"] += 1
            else:
                good.append(c)
        pick = rng.sample(good, min(per_repo, len(good)))
        funnel = {"repo": repo, "pages_before_cutoff": lo, "seen": len(seen), **why, "usable": len(good)}
        return funnel, [{"id": f"gh-{c['id']}", "source": "github", "repo": repo, "pr": int(c["pull_request_url"].rsplit("/", 1)[1]),
                         "db": c["id"], "comment": c["body"], "hunk": c["diff_hunk"], "path": c["path"],
                         "commit": c["original_commit_id"]} for c in pick]
    with ThreadPoolExecutor(5) as ex:
        got = list(ex.map(repo_sample, REPOS))
    (ROOT / "github-funnel.json").write_text(json.dumps([f for f, _ in got], indent=1))
    write("gh.jsonl", [r for _, rs in got for r in rs])


THREADS = """licenseInfo{spdxId} pullRequest(number:%d){createdAt mergedAt baseRefOid headRefOid mergeCommit{oid} author{login}
 commits(last:60){totalCount nodes{commit{oid committedDate}}}
 reviewThreads(first:60){totalCount nodes{path isResolved isOutdated originalLine originalStartLine diffSide comments(first:5){totalCount
 nodes{databaseId createdAt body diffHunk originalCommit{oid} author{__typename login} authorAssociation}}}}}"""


def graphql(parts, size, what):
    """parts: [(owner/name, selection)] -> the repository object for each, or None."""
    def one(chunk):
        q = "{" + " ".join("r%d:repository(owner:%s,name:%s){%s}" % (i, *map(json.dumps, repo.split("/", 1)), sel)
                           for i, (repo, sel) in enumerate(chunk)) + "}"
        try:
            d = retry(lambda: json.loads(gh("graphql", "-f", "query=" + q)), 3).get("data") or {}
        except (OSError, ValueError):
            if len(chunk) == 1:
                return [None]
            half = len(chunk) // 2
            return one(chunk[:half]) + one(chunk[half:])
        return [d.get(f"r{i}") for i in range(len(chunk))]
    chunks = [parts[i:i + size] for i in range(0, len(parts), size)]
    with ThreadPoolExecutor(4) as ex:
        out = [x for got in ex.map(one, chunks) for x in got]
    print(f"{what}: {len(parts)} lookups, {calls} API calls so far", file=sys.stderr)
    return out


def norm(s):
    return re.sub(r"\s+", " ", s or "").strip()


def scrub(s):
    s = re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "<email>", s)
    return re.sub(r"(?<![\w`/])@(?=[A-Za-z\d][\w-]*)[\w-]+(?![\w/(])", "@user", s)


def pick_thread(rec, pr):
    for t in pr["reviewThreads"]["nodes"]:
        for c in t["comments"]["nodes"]:
            if rec.get("db") == c["databaseId"] or not rec.get("db") and norm(c["body"])[:300] == norm(rec["comment"])[:300]:
                return t, c
    return None, None


def region_changed(old, new, a, b, slack=3):
    """Did lines a..b (1-based, give or take slack) of `old` change in `new`?"""
    import difflib
    x, y = old.split("\n"), new.split("\n")
    return any(tag != "equal" and i1 < b + slack and max(i2, i1 + 1) > a - 1 - slack
               for tag, i1, i2, _, _ in difflib.SequenceMatcher(None, x, y, autojunk=False).get_opcodes())


def hunk_line(hunk):
    """(new-side line number, its text) of the last line of a hunk; the comment sits there."""
    head, *body = hunk.split("\n")
    m = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)", head)
    if not m or not body:
        return None, None
    if body[-1].startswith("-"):
        return None, body[-1][1:]
    return int(m[2]) + sum(not x.startswith(("-", "\\")) for x in body) - 1, body[-1][1:]


def enrich(names):
    """Attach timestamps, licence, file contents at the commented commit, and the first later commit that touches the lines."""
    recs = [r for n in names for r in read(n)]
    prs = graphql([(r["repo"], THREADS % r["pr"]) for r in recs], 5, "threads")
    todo = []
    for r, repo in zip(recs, prs):
        r["ok"] = False
        if not repo or not repo.get("pullRequest"):
            r["why"] = "repository or pull request gone"
            continue
        pr = repo["pullRequest"]
        r["licence"] = (repo["licenseInfo"] or {}).get("spdxId")
        r["pr_created"], r["merged_at"] = pr["createdAt"], pr["mergedAt"]
        if r.get("negative"):
            r["why"] = "negative"
            continue
        t, c = pick_thread(r, pr)
        if not t:
            r["why"] = "comment not found" + (" (more than 60 threads)" if pr["reviewThreads"]["totalCount"] > 60 else "")
            continue
        who = c["author"] or {}
        r |= {"created_at": c["createdAt"], "bot": who.get("__typename") == "Bot" or bool(re.search(r"bot$", who.get("login", ""), re.I)),
              "self": who.get("login") == (pr["author"] or {}).get("login", ""), "association": c["authorAssociation"],
              "resolved": t["isResolved"], "outdated": t["isOutdated"], "replies": t["comments"]["totalCount"] - 1, "path": t["path"],
              "url": f"https://github.com/{r['repo']}/pull/{r['pr']}#discussion_r{c['databaseId']}",
              "commit": (c["originalCommit"] or {}).get("oid") or r.get("commit"), "hunk_full": c["diffHunk"],
              "line": t["originalLine"], "start": t["originalStartLine"] or t["originalLine"], "side": t["diffSide"],
              "head": pr["headRefOid"], "merge": (pr["mergeCommit"] or {}).get("oid"), "comment": scrub(r["comment"])}
        r["later"] = [n["commit"]["oid"] for n in pr["commits"]["nodes"] if n["commit"]["committedDate"] > r["created_at"]][:10]
        todo.append(r)
    blob = lambda k, rev, r, f: f"{k}:object(expression:{json.dumps(rev + ':' + r['path'])}){{... on Blob{{{f}}}}}" if rev else ""
    sel = lambda r: " ".join([blob("base", r["commit"], r, "oid byteSize isTruncated text"), blob("head", r["head"], r, "oid"),
                              blob("merge", r["merge"], r, "oid"), *(blob(f"l{i}", c, r, "oid") for i, c in enumerate(r["later"]))])
    texts, want = {}, []
    for r, o in zip(todo, graphql([(r["repo"], sel(r)) for r in todo], 6, "blobs")):
        o = o or {}
        oid = lambda k: (o.get(k) or {}).get("oid")
        base = o.get("base") or {}
        if not base.get("text") or base.get("isTruncated"):
            r["why"] = "file at the commented commit is gone, binary or truncated"
            continue
        r["base_text"], texts[base["oid"]] = base["text"], base["text"]
        r["steps"] = [(c, oid(f"l{i}")) for i, c in enumerate(r["later"])] + [(r["head"], oid("head")), (r["merge"], oid("merge"))]
        r["steps"] = [(c, x) for c, x in r["steps"] if x and x != base["oid"]]
        want += [(r["repo"], x) for _, x in r["steps"] if x not in texts]
        r["ok"] = True
    want = sorted(set(want))
    for (repo, x), o in zip(want, graphql([(p, f'b:object(oid:"{x}"){{... on Blob{{isTruncated text}}}}') for p, x in want], 8, "contents")):
        texts[x] = ((o or {}).get("b") or {}).get("text")
    for r in todo:
        if not r["ok"]:
            continue
        n, text = hunk_line(r["hunk_full"])
        lines = r["base_text"].split("\n")
        r["line"] = r["line"] if r["side"] != "LEFT" else None
        r["line"] = r["line"] or n
        r["hunk_matches"] = bool(n and n <= len(lines) and norm(lines[n - 1]) == norm(text))
        r["fix"] = None
        if r["line"] and r["hunk_matches"]:
            a = r["start"] if r["start"] and r["start"] <= r["line"] else r["line"]
            for commit, x in r["steps"]:
                if texts.get(x) and region_changed(r["base_text"], texts[x], a, r["line"]):
                    r["fix"], r["fix_text"] = commit, texts[x]
                    r["fix_is"] = "commit" if commit in r["later"] else "final"
                    break
        r.pop("steps")
        r.pop("later")
    write("enriched.jsonl", recs)
    print(f"{calls} GitHub API calls; collected at {datetime.now(timezone.utc):%Y-%m-%d}")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("what", choices=["codereviewer", "train-meta", "hf", "github", "enrich"])
    p.add_argument("-n", type=int, default=100)
    p.add_argument("--part", default="valid", choices=["valid", "test"])
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--files", nargs="*", default=["cr-valid.jsonl", "cr-test.jsonl", "hf.jsonl", "gh.jsonl"])
    a = p.parse_args()
    if a.what == "enrich":
        enrich(a.files)
    elif a.what == "train-meta":
        codereviewer("train", 0, a.seed)
    elif a.what == "codereviewer":
        codereviewer(a.part, a.n, a.seed)
    else:
        {"hf": hf, "github": github}[a.what](a.n, a.seed)


if __name__ == "__main__":
    main()
