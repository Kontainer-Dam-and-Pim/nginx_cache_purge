# Key index benchmark: upstream walk, key index, fork master and develop

Builds four modules against the same nginx source:

- `walk`: upstream main (`WALK_REF`, default `ef371c3`), which walks the cache directory
- `index`: the key index for #93 (`INDEX_REF`, default the `upstream` branch)
- `master`: this fork's production module (`MASTER_REF`, default `master`)
- `develop`: the fork's symlink-safe rework of master (`DEVELOP_REF`, default `develop`)

It fills a proxy cache with `BENCH_FILES` entries (default 200000, 10 per
prefix) through nginx, then on a fresh copy of that cache per run:

- `fill_per_s`: request rate while filling, alternating the variants
  `BENCH_REPEAT` times (`index-off` is the index build without the directive)
- `index_build_ms`: time from start until the index is ready
- `index_build_syscalls`: syscalls of one build, nginx started under `strace -c -f`
- `wildcard_10`, `purge_all`, `exact_vary_aware`: one PURGE until its cleanup is done
- `generation_exact`: one exact PURGE in `cache_purge_namespace` mode

Syscalls are counted once per scenario with `strace -c -f` on the only
worker; times are the median of `BENCH_REPEAT` untraced runs. Every run
checks how many files are left.

```
t/bench-index/run.sh
```

Needs Docker. `BENCH_ONLY=fill` runs the fill comparison alone,
`BENCH_ONLY=build` one fill and the index builds.
