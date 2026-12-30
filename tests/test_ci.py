import base64
import json
import os
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from vcts_cci import app, ci
from vcts_cci.store import DEFAULTS, Store

JOB = '[job.t]\nrun = "true"\n'


def make(root, **worker):
    w = {"host": "nobody@invalid", "cpus": 4, "memory_gb": 12} | worker
    return Store({"root": Path(root), "limits": dict(DEFAULTS), "models": {}, "worker": {"w": w}})


class Spec(unittest.TestCase):
    def test_rejects_hostile_values(self):
        for body in ('run = 3', 'run = ""', 'run="x"\nimage="--privileged"', 'run="x"\nprofile="huge"', 'run="x"\ntimeout=9999', 'run="x"\ntimeout=true',
                     'run="x"\nvolumes=["/:/host"]', 'run="x"\nenv={CCI_SHA="x"}', 'run="x"\nenv={"A=B"="x"}', 'run="x"\nartifacts=["--to-command=sh"]',
                     'run="x"\ncache=["../x"]', 'run="x"\ncache=["/a/../../etc"]'):
            with self.assertRaises(ci.SpecError, msg=body):
                ci.parse_spec("[job.t]\n" + body)
        for text in ("", "job = 1", "[job]", '[job."a;b"]\nrun="x"', "not toml ["):
            with self.assertRaises(ci.SpecError, msg=text):
                ci.parse_spec(text)

    def test_os_and_tags(self):
        for body in ('run="x"\nos="macos"', 'run="x"\nos="windows"\nimage="x"', 'run="x"\nos="windows"\ncache=["/c"]', 'run="x"\ntags=["-x"]'):
            with self.assertRaises(ci.SpecError, msg=body):
                ci.parse_spec("[job.t]\n" + body)
        tagged = ci.parse_spec('[job.t]\nrun="x"\ntags=["v*"]')["t"]
        both = ci.parse_spec('[job.t]\nrun="x"\ntags=["v*"]\nbranches=["main"]')["t"]
        plain = ci.parse_spec(JOB)["t"]
        self.assertEqual([ci.wanted(tagged, r) for r in ("refs/tags/v2.5.0", "refs/tags/laya-1", "refs/heads/main")], [True, False, False])
        self.assertEqual([ci.wanted(both, r) for r in ("refs/tags/v1", "refs/heads/main", "refs/heads/f")], [True, True, False])
        self.assertEqual([ci.wanted(plain, r) for r in ("refs/tags/v1", "refs/heads/f")], [False, True])

    def test_shell_metacharacters_stay_data(self):
        spec = ci.parse_spec("[job.t]\nrun='x'\nenv={A=\"$(touch /tmp/pwn)' ; id\"}\nartifacts=['$(id)']")["t"] | {"name": "t"}
        script = ci.start_script(7, spec, "o/r", "a" * 40, "refs/heads/x;id")
        subprocess.run(["bash", "-n"], input=script.encode(), check=True)
        fake = 'sudo() { [ "$2" = network ] || printf "%s\\0" "$@"; }; mkdir() { :; }; tar() { :; }\n' + script.replace("exec ", "")
        args = subprocess.run(["bash", "-c", fake], capture_output=True).stdout.decode().split("\0")
        self.assertIn("A=$(touch /tmp/pwn)' ; id", args)
        self.assertIn("CCI_REF=refs/heads/x;id", args)


