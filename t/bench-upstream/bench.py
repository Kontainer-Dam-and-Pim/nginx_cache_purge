import http.client
import json
import os
import shutil
import signal
import subprocess
import sys
import time

N = int(os.environ.get("BENCH_FILES", "200000"))
GROUP = 10
PORT = 8080
ROOT = "/bench"
FORK = "/usr/sbin/nginx"
UPSTREAM = "/opt/up/sbin/nginx"
KEEP = ("openat", "getdents64", "read", "pread64", "newfstatat", "fstat",
        "close", "unlink", "unlinkat", "lseek")

COMMON = """
worker_processes 1;
daemon on;
master_process on;
error_log {root}/error.log warn;
pid {root}/nginx.pid;
thread_pool default threads=2;
events {{ worker_connections 1024; }}
http {{
    access_log off;
    proxy_cache_path {cache} levels=1:2 keys_zone=zone:64m inactive=1d use_temp_path=off;
    upstream origin {{ server 127.0.0.1:{port}; keepalive 16; }}
    {http}
    server {{
        listen {port};
        location /origin {{ return 200 "x"; }}
        {server}
    }}
}}
"""

PROXY = """
        proxy_pass http://origin/origin;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_cache zone;
        proxy_cache_valid 200 1d;
"""


def conf(name, cache, http, server):
    root = f"{ROOT}/{name}"
    os.makedirs(f"{root}/logs", exist_ok=True)
    path = f"{root}/nginx.conf"
    with open(path, "w") as f:
        f.write(COMMON.format(root=root, cache=cache, port=PORT, http=http,
                              server=server))
    return root, path


def start(binary, root, path):
    subprocess.run([binary, "-p", root, "-c", path], check=True)
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            request("GET", "/origin")
            return
        except OSError:
            time.sleep(0.05)
    raise RuntimeError(f"nginx {binary} did not start, see {root}/error.log")


def stop(binary, root, path):
    subprocess.run([binary, "-p", root, "-c", path, "-s", "stop"], check=True)
    pidfile = f"{root}/nginx.pid"
    deadline = time.time() + 10
    while os.path.exists(pidfile) and time.time() < deadline:
        time.sleep(0.05)


def request(method, uri, conn=None):
    own = conn is None
    if own:
        conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=60)
    conn.request(method, uri)
    resp = conn.getresponse()
    body = resp.read()
    if own:
        conn.close()
    return resp.status, body


def fill(prefix):
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=60)
    for i in range(N):
        status, _ = request("GET", f"{prefix}{i // GROUP}/{i}.jpg", conn)
        if status != 200:
            raise RuntimeError(f"fill {prefix} {i}: HTTP {status}")
    conn.close()


def worker_pid(root):
    with open(f"{root}/nginx.pid") as f:
        master = f.read().strip()
    children = subprocess.run(["pgrep", "-P", master], capture_output=True,
                              text=True, check=True).stdout.split()
    out = []
    for pid in children:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            if b"worker process" in f.read():
                out.append(pid)
    if len(out) != 1:
        raise RuntimeError(f"expected one worker of {master}, got {out}")
    return out[0]


def idle_upstream():
    _, body = request("GET", "/status")
    s = json.loads(body)
    return (s["queue"]["size"] == 0 and s["queue"]["running"] == 0
            and s["cache"]["active"] == 0)


def idle_fork():
    _, body = request("GET", "/status")
    q = json.loads(body)["queue"]
    return q["size"] == 0 and q["in_progress"] == 0 and q["backing_off"] == 0


def index_ready():
    _, body = request("GET", "/status")
    return all(i["state"] == "ready" for i in json.loads(body)["indexes"])


def wait(cond, what):
    deadline = time.time() + 600
    while not cond():
        if time.time() > deadline:
            raise RuntimeError(f"timeout waiting for {what}")
        time.sleep(0.02)


