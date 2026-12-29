# stormhook

[![CI](https://github.com/mjaksn/stormhook/actions/workflows/ci.yml/badge.svg)](https://github.com/mjaksn/stormhook/actions/workflows/ci.yml)
[![Release](https://github.com/mjaksn/stormhook/actions/workflows/release.yml/badge.svg)](https://github.com/mjaksn/stormhook/actions/workflows/release.yml)
[![PyPI](https://img.shields.io/pypi/v/stormhook)](https://pypi.org/project/stormhook/)
[![GHCR](https://img.shields.io/badge/ghcr.io-stormhook-blue)](https://github.com/mjaksn/stormhook/pkgs/container/stormhook)
[![Docker Hub](https://img.shields.io/docker/v/mjaksn/stormhook?label=docker%20hub&sort=semver)](https://hub.docker.com/r/mjaksn/stormhook)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://github.com/mjaksn/stormhook/blob/main/LICENSE)

stormhook watches public weather data for one location and calls a webhook when
something you chose happens: a tornado warning covers your home, say, or a freeze is
forecast within the next day. The webhook usually starts a Home Assistant automation,
which decides what to do about it. stormhook is meant to run in Docker on a Raspberry
Pi, and is set up from its own web pages.

> **stormhook is not an official warning system.** It reads the same public data the
> National Weather Service (NWS) and the Storm Prediction Center (SPC) publish, and it
> can miss, delay or misread it: a source can be late, a network or a receiver can be
> down, and stormhook can have bugs. Keep an official way to get warnings, such as NOAA
> Weather Radio or Wireless Emergency Alerts on a phone, and treat what stormhook sends
> as an extra.

**Status: early, released as 0.3.0.** The
[changelog](https://github.com/mjaksn/stormhook/blob/main/CHANGELOG.md) lists what each
release changed. Before 1.0, a minor version may change the configuration or the
payload.

## How it works

![stormhook polls four public weather sources, tracks what applies to your location, matches the changes against your triggers, and sends a JSON request to a receiver such as Home Assistant, which can call back. Its settings UI sets it up, and it emails you only when stormhook itself is failing.](https://raw.githubusercontent.com/mjaksn/stormhook/main/docs/overview.svg)

1. **Poll.** stormhook fetches the NWS alerts for your location, and each other source
   while a trigger reads it. A source that stops updating looks just like calm weather,
   so one that has gone too long without a good read is reported as stale.
2. **Track.** Each alert, forecast low or high, outlook and discussion is followed from
   when it first appears until it is over. An update is not mistaken for something new,
   and a restart does not report it all again.
3. **Match.** A **trigger** is a condition you set. It reports when its condition starts
   to hold, when something about it is updated, and when it ends, and you choose which
   of those you want to hear about.
4. **Deliver.** Each report goes to the trigger's **target**, a webhook URL, as a JSON
   request. If the receiver cannot be reached or has a fault of its own, it is tried up
   to three times. A trigger can also expect a **callback**, which the automation sends
   as its last step to confirm that it ran.

That request is the only thing stormhook does about the weather. Lights, speakers, phone
notifications and reminders are up to whatever receives it. If you use MQTT, stormhook
can also show each trigger as a sensor on your Home Assistant dashboards, and automations
can call back through the broker.

## What a trigger can watch

| Source | A trigger can report | Polled |
| --- | --- | --- |
| NWS alerts | an alert you name, such as a Tornado Warning or a Winter Storm Watch, that covers your location | every 30 seconds |
| NWS forecast | a daily low or high that crosses a temperature you set, within the hours you set | every 15 minutes |
| SPC outlooks | a severe weather risk that reaches the level you set, today, tomorrow or the day after; or a tornado, wind or hail probability that reaches the percent you set, today or tomorrow | every 5 minutes |
| SPC mesoscale discussions | a discussion that covers your location, or only one that gives at least the chance of a watch you set | every 2 minutes |

A trigger on the forecast or on an outlook can watch for more than one such thing, and
reports whatever meets any one of them: a tornado risk of 2 percent tomorrow, or a hail
risk of 10 percent.

## What it sends

Each delivery is a `POST` with a JSON body. This one is shortened:

```json
{
  "schema": "stormhook.delivery/1",
  "delivery": {"id": "dlv_6Jx3TqkV9Rz2mWbN4cA8", "attempt": 1, "test": false},
  "trigger": {"id": "tornado-warning", "name": "Tornado warning at home"},
  "transition": "started",
  "item": {
    "source": "nws.alerts",
    "event": "Tornado Warning",
    "severity": "Extreme",
    "ends_at": "2026-12-03T22:30:00Z"
  }
}
```

It never carries your coordinates. A retry keeps the same `delivery.id`, so a receiver
can tell a repeat. [Payload and
configuration](https://github.com/mjaksn/stormhook/blob/main/docs/design/payload-and-config.md)
describes every field.

## Quick start

With Docker, on a Raspberry Pi (32-bit or 64-bit) or an amd64 machine:

```
docker run --detach --name stormhook --restart unless-stopped \
  --publish 5002:5002 --volume stormhook-data:/data ghcr.io/mjaksn/stormhook:0.3.0
docker logs stormhook 2>&1 | grep "setup code"
```

It takes a moment to start, so run the last line again if it prints nothing. Then open
`http://<address>:5002/` in a browser and:

1. Enter the setup code from the log and choose a password.
2. On the settings page, set your location and a contact address. The NWS asks for the
   address, and nothing is polled until both are set.
3. Add a target, which is the webhook URL to call, and a trigger that calls it.
4. Use **Send a test** on the triggers page to try it.

The [setup guide](https://github.com/mjaksn/stormhook/blob/main/docs/setup.md) goes
through each step in more detail, with two Home Assistant blueprints (phone alerts, and
actions of your own), automations to copy, dashboard sensors, setup by hand from the
files in [`examples/`](https://github.com/mjaksn/stormhook/tree/main/examples),
and how to upgrade.

### Other ways to run it

stormhook is also a Home Assistant app, set up from the sidebar, for Home Assistant OS on a
64-bit machine. [Its
documentation](https://github.com/mjaksn/stormhook/blob/main/home-assistant/DOCS.md) says
how to install it, and how to move there from Docker.

The image is also on Docker Hub, as `mjaksn/stormhook:0.3.0`. To build it yourself, run
`docker build -t stormhook .` in a clone.

Without Docker, on Python 3.14 or later, install it from PyPI:

```
pip install stormhook
stormhook --port 5002 --data-dir .
```

or from a clone, with every file checked against the hashes in the lock files:

```
pip install --require-hashes -r requirements.lock
pip install --require-hashes -r requirements-build.lock
pip install --no-deps --no-build-isolation .
stormhook --port 5002 --data-dir .
```

## When something goes wrong

**Email.** Once email is set up, stormhook emails you when a source goes stale and when
it is current again. For a trigger that expects a callback, it also emails when a
delivery fails for good and when the callback does not come in time, comes late or
reports a failure. It never emails about the weather. **Send a test email** on the
settings page checks the email settings, and so does `stormhook --test-email`.

**The status and history pages.** They show each source's last good read and the newest
200 deliveries, with how each one ended.

**`GET /health`.** It needs no login, and Docker uses it to mark the container healthy
or unhealthy:

| Answer | `status` | Meaning |
| --- | --- | --- |
| 200 | `ok` | every source it polls is current, or no trigger needs one yet |
| 503 | `stale` | a source, or part of one, has gone unread for longer than its limit; `stale_sources` names it |
| 503 | `not polling` | an enabled trigger has nothing to read, because the location or the contact address is not set |
| 503 | `polling stopped` | polling ended, and stormhook exits with an error so that Docker can start it again |

Once sources are polled, it also counts failed deliveries, missed callbacks and, with
email set up, failed emails since the start, and with an MQTT broker set,
`mqtt_connected` says whether the sensors are being published. None of these changes the
status. The limits are on the settings page.

**The clock.** A Raspberry Pi's clock can be wrong until it has synced over the network.
While it is more than five minutes off the time the weather servers give, stormhook goes
by theirs and logs a warning.

## What it keeps

Everything is in the data directory: `/data` in the container, and otherwise the one
`--data-dir` names.

| File | Holds |
| --- | --- |
| `config.toml` | the triggers, the targets' names and other settings; nothing secret, so it is safe to share |
| `secrets.toml` | the location, webhook URLs, contact and email addresses, email and MQTT logins and the password's hash |
| `nws-alerts`, `nws-forecast`, `spc-outlook` and `spc-md`, each as `.json` and `.point` | what each source is tracking with the deliveries not yet made, and the location that was kept for |
| `callback.key`, `callbacks.json` | the key callback URLs are made with, and the callbacks still awaited |
| `history.json` | the newest delivery outcomes |

stormhook creates what it needs, and the settings UI writes the first two. All but
`config.toml` are private, and are written for the service's user only. Changing the
location makes tracking start afresh.

## Security

The settings UI and the callback endpoint are plain HTTP, meant for a trusted home
network. Do not forward port 5002 from the internet.
[SECURITY.md](https://github.com/mjaksn/stormhook/blob/main/SECURITY.md) says how to run
stormhook safely and how to report a vulnerability.

## Documentation

- [Setting up stormhook](https://github.com/mjaksn/stormhook/blob/main/docs/setup.md):
  from nothing to Home Assistant automations on a Raspberry Pi, and upgrading.
- [Payload and
  configuration](https://github.com/mjaksn/stormhook/blob/main/docs/design/payload-and-config.md):
  every field and setting, and the rules deliveries follow.
- Flow charts of the service as it is in `main`:
  - [How the service
    runs](https://github.com/mjaksn/stormhook/blob/main/docs/program-flow.md): startup,
    polling, staleness, the clock, `GET /health` and shutdown.
  - [How weather data becomes a trigger
    transition](https://github.com/mjaksn/stormhook/blob/main/docs/sources.md): each
    source, from the fetch to `started`, `updated` and `ended`.
  - [How a transition reaches its
    receiver](https://github.com/mjaksn/stormhook/blob/main/docs/deliveries.md):
    retries, restarts, callbacks, the failure email and the settings UI.
- [Research](https://github.com/mjaksn/stormhook/blob/main/docs/research/README.md):
  what the data sources and Home Assistant actually do, checked live, and each source's
  terms.
- [AGENTS.md](https://github.com/mjaksn/stormhook/blob/main/AGENTS.md): the design
  decisions, and how to work on the code.

## Licence

stormhook is released under the [MIT
licence](https://github.com/mjaksn/stormhook/blob/main/LICENSE). The weather data it
reads comes from NOAA, which the NWS and the SPC are part of, and is in the public
domain.
