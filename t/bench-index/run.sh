#!/usr/bin/env bash
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
repo=$(git -C "$here" rev-parse --show-toplevel)
nginx_version=${NGINX_VERSION:-1.31.11}
walk_ref=${WALK_REF:-ef371c3}
index_ref=${INDEX_REF:-refs/heads/upstream}
master_ref=${MASTER_REF:-refs/heads/master}
develop_ref=${DEVELOP_REF:-refs/heads/develop}
base=ngx-cache-purge-test:${nginx_version}-24.04
image=ngx-purge-bench-index:${nginx_version}

context=$(mktemp -d)
trap 'rm -rf "$context"' EXIT
for pair in "walk:$walk_ref" "index:$index_ref" "master:$master_ref" "develop:$develop_ref"; do
    mkdir -p "$context/modules/${pair%%:*}"
    git -C "$repo" archive --format=tar "${pair#*:}" \
        | tar -x -C "$context/modules/${pair%%:*}"
done
cp "$here/Dockerfile" "$context/"

make -C "$repo/t" build NGINX_VERSION="$nginx_version" UBUNTU_VERSION=24.04
docker build --build-arg BASE="$base" -t "$image" "$context"
docker run --rm --cap-add SYS_PTRACE --security-opt seccomp=unconfined \
    -e BENCH_FILES="${BENCH_FILES:-200000}" \
    -e BENCH_REPEAT="${BENCH_REPEAT:-3}" \
    -e BENCH_ONLY="${BENCH_ONLY:-}" \
    -v "$here/bench.py:/scripts/bench.py:ro" \
    "$image" python3 -I /scripts/bench.py
