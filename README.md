# stormhook

[![CI](https://github.com/mjaksn/stormhook/actions/workflows/ci.yml/badge.svg)](https://github.com/mjaksn/stormhook/actions/workflows/ci.yml)
[![Release](https://github.com/mjaksn/stormhook/actions/workflows/release.yml/badge.svg)](https://github.com/mjaksn/stormhook/actions/workflows/release.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://github.com/mjaksn/stormhook/blob/main/LICENSE)

stormhook is a Home Assistant app. It watches public weather data for one location and
calls a webhook when something you chose happens: a tornado warning covers your home,
say, or a freeze is forecast within the next day. The webhook starts a Home Assistant
automation, which decides what to do about it. stormhook is set up from its own pages
in Home Assistant's sidebar.

> **stormhook is not an official warning system.** It reads the same public data the
> National Weather Service (NWS) and the Storm Prediction Center (SPC) publish, and it
> can miss, delay or misread it: a source can be late, a network or a receiver can be
> down, and stormhook can have bugs. Keep an official way to get warnings, such as NOAA
> Weather Radio or Wireless Emergency Alerts on a phone, and treat what stormhook sends
> as an extra.

**Status: early, released as 0.4.0.** The
[changelog](https://github.com/mjaksn/stormhook/blob/main/CHANGELOG.md) lists what each
release changed. Before 1.0, a minor version may change the configuration or the
payload.

## How it works

![stormhook polls four public weather sources, tracks what applies to your location, matches the changes against your triggers, and sends a JSON request to Home Assistant, which can call back. Its settings UI sets it up. Only when stormhook itself is failing, it emails you and shows a notification in Home Assistant.](https://raw.githubusercontent.com/mjaksn/stormhook/main/docs/overview.svg)

1. **Poll.** stormhook fetches the NWS alerts for your location, and each other source
   while a trigger reads it. A source that stops updating looks just like calm weather,
   so one that has gone too long without a good read is reported as stale.
2. **Track.** Each alert, forecast low or high, outlook and discussion is followed from
   when it first appears until it is over. An update is not mistaken for something new,
   and a restart does not report it all again.
3. **Match.** A **trigger** is a condition you set. It reports when its condition starts
   to hold, when something about it is updated, and when it ends, and you choose which
   of those you want to hear about.
4. **Deliver.** Each report goes to the trigger's **target**, the webhook of a Home
   Assistant automation, as a JSON request. If Home Assistant cannot be reached or has a
   fault of its own, it is tried up to three times. A trigger can also expect a
   **callback**, which the automation sends as its last step to confirm that it ran.

That request is the only thing stormhook does about the weather. Lights, speakers, phone
notifications and reminders are up to the automation that receives it. If you use MQTT,
stormhook can also show each trigger as a sensor on your dashboards, and automations can
call back through the broker. About itself, stormhook says more: Home Assistant shows a
notification while stormhook is failing, and it can email you.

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

stormhook needs Home Assistant OS on a 64-bit machine, with Home Assistant 2026.12 or
later.

1. In Home Assistant, go to **Settings** > **Apps** and select **Install app**.
2. In the menu at the top right, select **Repositories** and add
   `https://github.com/mjaksn/stormhook`.
3. Select **stormhook** in the list, install it, start it and open its pages.
4. On the settings page, set your location and a contact address. The NWS asks for the
   address, and nothing is polled until both are set.
5. Add a target, which is the webhook of an automation, and a trigger that calls it. The
   targets page imports a blueprint that makes the automation for you.
6. Use **Send a test** on the triggers page to try it.

[The app's
documentation](https://github.com/mjaksn/stormhook/blob/main/home-assistant/DOCS.md) goes
through each step. The [setup
guide](https://github.com/mjaksn/stormhook/blob/main/docs/setup.md) says more about the two
blueprints (phone alerts, and actions of your own), and has automations to copy and
dashboard sensors.

## When something goes wrong

**Notifications in Home Assistant.** While a source is stale, Home Assistant shows a
notification titled **Stormhook Issue**, and stormhook takes it away once the source is
read again. For a trigger that expects a callback, there is one when it is not confirmed
that the automation ran: the delivery failed for good, the callback did not come in time,
or it reported a failure. That one stays until you dismiss it. Nothing has to be set up.

**Email.** Once email is set up, stormhook emails you when a source goes stale and when
it is current again. For a trigger that expects a callback, it also emails when a
delivery fails for good and when the callback does not come in time, comes late or
reports a failure. It never emails about the weather, and it reaches you while Home
Assistant is down. **Send a test email** on the settings page checks the email settings.

**The status and history pages.** They show each source's last good read and the newest
200 deliveries, with how each one ended. The status page also counts failed deliveries,
missed callbacks and, with email set up, failed emails since the start, and says when the
MQTT sensors are not being published or Home Assistant is not taking the notifications.
The limits for staleness are on the settings page.

**The log.** The app's **Log** tab says what stormhook polls and what it could not do. If
polling ever stops, stormhook exits with an error, and Home Assistant starts it again
once **Watchdog** is on in the app's **Info** tab.

**The clock.** A machine's clock can be wrong until it has synced over the network.
While it is more than five minutes off the time the weather servers give, stormhook goes
by theirs and logs a warning.

## What it keeps

Everything is in the app's own data folder, which Home Assistant's backups include.

| File | Holds |
| --- | --- |
| `config.toml` | the triggers, the targets' names and other settings; nothing secret |
| `secrets.toml` | the location, webhook URLs, contact and email addresses, and the email and MQTT logins |
| `nws-alerts`, `nws-forecast`, `spc-outlook` and `spc-md`, each as `.json` and `.point` | what each source is tracking with the deliveries not yet made, and the location that was kept for |
| `callback.key`, `callbacks.json` | the key callback URLs are made with, and the callbacks still awaited |
| `history.json` | the newest delivery outcomes |

stormhook creates what it needs, and its pages write the first two. All but `config.toml`
are private, and are written for the service's user only. Changing the location makes
tracking start afresh.

## Security

Only administrators of your Home Assistant can open stormhook's pages, and the app opens
no port on your network. It can use Home Assistant's API, which it does for one thing: the
notifications about its own failures.
[SECURITY.md](https://github.com/mjaksn/stormhook/blob/main/SECURITY.md) says more, and how
to report a vulnerability.

## Documentation

- [The app's
  documentation](https://github.com/mjaksn/stormhook/blob/main/home-assistant/DOCS.md):
  installing it and the first steps.
- [Setting up stormhook](https://github.com/mjaksn/stormhook/blob/main/docs/setup.md):
  the blueprints, automations written by hand, callbacks and dashboard sensors.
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
    retries, restarts, callbacks, the failure email, the notifications and the settings
    UI.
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
