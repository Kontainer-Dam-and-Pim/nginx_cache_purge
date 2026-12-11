ARG BASE
FROM ${BASE}

RUN apt-get update \
    && apt-get install -y --no-install-recommends strace procps \
    && rm -rf /var/lib/apt/lists/*

COPY modules /modules

RUN set -e; for variant in walk index master develop; do \
        cp -a /opt/nginx /tmp/nginx-$variant; \
        cd /tmp/nginx-$variant; \
        rm -rf objs Makefile; \
        ./configure --with-cc-opt="-g -O2" --prefix=/opt/$variant \
            --with-threads --with-http_slice_module --with-file-aio \
            --add-module=/modules/$variant >/dev/null; \
        make -j"$(nproc)" >/dev/null; \
        make install >/dev/null; \
        cd /; rm -rf /tmp/nginx-$variant; \
    done
