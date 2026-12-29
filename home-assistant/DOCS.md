# stormhook

stormhook watches public weather data for one location and calls a webhook when a
condition you set is met. It is not an official warning system: keep another way to get
warnings.

## Installing

The app needs Home Assistant OS on a 64-bit machine, with Home Assistant 2026.12 or later.
Its Supervisor has to be 2026.10.4 or later too, which it is unless you have turned its
updates off.

1. In Home Assistant, go to **Settings** > **Apps** and select **Install app**.
2. In the menu at the top right, select **Repositories** and add
   `https://github.com/mjaksn/stormhook`.
3. Select **stormhook** in the list and install it.

## Setting up

The app has no options on its **Configuration** tab. Everything is on its own pages, which
**Open Web UI** shows, or the sidebar once **Show in sidebar** is on. Only administrators
of your Home Assistant can open them, and they need no other password. The **Status** page
lists these steps too, and marks each one that is done.

1. **Start the app** and open its pages.
2. **On Settings**, enter your latitude, longitude and contact email address. The National
   Weather Service asks for the address, and nothing is watched until all are set. If you
   have the Mosquitto broker app, also open **Home Assistant sensors and callbacks (MQTT)**
   there and press **Use Home Assistant's broker**.
   stormhook starts again after each save, which takes a moment.
3. **On Targets**, open **Add a target**, type a name of your own and press **Make a Webhook
   ID**. It makes the URL too. Press **Add the target**.
4. **Also on Targets**, press **Import "Phone alerts"**, or **Import "Your own actions"** to
   do something else. Home Assistant opens its import page: confirm there. If you have
   imported it before, press **Open Blueprints** instead.
5. **In Home Assistant**, make an automation from the blueprint, which is under
   **Settings** > **Automations & scenes** > **Blueprints**. For its **Webhook ID**, press
   **Show the Webhook ID** on the target in stormhook, copy it and paste it. Save the
   automation.
6. **On Triggers**, choose what to watch for and pick that target. Save it, then press
   **Send a test**. Your phone, or a notification in Home Assistant, says "Test: ...".
7. **On the app's Info tab**, turn on **Watchdog**, so that Home Assistant starts stormhook
   again if it ever stops. It is off until you do.

An automation treats all the triggers that share its target alike. To have some alerts ring even
on silent and others not, add a second target and make a second automation for it, with **Ring
even on silent** on. Then pick that target in the triggers that are to ring.

You can also press **Type the URL yourself**, for an automation you already have. It is
`http://homeassistant:8123/api/webhook/` and then the automation's Webhook ID, exactly as it
is there. If that is `your-webhook-id`, the URL is
`http://homeassistant:8123/api/webhook/your-webhook-id`. The button starts the URL with
`homeassistant` as well, which is right whatever address you use yourself. Only if Home
Assistant itself serves https on port 8123, use its usual https address instead.

If a test says that Home Assistant answered and nothing else happens, compare the two IDs
first: **Show the Webhook ID** on the target must give the automation's Webhook ID. If it does,
Home Assistant may have taken the call for one
from outside your network. Its own log then says that it received a remote request for a
local webhook: turn off **Accept local requests only** in the automation, under
**Advanced**.

