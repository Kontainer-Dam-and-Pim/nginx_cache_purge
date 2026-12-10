ARG BASE
FROM ${BASE}

ARG UPSTREAM_VERSION
RUN apt-get update \
    && apt-get install -y --no-install-recommends strace \
    && rm -rf /var/lib/apt/lists/*

RUN test -n "${UPSTREAM_VERSION}" \
    && mkdir /module-up \
    && curl -fsSL "https://github.com/nginx-modules/ngx_cache_purge/archive/refs/tags/${UPSTREAM_VERSION}.tar.gz" \
       | tar xz --strip-components=1 -C /module-up \
    && cp -a /nginx-src /nginx-src-up \
    && rm -rf /nginx-src-up/objs /nginx-src-up/Makefile \
    && cd /nginx-src-up \
    && ./configure --with-cc-opt="-g -O2" --prefix=/opt/up \
        --with-threads --with-http_slice_module --with-file-aio \
        --add-module=/module-up \
    && make -j"$(nproc)" \
    && make install
