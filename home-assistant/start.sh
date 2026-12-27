#!/bin/sh
# Starts stormhook inside Home Assistant, in two runs of this script.
#
# Home Assistant makes /data for root alone, and stormhook runs as its own user. So the
# first run is root's: it takes in settings copied from another stormhook, hands /data
# over, and gives root up for good by becoming the second. -P keeps Python from
# importing anything from the directory it happens to start in.
set -eu

stopping=
child=
trap 'stopping=1; [ -z "$child" ] || kill "$child" || :' TERM

# Runs a command, and passes a stop on to it. Told to stop, a command ends by the signal
# it got, and Home Assistant shows any end but 0 as a failure. So the shell stays, waits
# until the command has stopped, and answers 0.
run() {
    "$@" &
    child=$!
    code=0
    [ -n "$stopping" ] || wait "$child" || code=$?
    if [ -n "$stopping" ]; then
        # The signal ended that wait at once. It may have come before there was a child to
        # tell, or before the child was the command yet, so it is told until it has gone.
        while kill "$child" 2>/dev/null; do
            sleep 0.1
        done
        exit 0
    fi
    child=
    return "$code"
}

if [ "$(id -u)" = 0 ]; then
    run python -P -m stormhook.home_assistant /config /data
    run chown -R stormhook:stormhook /data
    # From here there is no child to wait for, and a stop noted after the check is lost.
    trap 'exit 0' TERM
    [ -z "$stopping" ] || exit 0
    exec setpriv --reuid stormhook --regid stormhook --init-groups --no-new-privs \
        /bin/sh "$0"
fi

run stormhook --home-assistant --host 0.0.0.0 --data-dir /data
