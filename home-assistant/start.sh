#!/bin/sh
# Starts stormhook inside Home Assistant.
#
# Home Assistant makes /data for root alone, and stormhook runs as its own user. So
# this begins as root, takes in settings copied from another stormhook, hands /data
# over, and gives root up for good. -P keeps Python from importing anything from the
# directory it happens to start in.
set -eu

# Home Assistant shows any other end as a failure, a stop before stormhook runs included.
trap 'exit 0' TERM

python -P -m stormhook.home_assistant /config /data
chown -R stormhook:stormhook /data
exec setpriv --reuid stormhook --regid stormhook --init-groups --no-new-privs \
    stormhook --home-assistant --host 0.0.0.0 --data-dir /data
