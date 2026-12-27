"""Talk to an OpenAI-compatible server, starting an SSH tunnel or a local llama-server only for as long as needed."""
import ctypes
import fcntl
import json
import os
import signal
import socket
import subprocess
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path

from .store import GB, mem_available


class ModelError(SystemExit):
    pass


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def post(url, body, timeout):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        raise ModelError(f"model server said {e.code}: {e.read()[:300].decode(errors='replace')}")
    except (OSError, ValueError) as e:
        raise ModelError(f"model server unreachable or cut off: {e}")


def wait_ready(base, proc, seconds, hint):
    end = time.time() + seconds
    while time.time() < end:
        if proc.poll() is not None:
            break
        try:
            with urllib.request.urlopen(base + "/v1/models", timeout=3) as r:
                return json.load(r)
        except (OSError, ValueError):
            time.sleep(0.2)
    err = ""
    if proc.poll() is not None and proc.stderr:
        err = proc.stderr.read().decode(errors="replace").strip()[-300:]
    raise ModelError(f"{hint}. {err}".strip())


LIBC = ctypes.CDLL(None)


def die_with_parent():
    LIBC.prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG: covers us being killed, when `finally` never runs


@contextmanager
def child(cmd, **kw):
    """The server belongs to this process: it dies with the `with` block, or with us."""
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, preexec_fn=die_with_parent, **kw)
    try:
        yield proc
    finally:
        proc.terminate()
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()


@contextmanager
def serve(prof, store):
    """Yield (base_url, load_seconds) for a model profile: `url`, `ssh` + `remote_port`, or `gguf` + `server`."""
    t = time.time()
    if "url" in prof:
        yield prof["url"].rstrip("/"), 0.0
    elif "ssh" in prof:
        port = free_port()
        cmd = ["ssh", "-N", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes", "-o", "ConnectTimeout=10",
               "-L", f"127.0.0.1:{port}:127.0.0.1:{prof['remote_port']}", prof["ssh"]]
        with child(cmd, stderr=subprocess.PIPE, stdout=subprocess.DEVNULL) as proc:
            base = f"http://127.0.0.1:{port}"
            # Straight to the model's own port, never the router: a review must not evict what the GPU is doing.
            wait_ready(base, proc, prof.get("wait", 15), f"{prof['model']} is not loaded on the remote host (cci will not load it for you)")
            yield base, time.time() - t
    elif "gguf" in prof:
        gguf, server = Path(prof["gguf"]).expanduser(), Path(prof["server"]).expanduser()
        need = gguf.stat().st_size * 1.1 + prof.get("overhead_gb", 0.6) * GB
        with open(store.root / "local-model.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)  # two local models would not fit in laptop RAM
            if mem_available() < need:
                raise ModelError(f"{gguf.name} needs about {need/GB:.1f} GB of RAM, {mem_available()/GB:.1f} GB is available")
            port, libs = free_port(), [str(server.parent)] + prof.get("libs", [])
            env = os.environ | {"LD_LIBRARY_PATH": ":".join(os.path.expanduser(x) for x in libs)}
            cmd = [str(server), "-m", str(gguf), "--host", "127.0.0.1", "--port", str(port), "-c", str(prof.get("context", 8192)),
                   "-np", "1", "--jinja", *prof.get("args", [])]
            with child(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
                base = f"http://127.0.0.1:{port}"
                wait_ready(base, proc, 180, "llama-server did not start")
                prof["_pid"] = proc.pid
                yield base, time.time() - t
    else:
        raise ModelError("model profile needs url, ssh or gguf")


def chat(base, prof, system, user, schema, max_tokens=2000):
    body = {"model": prof["model"], "temperature": 0, "max_tokens": max_tokens,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "response_format": {"type": "json_schema", "json_schema": {"name": "review", "strict": True, "schema": schema}},
            "chat_template_kwargs": {"enable_thinking": False}} | prof.get("extra", {})
    t = time.time()
    r = post(base + "/v1/chat/completions", body, prof.get("timeout", 600))
    try:
        c, u = r["choices"][0], r["usage"]
        return {"text": c["message"]["content"] or "", "finish": c["finish_reason"], "seconds": time.time() - t,
                "prompt_tokens": u["prompt_tokens"], "completion_tokens": u["completion_tokens"], "timings": r.get("timings")}
    except (KeyError, IndexError, TypeError):
        raise ModelError("model server returned an unexpected response")
