# AGENTS.md

Instructions for AI coding agents working in this repository. Every agent that reads
an `AGENTS.md` gets these, which is why they live here and not in a vendor-specific
file. `CLAUDE.md` is a one line pointer to this file and holds nothing of its own.

## What this project is

stormhook watches publicly accessible weather data for one location and, when a
condition the user has configured is met, sends an HTTP request carrying a JSON payload
that describes what happened. It is a Home Assistant app: it runs inside Home Assistant,
and Home Assistant's webhook automations receive what it sends.

**No other use is intended**, decided on 2026-12-29, and the code serves no other. The
settings pages have no login of their own and answer only Home Assistant's proxy.
Nothing is published to PyPI or Docker Hub. Started anywhere else, stormhook still polls
and delivers, but its pages open for nobody.

**Status: early, released as 0.4.0.** The service runs and answers `GET /health`, with a
503 while a source it polls is stale (named in `stale_sources`) or while an enabled
trigger reads a source that cannot be polled; if polling or delivery ever stops, that
answers 503 and the process exits with an error. It also counts the deliveries that have
failed since the start, the callbacks that did not come in time and, if email is set up,
the failure emails that could not be sent. At start it loads `config.toml` and
`secrets.toml` from `--data-dir` (`stormhook/config.py`), refuses to run if either is
invalid, and logs what is missing. Once a location and a contact address are set it
polls NWS alerts for the point, waiting 30 seconds after each request
(`stormhook/poller.py`), tracks each alert across its updates, and sends each transition
an `nws.alerts` trigger reports to its target as the documented payload
(`stormhook/delivery.py`). A trigger that expects a callback has its deliveries carry a
callback URL, and `POST /callbacks/{token}` takes the call (`stormhook/callbacks.py`);
with an MQTT broker set they carry a topic too, and a message there does the same.
If email is set up, it emails the owner when NWS alerts go stale and again when they are
current, and when a callback is missed or reports a failure or a callback-expecting
trigger's delivery fails (`stormhook/mail.py`); `stormhook --test-email`, or **Send a
test email** on the settings page (`stormhook/ui/email_test.py`), checks the settings.
If an MQTT broker is set, it also publishes each trigger to it as a Home Assistant
binary sensor (`stormhook/sensors.py` says what, `stormhook/mqtt.py` how), and
`/health` says whether it is connected.
In the Home Assistant app, Home Assistant shows a persistent notification while a source
is stale, and when an automation is not confirmed to have run
(`stormhook/notifications.py`); `/health` says whether Home Assistant takes them.
While an enabled trigger reads the NWS forecast, it also looks the point up in `/points`
and polls its gridpoint forecast every 15 minutes with `If-Modified-Since`
(`stormhook/forecast_poller.py`), tracks each daily low and high
(`stormhook/sources/nws_forecast.py`), and delivers what `nws.forecast` triggers report
the same way, with its own staleness email. While an enabled trigger reads the SPC
outlook, it polls the Day 1 to 3 categorical files every 5 minutes with conditional
requests, and the Day 1 and 2 probability and intensity files of each hazard (tornado,
wind, hail) a trigger reads (`stormhook/spc_poller.py`), finds the category or percent
at the point with a small even-odd test (`stormhook/geometry.py`), and tracks each SPC
day as an item per product (`stormhook/sources/spc_outlook.py`). While an enabled
trigger reads SPC mesoscale discussions, it polls the NWS API's list of them every 2
minutes, reads each recent one's text once, and tracks those whose area holds the point
until their window closes (`stormhook/md_poller.py`, `stormhook/sources/spc_md.py`).
Pollers besides the alerts share `stormhook/polled.py`, and each also polls until it has
finished what its state file holds for a trigger that no longer reads its source. Each
poller keeps its last good read as `last_read`, and the status page's sources table
words a Latest line from it and from the items held (`stormhook/ui/latest.py`). It also
keeps the text of that read as `last_bodies`, in memory only. The alerts' and the
forecast's text is masked as it is taken (`stormhook/masked.py`); the SPC files and
discussions are national, so they are kept as received. The table's Most Recent Data
link shows it in a dialog with Copy and Close. No other source is read. `home-assistant/DOCS.md`
is how to install and set up the app. `docs/setup.md` covers what Home Assistant does
with a request: automations written by hand, callbacks, sensors, and the two Home
Assistant blueprints in `blueprints/`, whose wording `tests/test_blueprints.py` renders
from the test payloads. `examples/` holds an example configuration, which
`tests/test_examples.py` keeps loadable. Each blueprint has an optional **Name**: filled in, it is the
title in place of the one made from the weather, and the message says the weather.
`home-assistant/` makes a Home Assistant app of the published
image, and `stormhook/home_assistant.py` holds what is about Home Assistant: its proxy,
the app's own address, its broker, and the settings taken in at a first start. The
research round is recorded in `docs/research/`. The
decisions below are the design that 0.1.0 was built to. Where one is not built yet, as with the `speed` and `length` units, which are saved
but not yet used, it still says what is to be built. The Commands section covers what
was run.

## The one action

**The only thing stormhook ever does in response to weather data is send an HTTP
request with a JSON payload to a configured URL.** This rule exists to stop scope
creep and is a boundary, not a starting point. stormhook does not drive a sign, send a
phone notification, remind anyone of anything or call any other service's API
directly. Outcomes are decided by whatever receives the request, usually a Home
Assistant automation, which is where that complexity belongs.

**There are three exceptions, and each is narrow. The first is email about stormhook's
own health.** stormhook
sends email through a user-provided SMTP connection only to report that stormhook
itself is failing: a callback that did not arrive or reported a failure, a delivery
that could not be made for a trigger that expects a callback, a source that has gone
stale, and the follow-up when a late callback does arrive. Email is never a target, no
trigger can choose it, and no weather data is ever reported by it. A request to let a
trigger send email is a request to break this rule; say so.

