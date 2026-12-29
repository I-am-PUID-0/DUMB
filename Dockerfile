# syntax=docker/dockerfile:1.7

# Keep manual builds reproducible. CI resolves and passes the current release.
ARG RCLONE_TAG=1.76.1
ARG GO_VERSION=1.27.5
ARG DUMB_DOCS_REF=master

FROM golang:${GO_VERSION}-bookworm AS go-runtime
FROM mcr.microsoft.com/dotnet/aspnet:10.0-noble AS dotnet-runtime
FROM mcr.microsoft.com/dotnet/sdk:10.0-noble AS dotnet-sdk

####################################################################################################################################################
# Stage 0: base (Ubuntu 26.04 with common tooling)
####################################################################################################################################################
FROM scratch AS node-tar-source
ADD --checksum=sha256:ec9d0170c69c3818bb0b3216105076fb4d74bf53de0bc7706b2b31d25d028b76 \
    https://registry.npmjs.org/tar/-/tar-8.2.1.tgz /node-tar.tgz
COPY scripts/install_node_tar.cjs scripts/node_tar_compat.cjs /

FROM ubuntu:26.04 AS base

ARG APT_REFRESH=manual
ARG NPM_VERSION=12.2.3
ARG PNPM_VERSION=10.34.10

# ---- Environment ---------------------------------------------------------------------------------------------------------------------------------
ENV DEBIAN_FRONTEND=noninteractive \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PATH="/usr/local/go/bin:/usr/lib/postgresql/16/bin:$PATH"

COPY --from=go-runtime /usr/local/go /usr/local/go
COPY --from=go-runtime /etc/ssl/certs/ca-certificates.crt /etc/ssl/certs/ca-certificates.crt
COPY --from=dotnet-runtime /usr/share/dotnet /usr/share/dotnet

