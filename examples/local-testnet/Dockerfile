# Local-testnet validator image: Debian 13 + the AITBC repo at a pinned ref,
# its pinned venv, redis, and curl for healthchecks.
#
# The repo is cloned inside the image rather than copied from the build
# context: the checkout is ~2 GB, far past what a sane build context should
# carry, and cloning means the image always contains the published tree at
# AITBC_REF — the same code a fresh cloner gets.
#
# Build args:
#   AITBC_REPO_URL  git remote (default: the public GitHub mirror)
#   AITBC_REF       branch, tag, or commit sha (default: main)
FROM debian:13

ARG AITBC_REPO_URL=https://github.com/oib/AITBC.git
ARG AITBC_REF=main

# python3-venv/pip provide the venv; redis-server is the gossip broadcast
# backend every node runs locally; curl backs the compose healthcheck.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        python3 \
        python3-venv \
        python3-pip \
        git \
        curl \
        ca-certificates \
        redis-server \
        sqlite3 \
    && rm -rf /var/lib/apt/lists/*

# requirements.txt pins every dependency to the interpreter the repo was
# locked against (python_full_version == "3.13.5" markers throughout), so a
# base image shipping a different 3.13.x fails here loudly instead of
# silently installing an empty dependency set.
RUN python3 -c 'import sys; v = sys.version_info; assert (v.major, v.minor, v.micro) == (3, 13, 5), f"AITBC requires Python 3.13.5, got {v.major}.{v.minor}.{v.micro}"'

RUN git init /opt/aitbc \
    && git -C /opt/aitbc remote add origin "${AITBC_REPO_URL}" \
    && git -C /opt/aitbc fetch --depth 1 origin "${AITBC_REF}" \
    && git -C /opt/aitbc checkout FETCH_HEAD \
    && rm -rf /opt/aitbc/.git

# requirements.txt references ./packages/... path deps relative to the repo
# root, so pip must run from there.
WORKDIR /opt/aitbc
RUN python3 -m venv /opt/aitbc/venv \
    && /opt/aitbc/venv/bin/pip install --no-cache-dir --upgrade pip \
    && /opt/aitbc/venv/bin/pip install --no-cache-dir -r requirements.txt

# The example scripts ship inside the cloned repo, so the image always runs
# the entrypoints matching its own AITBC_REF.
ENTRYPOINT ["/opt/aitbc/examples/local-testnet/node-start.sh"]