**The second is showing the triggers' state on a Home Assistant dashboard.** If the user
sets an MQTT broker, stormhook publishes to it, and only to it, whether each trigger is
on and the items it is on for, plus its own health as `/health` has it (the stale sources
and the counts of failures), as sensors Home Assistant finds by MQTT discovery. That is a
view of what the triggers already hold: it decides nothing, commands nothing, and
publishes no item a trigger did not start. MQTT is never
a target and no trigger can choose it. Webhooks stay
the way to act on the weather, with their retries, callbacks and history, which the
sensors have none of. The one message stormhook takes from the broker is a callback for a
delivery it is waiting on, which says what the same callback says over HTTP and changes
nothing else. A request to publish anything else, or to act on any other MQTT message, is
a request to break this rule; say so.

**The third is a notification in Home Assistant about stormhook's own health**, decided on
2026-12-29. In the Home Assistant app, stormhook has Home Assistant show a persistent
notification for what the failure email covers: a source that has gone stale, a delivery
that could not be made for a trigger that expects a callback, and a callback that did not
arrive or reported a failure. It dismisses a source's notification once the source is read
again. It is never a target, no trigger can choose it, and no weather data is ever
reported by it. These two calls, `persistent_notification.create` and
`persistent_notification.dismiss`, are the only use stormhook makes of Home Assistant's
API. A request to call any other action there, or to notify about the weather, is a
request to break this rule; say so.

A feature that needs stormhook to do anything else is out of scope. Say so rather than
building it, and suggest how the receiver could do it from the payload instead.

## What things are called

| Term | Meaning |
| --- | --- |
| **trigger** | A configured condition on the data, such as "a tornado warning covers my location" or "the forecast calls for freezing temperatures in the next 24 hours". A trigger **fires** when its condition is met and **calls** its target. Triggers can be enabled and disabled. |
| **target** | The webhook URL a trigger calls, configured once and referred to by name. A trigger has exactly one. |
| **delivery** | One request sent to a target, with its outcome: answered, failed, and for a trigger that expects one, confirmed, confirmed late, reported failed or never confirmed. |
| **callback** | A request the receiving automation sends back to stormhook, as its last action, to say it ran and everything in it succeeded. Triggers that expect one say so per trigger. |

Two collisions to keep straight:

- Home Assistant also says "webhook trigger" for the receiving end of the request. In
  this repository, prose and code, "trigger" always means stormhook's configured
  condition. Payload field names should make clear which side they describe.
- **alert, watch, warning, advisory, outlook** are data terms from the National Weather
  Service and the Storm Prediction Center. Do not use any of them as names for
  stormhook's own concepts.

## Decisions so far

- **Location is a latitude and longitude supplied by the user.** Everything else the
  service needs about the place (forecast office, zones, county, time zone) is looked
  up from that point rather than asked for.
- **Sources produce items with an identity and a lifecycle**: issued, updated or
  extended, cancelled, expired. Triggers act on changes to those items, not on raw poll
  responses, so that an update is not mistaken for a new event and a restart does not
  fire anything a second time.
- **There is one shape of trigger**, and it covers both behaviours needed: following a
  state for as long as it lasts (a warning in effect) and firing once when a threshold
  is crossed (an outlook category reaching a level). A trigger's condition starts,
  updates and ends per item; each trigger chooses which of those transitions it
  reports, and the payload says which one it is.
- **A trigger can have several conditions of its own kind**: its own, and up to five more
  under `or`, on a forecast trigger and on both kinds of outlook trigger. It is still the
  one shape. An item that meets any one condition starts for the trigger, each condition
  judged alone and each item on its own, so a tornado risk and a hail risk that both hold
  are two `started`s. The payload does not say which condition was met, since the item
  says what the weather is. An outlook period is held to the conditions of the day it
  started under: a lower level asked of a day other than the period's neither starts it
  nor keeps it, and a trigger left with no condition for that day ends it there, as one
  moved to another day does. A period that stops meeting those conditions after it has
  become another day, but meets a condition for the day it is by then, goes on with an
  `updated` and is held to that day from there: an `ended` would be a false all-clear,
  with a `started` at the next poll. A forecast trigger's `unit` stays the trigger's one.
  An alerts trigger's `events` are any of several already, and of two watch probabilities
  the lower is the whole condition, so neither takes an `or`. A trigger with one condition
  is saved as it was before there were more. A test from the UI is made up for the
  trigger's own condition.
- **A trigger has exactly one target.** One delivery, one callback to track; a Home
  Assistant automation can fan out to several actions itself.
- **Watches are handled as well as warnings.**
- **The first version reads four sources**: NWS alerts, NWS gridpoint forecasts (for
  threshold triggers such as a freeze), SPC convective outlooks for Days 1 to 3, and SPC
  mesoscale discussions. `docs/research/` holds what each actually does, checked live.
- **Only sources whose terms permit this use without a key or conditions.** NOAA and
  USGS data is public domain and qualifies. Blitzortung forbids use in storm warning
  systems, Open-Meteo's free tier is non-commercial only, and AirNow needs a key and
  imposes handling conditions; none of them is used. Record a source's terms beside the
  code that reads it.
- **An SPC "day" is the SPC's own period.** A trigger on the outlook for a date means the
  period starting 12Z that date (06:00 CST, 07:00 CDT) and ending 12Z the next, and the
  payload states the exact valid window. It is never approximated to a local calendar
  day. A trigger that has started a period follows it to its end, past the local
  midnight at which it stops being the period its `day` names. Pointed at another
  target meanwhile, it ends the period at the old target and starts it at the new one,
  though a trigger added or enabled then would not start it.