# ---- Common packages & language runtimes ----------------------------------------------------------------------------------------------------------
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    --mount=type=cache,target=/root/.npm,sharing=locked \
    echo "Refreshing APT metadata for ${APT_REFRESH}" && \
    # The Ubuntu rock includes an unowned Go supervisor. DUMB runs tini, not Pebble.
    rm -f /usr/bin/pebble /etc/apt/apt.conf.d/docker-clean && \
    # Ubuntu 26.04's minimal image has the HTTPS method but not the
    # ca-certificates package. Point APT at the bootstrapped bundle explicitly
    # until the current Ubuntu package is installed during this layer.
    printf '%s\n' 'Acquire::https::CaInfo "/etc/ssl/certs/ca-certificates.crt";' \
      > /etc/apt/apt.conf.d/99https-ca-info && \
    # ARM runners in particular can have port 80 blocked while HTTPS remains
    # reachable. Use HTTPS for Ubuntu before the first metadata refresh.
    sed -i 's#http://ports.ubuntu.com#https://ports.ubuntu.com#g; s#http://archive.ubuntu.com#https://archive.ubuntu.com#g; s#http://security.ubuntu.com#https://security.ubuntu.com#g' \
      /etc/apt/sources.list /etc/apt/sources.list.d/ubuntu.sources 2>/dev/null || true && \
    rm -rf /var/lib/apt/lists/* && \
    apt-get -o Acquire::Retries=5 -o Acquire::https::Timeout=30 -o APT::Update::Error-Mode=any update && \
    apt-get -o Acquire::Retries=5 upgrade -y && \
    # minimal helpers first
    apt-get install -y software-properties-common curl wget gnupg2 lsb-release ca-certificates && \
    # language / toolchain PPAs
    add-apt-repository ppa:deadsnakes/ppa -y && \
    # PostgreSQL APT repo
    install -d -m 0755 /etc/apt/keyrings && \
    wget -qO /etc/apt/keyrings/postgresql.asc https://www.postgresql.org/media/keys/ACCC4CF8.asc && \
    echo "deb [signed-by=/etc/apt/keyrings/postgresql.asc] https://apt.postgresql.org/pub/repos/apt $(lsb_release -cs)-pgdg main" \
      > /etc/apt/sources.list.d/pgdg.list && \
    rm -rf /var/lib/apt/lists/* && \
    apt-get -o Acquire::Retries=5 -o Acquire::https::Timeout=30 -o APT::Update::Error-Mode=any update && \
    # core build/runtime packages shared by almost every stage
    apt-get install -y --no-install-recommends \
      build-essential libxml2-utils git jq tzdata nano locales python3 \
      python3.11 python3.11-venv python3.11-dev python3.12 python3.12-venv python3.12-dev libffi-dev libpython3.11 libpq-dev \
      fuse3 libfuse-dev ffmpeg mesa-va-drivers mesa-vulkan-drivers openssl unzip par2 unrar 7zip pkg-config \
      libcairo2-dev libpango1.0-dev libjpeg-dev libgif-dev libpixman-1-dev librsvg2-dev \
      php-cli php-mbstring php-xml php-curl php-zip \
      postgresql-client-16 postgresql-16 postgresql-contrib-16 postgresql-16-pgvector pgagent libvips-dev \
      htop bash tini gpgv && \
    test -f /usr/include/fuse/fuse.h && \
    # Native mounts run as the configured user and are shared with media apps.
    printf '\nuser_allow_other\n' >> /etc/fuse.conf && \
    # Python convenience + locale
    locale-gen en_US.UTF-8 && \
    update-alternatives --install /usr/bin/python python /usr/bin/python3.11 1 && \
    ln -sf /usr/lib/$(uname -m)-linux-gnu/libpython3.11.so.1 /usr/local/lib/libpython3.11.so.1 && \
    ln -sf /usr/lib/$(uname -m)-linux-gnu/libpython3.11.so.1.0 /usr/local/lib/libpython3.11.so.1.0 && \
    ln -sf /usr/share/dotnet/dotnet /usr/local/bin/dotnet && \
    # Node.js 24.x + global npm / pnpm (used by multiple builders)
    curl -fsSL https://deb.nodesource.com/setup_24.x | bash - && \
    apt-get install -y --no-install-recommends nodejs && \
    npm install -g "npm@${NPM_VERSION}" "pnpm@${PNPM_VERSION}" && \
    # Repository setup tools are not needed by the running image. Removing them
    # also removes their unused system Python dependency tree.
    apt-get purge -y software-properties-common gnupg2 lsb-release && \
    apt-get autoremove -y && \
    rm -rf /var/lib/apt/lists/* && \
    go version && dotnet --info >/dev/null && node --version && \
    node -e "const version = process.versions.node; const match = /^24\.(\d+)\.\d+$/.exec(version); if (!match || Number(match[1]) < 15) { console.error('DUMB requires Node.js >=24.15.0 <25; found ' + process.version); process.exit(1); }" && \
    npm --version && pnpm --version

# npm 12 and pnpm 10 still bundle tar 7. Use the verified upstream v8
# parser and adapt only their legacy CommonJS stream interfaces.
RUN --mount=type=bind,from=node-tar-source,target=/tmp/node-tar-source \
    mkdir /tmp/node-tar-8 && \
    tar -xzf /tmp/node-tar-source/node-tar.tgz --no-same-owner --strip-components=1 -C /tmp/node-tar-8 && \
    node /tmp/node-tar-source/install_node_tar.cjs /tmp/node-tar-8 "$(npm root -g)" && \
    rm -rf /tmp/node-tar-8 && npm --version && pnpm --version

# Keep login shells and setup subprocesses on a UTF-8 locale. PostgreSQL
# initialization also pins its locale and encoding explicitly below.
ENV LANG=C.UTF-8 \
    LC_ALL=C.UTF-8

# make Postgres client binaries available in login shells
RUN echo "export PATH=/usr/lib/postgresql/16/bin:\$PATH" > /etc/profile.d/postgresql.sh
RUN echo "export PATH=/usr/lib/postgresql/16/bin:\$PATH" >> /root/.bashrc

####################################################################################################################################################
# Chaptarr conversion tools: retain native utilities, source and notices, not build dependencies.
####################################################################################################################################################
FROM base AS chaptarr-tools-builder
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    apt-get update && \
    apt-get install -y --no-install-recommends cmake ninja-build && \
    rm -rf /var/lib/apt/lists/*
COPY scripts/install_chaptarr_tools.py scripts/chaptarr_tool_licenses.json /tmp/chaptarr-tools-build/
COPY scripts/chaptarr_tool_licenses /tmp/chaptarr-tools-build/chaptarr_tool_licenses
COPY scripts/chaptarr_php_time /tmp/chaptarr-tools-build/chaptarr_php_time
RUN python3 /tmp/chaptarr-tools-build/install_chaptarr_tools.py --prefix /opt/chaptarr-tools && \
    rm -rf /tmp/chaptarr-tools-build

####################################################################################################################################################
# Stage 1: pgadmin-builder
####################################################################################################################################################
FROM base AS pgadmin-builder
COPY scripts/prepare_pgadmin_assets.py /tmp/pgadmin-build/scripts/prepare_pgadmin_assets.py
COPY utils/__init__.py utils/artifact_verification.py /tmp/pgadmin-build/utils/
COPY utils/signing_keys/pgadmin.asc /tmp/pgadmin-build/utils/signing_keys/pgadmin.asc
ARG PGADMIN_VERSION=9.20
RUN --mount=type=cache,target=/root/.cache/pip,sharing=shared \
    python3.11 -m venv /pgadmin/venv && \
    /pgadmin/venv/bin/python -m pip install --upgrade pip setuptools wheel && \
    /pgadmin/venv/bin/python -m pip install "pgadmin4==${PGADMIN_VERSION}" && \
    # Preserve pgAdmin 9.18's setuptools 84.x requirement. Older pgAdmin
    # overrides pin 82.x or 83.x; normalize only those legacy requirements
    # to the secured 83.x range containing the CVE-2026-59890 fix.
    PGADMIN_METADATA="$(find /pgadmin/venv/lib/python3.11/site-packages \
      -path '*/pgadmin4-*.dist-info/METADATA' -print -quit)" && \
    test -n "${PGADMIN_METADATA}" && \
    sed -E -i 's/setuptools==(82|83)\.\*/setuptools>=83,<84/' "${PGADMIN_METADATA}" && \
    PGADMIN_SETUPTOOLS_SPEC=$(sed -n \
      's/^Requires-Dist: \(setuptools[^;]*\); python_version > "3.9"$/\1/p' \
      "${PGADMIN_METADATA}") && \
    test -n "${PGADMIN_SETUPTOOLS_SPEC}" && \
    /pgadmin/venv/bin/python -m pip install --upgrade --no-deps \
      "${PGADMIN_SETUPTOOLS_SPEC}" "setuptools>=83" && \
    /pgadmin/venv/bin/python -m pip check && \
    /pgadmin/venv/bin/python -c \
      'import importlib.metadata, pgadmin4; assert int(importlib.metadata.version("setuptools").split(".")[0]) >= 83' && \
    find /pgadmin/venv/lib/python3.11/site-packages -type d \
      \( -name tests -o -name test \) -prune -exec rm -rf '{}' + && \
    PYTHONPATH=/tmp/pgadmin-build /pgadmin/venv/bin/python -m scripts.prepare_pgadmin_assets

