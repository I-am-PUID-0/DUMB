# syntax=docker/dockerfile:1.7

ARG DUMB_IMAGE=ghcr.io/i-am-puid-0/dumb:dev
FROM ${DUMB_IMAGE}

ARG POETRY_VERSION=2.5.1

# Source-built service artifacts persist across devcontainer rebuilds. Install
# Maintainerr's canvas dependencies here as well as in the production image so
# a locally rebuilt devcontainer does not depend on the last published dev tag.
RUN --mount=type=cache,target=/var/cache/apt,sharing=locked \
    apt-get update && \
    apt-get install -y --no-install-recommends \
      libcairo2-dev libpango1.0-dev libjpeg-dev libgif-dev \
      libpixman-1-dev librsvg2-dev tini gpgv gnupg util-linux mount \
      cmake ninja-build php-cli php-mbstring php-xml php-curl php-zip && \
    rm -rf /var/lib/apt/lists/*

COPY scripts/install_chaptarr_tools.py scripts/chaptarr_tool_licenses.json /tmp/dumb-dev-conversion/
COPY scripts/chaptarr_tool_licenses /tmp/dumb-dev-conversion/chaptarr_tool_licenses
COPY scripts/chaptarr_php_time /tmp/dumb-dev-conversion/chaptarr_php_time
RUN python3 /tmp/dumb-dev-conversion/install_chaptarr_tools.py --prefix /opt/chaptarr-tools && \
    rm -rf /tmp/dumb-dev-conversion

COPY pyproject.toml poetry.lock /tmp/dumb-dev-dependencies/

RUN --mount=type=cache,target=/root/.cache/pip,sharing=shared \
    python3.11 -m venv /opt/poetry && \
    /opt/poetry/bin/python -m pip install --upgrade pip setuptools wheel && \
    /opt/poetry/bin/python -m pip install "poetry==${POETRY_VERSION}" && \
    VIRTUAL_ENV=/venv /opt/poetry/bin/poetry \
      --directory /tmp/dumb-dev-dependencies \
      config virtualenvs.create false && \
    VIRTUAL_ENV=/venv /opt/poetry/bin/poetry \
      --directory /tmp/dumb-dev-dependencies \
      install --no-root --with dev --no-interaction && \
    /venv/bin/python -m pip install --upgrade --force-reinstall \
      "cffi>=1.16,<3.0" "cryptography>=50.0.0,<51.0.0" && \
    rm -rf /tmp/dumb-dev-dependencies

ENV PATH="/venv/bin:/opt/poetry/bin:${PATH}" \
    VIRTUAL_ENV=/venv

RUN activation='. /venv/bin/activate'; \
    touch /root/.bashrc; \
    grep -Fxq "${activation}" /root/.bashrc || \
      printf '\n%s\n' "${activation}" >> /root/.bashrc

RUN poetry --version && \
    /venv/bin/python -m pre_commit --version && \
    /venv/bin/python -m black --version && \
    /venv/bin/python -m ruff --version

# Published base images may predate the production init entrypoint.
ENTRYPOINT ["/usr/bin/tini", "-s", "--", "python", "/main.py"]
