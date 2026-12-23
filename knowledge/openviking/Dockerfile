FROM python:3.13-slim

# This Dockerfile builds an image that is intended for deployment on SPIN.
# It provides the following:
# * group and user management (needed to attach to a NERSC account)
# * installation of pinned versions of openviking and litellm[google] (litellm
#   deliberately newer than openviking's own pin; see below)
# * the migrate-embedding script (for updating embedding models as necessary)
# * /ov directory for volume mounts
# Note that this assumes that the config file is mounted at OV_CONFIG_PATH
# (default /var/openviking/ov.conf). That will need to be set up via
# Rancher/Kubernetes (or a bind mount for docker-compose).

# Locations are parameterized so the same image works under SPIN/K8s and
# docker-compose. Override OV_CONFIG_PATH / OV_HOME at build or run time.
ARG OV_CONFIG_PATH=/var/openviking/ov.conf
ARG OV_HOME=/ov
ENV OV_CONFIG_PATH=${OV_CONFIG_PATH}
ENV OV_HOME=${OV_HOME}


# Add SPIN user id. `--home` + `--shell` give the account a real, writable
# HOME — without these, `adduser --system` defaults to HOME=/nonexistent,
# which breaks any tool that reads/writes under $HOME (e.g. the bundled
# `claude` CLI used by the chat feature hangs on its config path).
RUN addgroup --system --gid 76761 openviking
RUN adduser --system --uid 76761 \
    --home /home/ov \
    --shell /bin/bash \
    --ingroup openviking \
    ov

# libcairo2: openviking's cairosvg dependency loads it to parse SVG files. The
# server starts without it, but SVG ingest fails.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libcairo2 \
    && rm -rf /var/lib/apt/lists/*

# Keep the server pin in step with the root pyproject.toml (and its SDK pin
# with ui/pyproject.toml); see the comment there. Specifiers are quoted: an
# unquoted `>=` is a shell redirect.
RUN pip install --no-cache "openviking==0.5.10"

# Deliberate override: openviking 0.5.10 pins litellm to exactly 1.103.10, and
# this installs a newer one over it, so `pip check` reports the conflict. Keep
# it in step with the root pyproject's [tool.uv] override, and re-run the
# embedding + VLM smoke test (DEPLOYMENT.md) whenever either version changes;
# fall back to openviking's own pin if it fails.
RUN pip install --no-cache "litellm[google]==1.114.1"

# orjson (required by openviking 0.5.10 for its embedded gateway) has an
# unpatched critical CVE (CVE-2026-120506, <= 3.13.0). The gateway is off in
# our ov.conf and nothing else here imports orjson, so remove it rather than
# ship it. If the gateway is ever enabled, the server fails at startup with
# ImportError. Drop this once a patched orjson is released.
RUN pip uninstall -y orjson

COPY migrate-embedding ${OV_HOME}/migrate-embedding

# Pre-create the workspace dir owned by ov. A named volume mounted at
# ${OV_HOME}/workspace inherits ownership/permissions from this image
# directory; without it Docker creates the volume root as root:root and the
# ov user gets PermissionError trying to write under /ov/workspace.
RUN mkdir -p ${OV_HOME}/workspace

WORKDIR ${OV_HOME}
RUN chown -R ov:openviking ${OV_HOME}

USER ov

EXPOSE 1933
EXPOSE 8020

# Shell form so ${OV_CONFIG_PATH} is expanded from the environment at runtime;
# `exec` replaces the shell so the server (PID 1) receives OS signals directly.
CMD exec openviking-server --config ${OV_CONFIG_PATH}
