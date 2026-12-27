#!/bin/sh
# Starts stormhook inside Home Assistant, in two runs of this script.
#
# Home Assistant makes /data for root alone, and stormhook runs as its own user. So the
# first run is root's: it takes in settings copied from another stormhook, hands /data
# over, and gives root up for good by becoming the second. -P keeps Python from
# importing anything from the directory it happens to start in.
set -eu

# Told to stop, stormhook ends by the signal it got, before its own handler is in place
# and after. Home Assistant shows any end but 0 as a failure, so the shell stays, to
# answer 0 for a stop.
trap 'exit 0' TERM

if [ "$(id -u)" = 0 ]; then
    python -P -m stormhook.home_assistant /config /data
    chown -R stormhook:stormhook /data
    exec setpriv --reuid stormhook --regid stormhook --init-groups --no-new-privs \
        /bin/sh "$0"
fi

stopping=
child=
trap 'stopping=1; [ -z "$child" ] || kill "$child" || :' TERM
stormhook --home-assistant --host 0.0.0.0 --data-dir /data &
child=$!
# Told to stop before there was a child to tell.
[ -z "$stopping" ] || kill "$child" || :
code=0
wait "$child" || code=$?
if [ -n "$stopping" ]; then
    # The signal ended that wait at once. This one lasts until stormhook has stopped.
    wait "$child" || :
    code=0
fi
exit "$code"
