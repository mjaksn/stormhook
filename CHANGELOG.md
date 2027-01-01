# Changelog

Each release's changes, newest first. Versions follow semantic versioning; before
1.0, a minor version may change the configuration or the payload, and its entry here
says how.

## 0.4.0 - 2026-12-29

stormhook is now a Home Assistant app and nothing else. If you run it in a container of
your own, stay on 0.3.0 or move to the app: from this version the settings pages open
only inside Home Assistant. This release adds notifications in Home Assistant about
stormhook's own failures, triggers that watch for more than one thing, and a name of your
own in the blueprints. An existing configuration works as it is. One that has an `or` in
it does not load in 0.3.0 or earlier.

### Added

- Home Assistant shows a notification, titled "Stormhook Issue", when stormhook itself is
  failing. There is one while a weather source has gone stale, and stormhook dismisses it
  once the source is read again. For a trigger that expects a callback there is one when
  it is not confirmed that the automation ran: the delivery failed after its retries, the
  callback did not come in time, or it came to say the automation failed. That one stays
  until you dismiss it. Nothing has to be set up, and the failure email works as before.
  The ids are `stormhook.nws.alerts.problem`, `stormhook.nws.forecast.problem`,
  `stormhook.spc.outlook.problem`, `stormhook.spc.md.problem` and
  `stormhook.callback.<trigger id>.problem`. The status page says when Home Assistant does
  not take a notification, or gave the app nothing to make one with, and `/health` has
  `home_assistant_reached`: null until one has been tried, then whether Home Assistant
  takes them.
- A trigger can have more than one condition of its own kind, and reports whatever meets
  any one of them: a tornado risk of 2 percent tomorrow or a hail risk of 10 percent, in
  one trigger with one name, one target and one sensor. It is for triggers on the NWS
  forecast, the SPC categorical outlook and the SPC probabilities. The trigger's form has
  **Add another** under what it watches, for up to five more. In `config.toml` each is a
  table under `or` in the trigger. Each low, high or outlook period that meets a condition
  is still reported on its own, with a `started` and an `ended` of its own, and the
  payload does not change. A trigger with one condition is saved as it was. An NWS alerts
  trigger takes several event names already, and of two watch probabilities for a
  mesoscale discussion the lower would be the whole condition, so those two have no such
  button.
- Both blueprints have a **Name** field. Filled in, it is the title of what the automation
  reports, in place of one made from the weather such as "Tornado risk: 10%", and the
  message says what the weather is. Left empty, nothing changes. Import the blueprints
  again to have it: **Blueprints**, then **Re-import blueprint**. Automations made from
  them stay as they are.

### Changed

- Every line in the app's log starts with when it was written, as in
  `2026-12-29 09:24:25-0600 WARNING:  Could not read the SPC tornado outlook`. The time is
  the app's own clock with its offset from UTC written out, so it reads the same whichever
  time zone the app was given. Home Assistant's log viewer adds no time of its own. The
  line the app stops on, such as one about an invalid `config.toml`, has its time too.
- The app now asks for access to Home Assistant's own API, which it uses only to make and
  dismiss those notifications.
- The documents describe the Home Assistant app only. The app's documentation still says
  how to move your settings over from a stormhook in a container.
- Where a saved delivery is dropped because its trigger no longer watches that day, the
  delivery history and the log say so, as in "no longer watches the tornado outlook for
  tomorrow". They named the day the trigger watches now, which a trigger with several
  conditions can have more than one of.

### Removed

- The settings pages' own password, with its setup code and the Password page. Home
  Assistant signs people in, and the pages answer only Home Assistant, for one of its
  administrators. A stormhook started anywhere else still polls and sends, but nobody can
  open its pages.
- The releases on PyPI and Docker Hub. 0.3.0 is the last version on either. The image on
  GHCR still comes out with each release, since the app is built on it.
- The health check of that image. The app has its own.

### Fixed

- A forecast trigger that reports only `started` could report one low or high twice, if
  its unit was changed while the first report was still waiting to be sent. Only the one
  in the new unit goes now.

## 0.3.0 - 2026-12-28

stormhook as a Home Assistant app, callbacks over MQTT, and settings pages that take less
typing. An existing configuration works as it is. The app's image comes out with this
release, and Home Assistant can install it once this repository lists it, which is a change
of its own right after.

### Added

- stormhook as a Home Assistant app, in `home-assistant/`. Its settings pages open from
  Home Assistant's sidebar, behind Home Assistant's own sign-in, for administrators only.
  It opens no port on the network, fills in its own callback address, can take the MQTT
  broker's login from Home Assistant, and takes in the settings of a stormhook that runs
  in Docker. It needs Home Assistant 2026.12 or later on a 64-bit machine, with its
  Supervisor at 2026.10.4 or later.
