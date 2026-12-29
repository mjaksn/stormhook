# Setting up stormhook

This takes stormhook from nothing to a running container on a Raspberry Pi that calls
Home Assistant automations. It assumes Docker is already installed on the Pi (see
Docker's own instructions for Raspberry Pi OS) and that Home Assistant runs somewhere on
the same network. On Home Assistant OS there is also a Home Assistant app, which needs
none of this: [its documentation](../home-assistant/DOCS.md) covers it, moving there from
Docker included.

stormhook has a settings UI, served on the same port as everything else, where you set
the location, the email, the targets and the triggers, test a trigger's target and see
the delivery history. The settings live in two files, `config.toml`, which holds nothing
private, and `secrets.toml`, which holds the location, the webhook URLs, the email and
MQTT logins and the settings UI's password hash. You can also write the files by hand, and
`examples/` has a working pair to start from; step 2 is only for that.

## 1. Get the image

Each release is published on the GitHub Container Registry for arm/v7 (32-bit
Raspberry Pi OS), arm64 (64-bit) and amd64. Docker picks the right one. On the Pi:

```
docker pull ghcr.io/mjaksn/stormhook:0.3.0
docker tag ghcr.io/mjaksn/stormhook:0.3.0 stormhook
```

Tagging it `stormhook` lets the commands below stay the same whichever way you got
it. To move to a newer release later, see [Upgrading](#upgrading) at the end.

Or build it from source. On the Pi itself:

```
git clone https://github.com/mjaksn/stormhook.git
cd stormhook
docker build -t stormhook .
```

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

## 2. Write the configuration by hand (optional)

Skip this step to set everything up in the settings UI instead (step 4), and go
straight to step 3 with an empty volume. To start from the examples, copy them
somewhere private and edit them. From a clone of the repository:

```
mkdir -p ~/stormhook-config
cp examples/config.toml ~/stormhook-config/config.toml
cp examples/secrets.example.toml ~/stormhook-config/secrets.toml
chmod 600 ~/stormhook-config/secrets.toml
```

Or, after pulling the image without a clone, download them from the release's tag:

```
mkdir -p ~/stormhook-config
cd ~/stormhook-config
curl -fsSL -o config.toml https://raw.githubusercontent.com/mjaksn/stormhook/v0.3.0/examples/config.toml
curl -fsSL -o secrets.toml https://raw.githubusercontent.com/mjaksn/stormhook/v0.3.0/examples/secrets.example.toml
chmod 600 secrets.toml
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
  `http://192.0.2.10:5002`: the address of the Pi, and the port from step 3. Change it
  from the example's value: it is needed whenever
  a trigger has `expect_callback = true`, as the example's `tornado-warning` does,
  and stormhook cannot tell when it points at the wrong machine. With an MQTT broker set,
  automations can call back through that instead, and you can leave the address out.
- `[email]`: your SMTP server.
- The targets and triggers you want. The example has one trigger of each kind; delete
  the ones you do not need. `docs/design/payload-and-config.md` describes every
  setting.

## 3. Put it in the data volume and start

The container keeps its settings and state in `/data`, a volume owned by its own user
(uid 10001). Create it:

```
docker volume create stormhook-data
```

If you wrote the files in step 2, feed each to a throwaway container on its standard
input, so your shell reads the file and the container writes it with that owner,
readable by it alone:

```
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

A save in the settings UI applies at once: stormhook starts again with the new
settings by itself. After editing the files by hand instead, run the same loop again
and then `docker restart stormhook`.

## 4. Set a password for the settings UI

The first time it starts, stormhook writes a setup code to its log:

```
docker logs stormhook 2>&1 | grep "setup code"
```

Open `http://<pi>:5002/` in a browser, enter that code, and choose a password of at
least 10 characters. The code works once, and a new one is written at each start until
a password is set. The page is plain HTTP, so use it from your own network only; to
reach it from elsewhere, put it behind a reverse proxy that adds TLS.

On the settings page, set the location and contact address first: nothing is polled
until both are set. The status page lists the first steps in order until they are done.
Then add a target for each Home Assistant automation on the targets
page, and the triggers that call them on the triggers page. Each trigger has a **Send a
test** button (see step 5).

## 5. Check it is working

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

The status page, `/` after signing in, has a sources table. Each source has a Latest
line saying what its last good read held and what applies to your location, in your
time zone (UTC until one is known) and temperature unit. Before a source's first read
after a start, the line says so and gives what was kept. The Most Recent Data link
beside it opens the full text of that last read in a window, with Copy and Close. Your
coordinates and your forecast grid cell show there as `[point]`, and the text is kept in
memory only, so it is empty again after a restart. The alerts still name the counties
and areas around your location, so check the text before you share it.

To check the email settings, use **Send a test email** on the settings page once they
are saved; it shows beside the button whether the email went. The same check runs from
the command line:

```
docker run --rm --volume stormhook-data:/data stormhook --test-email
```

To check a target, use **Send a test** on the triggers page. It sends that trigger's
payload once, made up and with `delivery.test` set to `true`, so an automation can
check the flag and do something harmless. For a trigger that does not expect a
callback, a pass says only that Home Assistant answered, which it does even when no
automation ran. For one that expects a callback, the test waits for it, and a pass
means the automation ran and called back. Every test, and every real delivery, is
listed on the history page.

## 6. Home Assistant

Each target is a Home Assistant automation with a webhook trigger. Every request is a
JSON `POST`, so the automation finds it in `trigger.json`:

- `trigger.json.trigger.id`: which stormhook trigger fired, safe to branch on. stormhook makes
  it from the trigger's first name, in lower case with hyphens for the spaces, so "Tornado
  warning" is `tornado-warning`, and it stays the same if you rename the trigger. The settings
  pages do not show it, and the blueprints do not need it: it is in the request, which the
  automation's trace in Home Assistant shows, and in `config.toml`.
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

### Ready-made automations

Two blueprints make the automation for you, from a form in Home Assistant. Both call
stormhook back last, if the trigger expects a callback, and both write a title and a
message for each kind of weather. The targets page has a button to import each, and so do
the links here.

Both have a **Name** field, which you can leave empty. Fill it in to give what the
automation reports a name of your own, such as "Storms likely tomorrow". That name is then
the title, in place of one made from the weather, such as "Tornado risk: 10%", and the
message says what the weather is. Every trigger that uses the automation's webhook gets the
same name.

- **Phone alerts** sends to the phones, tablets and notify groups you pick. An update
  replaces the alert before it, and the end clears it or says that it is over. It can ring even
  on silent when the weather starts, and do actions of your own then, such as turning on a
  light. It needs Home Assistant 2025.4 or later.
  [Import it](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fmjaksn%2Fstormhook%2Fblob%2Fmain%2Fblueprints%2Fstormhook_phone.yaml).
- **Your own actions** runs the actions you pick when the weather starts, changes and
  ends. They can use `title`, `message` and the whole of `trigger.json`. It needs Home
  Assistant 2024.10 or later. [Import it](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fmjaksn%2Fstormhook%2Fblob%2Fmain%2Fblueprints%2Fstormhook_actions.yaml).

If the links do not open your Home Assistant, go to **Settings**, **Automations &
scenes**, **Blueprints**, **Import blueprint**, and paste one of these:

```
https://github.com/mjaksn/stormhook/blob/main/blueprints/stormhook_phone.yaml
https://github.com/mjaksn/stormhook/blob/main/blueprints/stormhook_actions.yaml
```

Before you make an automation from the blueprint, add a target on stormhook's targets page.
Give it any name no other target has and press **Make a Webhook ID**, which makes a long
random ID and the URL with it. If stormhook does not know your Home Assistant's address yet,
type it at the start of the URL, such as `http://192.0.2.20:8123`. Save the target. Then make
the automation, and paste the target's ID as its **Webhook ID**: **Show the Webhook ID** on the
targets page gives it to copy, now or at any time later.

To do it by hand, press **Type the URL yourself**, and make up a long random text of letters and digits as the automation's
**Webhook ID**. The target's URL is Home Assistant's address, then `/api/webhook/`, then that
same id, character for character. If the Webhook ID in the automation is `your-webhook-id`,
the URL is `http://192.0.2.20:8123/api/webhook/your-webhook-id`, with your own Home
Assistant's address.

Several triggers can share a target and its automation, which then treats them alike. Give
those that should do something else a target and an automation of their own. To have tornado
warnings ring even on silent and a freeze not, for example:

1. On stormhook's targets page, add two targets, such as "Phone, ring" and "Phone, quiet".
2. In Home Assistant, make an automation from **Phone alerts** for each, with that target's
   Webhook ID and the same phones. Turn on **Ring even on silent** in the first alone.
3. On the triggers page, pick the first target in the tornado trigger, and the second in the
   other.

If two automations of yours do the same long list of actions, put the list in a script, and
start it from both. Do not give two automations the same webhook where a callback is expected:
the first to finish would answer for both.

Send a test from the triggers page to try it. A test alerts the phones, as "Test: ...",
and rings if the automation does. In the other blueprint a test only
shows a notification in Home Assistant, unless you turn on running the actions for it.

Requests are handled one at a time, in order, so that an end never overtakes its start.
A wait in your own actions therefore holds back the callback and the next alert. Put
anything long in a script, and start it with `script.turn_on`, which does not wait.

A callback from the phone blueprint says that Home Assistant knows every phone and tried
to send to it, not that each phone showed the alert. When Google's or Apple's service
refuses an alert or cannot be reached, Home Assistant only writes that in its log. The
same goes for a phone notification among your own actions. Give each phone a device name
of its own in the Home Assistant app: of two with one name, only one gets the alert. The
blueprint cannot tell which, so stormhook gets no callback unless both are in one group.
That counts a phone you did not pick, such as an old one that is still registered: delete
it under **Settings** > **Devices & services** > **Mobile App**, or rename one of the two.

Phone alerts takes both kinds of notify group, with or without phones picked beside them:

- **A group made as a helper**, under **Settings** > **Devices & services** > **Helpers**.
  Each phone in it gets the alert as if you had picked it, and only once. One phone of the
  group that could be sent to is enough for the callback, so a device you are not using
  does no harm. Members that are not phones or tablets with the app get nothing.
- **A group in `configuration.yaml`**, with `platform: group` under `notify:`. Type its
  name, such as `notify.my_devices`. Home Assistant does not say who is in it, so a phone
  that you also picked is alerted twice. Nor does it say when a member was missed: it only
  writes that in its log, and the callback goes out if the group exists. A name that is
  not such a group is not sent to, nor are the groups after it, and stormhook gets no
  callback. The phones and your own actions go ahead. Send a test after adding one.

Your own actions in this blueprint start together with the alerts, not after them, and are
done even if a phone or a group is missed.

#### The callback

You have no address to look up for the callback: stormhook sends one along with each
request. If the settings page has the MQTT broker Home Assistant uses (see
[Sensors for your dashboards](#sensors-for-your-dashboards)), the blueprints call back
through it, and Home Assistant needs nothing else.

If stormhook has an **Address receivers call back to** as well, as the Home Assistant app
always has, the blueprints call that address once stormhook has not been able to listen to
the broker for two minutes. That needs the `rest_command` below. Without it, stormhook
reports those callbacks as missed until it can listen to the broker again.

#### Calling back without MQTT

Without a broker, or while stormhook cannot use it, the automation calls stormhook over the
network:

1. On stormhook's settings page, open **Callbacks, units and staleness** and set **Address
   receivers call back to**: the address of the
   machine stormhook runs on and its port, such as `http://192.0.2.10:5002`. The Home
   Assistant app fills in its own.
2. Add this to Home Assistant's `configuration.yaml` once, exactly as it stands, and
   restart Home Assistant. `{{ url }}` is not for you to fill in: Home Assistant puts the
   address stormhook sent there each time.

   ```yaml
   rest_command:
     stormhook_confirm:
       url: "{{ url }}"
       method: post
   ```

You can also limit where Home Assistant calls back to. Each request names the address, so
somebody who learned the webhook id could name one of their own. In the automation, under
**Advanced**, copy stormhook's **Address receivers call back to** into **stormhook's own
address**, and Home Assistant calls back there and nowhere else. If the two differ,
stormhook gets no callback. Leave it empty to call back over MQTT: once it is filled in,
the automation uses the network instead.

#### A newer blueprint

Home Assistant keeps its own copy of a blueprint. To take a newer one, open it under
**Blueprints** and choose **Re-import blueprint**. **Open Blueprints** on stormhook's targets
page goes there. A copy from before the blueprints had a **Name** field shows none until
then.

The blueprints from 0.2.0 had two fields for trigger ids, **Only these stormhook triggers** and
**Ring even on silent for these**. The newer ones have neither. An automation where one was
filled in still runs, but as if it were empty: it acts on every trigger that uses its webhook,
and **nothing in it rings on silent until you turn on Ring even on silent**. Where it was to
act on some triggers only, give the others a target of their own, or none that leads there.

The rest of this section is for writing the automation by hand.

### Webhook ids and where the YAML goes

The webhook id is the last part of the target's URL, in `secrets.toml` or on the targets
page, and the automation's has to be exactly the same. The examples below read it from
Home Assistant's `secrets.yaml`. They cover two of the example configuration's three
targets, `ha-warning` and `ha-prep`, so for them that file holds:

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

With an MQTT broker on stormhook's settings page, make this the last action instead.
`retain` has the broker keep it for a stormhook that is starting again just then:

```yaml
      - variables:
          topic: >-
            {{ (trigger.json.delivery.callback or {}).mqtt_topic | default('', true) }}
      - if: "{{ topic is match('^stormhook/callback/cb_[A-Za-z0-9_-]{43}$') }}"
        then:
          - action: mqtt.publish
            data:
              topic: "{{ topic }}"
              payload: '{"status": "succeeded"}'
              qos: 1
              retain: true
        else:
          - if: "{{ (trigger.json.delivery.callback or {}).url | default('', true) != '' }}"
            then:
              - action: rest_command.stormhook_confirm
                data:
                  url: "{{ trigger.json.delivery.callback.url }}"
```

Keep the check on the topic. The request names it, so without the check somebody who
learned the webhook id could have Home Assistant publish to any topic on your broker.
If you changed the **Topic** on stormhook's settings page, put it there in place of
`stormhook`.

The `else` is for when stormhook has an **Address receivers call back to** as well, which the
Home Assistant app always has. A request leaves the topic out once stormhook has not been
able to listen to the broker for two minutes, and this then calls that address, so keep the
`rest_command` too. With no such address, leave out both.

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

### Sensors for your dashboards

If Home Assistant has the MQTT integration set up, stormhook can show each trigger as a
sensor there, and automations can call back through the same broker. This is optional, and
webhooks go out with or without it.

1. In the broker, make a login for stormhook. With the Mosquitto app (add-on), that can
   be a Home Assistant user made for it. If the broker has an access list, let the login
   read and write `stormhook/#` and `homeassistant/#`.
2. On stormhook's settings page, open **Home Assistant sensors and callbacks (MQTT)** and enter
   the broker's address and the login. With the Mosquitto app the address is Home
   Assistant's own, and the port is 1883. Save.
3. In Home Assistant, a device named **stormhook** appears under the MQTT integration,
   with a sensor for each trigger. The status page says whether they are being
   published.

A sensor such as `binary_sensor.stormhook_tornado_warning` is:

- **on** while something the trigger watches for is in effect, whichever of `started`,
  `updated` and `ended` the trigger reports. Its attributes have the `count`, and the
  `items` with the same fields as `trigger.json.item` in a webhook, except an alert's
  long `description` and `instruction`.
- **off** while there is nothing.
- **unavailable** while stormhook cannot say: it is stopped or has not read the source
  yet, the source is stale or has something stormhook could not read, the trigger is
  off, or the broker is unreachable. An SPC outlook trigger on tomorrow or the day after
  is also unavailable for an hour or more each night, from midnight until SPC first
  publishes that day, unless it is still on from the day before. After Home Assistant
  starts, the sensors take up to ten seconds to show.

**Source problem** is on while any source is stale, and counts failed deliveries and
missed callbacks in its attributes.

This Markdown card lists what a trigger is on for:

```yaml
type: markdown
content: >-
  {% set sensor = 'binary_sensor.stormhook_tornado_warning' %}
  {% if states(sensor) not in ['on', 'off'] %}stormhook cannot say right now.
  {% else %}{% for item in state_attr(sensor, 'items') or [] %}
  **{{ item.event }}** until {{ (item.ends_at or item.expires_at) | as_timestamp
  | timestamp_custom('%-I:%M %p') }}: {{ item.headline }}

  {% else %}Nothing in effect.{% endfor %}{% endif %}
```

Keep automations that matter on webhooks, which are retried, can be confirmed by a
callback, and are listed on the history page. A sensor has none of that. If you do use
one in an automation, give the trigger `from: "off"` as well as `to: "on"`: without it, a
sensor that comes back from unavailable while a warning is still in effect runs the
automation again.

A second copy of stormhook on the same broker, such as one you are trying out, needs a
**Topic** of its own, which also names its device. The topic also has to be a name that
no other device on the broker has: stormhook publishes under `<topic>/`, where a device
of the same name may publish as well. Removing a trigger, changing the topic or turning
MQTT off on the settings page removes the sensors it leaves behind, and only
sensors stormhook made. If the broker is unreachable or nothing is being polled just
then, which the log says, or you made the change by hand in the files, delete the old
device from the MQTT integration in Home Assistant.

Change the topic or the broker, or turn MQTT off, while no alert has just gone out. An
automation that has yet to call back was told the old topic, and stormhook no longer
listens there: the callback is reported as missed though the automation ran, and what it
published stays in the old broker until you delete it there.

## What stormhook emails about

With `[email]` set, stormhook emails only about itself: a source that has gone stale,
again while it is stale if more of it goes unread or it is fetched again with a part
still unread, and when it is current again, and, for a trigger with
`expect_callback = true`, a delivery that could not be made after its retries and an
automation that did not call back in time, called back to say it failed, or called back
late. Everything that happens within a minute of the first event goes in one email.

## Upgrading

A new image does not change a container that is already running, so pull the new
release, tag it, and make the container again from it. The settings and the state
stay in the `stormhook-data` volume, which is kept. With the new version in place of
`0.3.0`:

```
docker pull ghcr.io/mjaksn/stormhook:0.3.0
docker tag ghcr.io/mjaksn/stormhook:0.3.0 stormhook
docker stop stormhook
docker rm stormhook
docker run --detach --name stormhook --restart unless-stopped \
  --publish 5002:5002 --volume stormhook-data:/data stormhook
```

From source, pull the repository at the new tag and run `docker build -t stormhook .`
in place of the first two lines. The [changelog](../CHANGELOG.md) says what each
release changed, including anything the configuration needs.
