# Setting up stormhook

This takes stormhook from nothing to a running container on a Raspberry Pi that calls
Home Assistant automations. It assumes Docker is already installed on the Pi (see
Docker's own instructions for Raspberry Pi OS) and that Home Assistant runs somewhere
on the same network.

stormhook has no web UI for its settings yet. Until it does, the configuration is two
files you edit by hand: `config.toml`, which holds nothing private, and
`secrets.toml`, which holds the location, the webhook URLs and the email login.
`examples/` has a working pair to start from.

## 1. Build the image

There is no published image yet, so build it. On the Pi itself:

```
git clone https://github.com/mjaksn/stormhook.git
cd stormhook
docker build -t stormhook .
```

While the repository is private, cloning it needs a GitHub login with access to it.
Every dependency ships a wheel for arm/v7 and arm64, so nothing is compiled and the
build takes a few minutes. To build on a faster machine instead and copy the image
across:

```
docker buildx build --platform linux/arm/v7 --load -t stormhook .
docker save stormhook | ssh pi.local docker load
```

Use `linux/arm64` instead for a 64-bit Raspberry Pi OS. On a Linux machine that is not
itself ARM, building for another platform needs QEMU emulation set up for Docker
(Docker Desktop has it already). Boards that need arm/v6, such as the Pi Zero W and
the Pi 1, are not supported.

## 2. Write the configuration

Copy the examples somewhere private and edit them:

```
mkdir -p ~/stormhook-config
cp examples/config.toml ~/stormhook-config/config.toml
cp examples/secrets.example.toml ~/stormhook-config/secrets.toml
chmod 600 ~/stormhook-config/secrets.toml
```

In `secrets.toml`, set:

- `[location]`: your home's latitude and longitude, to four decimal places.
- `[contact]`: an email address. The NWS API asks for one in each request, and
  stormhook polls nothing until it is set.
- `[email]`: where stormhook's own failure email goes and the account it sends from.
  Many providers want an app password here rather than the account's own.
- One `[targets.<id>]` URL for each target in `config.toml`. For Home Assistant that is
  `http://<home-assistant>:8123/api/webhook/<webhook id>`. The webhook id is the whole
  of its key, so make each one long and random, for example with
  `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`. Give Home
  Assistant's address as the Pi reaches it, and change it from the example's value. An
  IP address is safest: the container has no mDNS, so a name ending in `.local`
  resolves there only if your network's DNS server answers for it.

In `config.toml`, set:

- `callbacks.base_url`: the address Home Assistant can reach stormhook at, such as
  `http://192.0.2.10:5002`. Change it from the example's value: it is needed whenever
  a trigger has `expect_callback = true`, as the example's `tornado-warning` does,
  and stormhook cannot tell when it points at the wrong machine.
- `[email]`: your SMTP server.
- The targets and triggers you want. The example has one trigger of each kind; delete
  the ones you do not need. `docs/design/payload-and-config.md` describes every
  setting.

## 3. Put it in the data volume and start

The container keeps its settings and state in `/data`, a volume owned by its own user
(uid 10001). Feed each file to a throwaway container on its standard input, so your
shell reads the file and the container writes it with that owner, readable by it alone:

```
docker volume create stormhook-data
for f in config.toml secrets.toml; do
  docker run --rm -i --volume stormhook-data:/data --entrypoint sh stormhook \
    -c "umask 077 && cat > /data/$f" < ~/stormhook-config/$f
done
```

Then start it:

```
docker run --detach --name stormhook --restart unless-stopped \
  --publish 5002:5002 --volume stormhook-data:/data stormhook
```

stormhook reads its settings at start. After editing them, run the same loop again and
then `docker restart stormhook`.

## 4. Check it is working

```
docker logs stormhook
```

If the container keeps restarting, a setting is invalid: the last line names the file
and the setting, as in `stormhook: config.toml: ...`, never its value. Otherwise the
first lines say which files were read, anything still missing (no location, a
target with no URL, email not set up), and which sources it polls, for example
`Polling nws.alerts, nws.forecast, spc.outlook, spc.md`. A trigger whose source is not
in that line is not being read.

```
curl http://localhost:5002/health
```

`{"status": "ok", ...}` means every source is current. A 503 says why in `status`:
`stale` (and `stale_sources` names which), `not polling` (no location or contact
address), or `polling stopped` (stormhook then exits, and the restart policy starts it
again). Docker also shows the container as unhealthy while `/health` answers 503.

To check the email settings, send a test email; it says whether that worked:

```
docker run --rm --volume stormhook-data:/data stormhook --test-email
```

There is no test delivery to a target yet. Until there is, a target's first request
comes with real weather.

## 5. Home Assistant

Each target is a Home Assistant automation with a webhook trigger. Every request is a
JSON `POST`, so the automation finds it in `trigger.json`:

- `trigger.json.trigger.id`: which stormhook trigger fired, safe to branch on.
- `trigger.json.transition`: `started`, `updated` or `ended`.
- `trigger.json.item`: what it is about. Its fields depend on `item.source`:
  - `nws.alerts`: `event`, `headline`, `severity`, `ends_at`, `instruction`.
  - `spc.outlook`: `category.label` and `category.name` for the categorical outlook,
    or `probability.percent` for tornado, wind and hail, with `local_date`.
  - `spc.md`: `number`, `concerning`, `watch_probability_percent`, `valid_to`, `url`.
  - `nws.forecast`: `value`, `unit`, `metric`, `local_date`.
- `trigger.json.delivery.id`: the same on every retry of one request, so an
  automation that must not run twice can remember it.

The payload never carries your coordinates.

### Webhook ids and where the YAML goes

The webhook id is the last part of the target's URL in `secrets.toml`. The examples
below read it from Home Assistant's `secrets.yaml`, so for the example targets that
file holds:

```yaml
stormhook_warning_webhook: replace-with-a-long-random-id-1   # [targets.ha-warning]
stormhook_prep_webhook: replace-with-a-long-random-id-2      # [targets.ha-prep]
```

`!secret` works only in YAML files, not in the automation editor in the UI. A default
`configuration.yaml` already has `automation: !include automations.yaml`, and may
already have a `rest_command:` section, so do not paste a second top-level
`automation:`. Put these automations under a labelled key such as
`automation stormhook:`, or in a package, and add `stormhook_confirm` to any existing
`rest_command:` section.

### An automation that confirms it ran

A trigger with `expect_callback = true` waits for the automation to call back. If it
does not within `callbacks.timeout_seconds`, stormhook emails you if email is set
up, and `/health` counts it in `missed_callbacks` either way. Make the callback
the automation's last action, so an action that fails stops the automation before it
and the missing callback reports the failure:

```yaml
rest_command:
  stormhook_confirm:
    url: "{{ url }}"
    method: post

automation stormhook:
  - alias: Warning at home from stormhook
    # Two warnings can arrive together; the default mode would drop the second run,
    # and its missing callback would be reported as a failure.
    mode: queued
    triggers:
      - trigger: webhook
        webhook_id: !secret stormhook_warning_webhook
        allowed_methods: [POST]
        local_only: true
    actions:
      - if: "{{ trigger.json.transition == 'started' }}"
        then:
          - action: notify.notify
            data:
              title: "{{ trigger.json.item.event }}"
              message: "{{ trigger.json.item.headline }}"
      - if: "{{ trigger.json.delivery.callback is not none }}"
        then:
          - action: rest_command.stormhook_confirm
            data:
              url: "{{ trigger.json.delivery.callback.url }}"
```

`local_only: true` makes Home Assistant take the request only from an address it counts
as local: loopback, a private range (10.x, 172.16 to 172.31, 192.168.x, or IPv6's
`fc00::/7`) or a link-local one. If stormhook's requests come from any other address,
such as a Tailscale one, set `local_only: false`. Otherwise Home Assistant answers 200
to every request and runs nothing, and only a trigger that expects a callback would
report it.

Avoid `continue_on_error: true` before the callback on anything that matters: it lets
the automation reach the callback after a failure. Where an action returns a response,
check it before calling back. stormhook can only take the callback at its word.

### One automation for several triggers

The example's prep target hears three triggers. Branch on the trigger's id:

```yaml
automation stormhook prep:
  - alias: Severe weather prep from stormhook
    mode: queued
    triggers:
      - trigger: webhook
        webhook_id: !secret stormhook_prep_webhook
        allowed_methods: [POST]
        local_only: true
    conditions:
      - "{{ trigger.json.transition == 'started' }}"
    actions:
      - choose:
          - conditions: "{{ trigger.json.trigger.id == 'severe-tomorrow' }}"
            sequence:
              - action: notify.notify
                data:
                  message: >-
                    {{ trigger.json.item.category.name }} tomorrow
                    ({{ trigger.json.item.local_date }}).
          - conditions: "{{ trigger.json.trigger.id == 'tornado-tomorrow' }}"
            sequence:
              - action: notify.notify
                data:
                  message: >-
                    {{ trigger.json.item.probability.percent }}% tornado risk
                    tomorrow.
          - conditions: "{{ trigger.json.trigger.id == 'md-here' }}"
            sequence:
              - action: notify.notify
                data:
                  message: >-
                    SPC mesoscale discussion {{ trigger.json.item.number }}
                    covers home: {{ trigger.json.item.concerning }}
```

These are illustrations: check the syntax against your Home Assistant version, and
replace `notify.notify` with your own notification action.

## What stormhook emails about

With `[email]` set, stormhook emails only about itself: a source that has gone stale,
again while it is stale if more of it goes unread or it is fetched again with a part
still unread, and when it is current again, and, for a trigger with
`expect_callback = true`, a delivery that could not be made after its retries and an
automation that did not call back in time, called back to say it failed, or called back
late. Everything that happens within a minute of the first event goes in one email.