- An automation can call back over MQTT. With a broker set, a payload's
  `delivery.callback` has an `mqtt_topic` beside its `url`, and a message there counts as
  the `POST` does. Both blueprints use it when it is there, so Home Assistant needs no
  `rest_command` for them. Import them again to have that: **Blueprints**, then
  **Re-import blueprint**. Without a broker nothing changes. With a callback address set
  as well, the topic is left out once stormhook has not been able to listen to the broker
  for two minutes, so that the address is used, which does need the `rest_command`.
- Buttons on the targets page that open Home Assistant's import page for each blueprint, and
  one that opens its list of blueprints.
- The targets page says beside each URL that it has to end in the automation's Webhook ID,
  with an example.
- An NWS alerts trigger's form has a list of the NWS event names to search and tick, in
  place of a box to type them in. A name that is not in the list can still be typed. What
  is saved does not change.
- A trigger's form can add a new target, and saves the two together.
- A button beside each target's URL that makes a long random Webhook ID, fills in the URL
  and copies the ID, to paste into the automation. A URL can still be typed.
- A saved target's Webhook ID can be shown again to copy, on a press of a button.
- The targets page and the triggers page say first what a target and a trigger are.
- The status page lists the first steps in order, from the location to a first test, and marks
  those that are done. The list goes once all of them are.
- The phone alerts blueprint can send to notify groups, both those made as helpers and
  those in `configuration.yaml`, with or without phones picked beside them. Automations
  made from it stay as they are.

### Changed

- **The blueprints no longer ask for trigger ids, so check your automations once you have
  imported them again.** The phone alerts blueprint has one switch, **Ring even on silent**, in
  place of the list **Ring even on silent for these**. It is off until you turn it on, so an
  automation that had something in that list no longer rings on silent before you do. **Only
  these stormhook triggers** is gone from both blueprints, so an automation that had something
  in it now acts on every trigger that uses its webhook. To treat some triggers differently,
  give them a target and an automation of their own.
- The blueprints say what **stormhook's own address** is for, when to fill it in and what
  with.
- The settings pages no longer ask for an id. A target needs only a name, and its id is not
  shown. A trigger's id is made from its name, so "Tornado alert" is `tornado-alert`, and is not
  shown either. For that, a trigger's name can have only letters A to Z, digits and spaces. Each needs a name of its own. Targets and triggers
  you have keep their ids, so automations, sensors and the history go on as they were, and a
  `config.toml` written by hand is read as before. A trigger with another kind of name works
  as it did, and keeps it until you rename it. The status page and the failure email name
  both by their names.
- On the settings page the failure email, MQTT and the callbacks, units and staleness are each
  closed until you open them, and say whether they are set.
- The form to add a target is closed until you open it. It shows the button that makes the
  Webhook ID and the URL, and the box for the URL only when you ask to type one, unless
  stormhook does not know Home Assistant's address yet. A trigger's form says that a new
  target takes the place of the one it has.
- In the phone alerts blueprint, your own actions for when the weather starts no longer wait
  for the phones, and are done even if one is missed.
- A trigger is deleted from the list of triggers, after a question, and no longer from its own
  page. A target is deleted after a question too.
- **Expect a callback** on a trigger's form is now **Tell me if the automation does not confirm
  that it ran**. It does what it did.
- `callbacks.base_url` is no longer required for a trigger that expects a callback while
  an MQTT broker is set. A payload's `delivery.callback.url` is then `null`. 0.2.0 refuses
  such a configuration, so set the address again before going back to it.
- A forecast trigger's form has the unit from the settings picked, in place of a choice called
  "The default", and saves the one that is picked. A trigger that names none in `config.toml`
  still follows the settings until it is saved from the form.

### Fixed

- A false alert from a temperature trigger. The NWS forecast has given -100 °F as a night's
  low beside a mild high, and stormhook took it for the low. A value below about -90 °F or
  above 140 °F is now left out, so it neither starts an alert nor hides or ends a real one.
  An alert that such a value started ends at the first good read after the upgrade.

## 0.2.0 - 2026-12-27

Sensors for Home Assistant dashboards, and blueprints for its automations. The payload
does not change, and an existing configuration works as it is: the sensors stay off until
an MQTT broker is set. Once one has been set, going back to 0.1.2 needs the `[mqtt]`
section taken out of `config.toml` and `secrets.toml` first, since 0.1.2 refuses to start
with it.

### Added

- Each trigger can be shown in Home Assistant as a sensor, for dashboards, through an
  MQTT broker. It is on while something the trigger watches for is in effect, with the
  details as attributes, and unavailable, never off, while its source is stale or
  stormhook is not running. One more sensor shows a stale source. It is off until a
  broker is set on the settings page, or under `[mqtt]` in `config.toml` and
  `secrets.toml`; webhooks work as before either way.
- `/health` has `mqtt_connected` while a broker is set, and the status page says whether
  the sensors are being published.