- **SPC probability triggers cover tornado, wind and hail** for today and tomorrow, at
  or above a chosen percent, optionally only inside a conditional intensity group
  (CIG1 or higher, the hatched areas on SPC's maps). That option stays a yes or no,
  not a minimum group, until CIG2 and CIG3 have been seen in live data. SPC
  publishes no single-hazard probability for Day 3, so those are refused, and Day
  3's combined probability gets no trigger of its own. The payload carries no
  previous probability. A trigger on tomorrow holds its state while tomorrow is only
  in the Day 3 file, until the Day 2 outlook covers it, usually about an hour after
  local midnight.
- **A mesoscale discussion trigger starts when a discussion covers the point and ends
  when it expires** or a correction moves it off the point, optionally only when it
  states a watch probability at least as high as the one set. A discussion that states
  none does not match that minimum. A recent discussion whose text cannot be fetched or
  cannot be read may cover the point, so either makes the source stale once it has
  lasted longer than the limit.
- **The configuration lives in a data directory**, `--data-dir`: `/data` in the app,
  which its start script hands to the service user, and the current directory when run
  from a checkout. A directory that does not exist, or a file that is invalid or
  unreadable, stops stormhook at start rather than letting it run as an empty first run.
  The same
  directory holds `nws-alerts.json`, the alerts already seen and the deliveries not yet
  made, written owner-only because the alerts name the counties around the location, and
  `nws-alerts.point`, the point they were kept for, owner-only like `secrets.toml`. The
  coordinates are never in the state file: a hash of them would sit beside the county
  names, which narrow a search for the point enough to recover it. When the location
  changes the state is emptied and the new point recorded. A point file that cannot be
  read is not taken as a change: the state is kept, and a move made at the same time
  shows only as the old point's alerts ending. It also holds `callback.key`, the key
  callback tokens are made with, made at the first start and owner-only; one that cannot
  be read stops stormhook, since a new key would turn away every callback still due. A
  new key that cannot be saved is used for that run only, with a warning. And
  `callbacks.json`, owner-only, the deliveries whose callback is still awaited or still
  taken late. And `history.json`, owner-only, the newest 200 delivery outcomes for the
  UI's history page, since an alert's names the counties around the point; it holds no
  URL, token or payload. Every one of these files is written to a temporary file beside
  it and renamed into place. A write cut short leaves that temporary file, holding what
  its target was about to, so each start removes those written more than a minute from
  now, earlier or later, and logs how many, before it serves. `stormhook --test-email`
  removes none.
- **The HTTP client is `httpx2`**, for polling and for deliveries: async, with
  per-request timeouts and a mock transport for tests. Each has its own client, so the
  contact address in the NWS User-Agent can never go to a target.
- **Point-in-polygon is done locally**, on the products' own GeoJSON, by a small
  hand-written even-odd test. No geometry library (shapely has no 32-bit arm wheel) and
  no dependence on NOAA's ArcGIS point query service.
- **Testing a target sends a realistic payload flagged as a test**: shaped exactly like
  the trigger's real payload, with a test marker the receiver can check. For a trigger
  that does not expect a callback, the UI says only that the receiver answered, because
  Home Assistant answers 200 whether or not an automation exists or ran. For one that
  does, the test waits for the callback and reports whether the automation confirmed it
  ran successfully.
- **A trigger can expect a callback**, set per trigger, so that a 200 from Home
  Assistant is not taken as proof an automation ran. It is for triggers whose silent
  failure matters (a tornado warning); a nice-to-have trigger leaves it off, so a
  transient failure there makes no noise.
  - Each delivery from such a trigger carries a callback URL holding a single-use token,
    derived from the delivery's id with the key in `callback.key`, so every try of one
    delivery carries the same one and nothing secret is stored. The automation's last
    action POSTs to it, from Home Assistant with a `rest_command` given the URL from
    `trigger.json`. The token is the whole of the authentication, so it is treated like
    a target URL: never logged, and uvicorn's access log shows its path as
    `/callbacks/[redacted]`.
  - With an MQTT broker set, the delivery also carries a topic that ends in the same
    token, `<topic>/callback/<token>`, and the automation can publish there instead. Home
    Assistant has an action for that already, so it needs nothing in its
    `configuration.yaml`, and the blueprints prefer it. The message has to say
    `{"status": ...}`: an empty one is stormhook clearing the topic. Retained, it waits
    for a stormhook that is starting again. stormhook takes it first and clears it only
    once what came of it is saved, so a stop or a full disk in between leaves it for the
    next start, where a token that is used up is turned away. One that cannot be read stays
    in the broker while its token is waited for, since clearing it could take out a
    corrected one that is on its way. No callback waits for the save of another to count. stormhook touches nothing else under that topic but `check`, below.
    `base_url` is required for a callback only where no broker is set.
  - Callbacks over MQTT do not depend on the sensors. They are taken as they come, in
    the order they came, and whether or not the sensors can be published: sensors that do
    not get through are tried again over the same connection. Nor do the sensors depend on
    callbacks. The broker has to agree to send them, and since Mosquitto agrees to a topic
    its access list denies, a message to `<topic>/callback/check`, which is not kept, has
    to come back too. That is looked at every minute, since a login can lose its access
    while it is connected. If either fails, the log and the status page say so, the sensors
    go on, and the broker is asked again a minute later.
  - Where a URL is set too, the topic is left out of a delivery once stormhook has not
    been able to listen to the broker for two minutes. The blueprints prefer the topic,
    and a callback published where nobody listens is lost. With no URL the topic always
    goes, since the broker keeps the callback until stormhook is back. A test from the
    UI follows the same rule, and is not sent where there is no way back at all.
  - The blueprints publish only to a topic of that shape, and so do the examples in the
    documents. A webhook's caller could otherwise have Home Assistant publish anywhere
    on its broker. The shape of a token is written once, in `stormhook/callbacks.py`,
    and `tests/test_blueprints.py` holds the blueprints and the documents to it.
  - Every delivery the trigger makes expects one, its started, updated and ended
    transitions alike, while the trigger is enabled and reports to that target. The
    `ended` it sends when it is disabled or pointed elsewhere expects none, since the
    receiver's automation may be off too.
  - **A callback means the automation ran and, as far as it can tell, everything in it
    succeeded.** It is sent last, after the automation has checked the results it can
    check, such as the response of a third-party notification service it relied on. An
    automation that sees a failure does not call back, and the missing callback is
    what reports it. stormhook takes the callback at its word and cannot verify it.
  - The timeout therefore has to cover the automation's whole run, not only its
    start, including any waits or retries inside it.
  - The timeout counts from when the answered try was sent, which is the `expires_at`
    its payload carried. A callback that comes while the delivery is still being tried
    stops the tries, since sending again could run the automation twice. It stays on
    disk until the outbox is saved without the delivery, so a restart in between does
    not send it either.
  - No callback within the timeout means an email, not a resend. The webhook is resent
    only when the request itself fails; resending on a missing callback could run an
    automation twice when only the callback was lost.
  - An automation that detects a failure may say so, optionally, with a callback whose
    body is `{"status": "failed", "reason": "..."}`. The failure email then goes out at
    once with the reason, as plain text. Silence still means failure; the explicit
    form only makes a known failure faster and clearer.
  - A callback that arrives after the failure email is recorded as late, for 24 hours
    after the timeout; then its token answers 404, as a used one does. A late success
    sends a short all-clear after the failure email; a late failure sends a follow-up
    with its reason. What is awaited is kept in `callbacks.json`, so a restart neither
    forgets a wait nor turns away its callback, and one whose timeout passed while
    stormhook was stopped is emailed at the first good poll, whose time can be trusted.
    Within a run every deadline counts on the monotonic clock, so NTP putting the clock
    right moves none of them.
  - The receiver has to be able to reach stormhook's callback endpoint, which is the
    service's one inbound surface besides its own UI and health check, or its broker.
- **The failure email covers three things**: a callback that was missed or reported a
  failure, a delivery to a callback-expecting trigger's target that could not be made
  after its retries (refused, timed out or an error status), and a source that has not
  been fetched and read whole for too long, the email naming the part that went unread
  where the rest was fetched. While a source is stale, more of it going unread is
  emailed too: another part, the source as a whole, or one of them a second time. A part
  still unread once the source is fetched again is emailed as well. So the latest email
  never names less than is unread. Where a part was named, the all-clear claims no read.
  Delivery failures on triggers that expect no callback are not emailed; they show in
  the delivery history and the health check.
- **Emails are batched.** When Home Assistant or the network is down, every delivery
  fails at once; that is one email describing the outage, not one per delivery. An email
  goes a minute after the first event, carrying every event in that minute. A source
  that is current again after going stale gets an all-clear, batched the same way,
  saying when the last good fetch before it was: an outage that took the source out of
  reach often takes the mail server too, so the stale email may never have gone. A send
  that fails is tried again after one minute and after five more; one that still fails
  is logged and counted in `/health` as `failed_emails`, which does not change its
  status. Reports wait in memory, so a restart drops those not yet sent, with a log
  line. An email never carries the location, a target URL, a callback token or the
  contact address. `stormhook --test-email` sends one test email with the saved
  settings, says whether it worked, and exits. **Send a test email** on the settings
  page does the same in the background, one at a time, and shows the outcome beside
  the button; like the command, it is never batched, counted in `failed_emails` or
  written to the delivery history.
- **The callback timeout, the email destination and the SMTP settings are global**,
  not per trigger. Email goes through the standard library's `smtplib`, so it adds no
  dependency.
- **Configuration is two local files.** `config.toml` holds nothing secret or personal
  and can be backed up and shared freely. `secrets.toml` holds target URLs, SMTP and
  MQTT credentials, the contact and email addresses and the location, readable by the
  service's user only. Each setting lives in exactly one
  of them.
- **A contact address is required before any source is polled.** NWS asks for one in
  the User-Agent. It is personal data: it lives only in local configuration, and it is
  sent only to sources whose policy asks for it, never to targets.
- **The payload is a fixed, documented, versioned schema.** Users do not template it;
  the receiver reshapes it. It carries the item's stable identity and expiry so the
  receiver can manage its own state, and an idempotency key per request so a retry can
  be recognised. It never carries the configured coordinates: the receiver knows
  where home is. Units are US customary by default, with a per-trigger override.
  `docs/design/payload-and-config.md` holds the schema and the configuration model.
- **Delivery is at least once.** A transition a trigger reports is saved in its source's
  state file before its first request, by target id and never by URL, and sent again
  after a restart with the same `delivery.id`, which is how a receiver recognises a
  repeat. A failed save does not hold it back, since a failing disk must not silence a
  warning; a restart before a later save succeeds may then send it again under a new id.
  A request is retried only when it fails (refused, timed out, or a 5xx, 408 or 429):
  three attempts, at once and then after 30 and 90 seconds. Deliveries for one trigger,
  alert and target go in order, and each such set at its own pace, so a target that does
  not answer holds up no other. After a restart, saved deliveries wait for the first
  good poll. A `started` known not to have reached its receiver (never tried, or refused
  at every try before any of it was sent; the mark that tells is saved before each
  request, since even an error status may come from a proxy that passed the request on)
  is held while the feed has not just listed its alert, and dropped with what follows
  it, its `ended` included, once the alert is over: a cancelled alert is otherwise still
  tracked for one more poll. The same goes for one waiting between attempts when its
  alert's `ended` is queued, or when its alert is over and the trigger reports no
  `ended`. One that may have arrived is sent again before its `ended`. If the save
  before a request fails too, a restart may then drop a `started` that did arrive.
  Since it goes by id, a target added from the pages never gets the id of a deleted one
  that something is still owed to.
- **A trigger reports an alert from when it first matches it.** A trigger added, enabled
  or pointed at another target while a matching alert is in force sends `started` for it
  at the next poll. It sends `ended` only for an alert it started, to the target it
  started it at, and with `"end_reason": "trigger_changed"` when it stops reporting an
  alert still in force: pointed at another target, disabled, removed, no longer watching
  the event, or the alert updated into an event it does not watch. That early end goes
  only where the trigger reported both `started` and `ended` when it started the alert,
  so a receiver that hears only ends never takes one for the all-clear. A removed
  trigger's name and what it reported are remembered for this. A saved `started` or
  `updated` goes only where the trigger reports the alert, and that transition, now. It
  still sends `updated` and `ended` after a `started` that failed, since hearing about
  the alert matters more than the order.
- **A forecast that cannot be read is a failed poll.** A gridpoint answer with no low,
  or no high, while an enabled trigger reads that one, changes nothing and counts
  towards staleness, since taken as a good fetch it would look like mild weather. The
  grid cell whose forecast is held is recorded on the second line of
  `nws-forecast.point`, owner-only beside the coordinates and written nowhere else, so
  that a forecast from another cell is read though it is the older, even after a
  restart. The state file keeps when the newest forecast taken was updated, since an
  item kept from the cell before carries that cell's time. A forecast `started` refused
  until its range has ended is still sent on its next try, with its `ended` after it,
  if the trigger reports `ended` and that try comes before the next poll. Once a poll
  has queued its `ended`, the two are dropped together, as for an alert. Where the
  trigger reports no `ended`, the late `started` is dropped, since nothing would follow
  it.
- **The sensors never pass off old data as calm weather.** A sensor is unavailable until
  its source has been read since the start, while that source is stale or has something
  that could not be read or, for an SPC outlook, no file for its day yet (unless the
  trigger is on already), while its trigger is off and
  while stormhook is not connected, which the broker says for it through the MQTT last
  will. The broker never keeps an `online`, only an `offline`: a kept one would come back
  with old states after a power cut, or when Home Assistant starts, with stormhook down.
  So it is said again every ten seconds. Every state is said again each minute and expires
  in Home Assistant after three. On each connection `offline` is said first, every message
  is sent again and `online` is said last, after what the broker kept for
  removed triggers is cleared, and all of it has to come back from the broker, which
  answers in the same way for what the login may not publish. A kept message is cleared
  only if its content shows stormhook wrote it, since another device on the broker may
  have the same name and so the same topics. A goodbye the broker did not answer for ends
  without an MQTT disconnect, so that the last will still goes. What a sensor shows is
  judged once per poll, never from one half done. State, availability and details go in
  one message. A trigger is on while it has an item it started, whichever transitions it
  reports. An alert's `description` and `instruction` are left out, since Home
  Assistant's recorder drops details over 16 KB.
- **A broker that is down delays nothing**, but for one wait at a start. The publisher
  only reads what the pollers hold, every two seconds, so no poll or delivery waits for
  it. The exception: a source with a callback still due from before the start, its own or
  one of a source nothing polls now, gives the broker five seconds at most, before its
  first poll, to pass on the callbacks it kept, so that a saved delivery whose callback came meanwhile is not sent again. A broker
  that cannot be reached ends that wait at once. It retries by itself, the failure is
  logged once and shown on the status page and in `/health` as `mqtt_connected`, and
  neither the status nor the failure email changes with it: the sensors show it
  themselves, as unavailable. The MQTT client id is fixed for each topic, so a new
  connection ends a dead one at once, and two copies on one broker need different
  topics.
- **Sensors turned off or moved from the settings page are removed**, not left behind
  unavailable: their retained messages are cleared as stormhook stops to start again.
- **Target URLs are secrets.** A Home Assistant webhook id is the whole of its
  authentication. Never log one in full, never put one in a fixture, and keep them out
  of anything a test or an example prints.
- **Failing quietly is the worst failure.** A source that stops updating looks exactly
  like calm weather, so staleness has to be detected and reported.
- **It runs as a Home Assistant app, on amd64 and arm64.** The image under it is still
  built for arm/v7 as well. Every runtime dependency must publish wheels for each
  architecture the image targets; this is the constraint most likely to rule a library
  out.
- **The configuration UI is central to the project, and server-rendered.** FastAPI
  renders Jinja2 pages; htmx adds in-place updates such as a test's live result. htmx
  is one vendored file, checked against the npm registry's integrity value and served
  from the image, never from a CDN; there is no npm build chain.
- **The UI has no login of its own**, decided on 2026-12-29 with the decision that
  stormhook is a Home Assistant app only. Until then it had a password, a one-time setup
  code printed to the log and a signed session cookie, for a stormhook outside Home
  Assistant; all of that is removed. Every form that changes anything still carries a
  CSRF token, checked against an `HttpOnly`, `SameSite=Strict` cookie. The callback and
  health endpoints answer whoever can reach the port; the callback token is its own
  authentication. A `[ui]` table with a password hash, left in a `secrets.toml` from
  before, still loads and is used for nothing.
- **Home Assistant signs people in.** It shows an app's pages through its own proxy,
  which always asks from 172.30.32.2. Everything but `/health` and `/callbacks/` answers
  that address alone, going by the connection and never by a header, so uvicorn's reading
  of proxy headers is off. That holds however stormhook is started: the
  `--home-assistant` flag the app's start script passes is taken and changes nothing. Those
  pages are for Home Assistant's administrators, which is checked twice. The Supervisor
  refuses every request made for anyone else, from 2026.10.2 on, because
  `home-assistant/config.yaml` sets `panel_admin`. stormhook refuses a request from the
  proxy unless its one `X-Remote-User-Groups` header names `system-admin`, which the
  Supervisor sends from 2026.10.4 on, for the owner too. That version is also the first to
  take off such a header a request brought, so the app needs it: with an older one the
  pages open for nobody, and a header made by hand would pass. `config.yaml` can require a
  version of Home Assistant but not of its Supervisor, so `SECURITY.md` and the app's
  `DOCS.md` ask for it. The proxy says in `X-Forwarded-Prefix` which path the pages are
  under; every link, redirect and cookie carries it. That header can be trusted from Home
  Assistant 2026.12 on, which `home-assistant/config.yaml` therefore requires. Home
  Assistant puts `no-referrer` on every page, so a browser posts each form with
  `Origin: null`: there the CSRF token decides, with `Sec-Fetch-Site` where a browser
  sends it. Any other `Origin` still has to be Home Assistant's. The pages may be framed
  by the same site and no other.
- **The app is the published image, started another way.** `home-assistant/Dockerfile`
  adds a start script and the health check. The script begins as root because Home
  Assistant makes `/data` for root, hands it to the service's user and gives root up for
  good. The app asks for
  Home Assistant's own API (`homeassistant_api`), which is an administrator's, for one
  thing: the notifications about its own failures. That was decided on 2026-12-29, and
  before it the app asked for no such access. It reads nothing there. It also asks the
  Supervisor for the MQTT broker, when somebody presses the button for it. Home Assistant
  means to replace the token both use by a socket only root can open, and both would then
  stop, so nothing else may ever depend on it: no poll, no delivery and no failure email
  does. The pages still do not import a blueprint: a link opens Home Assistant's own page
  for that, where somebody confirms it. The app's health check, the
  only one there is, asks only whether the port answers, since a restart for a stale
  source would lose the failure email that reports it. There has to be one: Home
  Assistant waits for a check to pass before it opens the pages, and takes `HEALTHCHECK
  NONE` for one that never does. Settings copied
  from another stormhook are taken in at a start only while nothing is set, without the
  password, the callback address and the MQTT broker, which belong to the other one.
- **The notifications in Home Assistant show what is wrong now.** A source's is worked
  out every five seconds from what the source says, not from its events: one is wanted
  while the source is stale, in the failure email's words, and none once it is read whole
  again or nothing reads it. A source not read since the start and not yet stale is left
  alone, since a notification from before a restart may still be true. Nor is one made
  again for a source that is no longer stale while a part of it is still unread. One alert
  or forecast value that could not be read keeps no notification up, as it does not make
  its source stale. Home Assistant may not keep a notification across its own restart, so
  a stale source's is made again every ten minutes. One about an automation (a failed delivery, a missed callback or one that
  said failed, for a trigger that expects a callback) is made once per event under the
  trigger's id and never dismissed by stormhook, a late success included. The ids are
  `stormhook.<source>.problem` and `stormhook.callback.<trigger id>.problem`, and the
  title is "Stormhook Issue". Home Assistant shows a message as Markdown, so it is
  escaped. What Home Assistant does not take is tried again 30 seconds later, logged once
  by status or error type, and shown on the status page and in `/health` as
  `home_assistant_reached`, which changes neither the status nor the failure email. That
  is null until a notification has been tried, false once Home Assistant has not taken
  one or while the notifier's own rounds fail, and true once it takes one again. A
  notification that cannot be made at all is logged, each one, and given up, so it holds
  up no other; a dismissal that cannot be made is tried again. No poll or delivery waits
  for any of it, and a fault in it never ends polling. The token is never logged.
  Notifications about automations wait in memory, so a restart drops those not yet made,
  with a log line. With no location or contact address nothing is polled, and a notifier
  of the application's own dismisses what Home Assistant still shows about a source.
  Without the token there are no notifications: the log says so at each start, the
  status page says so, no page promises one, and everything else works.