####################################################################################################################################################
# Stage 2: systemstats-builder
####################################################################################################################################################
FROM base AS postgres-build-base
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    rm -rf /var/lib/apt/lists/* && \
    apt-get -o Acquire::Retries=5 -o Acquire::https::Timeout=30 -o APT::Update::Error-Mode=any update && \
    apt-get install -y --no-install-recommends postgresql-server-dev-16 && \
    rm -rf /var/lib/apt/lists/*

FROM postgres-build-base AS systemstats-builder
ARG SYS_STATS_TAG
WORKDIR /tmp
RUN curl -L https://github.com/EnterpriseDB/system_stats/archive/refs/tags/${SYS_STATS_TAG}.zip -o system_stats.zip && \
    unzip system_stats.zip && mv system_stats-* system_stats && \
    cd system_stats && make USE_PGXS=1 && make install USE_PGXS=1 && \
    mkdir -p /usr/share/postgresql/16/extension && \
    cp system_stats.control /usr/share/postgresql/16/extension/ && \
    cp system_stats--*.sql /usr/share/postgresql/16/extension/ && \
    cd / && rm -rf /tmp/system_stats*

####################################################################################################################################################
# Stage 3: zilean-builder
####################################################################################################################################################
FROM base AS dotnet-build-base
COPY --from=dotnet-sdk /usr/share/dotnet /usr/share/dotnet

FROM dotnet-build-base AS zilean-builder
ARG TARGETARCH
ARG ZILEAN_TAG
# This stage runs before the controller venv is available. Use the same
# pure-Python XML parser wheel and hash as poetry.lock, only in the builder.
ADD --checksum=sha256:a352e7e428770286cc899e2542b6cdaedb2b4953ff269a210103ec58f6198a61 \
    https://files.pythonhosted.org/packages/07/6c/aa3f2f849e01cb6a001cd8554a88d4c77c5c1a31c95bdf1cf9301e6d9ef4/defusedxml-0.7.1-py2.py3-none-any.whl /tmp/defusedxml.whl
COPY utils/zilean_dotnet.py /tmp/zilean_dotnet.py
WORKDIR /tmp
RUN --mount=type=cache,target=/root/.cache/pip,sharing=shared \
    --mount=type=cache,target=/root/.nuget/packages,sharing=locked \
    curl -L https://github.com/iPromKnight/zilean/archive/refs/tags/${ZILEAN_TAG}.zip -o zilean.zip && \
    unzip zilean.zip && mv zilean-* /zilean && echo ${ZILEAN_TAG} > /zilean/version.txt && \
    # Use the same compatibility transform as runtime release/branch installs.
    PYTHONPATH=/tmp/defusedxml.whl python3.11 -S /tmp/zilean_dotnet.py /zilean && \
    cd /zilean && dotnet restore -a ${TARGETARCH} && \
    cd /zilean/src/Zilean.ApiService && dotnet publish -c Release --no-restore -a ${TARGETARCH} -o /zilean/app/ && \
    cd /zilean/src/Zilean.Scraper && dotnet publish -c Release --no-restore -a ${TARGETARCH} -o /zilean/app/ && \
    grep -q '"tfm": "net10.0"' /zilean/app/zilean-api.runtimeconfig.json && \
    grep -q '"tfm": "net10.0"' /zilean/app/scraper.runtimeconfig.json && \
    cd /zilean && python3.11 -m venv /zilean/venv && . /zilean/venv/bin/activate && \
    pip install --upgrade pip setuptools wheel && pip install -r /zilean/requirements.txt && \
    find /zilean/venv/lib/python3.11/site-packages -type d \
      \( -name tests -o -name test \) -prune -exec rm -rf '{}' + && \
    rm -rf /zilean/src /zilean/tests /zilean/docs /zilean/eng /zilean/.github /zilean/.run && \
    find /zilean -maxdepth 1 -type f ! -name version.txt -delete && \
    rm -rf /tmp/zilean*

####################################################################################################################################################
# Stage 4: dumb-frontend-builder
####################################################################################################################################################
FROM base AS dumb-frontend-builder
ARG DUMB_FRONTEND_SOURCE_KIND
ARG DUMB_FRONTEND_REPOSITORY=I-am-PUID-0/dmbdb
ARG DUMB_FRONTEND_REF
ARG DUMB_FRONTEND_SHA
ARG DUMB_FRONTEND_PACKAGE_VERSION
COPY utils/frontend_source.py /tmp/frontend_source.py
RUN python3 -c 'import os,re; repo=os.environ.get("DUMB_FRONTEND_REPOSITORY", ""); pattern=r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}"; assert re.fullmatch(pattern, repo), "A valid frontend repository is required"; assert re.fullmatch(r"[0-9a-f]{40}", os.environ.get("DUMB_FRONTEND_SHA", "")), "A resolved full frontend SHA is required"' && \
    curl --fail --silent --show-error --location --retry 3 --retry-all-errors \
      "https://github.com/${DUMB_FRONTEND_REPOSITORY}/archive/${DUMB_FRONTEND_SHA}.zip" -o /tmp/dumb-frontend.zip && \
    frontend_archive_root="$(PYTHONPATH=/tmp python3 -c 'from frontend_source import frontend_archive_root; print(frontend_archive_root("/tmp/dumb-frontend.zip"))')" && \
    mkdir -p /tmp/dumb-frontend-source /dumb/frontend && \
    unzip -q /tmp/dumb-frontend.zip -d /tmp/dumb-frontend-source && \
    cp -a "/tmp/dumb-frontend-source/${frontend_archive_root}/." /dumb/frontend/ && \
    rm -rf /tmp/dumb-frontend.zip /tmp/dumb-frontend-source
WORKDIR /dumb/frontend
RUN --mount=type=cache,target=/root/.local/share/pnpm/store,sharing=locked \
    cpu_count="$(nproc)" && \
    child_concurrency="$(( (cpu_count + 3) / 4 ))" && \
    network_concurrency="$(( (cpu_count + 1) / 2 ))" && \
    if [ "${child_concurrency}" -gt 8 ]; then child_concurrency=8; fi && \
    if [ "${network_concurrency}" -lt 2 ]; then network_concurrency=2; fi && \
    if [ "${network_concurrency}" -gt 16 ]; then network_concurrency=16; fi && \
    printf '%s\n' \
      'store-dir=/root/.local/share/pnpm/store' \
      "child-concurrency=${child_concurrency}" \
      "network-concurrency=${network_concurrency}" \
      'fetch-retries=10' \
      'fetch-retry-factor=3' \
      'fetch-retry-mintimeout=15000' > /dumb/frontend/.npmrc && \
    pnpm --config.manage-package-manager-versions=true install --frozen-lockfile --reporter=verbose && \
    pnpm --config.manage-package-manager-versions=true run build --log-level verbose && \
    PYTHONPATH=/tmp python3 -c 'import os; from frontend_source import write_frontend_source; write_frontend_source("/dumb/frontend", {"repository":os.environ["DUMB_FRONTEND_REPOSITORY"], "source_kind":os.environ["DUMB_FRONTEND_SOURCE_KIND"], "requested_ref":os.environ["DUMB_FRONTEND_REF"], "commit_sha":os.environ["DUMB_FRONTEND_SHA"], "package_version":os.environ["DUMB_FRONTEND_PACKAGE_VERSION"]})' && \
    rm -rf node_modules .nuxt node-compile-cache .pnpm-store

####################################################################################################################################################
# Stage 5: cli_debrid-builder
####################################################################################################################################################
FROM base AS cli_debrid-builder
ARG CLI_DEBRID_TAG
COPY scripts/extract_cli_source.py /tmp/extract_cli_source.py
RUN test -n "${CLI_DEBRID_TAG}" && \
    curl -fL --retry 3 "https://github.com/godver3/clyde/archive/refs/tags/${CLI_DEBRID_TAG}.zip" -o /tmp/cli-source.zip && \
    python3.11 /tmp/extract_cli_source.py /tmp/cli-source.zip /cli_debrid && \
    rm /tmp/cli-source.zip /tmp/extract_cli_source.py
RUN --mount=type=cache,target=/root/.cache/pip,sharing=shared \
    python3.11 -m venv /cli_debrid/venv && \
    /cli_debrid/venv/bin/python -m pip install --upgrade pip setuptools wheel && \
    /cli_debrid/venv/bin/python -m pip install -r /cli_debrid/requirements-linux.txt && \
    /cli_debrid/venv/bin/python -m pip install --upgrade \
      "certifi>=2026.5.20" \
      "Flask>=3.1.3,<4" \
      "Flask-Cors>=6.0.0" \
      "idna>=3.7" \
      "Markdown>=3.8.1" \
      "Pillow>=12.2.0" \
      "protobuf>=5.29.6,<6" \
      "requests>=2.33.0" \
      "supervisor==4.3.0" \
      "urllib3>=2.7.0" \
      "Werkzeug>=3.0.6" && \
    # nyaapy 0.7 caps lxml below 6, but its HTML parsing remains compatible.
    # Override the stale metadata so lxml includes the CVE-2026-41066 fix.
    NYAAPY_METADATA="$(find /cli_debrid/venv/lib/python3.11/site-packages \
      -path '*/nyaapy-*.dist-info/METADATA' -print -quit)" && \
    test -n "${NYAAPY_METADATA}" && \
    sed -i 's/lxml (>=5.2.2,<6.0.0)/lxml (>=5.2.2,<7.0.0)/' "${NYAAPY_METADATA}" && \
    grep -q 'Requires-Dist: lxml (>=5.2.2,<7.0.0)' "${NYAAPY_METADATA}" && \
    /cli_debrid/venv/bin/python -m pip install --upgrade --no-deps \
      "lxml>=6.1.0,<7.0.0" && \
    /cli_debrid/venv/bin/python -c \
      'import flask, flask_cors, flask_login, flask_sqlalchemy, lxml, nyaapy; from bs4 import BeautifulSoup; assert BeautifulSoup("<p>ok</p>", "lxml").p.text == "ok"' && \
    /cli_debrid/venv/bin/python -m pip check && \
    find /cli_debrid/venv/lib/python3.11/site-packages -type d \
      \( -name tests -o -name test \) -prune -exec rm -rf '{}' + && \
    rm -rf /cli_debrid/tests /cli_debrid/windows_build.spec /cli_debrid/windows_wrapper.py