class Queue(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.c = ci.Controller(make(self.tmp.name), None)
        self.started = []
        self.c.execute = lambda jid, w: self.started.append(jid)

    def state(self, i):
        return tuple(self.c.q("SELECT state, conclusion FROM ci WHERE id=?", i)[0])

    def submit(self, sha="a" * 40, profile="medium", ref="refs/heads/x"):
        return self.c.submit("o/r", sha, ref, "push", ci.parse_spec(JOB + f'profile="{profile}"'), False)[0]

    def test_capacity_and_backfill(self):
        a, b, big, small = self.submit(ref="1"), self.submit(ref="2", profile="small"), self.submit(ref="3"), self.submit(ref="4", profile="small")
        self.c.dispatch()
        self.assertEqual([self.state(i)[0] for i in (a, b, big, small)], ["running", "running", "queued", "running"])
        too_big = self.submit(ref="5", profile="xlarge")
        self.c.dispatch()
        self.assertEqual(self.state(too_big), ("done", "failure"))

    def test_large_job_is_not_starved(self):
        self.submit(ref="1"), self.submit(ref="2", profile="small")
        self.c.dispatch()
        big = self.submit(ref="3", profile="large")
        self.c.set(big, queued=1.0)
        late = self.submit(ref="4", profile="small")
        self.c.dispatch()
        self.assertEqual([self.state(big)[0], self.state(late)[0]], ["queued", "queued"])

    def test_newer_push_replaces_older(self):
        a = self.submit()
        b = self.submit("b" * 40)
        self.assertEqual((self.state(a), self.state(b)[0]), (("done", "cancelled"), "queued"))

    def test_restart_requeues_once(self):
        a = self.submit()
        self.c.dispatch()
        again = ci.Controller(self.c.store, None)
        again.recover()
        self.assertEqual(self.state(a)[0], "queued")
        self.c.set(a, state="running", attempt=2)
        again.recover()
        self.assertEqual(self.state(a), ("done", "failure"))

    def test_jobs_go_to_a_worker_of_their_system(self):
        win = self.c.submit("o/r", "a" * 40, "refs/heads/w", "push", ci.parse_spec(JOB + 'os="windows"'), False)[0]
        self.c.dispatch()
        self.assertEqual(self.state(win), ("done", "failure"))
        self.assertIn("no windows worker", self.c.q("SELECT note FROM ci WHERE id=?", win)[0]["note"])
        self.c.workers["pc"] = ci.Worker("pc", {"host": "nobody@invalid", "cpus": 8, "memory_gb": 16, "os": "windows"})
        win, lin = (self.c.submit("o/r", "b" * 40, f"refs/heads/{o}", "push", ci.parse_spec(JOB + f'os="{o}"'), False)[0] for o in ("windows", "linux"))
        self.c.dispatch()
        self.assertEqual([tuple(r) for r in self.c.q("SELECT id, worker FROM ci WHERE id IN (?, ?) ORDER BY id", win, lin)], [(win, "pc"), (lin, "w")])

    def test_tags_are_trusted_and_run_tag_jobs_only(self):
        class Src:
            spec = staticmethod(lambda repo, sha: ci.parse_spec(JOB + '[job.rel]\nrun="x"\ntags=["v*"]\n'))
        app.queue(self.c, Src, "o/r", {"refs/heads/main": "a" * 40, "refs/tags/v1": "a" * 40}, "main")
        app.queue(self.c, Src, "o/r", {"refs/heads/main": "a" * 40, "refs/tags/v1": "a" * 40, "refs/tags/v2": "b" * 40}, "main")
        self.assertEqual([tuple(r) for r in self.c.q("SELECT ref, name, trusted FROM ci")], [("refs/tags/v2", "rel", 1)])
        # a controller that watched branches only: its first look at tags is a baseline, and later tags run
        self.c.q("DELETE FROM ci"), self.c.q("DELETE FROM ci_seen"), self.c.q("INSERT INTO ci_seen VALUES('o/r','refs/heads/main',?)", "a" * 40)
        app.queue(self.c, Src, "o/r", {"refs/heads/main": "a" * 40, "refs/tags/v1": "a" * 40}, "main")
        self.assertEqual(self.c.q("SELECT count(*) n FROM ci")[0]["n"], 0)
        app.queue(self.c, Src, "o/r", {"refs/heads/main": "a" * 40, "refs/tags/v1": "a" * 40, "refs/tags/v3": "c" * 40}, "main")
        self.assertEqual([r["ref"] for r in self.c.q("SELECT ref FROM ci")], ["refs/tags/v3"])
        # a repository with no tags yet: its first tag runs
        self.c.q("DELETE FROM ci"), app.queue(self.c, Src, "n/r", {"refs/heads/main": "a" * 40}, "main")
        app.queue(self.c, Src, "n/r", {"refs/heads/main": "a" * 40, "refs/tags/v1": "a" * 40}, "main")
        self.assertEqual([r["ref"] for r in self.c.q("SELECT ref FROM ci")], ["refs/tags/v1"])

    def test_down_worker_gets_nothing(self):
        a = self.submit()
        self.c.down = {"w": "gone"}
        self.c.dispatch()
        self.assertEqual(self.state(a)[0], "queued")

    def test_first_poll_is_a_baseline(self):
        class Src:
            spec = staticmethod(lambda repo, sha: ci.parse_spec(JOB) if sha[0] != "e" else ci.parse_spec("x"))
        app.queue(self.c, Src, "o/r", {"refs/heads/main": "a" * 40}, "main")
        self.assertEqual(self.c.q("SELECT count(*) n FROM ci")[0]["n"], 0)
        app.queue(self.c, Src, "o/r", {"refs/heads/main": "b" * 40, "refs/heads/f": "c" * 40}, "main")
        self.assertEqual([tuple(r) for r in self.c.q("SELECT ref, trusted FROM ci ORDER BY id")], [("refs/heads/main", 1), ("refs/heads/f", 0)])
        app.queue(self.c, Src, "o/r", {"refs/heads/main": "e" * 40}, "main")
        self.assertEqual(self.c.q("SELECT name, conclusion FROM ci ORDER BY id DESC")[0]["name"], "config")

    def test_log_is_capped_and_keeps_the_end(self):
        old, ci.LIMITS["log_mb"] = ci.LIMITS["log_mb"], 1
        self.addCleanup(ci.LIMITS.__setitem__, "log_mb", old)
        a = self.submit()
        p = subprocess.Popen(["bash", "-c", "head -c 5000000 /dev/zero | tr '\\0' x; echo THE END"], stdout=subprocess.PIPE)
        out = Path(self.tmp.name, "log")
        with open(out, "wb") as f:
            self.assertIsNone(self.c.pump(a, p, f, ci.time.time() + 60))
        self.assertLess(out.stat().st_size, 1_200_000)
        self.assertTrue(out.read_bytes().endswith(b"THE END\n"))

    def test_tidy_only_touches_its_own_files(self):
        art = self.c.root / "artifacts"
        for n in ("1.tar.gz", "notes.txt", "x.tar.gz"):
            (art / n).write_text("x")
            os.utime(art / n, (0, 0))
        self.c.tidy()
        self.assertEqual(sorted(p.name for p in art.iterdir()), ["notes.txt", "x.tar.gz"])


class Bundle(unittest.TestCase):
    def test_entry_script_runs_the_commit(self):
        with tempfile.TemporaryDirectory() as t:
            r = Path(t, "r")
            g = lambda *a: subprocess.run(["git", "-C", str(r), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True, text=True).stdout.strip()
            subprocess.run(["git", "init", "-q", str(r)], check=True)
            (r / "f").write_text("one")
            g("add", "."), g("commit", "-qm", "1"), g("config", "uploadpack.allowAnySHA1InWant", "true")
            sha = g("rev-parse", "HEAD")
            (r / "f").write_text("two")
            g("commit", "-qam", "2")
            ci.pack(r, sha, {"run": "cat f"}, Path(t, "b.tar"))
            Path(t, "in").mkdir()
            subprocess.run(["tar", "xf", f"{t}/b.tar", "-C", f"{t}/in"], check=True)
            out = subprocess.run(["git", "clone", "-q", f"{t}/in/repo.git", "-b", "cci", f"{t}/w"], capture_output=True, text=True)
            self.assertEqual((out.returncode, Path(t, "w/f").read_text()), (0, "one"), out.stderr)
            subprocess.run(["bash", "-n", f"{t}/in/entry.sh"], check=True)

    def test_windows_job_runs_in_its_directory_and_returns_artifacts(self):
        # The worker side of a Windows job, run with this machine's bash in place of Git Bash behind ssh.
        with tempfile.TemporaryDirectory() as t:
            r = Path(t, "r")
            g = lambda *a: subprocess.run(["git", "-C", str(r), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True, text=True).stdout.strip()
            subprocess.run(["git", "init", "-q", str(r)], check=True)
            (r / "f").write_text("one")
            g("add", "."), g("commit", "-qm", "1")
            sha = g("rev-parse", "HEAD")
            spec = ci.parse_spec('[job.t]\nos="windows"\ntimeout=1\nartifacts=["out/*"]\nenv={A="x y $(id)"}\n'
                                 'run="mkdir out; cat f > out/got; echo \\"$A\\" >> out/got; echo \\"$GITHUB_REF\\""')["t"] | {"name": "t"}
            ci.pack(r, sha, spec, Path(t, "b.tar"), ci.WIN_ENTRY)
            w = ci.Worker("pc", {"host": "x", "os": "windows", "root": f"{t}/root"})
            Path(t, "root/jobs").mkdir(parents=True)
            Path(t, "b.tar").rename(Path(t, "root/jobs/cci-9.tar"))  # where Worker.upload puts it
            p = subprocess.run(["bash", "-c", ci.start_script(9, spec, "o/r", sha, "refs/tags/v1", w)], stdin=subprocess.DEVNULL, capture_output=True, text=True)
            self.assertFalse(Path(t, "root/jobs/cci-9.tar").exists())
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn("refs/tags/v1", p.stdout)
            art = subprocess.run(["tar", "xOf", f"{t}/root/jobs/cci-9/artifacts.tar", "out/got"], capture_output=True, text=True)
            self.assertEqual(art.stdout, "onex y $(id)\n")
            # what PowerShell hands to Git Bash: the decoded script must reach bash whole, globs and newlines included
            cmd = w.command("printf '%s\\n' '*' \"$HOME\" | wc -l\nexit 3")
            inner = cmd.split(" -c '", 1)[1].split("'; exit $LASTEXITCODE")[0]
            q = subprocess.run(["bash", "-c", inner], capture_output=True, text=True)
            self.assertEqual((q.returncode, q.stdout.strip()), (3, "2"))


class GitHub(unittest.TestCase):
    def test_check_run_lifecycle_against_a_fake_api(self):
        calls, fail = [], [True]

        class H(BaseHTTPRequestHandler):
            def do(self):
                body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "null")
                calls.append((self.command, self.path, body, self.headers["Authorization"]))
                code = 200
                if self.path.endswith("/check-runs") and fail:
                    code = fail.pop() and 502
                data = json.dumps({"id": 42, "token": "inst"}).encode()
                self.send_response(code), self.send_header("Content-Length", str(len(data))), self.end_headers(), self.wfile.write(data)
            do_GET = do_POST = do_PATCH = do
            log_message = lambda *a: None
        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close), self.addCleanup(srv.shutdown)
        with tempfile.TemporaryDirectory() as t:
            key = Path(t, "k.pem")
            subprocess.run(["openssl", "genrsa", "-out", str(key), "2048"], check=True, capture_output=True)
            key.chmod(0o644)
            with self.assertRaises(SystemExit):
                app.App(1, str(key))
            key.chmod(0o600)
            a = app.App(1, str(key), f"http://127.0.0.1:{srv.server_port}")
            c = ci.Controller(make(t), None, a.report)
            i = c.submit("o/r", "a" * 40, "refs/heads/x", "push", ci.parse_spec(JOB), False)[0]
            with self.assertRaises(RuntimeError):
                c.publish()
            c.publish()
            c.publish()  # nothing new, must stay quiet
            c.set(i, state="done", conclusion="failure", started=1.0, ended=3.0, note="exit code 1")
            (c.root / "logs" / f"{i}.log").write_text("\x1b[31mboom\x1b[0m\n``` @everyone")
            c.publish()
            head, body, sig = calls[0][3].split()[1].split(".")
            pub = Path(t, "pub")
            subprocess.run(["openssl", "rsa", "-in", str(key), "-pubout", "-out", str(pub)], check=True, capture_output=True)
            Path(t, "sig").write_bytes(base64.urlsafe_b64decode(sig + "=="))
            ok = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(pub), "-signature", f"{t}/sig"], input=f"{head}.{body}".encode(), capture_output=True)
            self.assertEqual(ok.returncode, 0)
        runs = [x for x in calls if "check-runs" in x[1]]
        self.assertEqual([(m, p, b["status"]) for m, p, b, _ in runs], [("POST", "/repos/o/r/check-runs", "queued"), ("POST", "/repos/o/r/check-runs", "queued"),
                                                                       ("PATCH", "/repos/o/r/check-runs/42", "completed")])
        self.assertEqual({x[3] for x in runs}, {"Bearer inst"})
        self.assertEqual(runs[-1][2]["output"]["text"], "````\nboom\n``` @everyone\n````")
        tok = next(b for _, p, b, _ in calls if p.endswith("access_tokens"))
        self.assertEqual((tok["repositories"], tok["permissions"]["contents"]), (["r"], "read"))


if __name__ == "__main__":
    unittest.main()
