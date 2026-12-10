#!/usr/bin/env bash
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
nginx_version=${NGINX_VERSION:-1.31.11}
upstream_version=${UPSTREAM_VERSION:-4.0.2}
files=${BENCH_FILES:-200000}
base=ngx-cache-purge-test:${nginx_version}-24.04
image=ngx-purge-bench:${nginx_version}-${upstream_version}

make -C "$here/.." build NGINX_VERSION="$nginx_version" UBUNTU_VERSION=24.04
docker build -f "$here/Dockerfile" \
    --build-arg BASE="$base" \
    --build-arg UPSTREAM_VERSION="$upstream_version" \
    -t "$image" "$here"
docker run --rm --cap-add SYS_PTRACE --security-opt seccomp=unconfined \
    -e BENCH_FILES="$files" \
    -v "$here/bench.py:/scripts/bench.py:ro" \
    "$image" python3 -I /scripts/bench.py
