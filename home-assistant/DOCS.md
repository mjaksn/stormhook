# stormhook

stormhook watches public weather data for one location and calls a webhook when a
condition you set is met. It is not an official warning system: keep another way to get
warnings.

## Installing

**The app cannot be installed yet**: Home Assistant refuses the address below until its
first version is out. It needs Home Assistant OS on a 64-bit machine, with Home Assistant
2026.12 or later. Its Supervisor has to be 2026.10.4 or later too, which it is unless you
have turned its updates off.

1. In Home Assistant, go to **Settings** > **Apps** and select **Install app**.
2. In the menu at the top right, select **Repositories** and add
   `https://github.com/mjaksn/stormhook`.
3. Select **stormhook** in the list and install it.

## Setting up

The app has no options on its **Configuration** tab. Everything is on its own pages, which
**Open Web UI** shows, or the sidebar once **Show in sidebar** is on. Only administrators
of your Home Assistant can open them, and they need no other password.

1. Start the app and open its pages.
2. On **Settings**, enter your location and a contact address. The National Weather
   Service asks for the address, and nothing is watched until both are set.
3. On **Targets**, add the webhook of an automation, as
   `http://homeassistant:8123/api/webhook/` and the webhook's id. If Home Assistant itself
   serves https on that port, use its usual https address instead. The automation's
   webhook trigger can keep `local_only: true`, unless Home Assistant's own log then says
   that it received a remote request for a local webhook. It answers such a call as if it
   had worked and runs nothing, until that trigger has `local_only: false`.
4. On **Triggers**, choose what to watch for, then press **Send a test**.
5. On the app's **Info** tab, turn on **Watchdog**, so that Home Assistant starts stormhook
   again if it ever stops. It is off until you do.

stormhook has two blueprints to make those automations from, one that alerts phones and
one that runs actions of yours. The
[setup guide](https://github.com/mjaksn/stormhook/blob/main/docs/setup.md) has them, with
examples to copy.

## Failure email

Weather data that stops arriving looks just like calm weather. Under **Failure email** on
the settings page, give stormhook a mail server to tell you when that happens. It works
while Home Assistant restarts, but not while the machine they share is off.

## Callbacks

A trigger can expect its automation to call back, to confirm that it ran. The address for
that is filled in already. It works inside Home Assistant only, so no port is open on your
network.

## Sensors for dashboards

With the Mosquitto broker app and the MQTT integration, press **Use Home Assistant's
broker** on the settings page. Each trigger is then a sensor, on a device named
**stormhook**. For any other broker, or a topic or discovery prefix of your own, fill in
the form there instead.

## Moving from stormhook in Docker

1. Copy `config.toml` and `secrets.toml` out of the old container:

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
container is stopped, turn the sensors on in the app. If you had changed the topic or the
discovery prefix, fill in the form with the same ones, or Home Assistant makes a second
device beside the old one.

To switch over after a trial:

1. On **Targets**, give each target the webhook of your real automation again. **Until
   you do, the app's warnings reach only the automations of the trial.**
2. Stop the old container, then turn the sensors on in the app.
3. Press **Send a test** on a trigger, and check that the real automation runs.

Do it while nothing is in effect: a warning the app has already announced to the trial is
not announced again to the real automation.

To go back, turn the sensors off in the app, turn off **Start on boot** on its **Info**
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