- **Saved secrets are write-only in the UI, but for a target's Webhook ID.** A target URL
  shows masked (scheme, host, port and the last four characters of the webhook id) and the
  SMTP and MQTT passwords not at all. The owner has to be able to paste a Webhook ID into
  another automation, so a button on the target asks for it: a `POST` with the form's token,
  answered with that one id. No page holds it otherwise, not even in
  its source, and nothing logs it. Every other secret can be replaced, never read back.
- **The UI owns the configuration files.** It rewrites `config.toml` and `secrets.toml`
  whole, atomically (write a temporary file, then rename). Hand edits work while
  stormhook is stopped, but comments and layout are not kept across a UI save. Every
  form is checked by the same models that load the files, so the UI cannot save what
  the loader would refuse, and a save starts everything again in the same process:
  the server stops, the files are read again, and a new service and server start, as
  at a real start.
- **A test from the UI** sends the trigger's payload once, with no retries, made up and
  flagged `delivery.test`, to the trigger's target. Its callback token is random and
  held in memory only, so a test touches neither `callbacks.json`, the outbox nor the
  failure email. Its outcome goes in the history, marked as a test.

## Data sensitivity: Level 2

This project handles a record tied to a person: the location it watches is the user's
home. Even where data does not look sensitive, it may become sensitive when combined
with other data, so treat all of it as sensitive.