def measure(root, method, uri, idle):
    out = f"{root}/strace.txt"
    tracer = subprocess.Popen(["strace", "-c", "-f", "-o", out, "-p",
                               worker_pid(root)], stderr=subprocess.DEVNULL)
    time.sleep(1)
    t0 = time.monotonic()
    status, body = request(method, uri)
    answered = time.monotonic() - t0
    wait(idle, "background work")
    done = time.monotonic() - t0
    tracer.send_signal(signal.SIGINT)
    tracer.wait()
    calls = {}
    total = 0
    with open(out) as f:
        for line in f:
            parts = line.split()
            if len(parts) >= 5 and parts[-1] not in ("syscall", "total") \
                    and parts[3].isdigit():
                calls[parts[-1]] = int(parts[3])
            elif parts and parts[-1] == "total":
                total = int(parts[3])
    return {"status": status, "body": body.decode(errors="replace")[:120],
            "answered_ms": round(answered * 1000, 1),
            "done_ms": round(done * 1000, 1),
            "syscalls_total": total,
            "syscalls": {k: calls[k] for k in KEEP if k in calls}}


def files(cache):
    return sum(len(f) for _, _, f in os.walk(cache))


def legacy_cache():
    cache = f"{ROOT}/cache-legacy"
    root, path = conf("fill-legacy", cache, "",
                      f"location /w/ {{ {PROXY} proxy_cache_key $uri; }}")
    start(FORK, root, path)
    fill("/w/")
    stop(FORK, root, path)
    return cache


def run_upstream_wildcard(base):
    cache = f"{ROOT}/cache-up-wild"
    subprocess.run(["cp", "-a", base, cache], check=True)
    root, path = conf("up-wild", cache, """
    cache_purge_background_queue on;
    cache_purge_thread_pool default;
""", f"""
        location /w/ {{ {PROXY} proxy_cache_key $uri;
                        proxy_cache_purge PURGE from 127.0.0.1; }}
        location = /status {{ cache_purge_queue_status {cache}; }}
""")
    start(UPSTREAM, root, path)
    r = measure(root, "PURGE", "/w/123/*", idle_upstream)
    stop(UPSTREAM, root, path)
    r["files_left"] = files(cache)
    return r


def run_fork_index(base):
    cache = f"{ROOT}/cache-fork-index"
    subprocess.run(["cp", "-a", base, cache], check=True)
    root, path = conf("fork-index", cache, """
    cache_purge_background_queue on;
    cache_purge_index 64m;
    cache_purge_thread_pool default;
""", f"""
        location /w/ {{ {PROXY} proxy_cache_key $uri;
                        proxy_cache_purge PURGE from 127.0.0.1; }}
        location = /status {{ cache_purge_status; }}
""")
    start(FORK, root, path)
    wait(index_ready, "index build")
    r = measure(root, "PURGE", "/w/123/*", idle_fork)
    stop(FORK, root, path)
    r["files_left"] = files(cache)
    return r


def run_upstream_generation():
    cache = f"{ROOT}/cache-up-gen"
    state = f"{ROOT}/ns-state"
    os.makedirs(state, exist_ok=True)
    root, path = conf("up-gen", cache, f"""
    cache_purge_background_queue on;
    cache_purge_thread_pool default;
    cache_purge_namespace bench 4m {state};
""", f"""
        location /g/ {{ {PROXY} cache_purge_key bench $uri;
                        proxy_cache_key $cache_purge_key;
                        proxy_cache_purge PURGE from 127.0.0.1; }}
        location = /status {{ cache_purge_queue_status {cache}; }}
""")
    start(UPSTREAM, root, path)
    fill("/g/")
    r = measure(root, "PURGE", "/g/123/1230.jpg", idle_upstream)
    stop(UPSTREAM, root, path)
    r["files_left"] = files(cache)
    return r


def main():
    shutil.rmtree(ROOT, ignore_errors=True)
    os.makedirs(ROOT)
    base = legacy_cache()
    result = {"files": files(base),
              "upstream_4.0.2_wildcard": run_upstream_wildcard(base),
              "fork_index_wildcard": run_fork_index(base),
              "upstream_4.0.2_generation_exact": run_upstream_generation()}
    json.dump(result, sys.stdout, indent=2)
    print()


main()