The [setup guide](https://github.com/mjaksn/stormhook/blob/main/docs/setup.md) says more
about the blueprints, and has examples for writing an automation by hand.

## When stormhook itself fails

Weather data that stops arriving looks just like calm weather, so stormhook tells you when
that happens, in two ways.

**A notification in Home Assistant**, titled **Stormhook Issue**, with nothing to set up.
There is one while a weather source has gone too long without a good read, and stormhook
takes it away once the source is read again. There is also one when an automation did not
confirm that it ran, for a trigger where you asked for that (see Callbacks): that one stays
until you dismiss it.

**The failure email.** Under **Failure email** on the settings page, give stormhook a mail
server. The email says the same and reaches you while Home Assistant restarts, which a
notification cannot. Neither works while the machine is off.

## Callbacks

Tick **Tell me if the automation does not confirm that it ran** on a trigger to get a
notification when it did not, and an email once the failure email is set up: the
automation then confirms each alert to stormhook as its last step. You have no address to
find or fill in, since stormhook sends one along with each alert.

- **With Home Assistant's broker on**, the blueprints confirm through it, and that works
  with nothing else set up. While stormhook has not been able to use the broker for two
  minutes, they confirm over the network instead, which needs the lines below. Without
  them you get a notification about each alert in that time, though its automation ran.
- **Without a broker**, or to cover the time it is away, Home Assistant needs a few lines in
  its `configuration.yaml`, which the setup guide has under
  [Calling back without MQTT](https://github.com/mjaksn/stormhook/blob/main/docs/setup.md#calling-back-without-mqtt).

An automation you write yourself can do either. Callbacks stay inside Home Assistant, so
no port is open on your network.

## Sensors for dashboards

With the Mosquitto broker app and the MQTT integration, press **Use Home Assistant's
broker** on the settings page, under **Home Assistant sensors and callbacks (MQTT)**.
Each trigger is then a sensor, on a device named **stormhook**. For any other broker, or
a topic or discovery prefix of your own, fill in the form there instead.

## Moving from stormhook in Docker

This takes your settings along from a container. With only a trigger or two it is less work
to set them up again by hand, as above.

1. On the computer that runs the old container, which may well not be the one Home
   Assistant is on, open a terminal and copy the two files that hold the settings out of
   it. Use the container's own name if it is not `stormhook`. They land in the folder the
   terminal is in:

   ```
   docker cp stormhook:/data/config.toml .
   docker cp stormhook:/data/secrets.toml .
   ```

2. Install the app, but do not set anything up in it yet. Start it once, which makes its
   folder, and stop it again.
3. Put both files into that folder. It is inside `app_configs`, or `addon_configs`, which
   the Samba share, Studio Code Server and File editor apps can show, and its name ends in
   `_stormhook`.
4. Choose, because two copies that call the same webhooks have you hear everything twice:
   - To switch over now, stop the old container: `docker stop stormhook`.
   - To try the app beside it first, change each `url` in the copied `secrets.toml` to the
     webhook of another automation, one made for the trial.
5. Start the app. It takes the settings in and deletes both files, because `secrets.toml`
   holds your location, webhooks and passwords. The log says so. Delete your own copies
   too. A warning in effect at that moment is announced again.

The old password and callback address are left out, since the app needs neither. So is
the MQTT broker, because two copies cannot publish the same sensors at once. Once the old
container is stopped, press **Use Home Assistant's broker** in the app. If you had changed
the topic or the discovery prefix, use the same ones, or Home Assistant makes a second
device beside the old one. To have the broker during a trial, while the old container is
still using it, type another **Topic** beside that button first, such as `stormhook-trial`.

To switch over after a trial:

1. On **Targets**, give each target the webhook of your real automation again. **Until
   you do, the app's warnings reach only the automations of the trial.**
2. Stop the old container, then press **Use Home Assistant's broker** in the app, with the
   topic the container had, which is `stormhook` unless you changed it.
3. Press **Send a test** on a trigger, and check that the real automation runs.

Do it while nothing is in effect: a warning the app has already announced to the trial is
not announced again to the real automation.

To go back, press **Turn MQTT off** in the app, turn off **Start on boot** on its **Info**
tab, stop it, and start the old container. With **Start on boot** left on, the app is back
beside the old one the next time the machine restarts.

## Backups

Home Assistant's backups of this app hold everything it has saved: your location, webhooks
and passwords included. Keep them somewhere private.

## If something is wrong

- **"Open stormhook from Home Assistant's sidebar."** The pages answer to nobody else.
- **"Only an administrator of Home Assistant can open stormhook."** Sign in as one. If you
  are one, the Supervisor is older than 2026.10.4, and does not tell stormhook who is
  asking: update it.
- **The app starts and stops at once.** Its **Log** tab says why, such as a file you
  copied that has a mistake in it.
- **A webhook seems to do nothing.** The **History** page says whether Home Assistant
  answered. It answers the same way for a webhook id it does not know and for a call that
  `local_only` turns away, so check both. For the second, Home Assistant's own log has a
  warning.

Report a bug at [stormhook's issues](https://github.com/mjaksn/stormhook/issues). Leave out
your location, webhook ids and county names. stormhook is released under the MIT licence.