- Configuration, logs, payloads, request history, screenshots and fixtures taken from
  the author's own running of the software contain that location or the webhook URLs.
  They are personal data. Scrutinise every one before it is published anywhere: the
  repository, an issue, a pull request, a release, documentation, or a paste into
  another service.
- Use invented locations in examples, tests and documentation, never a real home.
  Recorded source data used as a fixture must have its coordinates and place names
  replaced before it is committed.
- The repository is public, history and all: every commit, branch, pull request,
  review comment and CI log can be read by anyone. Write each one as published.
- Real data is shared only after a case by case check of exactly what will be shared.
  Do not decide this alone: ask the author.
- Before adding code, assets or data that somebody else wrote, check that its licence
  allows the use and is compatible with this project's own licence. Keep the notices
  the licence requires, record the source and version, and add nothing whose licence
  or origin is unknown. Public weather data sources have terms of use of their own;
  record them alongside the code that reads each source.

## Dependencies

- Pin every dependency by version and hash.
- Use no third-party release less than seven days old.
- Read any install-time scripts of an unfamiliar package before it is installed.
- Add a dependency with the change that first uses it, not ahead of it.

Three lock files, each naming every package with `==` and a hash for every file the
index publishes for that version. Nothing resolves them, so a new package's own
dependencies are pinned by hand beside it, with a `# via` line under each transitive
pin.