COPY utils/build_mount_helper.sh /tmp/build_mount_helper.sh
RUN --mount=type=cache,target=/go/pkg/mod,sharing=shared \
    --mount=type=cache,target=/root/.cache/go-build,sharing=shared \
    if [ -f /cli_debrid/engine/go.mod ]; then \
      mkdir -p /cli_debrid/bin && \
      GOMODCACHE=/go/pkg/mod bash /tmp/build_mount_helper.sh clyde /cli_debrid/engine \
        -o /cli_debrid/bin/clid-engine ./cmd/clid-engine; \
    fi

####################################################################################################################################################
# Stage 6: requirements-builder
####################################################################################################################################################
FROM base AS poetry-builder
ARG POETRY_VERSION=2.5.1
RUN --mount=type=cache,target=/root/.cache/pip,sharing=shared \
    python3.11 -m venv /opt/poetry && \
    /opt/poetry/bin/python -m pip install --upgrade pip setuptools wheel && \
    /opt/poetry/bin/python -m pip install "poetry==${POETRY_VERSION}"

FROM base AS requirements-builder
COPY pyproject.toml poetry.lock ./
COPY --from=poetry-builder /opt/poetry /opt/poetry
RUN --mount=type=cache,target=/root/.cache/pip,sharing=shared \
    python3.11 -m venv /venv && \
    /venv/bin/python -m pip install --upgrade pip setuptools wheel && \
    # A concurrent pip uninstall can import a native codec before its wheel is fully written.
    VIRTUAL_ENV=/venv POETRY_INSTALLER_PARALLEL=false \
      /opt/poetry/bin/poetry install --only main --no-root --no-interaction && \
    /venv/bin/python -c 'from backports import zstd; assert zstd.decompress(zstd.compress(b"installation-codec-check")) == b"installation-codec-check"' && \
    # Repair crypto bindings without replacing the versions selected by the frozen lock.
    CFFI_VERSION=$(/venv/bin/python -c 'from importlib.metadata import version; print(version("cffi"))') && \
    CRYPTOGRAPHY_VERSION=$(/venv/bin/python -c 'from importlib.metadata import version; print(version("cryptography"))') && \
    /venv/bin/python -m pip install --force-reinstall --no-deps "cffi==${CFFI_VERSION}" "cryptography==${CRYPTOGRAPHY_VERSION}" && \
    /venv/bin/python -m pip check && \
    find /venv/lib/python3.11/site-packages -type d \
      \( -name tests -o -name test \) -prune -exec rm -rf '{}' + && \
    rm -rf /opt/poetry

