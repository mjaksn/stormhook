# Setting up stormhook

stormhook is a Home Assistant app. [The app's documentation](../home-assistant/DOCS.md)
says how to install it and takes you through the first steps: your location, a target, a
blueprint and a trigger. This guide goes further into what Home Assistant does with what
stormhook sends: the two blueprints, automations written by hand, callbacks, and sensors
for your dashboards.

Everything is set on stormhook's own pages, which Home Assistant shows from the sidebar:
the location, the failure email, the targets and the triggers. They also test a trigger's
target and show the delivery history.

## Check it is working

The status page has a sources table. Each source has a Latest line saying what its last
good read held and what applies to your location, in your time zone (UTC until one is
known) and temperature unit. Before a source's first read after a start, the line says so
and gives what was kept. The Most Recent Data link beside it opens the full text of that
last read in a window, with Copy and Close. Your coordinates and your forecast grid cell
show there as `[point]`, and the text is kept in memory only, so it is empty again after
a restart. The alerts still name the counties and areas around your location, so check
the text before you share it.

A trigger whose source is not in that table is not being read. The app's **Log** tab says
which files were read, anything still missing (no location, a target with no URL, email
not set up), and which sources are polled, for example
`Polling nws.alerts, nws.forecast, spc.outlook, spc.md`.

To check the email settings, use **Send a test email** on the settings page once they
are saved; it shows beside the button whether the email went.

To check a target, use **Send a test** on the triggers page. It sends that trigger's
payload once, made up and with `delivery.test` set to `true`, so an automation can
check the flag and do something harmless. For a trigger that does not expect a
callback, a pass says only that Home Assistant answered, which it does even when no
automation ran. For one that expects a callback, the test waits for it, and a pass
means the automation ran and called back. Every test, and every real delivery, is
listed on the history page.

## What a request carries

Each target is a Home Assistant automation with a webhook trigger. Every request is a
JSON `POST`, so the automation finds it in `trigger.json`:

- `trigger.json.trigger.id`: which stormhook trigger fired, safe to branch on. stormhook makes
  it from the trigger's first name, in lower case with hyphens for the spaces, so "Tornado
  warning" is `tornado-warning`, and it stays the same if you rename the trigger. The settings
  pages do not show it, and the blueprints do not need it: it is in the request, which the
  automation's trace in Home Assistant shows.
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

## Ready-made automations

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
random ID and the URL with it. Save the target. Then make the automation, and paste the
target's ID as its **Webhook ID**: **Show the Webhook ID** on the targets page gives it to
copy, now or at any time later.

To do it by hand, press **Type the URL yourself**, and make up a long random text of letters
and digits as the automation's **Webhook ID**. The target's URL is
`http://homeassistant:8123/api/webhook/`, then that same id, character for character. If the
Webhook ID in the automation is `your-webhook-id`, the URL is
`http://homeassistant:8123/api/webhook/your-webhook-id`.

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

### The callback

You have no address to look up for the callback: stormhook sends one along with each
request. If the settings page has the MQTT broker Home Assistant uses (see
[Sensors for your dashboards](#sensors-for-your-dashboards)), the blueprints call back
through it, and Home Assistant needs nothing else.

stormhook also has an address of its own inside Home Assistant, which it fills in by
itself. The blueprints call that address once stormhook has not been able to listen to
the broker for two minutes. That needs the `rest_command` below. Without it, stormhook
reports those callbacks as missed until it can listen to the broker again.

### Calling back without MQTT

Without a broker, or while stormhook cannot use it, the automation calls stormhook at its
own address inside Home Assistant. stormhook fills that address in by itself, as **Address
receivers call back to** under **Callbacks, units and staleness** on the settings page, so
you have nothing to set there. Home Assistant needs this in its `configuration.yaml` once,
exactly as it stands, and a restart after adding it. `{{ url }}` is not for you to fill in:
Home Assistant puts the address stormhook sent there each time.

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

### A newer blueprint

Home Assistant keeps its own copy of a blueprint. To take a newer one, open it under
**Blueprints** and choose **Re-import blueprint**. **Open Blueprints** on stormhook's targets
page goes there. A copy from before the blueprints had a **Name** field shows none until
then.

The blueprints from 0.2.0 had two fields for trigger ids, **Only these stormhook triggers** and
**Ring even on silent for these**. The newer ones have neither. An automation where one was
filled in still runs, but as if it were empty: it acts on every trigger that uses its webhook,
and **nothing in it rings on silent until you turn on Ring even on silent**. Where it was to
act on some triggers only, give the others a target of their own, or none that leads there.

## Automations written by hand

### Webhook ids and where the YAML goes

The webhook id is the last part of the target's URL, which **Show the Webhook ID** on the
targets page gives, and the automation's has to be exactly the same. The examples below
read it from Home Assistant's `secrets.yaml`. They are for two targets, one for warnings and
one for getting ready, so for them that file holds:

```yaml
stormhook_warning_webhook: replace-with-a-long-random-id-1   # the target for warnings
stormhook_prep_webhook: replace-with-a-long-random-id-2      # the target for getting ready
```

`!secret` works only in YAML files, not in the automation editor in the UI. A default
`configuration.yaml` already has `automation: !include automations.yaml`, and may
already have a `rest_command:` section, so do not paste a second top-level
`automation:`. Put these automations under a labelled key such as
`automation stormhook:`, or in a package, and add `stormhook_confirm` to any existing
`rest_command:` section.

### An automation that confirms it ran

A trigger with **Tell me if the automation does not confirm that it ran** ticked waits for
the automation to call back. If it does not within the timeout on the settings page,
Home Assistant shows a notification, stormhook emails you if email is set up, and the
status page counts it under missed callbacks. Make the callback the automation's last
action, so an action that fails stops the automation before it and the missing callback
reports the failure:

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

The `else` is for the time stormhook cannot listen to the broker. A request leaves the topic
out once that has lasted two minutes, and this then calls stormhook's own address, so keep
the `rest_command` too.

`local_only: true` makes Home Assistant take the request only from an address it counts
as local: loopback, a private range (10.x, 172.16 to 172.31, 192.168.x, or IPv6's
`fc00::/7`) or a link-local one. stormhook's requests come from inside Home Assistant, which
counts. If Home Assistant's own log still says that it received a remote request for a
local webhook, set `local_only: false`: it answers 200 to every such request and runs
nothing, and only a trigger that expects a callback would report it.

Avoid `continue_on_error: true` before the callback on anything that matters: it lets
the automation reach the callback after a failure. Where an action returns a response,
check it before calling back. stormhook can only take the callback at its word.

### One automation for several triggers

Here one target hears three triggers, named "Severe tomorrow", "Tornado tomorrow" and "MD
here". Branch on the trigger's id:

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

## Sensors for your dashboards

If Home Assistant has the MQTT integration set up, stormhook can show each trigger as a
sensor there, and automations can call back through the same broker. This is optional, and
webhooks go out with or without it.

1. On stormhook's settings page, open **Home Assistant sensors and callbacks (MQTT)**. With
   the Mosquitto broker app, press **Use Home Assistant's broker**, which fills in the
   address and a login. For any other broker, enter its address and a login made for
   stormhook there. If that broker has an access list, let the login read and write
   `stormhook/#` and `homeassistant/#`.
2. In Home Assistant, a device named **stormhook** appears under the MQTT integration,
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

The **Topic** has to be a name that no other device on the broker has: stormhook publishes
under `<topic>/`, where a device of the same name may publish as well. It also names
stormhook's device. Removing a trigger, changing the topic or turning MQTT off on the
settings page removes the sensors it leaves behind, and only sensors stormhook made. If the
broker is unreachable or nothing is being polled just then, which the log says, delete the
old device from the MQTT integration in Home Assistant.

Change the topic or the broker, or turn MQTT off, while no alert has just gone out. An
automation that has yet to call back was told the old topic, and stormhook no longer
listens there: the callback is reported as missed though the automation ran, and what it
published stays in the old broker until you delete it there.

## What stormhook tells you about itself

stormhook reports on itself in two ways, and never on the weather in either.

**A notification in Home Assistant**, titled **Stormhook Issue**, with nothing to set up:

- While a source has gone stale, which is longer than its limit on the settings page
  without being fetched and read whole. stormhook takes the notification away once the
  source is read again. Dismiss it yourself and it is back within ten minutes while the
  source is still stale.
- For a trigger that expects a callback, when it is not confirmed that the automation ran:
  the delivery could not be made after its retries, the callback did not come in time, or
  it came to say the automation failed. This one stays until you dismiss it. Each trigger
  has one, and a later one replaces it.

Each has an id of its own, for an automation of yours to act on:
`stormhook.nws.alerts.problem`, `stormhook.nws.forecast.problem`,
`stormhook.spc.outlook.problem` and `stormhook.spc.md.problem` for the sources, and
`stormhook.callback.<trigger id>.problem` for a trigger. If Home Assistant does not take a
notification, as while it restarts, stormhook tries again every 30 seconds, and its status
page says so.

**The failure email**, once it is set up on the settings page. It covers the same and a
little more: a source that has gone stale, again while it is stale if more of it goes unread
or it is fetched again with a part still unread, and when it is current again, and, for a
trigger that expects a callback, a delivery that could not be made after its retries and an
automation that did not call back in time, called back to say it failed, or called back
late. Everything that happens within a minute of the first event goes in one email. The
email reaches you while Home Assistant is down, which a notification cannot.

## Newer versions

Home Assistant offers each new version of the app on its **Settings** > **Apps** page. The
[changelog](../CHANGELOG.md) says what each release changed, including anything the
settings need.