| File | Holds |
| --- | --- |
| `requirements.lock` | what the service imports at run time |
| `requirements-dev.lock` | the test and lint tools, layered with `-r requirements.lock` |
| `requirements-build.lock` | setuptools, so the wheel builds with `--no-build-isolation` |

To move a version, edit the pin, then run `python scripts/lock_hashes.py` over all
three files; `--check` exits 1 if any would change. That script is a byte for byte
copy of `lock-hashes/lock_hashes.py` from `mjaksn/toolshed` at commit `88d47d8`. Do
not edit it here: change it in toolshed and copy it again. ruff skips it for that
reason.

Every runtime dependency must publish a wheel for amd64, arm64 and arm/v7 Linux on
the image's Python, because the image is built for all three and a source build
under emulation is not an option. Check before pinning, with a wheels-only dry run
per platform:

```
pip install --dry-run --ignore-installed --only-binary :all: --target <scratch> \
  --python-version 3.15 --platform manylinux_2_31_armv7l --platform manylinux_2_28_armv7l \
  --platform manylinux_2_17_armv7l --platform manylinux2014_armv7l <every runtime pin>
```

and the same with `aarch64` and `x86_64`. That rules out `uvicorn[standard]`,
anything needing cffi (argon2, cryptography) and shapely.

`tzdata` gives `zoneinfo` its time zone database where the host has none, as on
Windows; the image reads Debian's own first. It is pure data, one wheel for every
platform, with no install-time code, and the forecast's local dates need it.

