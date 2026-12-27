# The Home Assistant app: the published stormhook image, started another way.
#
# The version is the same as that image's. Home Assistant passes it when it builds the
# app itself, from a copy of this folder among its local apps whose config.yaml has no
# image line; with one, it pulls that image instead.
ARG STORMHOOK=ghcr.io/mjaksn/stormhook
ARG BUILD_VERSION=latest
FROM ${STORMHOOK}:${BUILD_VERSION}

# An ARG from before FROM is gone after it, unless it is asked for again.
ARG BUILD_VERSION
LABEL io.hass.type="app" \
      io.hass.version="${BUILD_VERSION}" \
      org.opencontainers.image.title="stormhook for Home Assistant" \
      org.opencontainers.image.description="stormhook as a Home Assistant app"

COPY --chmod=0755 start.sh /start.sh

# The image's own check fails while a weather source is stale, and with its Watchdog on
# Home Assistant would restart the app for that. This one asks only whether the port
# answers. It cannot be NONE: Home Assistant takes that for a check that has yet to
# pass, and does not open the pages until it does. The short interval is for the start,
# since the pages wait for it.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --start-interval=2s --retries=3 \
    CMD ["python", "-I", "-c", "import socket; socket.create_connection(('127.0.0.1', 5002), 4).close()"]

# Only for start.sh, which gives root up before it starts stormhook.
USER root

ENTRYPOINT ["/start.sh"]
