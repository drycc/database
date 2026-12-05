ARG CODENAME
FROM registry.drycc.cc/drycc/base:${CODENAME}

COPY rootfs/usr /usr/
COPY rootfs/entrypoint.sh /entrypoint.sh


ARG PYTHON_VERSION="3.15" \
  POSTGRES_EXPORTER_VERSION="0.20.1" \
  WALG_VERSION="3.0.11"

ARG PG_MAJOR="18"
ARG PG_MINOR="6"
ARG PRELOAD_STACK_VERSION=""

ENV HOME=/data \
  PG_MAJOR="${PG_MAJOR}" \
  PG_MINOR="${PG_MINOR}"

ENV PGDATA=$HOME/$PG_MAJOR

RUN set -ex; install-packages vim gcc pigz jq \
  && install-stack python $PYTHON_VERSION \
  && install-stack postgresql $PG_MAJOR.$PG_MINOR \
  && install-stack wal-g $WALG_VERSION \
  && install-stack postgres_exporter $POSTGRES_EXPORTER_VERSION \
  && . init-stack \
  && pip3 install --disable-pip-version-check --no-cache-dir psycopg[binary] patroni[kubernetes]==4.1.5 \
  && apt-get purge -y --auto-remove gcc \
  && apt-get autoremove -y \
  && apt-get clean -y \
  && rm -rf \
  /usr/share/doc \
  /usr/share/man \
  /usr/share/info \
  /usr/share/locale \
  /var/lib/apt/lists/* \
  /var/log/* \
  /var/cache/debconf/* \
  /etc/systemd \
  /lib/lsb \
  /lib/udev \
  /usr/lib/`echo $(uname -m)`-linux-gnu/gconv/IBM* \
  /usr/lib/`echo $(uname -m)`-linux-gnu/gconv/EBC* \
  && mkdir -p /usr/share/man/man{1..8} \
  && mkdir -p $PGDATA \
  && groupadd postgres && useradd -g postgres postgres \
  && chown -R postgres:postgres $HOME

# Optional cache entry for an offline major-upgrade E2E. Production images leave
# this empty; the upgrade Job installs the source stack from the stack endpoint.
RUN if [ -n "$PRELOAD_STACK_VERSION" ]; then \
      set -eux; \
      os_arch="$(dpkg --print-architecture)"; \
      . /etc/os-release; \
      stack_file="postgresql-${PRELOAD_STACK_VERSION}-linux-${os_arch}-${ID}-${VERSION_ID}.tar.gz"; \
      mkdir -p /tmp/drycc/stack/cache; \
      curl --silent --show-error --fail \
        "https://download.drycc.cc/stacks/postgresql/${stack_file}" \
        -o "/tmp/drycc/stack/cache/${stack_file}"; \
    fi

USER postgres
ENTRYPOINT ["init-stack", "/entrypoint.sh"]
EXPOSE 5432 8008