- A new dependency, `paho-mqtt`.
- Two Home Assistant blueprints in `blueprints/`: one sends alerts to phones, one runs
  actions of your choice. Both call stormhook back. They work with 0.1.2 as well.

## 0.1.2 - 2026-12-26

Clearer messages and documentation, with no change to the configuration, the payload or
the dependencies. Upgrading needs nothing beyond the new version, unless a trigger
watches "Excessive Heat Warning": see below.

### Fixed

- The failure email named an SPC outlook with its risk, though it is meant to report
  only on stormhook itself. It now gives the outlook's product and date. The delivery
  history still shows the risk. A callback already awaited during the upgrade can still
  name it once.
- The trigger page suggested "Excessive Heat Warning", a name the NWS no longer uses. It
  now suggests "Extreme Heat Warning". Event names are matched whole and saved triggers
  are not changed, so add the new name to a trigger that has only the old one.
- The targets page offered to keep a target's saved URL when none was saved. It now says
  that none is saved and asks for one.

### Changed

- The settings page and the example configuration say that the speed and length units
  are saved but not used yet.
- The targets page says more exactly when a Home Assistant webhook needs
  `local_only: false`: when stormhook's requests reach it from an address that is not a
  private one, such as a Tailscale address.
- When a mail server lacks something the email settings need, the hint names what that
  can be: STARTTLS, a login or a non-ASCII address. The failure email says that a
  delivery failed, not a request, since a target with no URL is never sent one.
- The README is reorganised around a diagram, with a quick start. The design document,
  the delivery flow charts and `SECURITY.md` were checked against the code and
  corrected.

## 0.1.1 - 2026-12-26

Fixes, with no change to the configuration or the payload. Upgrading needs nothing
beyond the new version.

### Fixed

- A save cut short, by a power cut or a kill, left a temporary file in the data
  directory for good. One left while saving `secrets.toml` holds a copy of its secrets.
  Each start now removes such files and logs how many. One written less than a minute
  before a start stays until the next.
- The delivery history and the log said an item had ended when a delivery was dropped
  because its trigger had stopped reporting the item there: disabled, removed or pointed
  at another target, say. They now give that reason.
- On Windows, a save could fail while another program, such as a virus scanner, had the
  file open for a moment, and a page could answer 500 while a save was replacing a file.
  Both are now tried again for up to half a second.

### Changed

- The settings UI reads the configuration on a thread, so a slow disk or SD card does
  not hold up polls and deliveries while a page loads.
- The settings UI says more exactly which failures are emailed, and when removing a
  trigger ends what it started. The README, the setup guide and the other documents
  were checked against the code and corrected.
- FastAPI is updated to 0.168.3 and uvicorn to 0.58.0.

## 0.1.0 - 2026-12-21

The first release. stormhook watches public weather data for one location and calls a
webhook, usually a Home Assistant automation, when a trigger fires.

### Sources

- **NWS alerts:** warnings, watches, advisories and statements for the point, each
  tracked across its updates, so an update is not reported as a new alert.
- **NWS forecast:** the point's daily lows and highs, for triggers on a temperature
  crossing a threshold within the next hours.
- **SPC categorical outlook:** the risk at the point for today, tomorrow and the day
  after, for triggers on it reaching a level.
- **SPC probabilities:** today's and tomorrow's tornado, wind and hail probability at
  the point, optionally only inside a conditional intensity group (the hatched areas on
  SPC's maps).
- **SPC mesoscale discussions:** a discussion covering the point, optionally only one
  stating a watch probability at least as high as the one set.

### Delivery

- One fixed, versioned JSON payload (`stormhook.delivery/1`), documented in
  `docs/design/payload-and-config.md`.
- Each trigger reports any of `started`, `updated` and `ended` to one target.
- Delivery is at least once, with retries, and survives a restart.
- A trigger can expect a callback from the receiving automation, so a silent failure
  there is noticed.

### Running it

- A settings UI behind a password: set the location, email, targets and triggers, send
  a test to a trigger's target and see the delivery history.
- A status page: when each source was last read, a line saying what that read held
  for the point, and the full text of it to view or copy. The point's coordinates and
  forecast grid cell are masked there, but alerts still name the areas around it, so
  check the text before sharing it.
- Email about stormhook's own health: a source gone stale, a missed or failed callback,
  or a delivery that could not be made for a trigger that expects a callback.
- `GET /health` for Docker's health check, naming any stale source.
- Images for arm/v7, arm64 and amd64 on the GitHub Container Registry, as
  `ghcr.io/mjaksn/stormhook:0.1.0`, and on Docker Hub, as `mjaksn/stormhook:0.1.0`.
- The package on PyPI, for running it without Docker: `pip install stormhook` on
  Python 3.14 or later.

### Known limits

- The settings UI and the callback endpoint are plain HTTP, for a trusted home
  network; see `SECURITY.md`.
- stormhook is not an official warning system. Keep an official way to get warnings.
