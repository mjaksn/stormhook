# stormhook in a container.
#
# Two stages. The first builds a virtual environment, the second copies the
# finished environment across, so the lock files, the source tree and the
# builder's layers are in nothing anybody pulls. pip itself still is: the base
# image ships it, and so does the environment. There is no compiler in either
# stage and nothing needs one: every pinned dependency has a wheel for amd64,
# arm64 and arm/v7, checked with a wheels-only dry run per platform when the
# lock was written.

# Pinned by digest, so a rebuild produces what it produced the first time. The
# digest names a manifest list covering amd64, arm64 and arm/v7.
#
# A patch tag rather than a rolling one, and not the newest patch: the newest is
# rebuilt while it is current, so its digest may be days old, and nothing that
# young is used here. 3.15.2-slim's digest was last pushed on 2026-11-27, 21
# days before it was pinned. Check the digest's age, not the version's, when
# moving this.
FROM python:3.15.2-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN python -m venv /opt/stormhook/venv
ENV PATH="/opt/stormhook/venv/bin:$PATH"

# The dependencies first and on their own, so editing the source does not
# invalidate the layer that took the time. --require-hashes refuses any file
# the lock does not name; --only-binary refuses a source build outright.
COPY requirements.lock requirements-build.lock ./
RUN pip install --require-hashes --only-binary :all: --requirement requirements.lock \
    && pip install --require-hashes --only-binary :all: --requirement requirements-build.lock

# Then the project. --no-deps so the ranges in pyproject.toml cannot pull a
# version the lock did not choose; --no-build-isolation so the wheel is built
# with the setuptools pinned above rather than an unverified one. setuptools
# then comes back out, since nothing needs it at run time.
COPY pyproject.toml README.md LICENSE ./
COPY stormhook ./stormhook
RUN pip install --no-deps --no-build-isolation . \
    && pip uninstall --yes setuptools


FROM python:3.15.2-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e

LABEL org.opencontainers.image.title="stormhook" \
      org.opencontainers.image.description="Watches public weather data for one location and calls webhooks when configured triggers fire" \
      org.opencontainers.image.source="https://github.com/mjaksn/stormhook" \
      org.opencontainers.image.licenses="MIT"

# A fixed UID and GID, above the range Debian hands to system accounts, so a
# bind-mounted state directory can be given a matching owner on the host.
# /data holds config.toml, secrets.toml and everything stormhook saves (each
# source's state, the callback key, the delivery history), so it is the service
# user's alone; a new named volume takes its owner and mode from here.
RUN groupadd --gid 10001 stormhook \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin stormhook \
    && install --directory --owner stormhook --group stormhook --mode 0700 /data

VOLUME /data

COPY --from=builder /opt/stormhook/venv /opt/stormhook/venv

ENV PATH="/opt/stormhook/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1

EXPOSE 5002

# urllib rather than curl, because the interpreter is already here and curl
# is not. It fails on the 503 /health gives while a source it polls is stale,
# once polling has stopped, or while an enabled trigger reads a source that is
# not being polled (no location or contact address), as well as when the
# process is not answering.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5002/health', timeout=4)"]

USER stormhook

ENTRYPOINT ["stormhook", "--host", "0.0.0.0", "--data-dir", "/data"]
