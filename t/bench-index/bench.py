import http.client
import json
import os
import shutil
import signal
import statistics
import subprocess
import sys
import time

N = int(os.environ.get("BENCH_FILES", "200000"))
REPEAT = int(os.environ.get("BENCH_REPEAT", "3"))
GROUP = 10
PORT = 8080
ROOT = "/bench"
BINARY = {v: f"/opt/{v}/sbin/nginx"
          for v in ("walk", "index", "master", "develop")}
KEEP = ("openat", "getdents64", "read", "pread64", "newfstatat", "fstat",
        "close", "unlink", "unlinkat", "lseek", "futex", "sched_yield")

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
    cache_purge_background_queue on;
    cache_purge_thread_pool default;
    {http}
    server {{
        listen {port};
        location /origin {{ return 200 "x"; }}
        location = /status {{ {status} }}
        location /all {{
            proxy_cache zone;
            proxy_cache_key {key};
            proxy_cache_purge PURGE purge_all from 127.0.0.1;
        }}
        location /w/ {{
            proxy_pass http://origin/origin;
            proxy_http_version 1.1;
            proxy_set_header Connection "";
            proxy_cache zone;
            proxy_cache_valid 200 1d;
            {location}
            proxy_cache_key {key};
            proxy_cache_purge PURGE from 127.0.0.1;
        }}
    }}
}}
"""

STATUS = {
    "walk": "cache_purge_queue_status {cache};",
    "index": "cache_purge_queue_status {cache};",
    "master": "cache_purge_status;",
    "develop": "cache_purge_status;",
}
INDEX = {"walk": "", "index": "cache_purge_index 64m;",
         "master": "cache_purge_index 64m;", "index-off": "",
         "develop": "cache_purge_index 64m;"}
BINARY["index-off"] = BINARY["index"]
STATUS["index-off"] = STATUS["index"]


class Server:
    def __init__(self, variant, name, cache, http="", location="",
                 key="$uri", traced=None):
        self.variant = variant
        self.traced = traced
        self.tracer = None
        self.binary = BINARY[variant]
        self.root = f"{ROOT}/{name}"
        self.cache = cache
        os.makedirs(f"{self.root}/logs", exist_ok=True)
        self.conf = f"{self.root}/nginx.conf"
        with open(self.conf, "w") as f:
            f.write(COMMON.format(
                root=self.root, cache=cache, port=PORT, key=key,
                http=INDEX[variant] + http, location=location,
                status=STATUS[variant].format(cache=cache)))

    def __enter__(self):
        command = [self.binary, "-p", self.root, "-c", self.conf]
        if self.traced:
            self.tracer = subprocess.Popen(
                ["strace", "-c", "-f", "-o", self.traced, *command],
                stderr=subprocess.DEVNULL)
        else:
            subprocess.run(command, check=True)
        wait(lambda: probe("/origin"), f"{self.variant} start", 10)
        return self

    def __exit__(self, *exc):
        subprocess.run([self.binary, "-p", self.root, "-c", self.conf,
                        "-s", "stop"], check=True)
        pidfile = f"{self.root}/nginx.pid"
        wait(lambda: not os.path.exists(pidfile), f"{self.variant} stop", 30)
        if self.tracer is not None and self.tracer.wait(60) != 0:
            raise RuntimeError(f"{self.variant}: strace failed")

    def status(self):
        _, body = request("GET", "/status")
        return json.loads(body)

    def idle(self):
        s = self.status()
        if self.variant in ("master", "develop"):
            q = s["queue"]
            return q["size"] == 0 and q["in_progress"] == 0 \
                and q["backing_off"] == 0
        return s["queue"]["size"] == 0 and s["queue"]["running"] == 0 \
            and s["cache"]["active"] == 0

    def ready(self):
        s = self.status()
        if self.variant in ("master", "develop"):
            return all(i["state"] == "ready" for i in s["indexes"])
        if self.variant == "index":
            return s["cache"]["index"]["state"] == "ready"
        return True

    def worker(self):
        with open(f"{self.root}/nginx.pid") as f:
            master = f.read().strip()
        children = subprocess.run(["pgrep", "-P", master],
                                  capture_output=True, text=True,
                                  check=True).stdout.split()
        out = []
        for pid in children:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                if b"worker process" in f.read():
                    out.append(pid)
        if len(out) != 1:
            raise RuntimeError(f"expected one worker of {master}, got {out}")
        return out[0]


def request(method, uri, conn=None):
    own = conn is None
    if own:
        conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=600)
    conn.request(method, uri)
    resp = conn.getresponse()
    body = resp.read()
    if own:
        conn.close()
    return resp.status, body


def probe(uri):
    try:
        request("GET", uri)
        return True
    except OSError:
        return False


def wait(cond, what, seconds=600):
    deadline = time.time() + seconds
    while not cond():
        if time.time() > deadline:
            raise RuntimeError(f"timeout waiting for {what}")
        time.sleep(0.02)


def fill():
    conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=60)
    t0 = time.monotonic()
    for i in range(N):
        status, _ = request("GET", f"/w/{i // GROUP}/{i}.jpg", conn)
        if status != 200:
            raise RuntimeError(f"fill {i}: HTTP {status}")
    elapsed = time.monotonic() - t0
    conn.close()
    return round(N / elapsed)


def files(cache):
    return sum(len(f) for _, _, f in os.walk(cache))


def copy(base, name):
    cache = f"{ROOT}/{name}"
    shutil.rmtree(cache, ignore_errors=True)
    subprocess.run(["cp", "-a", base, cache], check=True)
    return cache


def strace(server, method, uri):
    out = f"{server.root}/strace.txt"
    tracer = subprocess.Popen(["strace", "-c", "-f", "-o", out, "-p",
                               server.worker()], stderr=subprocess.DEVNULL)
    time.sleep(1)
    status, _ = request(method, uri)
    wait(server.idle, "background work")
    tracer.send_signal(signal.SIGINT)
    tracer.wait()
    return status, counts(out)


def counts(out):
    calls, total = {}, 0
    with open(out) as f:
        for line in f:
            parts = line.split()
            if len(parts) >= 5 and parts[-1] not in ("syscall", "total") \
                    and parts[3].isdigit():
                calls[parts[-1]] = int(parts[3])
            elif parts and parts[-1] == "total":
                total = int(parts[3])
    return {"total": total, **{k: calls[k] for k in KEEP if k in calls}}


def timed(server, method, uri):
    t0 = time.monotonic()
    status, _ = request(method, uri)
    answered = time.monotonic() - t0
    wait(server.idle, "background work")
    return status, answered * 1000, (time.monotonic() - t0) * 1000


def scenario(base, variants, method, uri, expect_left, http="",
             location=""):
    result = {}
    for variant in variants:
        runs, statuses, left = [], set(), set()
        for run in range(REPEAT + 1):
            cache = copy(base, f"cache-{variant}")
            with Server(variant, f"{variant}-run", cache, http,
                        location) as server:
                wait(server.ready, f"{variant} index build")
                if run == 0:
                    status, syscalls = strace(server, method, uri)
                else:
                    status, answered, done = timed(server, method, uri)
                    runs.append((answered, done))
                statuses.add(status)
            left.add(files(cache))
        if left != {expect_left}:
            raise RuntimeError(f"{variant} {method} {uri}: left {left}, "
                               f"expected {expect_left}")
        result[variant] = {
            "status": sorted(statuses),
            "answered_ms": round(statistics.median(r[0] for r in runs), 1),
            "done_ms": round(statistics.median(r[1] for r in runs), 1),
            "syscalls": syscalls,
        }
    return result


def build_time(base, variant):
    times = []
    for _ in range(REPEAT):
        cache = copy(base, f"cache-{variant}")
        with Server(variant, f"{variant}-build", cache) as server:
            t0 = time.monotonic()
            wait(server.ready, f"{variant} index build")
            times.append((time.monotonic() - t0) * 1000)
    return round(statistics.median(times), 1)


def build_syscalls(base, variant):
    cache = copy(base, f"cache-{variant}")
    out = f"{ROOT}/{variant}-build-strace.txt"
    with Server(variant, f"{variant}-build", cache, traced=out) as server:
        wait(server.ready, f"{variant} index build")
    return counts(out)


def generation(variant):
    state = f"{ROOT}/ns-{variant}"
    os.makedirs(state, exist_ok=True)
    cache = f"{ROOT}/cache-gen-{variant}"
    shutil.rmtree(cache, ignore_errors=True)
    with Server(variant, f"{variant}-gen", cache,
                f"cache_purge_namespace bench 4m {state};",
                "cache_purge_key bench $uri;",
                "$cache_purge_key") as server:
        wait(server.ready, f"{variant} index build")
        rate = fill()
        status, syscalls = strace(server, "PURGE", "/w/123/1230.jpg")
        status2, answered, done = timed(server, "PURGE", "/w/124/1240.jpg")
    left = files(cache)
    if left != N - 2:
        raise RuntimeError(f"{variant} generation: left {left}")
    return {"status": sorted({status, status2}), "fill_per_s": rate,
            "answered_ms": round(answered, 1), "done_ms": round(done, 1),
            "syscalls": syscalls}


def main():
    shutil.rmtree(ROOT, ignore_errors=True)
    os.makedirs(ROOT)
    fills = {}
    rates = {v: [] for v in ("walk", "index-off", "index", "master", "develop")}
    only = os.environ.get("BENCH_ONLY")
    for run in range(1 if only == "build" else REPEAT):
        for variant in ("walk",) if only == "build" else rates:
            cache = f"{ROOT}/base-{variant}"
            shutil.rmtree(cache, ignore_errors=True)
            with Server(variant, f"fill-{variant}", cache) as server:
                wait(server.ready, f"{variant} index build")
                rates[variant].append(fill())
            if files(cache) != N:
                raise RuntimeError(f"{variant} fill did not store every response")
    if only == "build":
        base = f"{ROOT}/base-walk"
        json.dump({v: {"ms": build_time(base, v),
                       "syscalls": build_syscalls(base, v)}
                   for v in ("index", "master", "develop")},
                  sys.stdout, indent=2)
        print()
        return
    fills = {v: round(statistics.median(r)) for v, r in rates.items()}
    if only == "fill":
        json.dump({"files": N, "repeat": REPEAT, "fill_per_s": rates}, sys.stdout)
        print()
        return
    base = f"{ROOT}/base-walk"
    vary = "cache_purge_vary_aware on;"
    result = {
        "files": N,
        "repeat": REPEAT,
        "fill_per_s": fills,
        "index_build_ms": {v: build_time(base, v)
                           for v in ("index", "master", "develop")},
        "index_build_syscalls": {v: build_syscalls(base, v)
                                 for v in ("index", "master", "develop")},
        "wildcard_10": scenario(base, ("walk", "index", "master", "develop"),
                                "PURGE", "/w/123/*", N - GROUP),
        "purge_all": scenario(base, ("walk", "index", "master", "develop"),
                              "PURGE", "/all", 0),
        "exact_vary_aware": scenario(base, ("walk", "index", "master", "develop"),
                                     "PURGE", "/w/123/1230.jpg", N - 1,
                                     http=vary),
        "generation_exact": {v: generation(v) for v in ("walk", "index")},
    }
    json.dump(result, sys.stdout, indent=2)
    print()


main()