FastAPI, from 0.165 on, requires `opentelemetry-api` outright, not as an extra. That
is why it is in the runtime lock with nothing in the code using it.

The MQTT client is `paho-mqtt`, the Eclipse Foundation's and the one Home Assistant
uses: pure Python, one wheel for every platform, no dependencies of its own. It is
dual-licensed; stormhook uses it under the BSD 3-Clause licence (EDL 1.0). Its own
reconnecting is off, because it would send what it had queued, by then old, over the
next connection.

The HTTP client is `httpx2`, which trusts the system's certificate store through
`truststore`; the image's `ca-certificates` package is what it reads. httpx2 logs
every request's URL at INFO, and the alerts URL holds the location, so
`stormhook/poller.py` raises its loggers to WARNING. Its exceptions quote the URL
too: log their type, never their text.

## Environment

- Python 3.14 or later. The image runs 3.15 (`python:3.15.2-slim`, pinned by digest); CI
  tests 3.14 and 3.15 on Ubuntu and Windows.
- The service listens on port 5002, which the app's `ingress_port` names.
- Every log line starts with its time and that time's offset from UTC, stormhook's own
  lines and uvicorn's alike (`stormhook/logs.py`). Home Assistant's log viewer shows the
  lines as they are and adds no time. The line stormhook ends with an error on goes
  through the log too (`logs.stop`), not as text to `sys.exit`, which has no time. Only
  `--test-email` answers a person at a terminal, and does that plainly. That module
  loads uvicorn only inside the function that needs it, because the step that gets
  `/data` ready runs as root and must load none of the server.
- Every subpackage must be named in `packages` under `[tool.setuptools]` in
  `pyproject.toml`. The editable install the tests use finds one that is missing, so
  every test passes; only the image, built from a real wheel, fails to start.

Set up a checkout exactly as CI does, so a missing pin fails here rather than there:

```
python -m venv .venv
.venv/Scripts/python -m pip install --require-hashes --only-binary :all: -r requirements-dev.lock -r requirements-build.lock
.venv/Scripts/python -m pip install --no-deps --no-build-isolation -e .
.venv/Scripts/python -m pip check
```

(`.venv/bin/python` on Linux.)

## Commands

Every command here has been run in this checkout on Windows, and the tests, lint, format
and type check in the Linux image too. No test count or run date is kept for those four:
both change with ordinary work, and CI shows the current result.

