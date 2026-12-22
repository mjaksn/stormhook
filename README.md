# stormhook

[![CI](https://github.com/mjaksn/stormhook/actions/workflows/ci.yml/badge.svg)](https://github.com/mjaksn/stormhook/actions/workflows/ci.yml)
[![Release](https://github.com/mjaksn/stormhook/actions/workflows/release.yml/badge.svg)](https://github.com/mjaksn/stormhook/actions/workflows/release.yml)
[![PyPI](https://img.shields.io/pypi/v/stormhook)](https://pypi.org/project/stormhook/)
[![GHCR](https://img.shields.io/badge/ghcr.io-stormhook-blue)](https://github.com/mjaksn/stormhook/pkgs/container/stormhook)
[![Docker Hub](https://img.shields.io/docker/v/mjaksn/stormhook?label=docker%20hub&sort=semver)](https://hub.docker.com/r/mjaksn/stormhook)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://github.com/mjaksn/stormhook/blob/main/LICENSE)

Watches publicly accessible weather data for one location and, when a configured
trigger fires, calls that trigger's target: an HTTP request carrying a JSON payload,
usually to a Home Assistant webhook. It is meant to run in Docker on a Raspberry Pi.

**Status: early, released as 0.1.0.** `CHANGELOG.md` lists what each release changed.
The service loads and checks its configuration at start, answers a health check, polls
NWS alerts for the configured point, and sends what each alert trigger reports to its
target. While a trigger reads the NWS forecast, it also polls the point's gridpoint
forecast and reports when a daily low or high crosses a threshold within the next hours,
and while a trigger reads the SPC outlook, it reports when today's, tomorrow's or the
day after's risk at the point reaches a level, or today's or tomorrow's tornado, wind or
hail probability reaches a percent, and when an SPC mesoscale discussion covers the
point. A settings UI, behind a password, sets everything up, sends a test to a trigger's
target, and lists the delivery history. If email is set up, stormhook emails the owner
when a source goes stale and when it is current again. A trigger can expect a callback
from the receiving automation, and one that does not come in time or reports a failure
is emailed. `AGENTS.md` records the design decisions so far, and `docs/research/`
records what the data sources and Home Assistant actually do.

**stormhook is not an official warning system.** It reads the same public data the
National Weather Service and the Storm Prediction Center publish, and it can miss,
delay or misread it: a source can be late, a network or a receiver can be down, and
stormhook can have bugs. Keep an official way to get warnings, such as NOAA Weather
Radio or Wireless Emergency Alerts on a phone, and treat what stormhook sends as an
extra.

## How it works, in diagrams

Three documents under `docs/` draw stormhook as Mermaid flow charts, which GitHub
renders in place. They draw the service as it is in `main`.

- [How the service runs, from startup to shutdown](https://github.com/mjaksn/stormhook/blob/main/docs/program-flow.md): the process
  starting, the service built for each serve, the loops that run while it serves, one
  poll, the staleness check, the clock guard, `GET /health`, and the orderly stop,
  which is also how a settings save starts everything again.
- [How weather data becomes a trigger transition](https://github.com/mjaksn/stormhook/blob/main/docs/sources.md): NWS alerts, the
  NWS forecast, the SPC categorical and probability outlooks and SPC mesoscale
  discussions, from the fetch to the items each tracks, and how any trigger turns their
  changes into `started`, `updated` and `ended`.
- [How a transition reaches its receiver, and the settings UI](https://github.com/mjaksn/stormhook/blob/main/docs/deliveries.md):
  the payload, retries and ordering, what a restart keeps, the callback, the failure
  email, and the settings UI: signing in, saving, and sending a test.

## Running it

`docs/setup.md` walks through a Raspberry Pi install with Home Assistant, and
`examples/` holds a `config.toml` and `secrets.example.toml` to start from. Without
Docker, on Python 3.14 or later, install it from PyPI:

```
pip install stormhook
stormhook --port 5002 --data-dir .
```

or from source, with every file checked against the hashes in the lock files:

```
pip install --require-hashes -r requirements.lock
pip install --require-hashes -r requirements-build.lock
pip install --no-deps --no-build-isolation .
stormhook --port 5002 --data-dir .
```

or in a container, with the configuration in a volume, from the published image
(`ghcr.io/mjaksn/stormhook:0.1.0`, or `mjaksn/stormhook:0.1.0` on Docker Hub, tagged
`stormhook` as `docs/setup.md` shows) or built from source:

```
docker build -t stormhook .
docker run --restart unless-stopped --publish 5002:5002 --volume stormhook-data:/data stormhook
```

With `[email]` set in both files, stormhook emails the address in `secrets.toml` when a
source it polls goes stale and again when it is current, and when a trigger that expects
a callback does not get one in time, gets one reporting a failure, or cannot deliver. To
check the email settings, use **Send a test email** on the settings page, or send one
from the command line; it says whether that worked and exits:

```
stormhook --test-email --data-dir .
docker run --rm --volume stormhook-data:/data stormhook --test-email
```

The settings UI is on the same port. `/` is its status page, which shows each source's
last good read, and `/settings` is the settings page. Until a password is set, every
page leads to `/setup`, which asks for the setup code stormhook logs at start. The UI
serves plain HTTP, so keep it on a trusted network or behind a TLS proxy.

The configuration is two files in the data directory: `config.toml`, which holds nothing
secret, and `secrets.toml`, which holds the location, webhook URLs, email credentials
and the settings page's password hash. Neither has to exist for a first run, and the
settings page writes both. The newest delivery outcomes are kept in `history.json` for
its history page. The same directory holds `nws-alerts.json`, the alerts stormhook has
already seen, so a restart does not report them again, and `nws-alerts.point`, the
location it was kept for. Changing the location empties the alert state, and stormhook
starts tracking afresh. The one exception is a start at which `nws-alerts.point` cannot
be read: the state is kept, so after a move made at the same time the old location's
alerts are reported ended. Each other source keeps the same pair of files, named
`nws-forecast`, `spc-outlook` and `spc-md`, and they are emptied the same way. Every
`.point` file holds the location, and `nws-forecast.point` also names the forecast grid
cell it falls in, so all are written for the service's user only. A trigger that expects
a callback needs `callbacks.base_url`, the address the receiver reaches stormhook at;
the automation posts to the callback URL each delivery carries. The token in it is made
with `callback.key`, created at the first start, and what is awaited is kept in
`callbacks.json`.

`GET /health` answers `{"status": "ok", "version": "...", "stale_sources": []}` once
sources are polled. Until a location and a contact address are set there is no
`stale_sources` and none of the counts below, only `status` and `version`. While any
source it polls has gone without a successful fetch for longer than its `[staleness]`
limit (`nws_alerts_minutes`, 3 to 10080, and `nws_forecast_minutes`,
`spc_outlook_minutes` and `spc_md_minutes`, 1 to 10080), it answers 503 with
`"status": "stale"`, and `stale_sources` names them (`"nws.alerts"`, `"nws.forecast"`,
`"spc.outlook"`, `"spc.md"`), so Docker marks the container unhealthy. A forecast that
arrives with no low, or no high, that an enabled trigger reads is no successful fetch,
nor is a categorical outlook file that arrives but cannot be read whole. A source is
also stale when a part of it has gone unread that long though the rest was fetched: one
hazard's SPC probability files, or the text of a recent mesoscale discussion. If an
enabled trigger reads a source but none can be polled, because the location or the
contact address is not set, it answers 503 with `"status": "not polling"`. If polling
ever stops, it answers 503 with `"status": "polling stopped"` and stormhook exits with
an error, which is what the restart policy above acts on; Docker does not restart a
container for failing its health check alone. stormhook also exits with an error if the
server never starts. The answer also counts `failed_deliveries`, `missed_callbacks` and,
with email set up, `failed_emails`; none of them changes the status. At start, stormhook
logs which sources it polls.

What every source gives is judged by the system clock. A Raspberry Pi has no clock of
its own until NTP first syncs, so once the system clock is more than five minutes from
the time a source's server gives with its answer, the NWS API's or the SPC's, stormhook
uses the server's time instead and logs a warning, and it trusts the system clock again
only once the two agree within a minute. The time judged by never steps back by five
minutes or less, so trading one clock for the other cannot put an alert that has just
ended back in force; a larger step back, a clock put right, is followed. Each delivery's
`sent_at`, and a callback's deadline, are stamped by the same time. Both hold while
stormhook runs; a restart starts from the system clock again.

## Security

The settings UI and the callback endpoint are plain HTTP, meant for a trusted home
network. Do not forward port 5002 from the internet. `SECURITY.md` says how to run it
safely and how to report a vulnerability.

## Licence

stormhook is released under the MIT licence, in `LICENSE`. The weather data it reads
comes from NOAA (the National Weather Service and the Storm Prediction Center) and is
in the public domain; `docs/research/` records each source's terms.
