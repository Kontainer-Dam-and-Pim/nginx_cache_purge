# Purge syscalls: upstream 4.0.2 walk vs this fork's key index

Fills a proxy cache with `BENCH_FILES` entries (default 200000, 10 per
prefix) through nginx, then counts the syscalls of one nginx worker with
`strace -c -f` from one PURGE until its background cleanup is finished:

- upstream 4.0.2, wildcard `/w/123/*` (10 matches), background queue and thread pool
- this fork with `cache_purge_index`, the same wildcard on a copy of the same cache
- upstream 4.0.2 in generation mode (`cache_purge_namespace`), one exact key

Both modules are built against the same nginx source.

```
t/bench-upstream/run.sh
```

Needs Docker. `NGINX_VERSION`, `UPSTREAM_VERSION` and `BENCH_FILES` override
the defaults. `result-200k.json` is a run with the defaults. Wall times are
measured under strace, which slows every syscall: compare the syscall counts.