| Task | Command | Result |
| --- | --- | --- |
| Test | `pytest` | all pass; Windows skips the POSIX file mode, directory sync and email deadline checks, and Linux skips the checks that Windows retries a refused rename and a refused read |
| Lint | `ruff check .` | clean |
| Format | `ruff format --check .` | clean |
| Type check | `mypy stormhook tests` | strict, clean |
| Run | `stormhook` (or `python -m stormhook`) | serves on 127.0.0.1:5002, configuration and saved state in the current directory; `--data-dir` names another. `/health` answers; the pages answer only Home Assistant's proxy, so nothing opens them from a checkout |
| Test email | `stormhook --test-email`, or `docker run --rm --volume stormhook-data:/data stormhook --test-email` | on 2026-12-18, both with `security = "none"` against a stand-in SMTP server (the image's on a Docker network, with the data directory bound to `/data`): sent, exit 0, no address printed |
| Image | `docker build -t stormhook .` then `docker run --restart unless-stopped --publish 5002:5002 --volume stormhook-data:/data stormhook` | before its health check was taken out on 2026-12-29, and not built since: amd64 built, healthy, runs as `stormhook`, `/data` a volume it owns (mode 700); pointed at a live warning, it logged the trigger's `started` |
| arm/v7 image | `docker buildx build --platform linux/arm/v7 --load -t stormhook:armv7 .` | on 3.15, built under emulation from wheels alone (only stormhook itself was built), under three minutes; it started, answered `/health`, ran as `stormhook` and reached the NWS API over HTTPS |
| Home Assistant app | `docker build --build-arg STORMHOOK=stormhook --build-arg BUILD_VERSION=latest -t stormhook-home-assistant home-assistant`, after the image | on 2026-12-27, run as Home Assistant runs it (its network, a `/data` made by root, without the four capabilities it is about to stop giving): stormhook ran as its own user with none, its pages worked through Home Assistant 2026.12.3's own proxy code, and it stopped with exit code 0 |

CI runs the same, and adds Python 3.15 on Windows, which is not run locally: lint, the
test matrix on Ubuntu and Windows, the image and Home Assistant app probes, and a
rehearsal of the release's image builds with nothing pushed, all summarised by one job
named `gate`, which is the only check the ruleset on `main` should require.

A release is cut by bumping the version in `pyproject.toml` and
`stormhook/__init__.py` together, adding its entry to `CHANGELOG.md` as
`## VERSION - DATE`, merging that, and then tagging the commit that landed on main
`v` and the version and pushing the tag (`git tag v0.2.0 <sha>`, then
`git push origin v0.2.0`). Tag with git, not from the releases page: the workflow
creates the GitHub release itself and fails if one already exists. The tag runs
`.github/workflows/release.yml`, which refuses a tag that is not on main or does not
match both version strings, builds the image for amd64, arm64 and arm/v7 through
`mjaksn/workflows` and pushes it to `ghcr.io/mjaksn/stormhook` as the version, as
MAJOR.MINOR and as `latest`, checks that the pushed image starts and
reports that version, and then creates the GitHub release with that version's
`CHANGELOG.md` section as its notes. It also builds the Home Assistant app on that image,
for amd64 and arm64, and pushes it to `ghcr.io/mjaksn/stormhook-home-assistant` with the
same tags; the release page does not wait for that. Nothing goes to PyPI or Docker Hub:
0.3.0 was the last release there. CI rehearses both image builds on every pull request,
so the release path is exercised before a tag needs it.

The Home Assistant app has the version of the image inside it, named in
`home-assistant/config.yaml`. Home Assistant offers whatever version that file on main
names, and pulls the image with that tag, so it moves in a pull request of its own after
the image is out.

`repository.yaml` at the root is what lets Home Assistant list the app. The image has to
stay a public package on GHCR, or Home Assistant cannot pull it.

For Python packages, Dependabot reads `pyproject.toml` and not the `.lock` files, so it
proposes bumps for the direct runtime dependencies only. It also proposes bumps for the
actions and the base image. The dev tools and every transitive pin move by hand, and a
Dependabot bump of a Python package needs `scripts/lock_hashes.py` run in the same pull
request. `httpx2` pins `httpcore2` exactly, so a bump of one moves both pins in the same
pull request.

## Testing

Tests live in `tests/`, most of them named for the module or source they cover. pytest
runs with warnings as errors. What holds for every test, a new one included:

- **No test leaves this machine.** Weather responses are built in the test from invented
  values in the shape of a live one, and served through httpx2's `MockTransport`.
  Deliveries go to a stand-in receiver the same way. The few tests that use a real
  server, uvicorn or a stand-in SMTP one, run it on localhost.
- **Every value is invented**: example.com hosts, made-up webhook ids, and a public place
  rather than a home. Configuration is written into `tmp_path`.
- **Nothing private gets out, and tests check that.** No secret reaches an error message,
  a `repr` or `config.toml`. No coordinates, contact address, API URL, target URL,
  callback token or exception text reaches the log. No email names a place, an address or
  a URL. No trace of the configured point survives masking. A new log line, error or
  email gets the same check.
- **Time is injected, not waited for.** Clocks and sleeps are passed in, so retries take
  no time. Where a test must act before a timeout, give it a long timeout and move the
  event loop's clock past it: a short real one can pass first on a slow CI runner.
- **A new alert rule gets a shape or a property** in `tests/test_tracking_properties.py`,
  not only a hand-built scenario. That file walks every short sequence of responses drawn
  from a set of invented feature shapes and checks, after each poll, what must hold
  whatever the feed did. A random sample also runs through the real poller, so the walk
  cannot drift from it.
- **`python -m stormhook` runs as a subprocess only where it exits before serving**, as
  with a bad `--data-dir` or an invalid file. The later exit paths run `main` in the test
  process with a stand-in for `uvicorn.Server`.
- **The version is held in step by one test**, across `pyproject.toml`,
  `stormhook.__version__` and `stormhook --version`. Nothing else does that.
- **Async tests use anyio's pytest plugin**, which comes with anyio.

## Secrets in code

Three pydantic behaviours each leak or destroy a secret, and each has a test:

- `model_dump(mode="json")` turns every `SecretStr` into asterisks. Saving that would
  overwrite the real secret, so `config.save` dumps in python mode and unwraps them.
- The text of a `ValidationError` includes the offending input. Never show one; build
  the message from `errors(include_input=False)`, as `config._validate` does for
  `config.ConfigError`.
- Its URL types normalise, adding a trailing slash, so URLs stay plain strings checked
  by hand.

## Out of bounds

- Do not push, open or edit pull requests or issues, or take any other action that
  changes something or sends files outside this machine, without explicit permission.
- Do not commit a real location, a webhook URL, an API key or a captured payload.