####################################################################################################################################################
# Stage 7: DUMB documentation snapshot
####################################################################################################################################################
FROM base AS dumb-docs-builder
ARG DUMB_DOCS_REF
# Only the Markdown is shipped. Bound scratch space even if the server
# ignores the partial-clone filter; never unpack the guide media archive.
RUN --mount=type=tmpfs,target=/tmp/docs-source,size=64m <<'EXPORT_DOCS'
#!/bin/bash
set -euo pipefail
export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_TERMINAL_PROMPT=0
export GIT_ALLOW_PROTOCOL=https GIT_LFS_SKIP_SMUDGE=1 GIT_ATTR_NOSYSTEM=1

retry_git() {
    for attempt in 1 2 3; do
        if timeout -k 5s 120s git "$@"; then return 0; fi
        if [[ $attempt == 3 ]]; then return 1; fi
        sleep "$attempt"
    done
}

# Both CI architectures pass an exact commit. Keep manual branch/tag builds.
[[ "$DUMB_DOCS_REF" != -* ]]
git check-ref-format "refs/heads/$DUMB_DOCS_REF"
cd /tmp/docs-source
git init --quiet --template= .
git config core.hooksPath /dev/null
git remote add origin https://github.com/I-am-PUID-0/DUMB_docs.git
git config remote.origin.promisor true
git config remote.origin.partialclonefilter blob:none
git sparse-checkout set --no-cone '/docs/**/*.md'
# Repository attributes must not transform blobs or invoke filters.
printf '%s\n' '* -text -eol -ident -filter -working-tree-encoding' > .git/info/attributes
# Git can silently select a tag over a same-named branch. Resolve short
# names to one exact namespace, never as user-supplied fetch refspecs.
ref=$DUMB_DOCS_REF
if [[ "$ref" != HEAD && "$ref" != refs/* && ! "$ref" =~ ^[a-fA-F0-9]{40}$ ]]; then
    branch="refs/heads/$ref"
    tag="refs/tags/$ref"
    matches=$(retry_git ls-remote --refs origin "$branch" "$tag" | cut -f2 | sort -u)
    if [[ "$matches" != "$branch" && "$matches" != "$tag" ]]; then
        echo 'Missing or ambiguous documentation ref; use refs/heads/ or refs/tags/.' >&2
        exit 1
    fi
    ref=$matches
fi
retry_git fetch --quiet --depth=1 --filter=blob:none --no-tags --no-recurse-submodules origin "$ref"
commit=$(git rev-parse --verify 'FETCH_HEAD^{commit}')
if [[ "$DUMB_DOCS_REF" =~ ^[a-fA-F0-9]{40}$ ]]; then
    [[ "$commit" == "${DUMB_DOCS_REF,,}" ]]
fi
retry_git checkout --quiet --detach --no-recurse-submodules "$commit"
printf 'Bundling documentation from %s\n' "$commit"

[[ -d docs && ! -L docs ]]
mkdir -p /dumb-docs
# Drive the export from the pinned tree, not just the files that happened
# to materialize. Reject links, omissions and any changed checkout bytes.
git ls-tree -r -z "$commit" -- docs | while IFS= read -r -d '' entry; do
    path=${entry#*$'\t'}
    metadata=${entry%%$'\t'*}
    [[ "$metadata" =~ ^100(644|755)[[:space:]]blob[[:space:]]([0-9a-f]{40})$ ]]
    [[ "$path" == *.md ]] || continue
    expected=${BASH_REMATCH[2]}
    [[ ! -L "$path" && -f "$path" ]]
    relative=${path#docs/}
    (cd docs && cp --parents -t /dumb-docs -- "$relative")
    [[ "$(git hash-object --no-filters -- "/dumb-docs/$relative")" == "$expected" ]]
done
test -s /dumb-docs/index.md
test -s /dumb-docs/features/ai-assistant.md
test -z "$(find /dumb-docs ! -type d ! -name '*.md' -print -quit)"
EXPORT_DOCS

####################################################################################################################################################
# Stage 8: final-stage
####################################################################################################################################################
FROM go-runtime AS rclone-binary
ARG RCLONE_TAG
COPY utils/build_mount_helper.sh /tmp/build_mount_helper.sh
RUN --mount=type=cache,target=/go/pkg/mod,sharing=shared \
    --mount=type=cache,target=/root/.cache/go-build,sharing=shared \
    bash /tmp/build_mount_helper.sh rclone "${RCLONE_TAG}" -o /usr/local/bin/rclone . && \
    /usr/local/bin/rclone version && \
    /usr/local/bin/rclone mount --help >/dev/null && \
    /usr/local/bin/rclone rc --help >/dev/null

FROM base AS final-stage
ARG TARGETARCH
ARG DEV_VERSION
ARG DUMB_API_VERSION
ARG ZURG_REF=main
ARG CLI_DEBRID_TAG
ARG ZILEAN_TAG
ARG DUMB_FRONTEND_SOURCE_KIND
ARG DUMB_FRONTEND_REPOSITORY=I-am-PUID-0/dmbdb
ARG DUMB_FRONTEND_REF
ARG DUMB_FRONTEND_SHA
ARG DUMB_FRONTEND_PACKAGE_VERSION
LABEL name="DUMB" \
      description="All-in-one Docker media automation platform for Debrid and Usenet workflows" \
      url="https://github.com/I-am-PUID-0/DUMB" \
      maintainer="I-am-PUID-0" \
      org.opencontainers.image.licenses="GPL-3.0-only" \
      io.github.dumb.frontend.repository="${DUMB_FRONTEND_REPOSITORY}" \
      io.github.dumb.frontend.source-kind="${DUMB_FRONTEND_SOURCE_KIND}" \
      io.github.dumb.frontend.requested-ref="${DUMB_FRONTEND_REF}" \
      io.github.dumb.frontend.revision="${DUMB_FRONTEND_SHA}" \
      io.github.dumb.frontend.package-version="${DUMB_FRONTEND_PACKAGE_VERSION}"

# Jellyfin FFmpeg supplies Silo's Intel media driver without installing Jellyfin.
# Keep the distro tools for other services; Silo selects this separate bundle.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    if [ "$(dpkg --print-architecture)" = "amd64" ]; then \
      install -d -m 0755 /etc/apt/keyrings /etc/apt/sources.list.d && \
      curl -fsSL --retry 5 https://repo.jellyfin.org/jellyfin_team.gpg.key -o /etc/apt/keyrings/jellyfin.asc && \
      chmod 0644 /etc/apt/keyrings/jellyfin.asc && \
      . /etc/os-release && \
      printf 'Types: deb\nURIs: https://repo.jellyfin.org/ubuntu\nSuites: %s\nComponents: main\nArchitectures: amd64\nSigned-By: /etc/apt/keyrings/jellyfin.asc\n' \
        "$VERSION_CODENAME" > /etc/apt/sources.list.d/jellyfin.sources && \
      chmod 0644 /etc/apt/sources.list.d/jellyfin.sources && \
      apt-get -o Acquire::Retries=5 -o Acquire::https::Timeout=30 -o APT::Update::Error-Mode=any update && \
      apt-get install -y --no-install-recommends --no-remove jellyfin-ffmpeg8 && \
      /usr/lib/jellyfin-ffmpeg/ffmpeg -version && \
      /usr/lib/jellyfin-ffmpeg/ffprobe -version && \
      test -s /usr/lib/jellyfin-ffmpeg/lib/dri/iHD_drv_video.so && \
      dpkg-query -W -f='${Package} ${Version}\n' jellyfin-ffmpeg8 && \
      rm -rf /var/lib/apt/lists/*; \
    fi

# Intel OpenCL is an image dependency, not a per-start installation. Ubuntu
# publishes these GPU runtimes only for amd64. The legacy package is explicit:
# --no-install-recommends must not silently omit older supported Intel GPUs.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    if [ "$(dpkg --print-architecture)" = "amd64" ]; then \
      apt-get -o Acquire::Retries=5 -o Acquire::https::Timeout=30 -o APT::Update::Error-Mode=any update && \
      apt-get install -y --no-install-recommends \
        ocl-icd-libopencl1 clinfo intel-opencl-icd intel-opencl-icd-legacy && \
      dpkg-query -W -f='${Package} ${Version}\n' \
        ocl-icd-libopencl1 clinfo intel-opencl-icd intel-opencl-icd-legacy && \
      rm -rf /var/lib/apt/lists/*; \
    fi

# Copy artifacts from builder stages ---------------------------------------------------------------------------------------------------------------
COPY --from=requirements-builder /venv /venv
COPY --from=chaptarr-tools-builder /opt/chaptarr-tools /opt/chaptarr-tools
COPY --from=pgadmin-builder /pgadmin/venv /pgadmin/venv
COPY --from=systemstats-builder /usr/share/postgresql/16/extension/system_stats* /usr/share/postgresql/16/extension/
COPY --from=systemstats-builder /usr/lib/postgresql/16/lib/system_stats.so /usr/lib/postgresql/16/lib/
COPY --from=zilean-builder /zilean/app /zilean/app
COPY --from=zilean-builder /zilean/venv /zilean/venv
COPY --from=zilean-builder /zilean/version.txt /zilean/version.txt
COPY --from=dumb-frontend-builder /dumb/frontend /dumb/frontend
COPY --from=cli_debrid-builder /cli_debrid /cli_debrid
COPY --from=rclone-binary /usr/local/bin/rclone /usr/local/bin/rclone
COPY --from=dumb-docs-builder /dumb-docs /usr/share/dumb/docs

RUN LAVAPIPE_ICD="$(find /usr/share/vulkan/icd.d -name 'lvp_icd*.json' -print -quit)" && \
    test -n "$LAVAPIPE_ICD" && \
    ln -sf "$LAVAPIPE_ICD" /usr/share/vulkan/icd.d/lavapipe_icd.json

# Zurg default config tweaks
ADD https://raw.githubusercontent.com/debridmediamanager/zurg-testing/${ZURG_REF}/config.yml /zurg/
ADD https://raw.githubusercontent.com/debridmediamanager/zurg-testing/${ZURG_REF}/scripts/plex_update.sh /zurg/
RUN sed -i 's/^on_library_update: sh plex_update.sh.*$/# &/' /zurg/config.yml

# Project code
COPY LICENSE THIRD_PARTY_NOTICES.md /usr/share/doc/dumb/
COPY . /./
# A dev build derives this once from its stable baseline and requested source.
# The SDK and its dependencies are not installed in the runtime image.
RUN if [ -n "$DUMB_API_VERSION" ]; then \
      python3 /scripts/sync_dev_version.py --root / --stamp-image --version "$DUMB_API_VERSION" && \
      PYTHONPATH=/ python3 -B /scripts/resolve_frontend_build.py --stamp-dev-image; \
    fi

# Stamp only fresh image programs, never a persistent/runtime override tree.
# A cached identical layer retains its origin; CI supplies a per-build token.
ARG DUMB_IMAGE_BUILD_ID
RUN find /dumb/frontend /cli_debrid /zilean -type d -exec chmod go-w '{}' + && \
    find /dumb/frontend /cli_debrid /zilean -type f -exec chmod go-w '{}' + && \
    python3 /utils/zilean_runtime_layout.py /zilean && \
    python3 /utils/runtime_origins.py --root / --build-id "${DUMB_IMAGE_BUILD_ID}"


ENV XDG_CONFIG_HOME=/config \
    TERM=xterm \
    DUMB_VERSION=${DEV_VERSION} \
    DUMB_DOCS_PATH=/usr/share/dumb/docs

ENV PATH="/venv/bin:$PATH"

WORKDIR /

HEALTHCHECK --interval=60s --timeout=10s CMD ["python", "/healthcheck.py"]
# Keep orphan reaping separate from Python-owned service/helper waits.
ENTRYPOINT ["/usr/bin/tini", "-s", "--", "python", "/main.py"]
