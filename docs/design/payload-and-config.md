# Payload and configuration

Status: **built, and released in 0.1.0.** The design was decided on 2026-12-04 and the
days listed at the end. Built: the configuration model in Configuration, whose two files
are loaded and checked at start (`stormhook/config.py`) and written by the settings UI
(`stormhook/ui/`); the `item` for `nws.alerts`, with its identity and ending rules and
the alert state files (`stormhook/sources/nws_alerts.py`, `stormhook/tracking.py`,
`stormhook/poller.py`); the payload around it with the delivery rules
(`stormhook/delivery.py`); the callback (`stormhook/callbacks.py`); the failure email
(`stormhook/mail.py`); the `item` for `nws.forecast`, with its gridpoint reader and
state file (`stormhook/sources/nws_forecast.py`, `stormhook/forecast_poller.py`); the
`item` for `spc.outlook`, categorical and probabilistic
(`stormhook/sources/spc_outlook.py`, `stormhook/spc_poller.py`); and the `item` for
`spc.md` (`stormhook/sources/spc_md.py`, `stormhook/md_poller.py`). Of the settings,
only `speed` and `length` in `[units]` are not acted on yet.

This document turns the decisions in `AGENTS.md` and the findings in `docs/research/`
into a concrete payload schema and configuration model. The decisions it rests on are
listed at the end. Before 1.0 a minor version may still change the configuration or the
payload, and `CHANGELOG.md` says how.

## The model in one paragraph

A **source** (NWS alerts, NWS forecast, SPC outlook, SPC mesoscale discussion) turns
what it fetches into **items**, each with a stable identity. A **trigger** is a
condition on one source's items. Whenever the condition becomes true for an item, the
trigger **starts** for it; while it stays true and the item changes, it **updates**;
when it stops being true, or the item disappears, it **ends**. Each transition the
trigger is configured to report becomes one **delivery**: a JSON payload sent to the
trigger's one **target**. A trigger that expects a **callback** waits for the receiving
automation to report that each delivery was handled successfully.

A trigger on the forecast or on an outlook can be given more conditions of its own kind,
under `or`. An item that meets any one of them meets the trigger's condition. Nothing
else about the model changes: each item still starts, updates and ends on its own.

### One shape for both kinds of trigger

There are two kinds of behaviour to cover: following a state (a warning in effect) and
firing once when a threshold is crossed (tomorrow's outlook reaching Enhanced). Both are
one shape, a condition with three transitions, and each trigger chooses which
transitions it reports:

| Trigger | Reports | Behaves as |
| --- | --- | --- |
| Tornado warning covers the point | started, updated, ended | follows the state |
| Tomorrow's outlook Enhanced or higher | started | fires once when crossed |
| Tomorrow's outlook Enhanced or higher | started, ended | fires when crossed, and again if it is downgraded below |

One engine, one payload shape, and the threshold trigger gains a useful option (tell me
when the risk goes away, so the reminders can stop) for nothing.

## The payload

Every delivery is a `POST` with `Content-Type: application/json` (Home Assistant fills
`trigger.json` only for a JSON content type). The body:

```json
{
  "schema": "stormhook.delivery/1",
  "delivery": {
    "id": "dlv_6Jx3TqkV9Rz2mWbN4cA8",
    "attempt": 1,
    "sent_at": "2026-12-04T21:43:09Z",
    "test": false,
    "callback": {
      "url": "http://192.0.2.10:5002/callbacks/cb_q8Lr2...",
      "mqtt_topic": "stormhook/callback/cb_q8Lr2...",
      "expires_at": "2026-12-04T21:48:09Z"
    }
  },
  "trigger": {
    "id": "tornado-warning",
    "name": "Tornado warning at home"
  },
  "transition": "started",
  "item": {
    "source": "nws.alerts",
    "id": "KSHV.TO.W.0060.2026",
    "...": "source-specific fields, below"
  }
}
```

| Field | Meaning |
| --- | --- |
| `schema` | Name and major version of this format. A change that could break a receiver bumps the number; adding a field does not. |
| `delivery.id` | Unique per delivery and **the same on every retry of it**, so it is the idempotency key. |
| `delivery.attempt` | 1 on the first send, counting up on retries. |
| `delivery.test` | `true` for a test sent from the UI. A receiver should do something visible but harmless. |
| `delivery.callback` | `null` unless the trigger expects a callback. `url` and `mqtt_topic` are two ways to make the same one call, each `null` while it is not set up. Where a `url` is set, `mqtt_topic` is also `null` once stormhook has not been able to listen to the broker for two minutes. Both hold a single-use token and are secrets; `expires_at` is when stormhook stops waiting and sends the failure email. A callback after that is still accepted and recorded as late. See "The callback" below. |
| `trigger` | Which trigger fired. `id` is stable and safe to branch on in an automation; `name` is for people, and can change. |
| `transition` | `started`, `updated` or `ended`. |
| `item` | The thing the trigger is about, as of this delivery. `item.source` says which of the shapes below it has. |

Deliberately absent: the configured latitude and longitude. The receiver already knows
where home is, and leaving coordinates out keeps them out of every log and history the
receiver keeps.

Every timestamp is UTC in ISO 8601 with a `Z`. Where a calendar date matters, an item
also carries a `local_date` in the location's time zone.

### `item` for `nws.alerts`

```json
{
  "source": "nws.alerts",
  "id": "KSHV.TO.W.0060.2026",
  "event": "Tornado Warning",
  "significance": "warning",
  "headline": "Tornado Warning issued December 3 at 3:43PM CST until December 3 at 4:30PM CST by NWS Shreveport LA",
  "severity": "Extreme",
  "urgency": "Immediate",
  "certainty": "Observed",
  "issued_at": "2026-12-03T21:43:00Z",
  "expires_at": "2026-12-03T22:30:00Z",
  "ends_at": "2026-12-03T22:30:00Z",
  "office": "KSHV",
  "area": "De Soto, LA; Sabine, LA",
  "description": "...",
  "instruction": "...",
  "tags": {
    "tornado_detection": "RADAR INDICATED",
    "max_hail_size_in": 1.0,
    "max_wind_gust_mph": null
  },
  "vtec_action": "CON",
  "message_id": "urn:oid:2.49.0.1.840.0....001.1",
  "url": "https://api.weather.gov/alerts/urn:oid:..."
}
```

- `id` is the VTEC office, phenomena, significance and event number, plus the year,
  which is what stays the same across a warning's updates. The year is the one the event
  was first issued in, which is the year its number belongs to, even when it begins in
  the next: for a `NEW` message, the year it was sent, or the year the event begins if
  that is earlier. Any later message takes the year of the tracked event whose message
  it names in `references` or in the `expiredReferences` parameter; failing that, of the
  one tracked event with that number from a year in which a message it names was sent,
  which covers a missed message in the chain; failing both, the year a `NEW` message
  would get, or the earliest year in which a message it names was sent if that is
  earlier, which covers a December event first seen in January with nothing tracked.
  That last step is taken only for a message carrying one event, since what a message
  names is not tied to one of several. A tracked event from another year is never
  assumed without such a reference, so a missed new event is not hidden as an update of
  last year's. Experimental VTEC (class `E` or `X`) is read as operational VTEC is,
  since its content is real and it shares the same event numbers. A product without VTEC
  (a Special Weather Statement), or with VTEC in a form stormhook does not read, uses
  its message id and ends at `expires_at`; one whose CAP message type is `Cancel`, or
  whose VTEC marks it a test product (class `T`), is not an item at all.
- `significance` is `warning`, `watch`, `advisory` or `statement`, from the VTEC
  significance letter, and `null` for a product without VTEC or with any other
  letter.
- `ends_at` can be `null` (some flood warnings run "until further notice"). Such an
  event lasts while the feed lists it, not until its message's `expires_at`. It is the
  alert's `ends`, or the end time in its VTEC string if the alert gives none. For a
  message carrying more than one live event, where the alert's `ends` may belong to
  another of them, it is the end time in the item's own VTEC string, or `null` if that
  states none; the alert's `ends` is kept only when that string's end cannot be read.
- `tags` normalises the NWS `parameters` that matter for decisions into typed values;
  any it does not carry are `null`.
- On `ended`, the item is the last version stormhook saw. The NWS gives no reliable
  cancellation message in the active feed, so an item ends with `"end_reason":
  "expired"` as soon as its own end time passes (`ends_at`, or `expires_at` for a
  product without VTEC), including when the first update stormhook sees has already
  moved the end into the past, in which case that update is the item, even while the
  feed still lists an older message of the event as in force, unless stormhook already
  holds a version sent at the same time as that update or after it: the older message is
  then judged against the version held, which ends only by its own end time or a message
  sent after it (a later version means the response is behind, and a segment sent with
  the update says nothing about another); and with `"gone"` once two good responses in a
  row have left it out. One response is not enough: a copy that is briefly behind would
  otherwise end a live warning and start it again a poll later. An older message of an
  event does not outrank the end time of a later one: once that has passed, the older
  message does not start the event again however long it stays listed, and a tracked
  event ends when a response lists only the older message. "Older" and "later" are by
  sent time alone: segments of one product are sent together, and one of them ending
  says nothing about another. A response holding an alert stormhook cannot read does not
  end anything as `"gone"`, nor a VTEC event as `"expired"`, whether on the end time
  stormhook last saw or on a later message of its own that is over, since the unreadable
  one may be the alert's latest update and may have extended it, until ten such
  responses in a row (about five minutes) have counted against the alert; one malformed
  alert that stays in the feed cannot keep every other alert in force for ever. While
  such an ending waits on a later message of the alert's own, stormhook remembers that
  message, across a restart too, and counts it as listed again in every response until
  the alert ends, or until a message of its own still in force, sent at the same time or
  later, updates it: a response that is behind cannot roll the alert forward to an older
  message, nor another alert listing it keep it in force, and the next complete response
  that lists no such message ends it. A tracked event the response lists inside another
  alert's message counts as present while the end that message gives it is still to
  come, even past the end time on the copy tracked, since that message may have extended
  it, even when that alert's own event is over, and even when the response also lists an
  older message of the event's own. Once the end it gives has passed, it no longer
  counts. Whatever end it gives, a later message of the event's own that is over, listed
  or waited on, outranks it.
- The same guard against a copy that is behind covers the other two transitions. An
  `updated` needs a message newer than the one tracked; an older one is ignored rather
  than rolling the alert back. Of two segments sent together that both cover the point,
  the item is the one that ends later, and a tracked segment gives way to it with one
  `updated`. An alert that has ended and is listed again with the same or an older
  message starts again only once two good responses in a row list it, as the version
  that ended if that is newer than the message listed, and an older message not at all
  once the end time of the version that ended has passed. stormhook remembers what has
  ended for a day, or until its message expires if that is later, and for as long as
  such an older message goes on being listed, in force or over itself. A later message
  that is over is remembered the same way for an event stormhook was not tracking, and
  for as long as it or an older message of the event is listed, so an older message
  cannot start an event its own later word has ended.
- An `ended` a trigger sends because it stopped reporting an alert still in force
  carries `"end_reason": "trigger_changed"`, and the item as last seen; see the delivery
  rules below.
- An alert the feed lists but stormhook cannot read is left out and logged by error
  type, so one malformed alert cannot hide the others.
- A message naming more than one live VTEC event (none had in a national snapshot on
  2026-12-05) is the item for the event its name describes, by significance and then
  phenomena ("Winter Storm Warning" is WS.W), chosen the same way whatever order the
  events are listed in. The others are left out and logged by full identity, year
  included, since the message's event name, headline and text describe only that one.

### `item` for `spc.outlook`

```json
{
  "source": "spc.outlook",
  "id": "categorical/2026-12-05T12:00Z",
  "product": "categorical",
  "local_date": "2026-12-05",
  "valid_from": "2026-12-05T12:00:00Z",
  "valid_to": "2026-12-06T12:00:00Z",
  "outlook_day": 2,
  "issued_at": "2026-12-04T17:11:00Z",
  "category": { "label": "ENH", "level": 3, "name": "Enhanced Risk" },
  "previous_category": { "label": "SLGT", "level": 2, "name": "Slight Risk" },
  "url": "https://www.spc.noaa.gov/products/outlook/day2otlk.html"
}
```

- `id` is the product and the period's start, so the same day keeps one identity as it
  moves from the Day 3 file through Day 2 to the Day 1 updates. `outlook_day` says which
  file this version came from.
- `category.level` is the familiar 1 to 5 ladder (TSTM is 0), not SPC's internal DN
  value, which a receiver should never need.
- For the probabilistic products, `id` starts with the hazard instead
  (`tornado/2026-12-05T12:00Z`), and `category` is replaced by
  `"probability": { "percent": 15, "conditional_intensity": "CIG1" }`. There is no
  `previous_category` counterpart; a receiver that wants the change keeps its own
  history. `conditional_intensity` is `null` outside every conditional intensity
  group, the hatched areas on SPC's maps.
- Only Days 1 and 2 have tornado, wind and hail probabilities; Day 3 has only a
  combined severe probability. "Tomorrow" sits in the Day 3 file for about an hour
  after local midnight, until the Day 2 outlook is issued, so for that hour a
  probability trigger on tomorrow has nothing to read. Its state holds: nothing starts
  or ends until the Day 2 outlook arrives.
- A hazard's percent is read from its layered probability file and its group from its
  intensity file (`day{1,2}otlk_torn` and `day{1,2}otlk_cigtorn`, and likewise for wind
  and hail), fetched only for the hazards an enabled trigger reads or one has started.
  The two files are written separately, so they are read together only once they agree
  on the issue time; until then that day keeps what it held, and so does Day 2 when it
  is Day 1's files that disagree, since Day 1 is read first. A fetch that fails leaves
  both days as held, since a hazard's files are all fetched before any is read. A hazard
  whose files fail or keep disagreeing holds up neither the categorical outlook nor the
  other hazards, and makes the source stale only once it has gone longer than
  `spc_outlook_minutes` without a good read. The log and the email then name the
  hazard's probabilities as what went unread, since the outlook itself was still
  fetched. What is unread is asked again at every check while the source is stale, and
  logged and emailed again when the answer names something it did not at the check
  before: another hazard, the outlook as a whole, one of them a second time, which takes
  it going unread for longer than the limit again, or a hazard still unread once the
  outlook is fetched again. One hazard of several being read again is not reported while
  the source is still stale. So the latest email never names less than is unread. The
  all-clear then says that no hazard's probabilities are overdue any more, which claims
  no read, since a hazard also stops being overdue when no trigger reads it any more;
  and it says when everything was last read, not when the last poll was. Until its files
  are read again, a start for it saved before a restart is not sent; one already being
  tried again still goes. Outside every area the percent is 0 and the group `null`. An
  update is a new percent or group.
- `previous_category` is `null` the first time the period is seen, and the category
  before the last change after that; a newer issue with the same category keeps it.
- `category` is `null` where the point is in no risk area, not even general
  thunderstorms.

A categorical trigger starts for the period of its `day`, counted from the local date at
the point (its time zone from the NWS API's `/points`, looked up daily), once the
category there is at least `at_least`. It updates when a later issue changes the
category and it is still at least that, and ends with `"end_reason":
"forecast_changed"` when a later issue lowers it below, with `"expired"` at 12Z when the
period is over, or with `"trigger_changed"`, which includes a trigger moved to another
day: that ends the old day's period and starts the new day's. The day is checked only
to start: once started, tomorrow's risk is not ended at local midnight when it becomes
today's, so a receiver's reminders run until the weather is over. The Day 1, 2 and 3
files are polled every 5 minutes with `If-None-Match` and `If-Modified-Since`; of two
copies of one period, the later issue is the one taken, and an issue older than the one
held, from a cache that is behind, is ignored. A file that cannot be fetched or read
fails the poll and changes nothing, and so does a risk category whose area is missing,
or an area whose category cannot be read at all (no label and no number for it), either
of which would otherwise look like a downgrade. A category that is read but not known,
as one the SPC adds later would be, is left out. A failed daily time zone lookup keeps
the zone already known. The state file is `spc-outlook.json`, with `spc-outlook.point`
beside it.

A trigger pointed at another target while it follows a period ends it at the old target
with `"trigger_changed"` and starts it at the new one, even after local midnight, when
the period is no longer the one its `day` names: the trigger is still following it, so
the new target hears of it. A trigger added or enabled then does not start that period.

### `item` for `spc.md`

```json
{
  "source": "spc.md",
  "id": "2026-2484",
  "number": 2484,
  "concerning": "Tornado Watch 707",
  "valid_from": "2026-12-04T00:21:00Z",
  "valid_to": "2026-12-04T01:45:00Z",
  "watch_probability_percent": 40,
  "url": "https://www.spc.noaa.gov/products/md/md2484.html"
}
```

`watch_probability_percent` is `null` when the discussion gives none, which includes
one about an existing watch.

The SPC publishes no GeoJSON for discussions, so they are read from their product text,
AWIPS id `SWOMCD`, which the NWS API lists under product type `SWO` and location `MCD`,
at `/products/types/SWO/locations/MCD`, and serves at `/products/{id}`: the list every 2
minutes, and each recent discussion's text once. The area is the text's `LAT...LON`
block (`LLLLOOOO`, with the leading 1 of a longitude of 100 W or more left off), the
window its `Valid DDHHMMZ - DDHHMMZ` line, and the watch probability its
`Probability of Watch Issuance...NN percent` line. The research round did not confirm
that line's exact wording, a longitude west of 100 W or the list's address live, so all
three want checking against the live API before this is relied on. Texts are fetched
four at a time, so a slow one holds up only its own slot. A text that fails to fetch is
logged once and tried again at the next poll, without holding up the rest; one that
fails for longer than `spc_md_minutes` makes the source stale. One that cannot be read
is logged once and not fetched again, and it makes the source stale in the same way,
since it may cover the point, until it is more than 12 hours old and would no longer be
fetched. The log and the email then say that a discussion's text could not be fetched or
read, since the list itself was still fetched. A discussion whose area holds the point
starts, and ends as `expired` when its window closes. A corrected discussion is a new
product under the same number, and the newest one decides: a correction that changes the
discussion is an `updated`, one that moves its area off the point ends it as `gone`, one
that lowers its watch probability below a trigger's minimum ends it for that trigger
with `forecast_changed`, and the window it gives is the one the discussion expires by,
so a correction can keep it open past the end first given. A correction whose text could
not be fetched until that end had passed comes after the discussion has ended as
`expired`; if its window is still open, the discussion starts again for the rest of it.
The newest one stays the one that decides across a restart, even before its text is
fetched again: the state file, `spc-md.json`, keeps when the newest product read for
each discussion was issued, whether it covers the point or not. A `started` saved before
a restart and not yet sent waits until the discussion's newest text has been read again,
since a correction may have moved it off the point meanwhile.

### `item` for `nws.forecast`

```json
{
  "source": "nws.forecast",
  "id": "min_temperature/2026-12-05",
  "metric": "min_temperature",
  "value": 27,
  "unit": "F",
  "valid_from": "2026-12-05T01:00:00Z",
  "valid_to": "2026-12-05T15:00:00Z",
  "local_date": "2026-12-05",
  "forecast_updated_at": "2026-12-04T19:02:11Z"
}
```

A forecast item is one low or high in the point's raw gridpoint forecast
(`minTemperature` and `maxTemperature`), over the range the forecast gives it: a night's
low from evening to morning, a day's high from morning to evening. Two freezing nights
are two items, each starting on its own.

- `id` is the metric and `local_date`, the date in the point's time zone (from
  `/points`) of the middle of the range, so a night's low takes the date of the morning
  it ends on. Two values of one metric centred on the same date are one item, the more
  extreme of the two.
- `value` is a whole degree, rounded as the NWS shows it (halves up), in the
  trigger's own `unit` if it names one, or the default from `[units]` if not. The
  settings pages always save one, with the default picked for a new trigger.
- `valid_from` and `valid_to` are the range, in place of a single time: the gridpoint
  gives no moment for a low or high.
- No `url`: the gridpoint's names the home's grid cell, about 2.5 km across, and would
  go wherever the receiver logs payloads.

A trigger's condition holds while the item's value is strictly past its threshold
(`below = 32` is 31 or lower) and its range overlaps the next `within_hours`. So
"freezing in the next 24 hours" starts when the window reaches a forecast low below
the threshold, or a later forecast brings one below it; updates when the whole-degree
value it reports changes, not on every refresh of the forecast; and ends with
`"end_reason": "expired"` once the range has passed, with `"forecast_changed"` if a later
forecast lifts the value back past the threshold or moves the range out of the window,
even one that also extends a range the poll comes after, or with `"trigger_changed"` as
for alerts, which includes a new threshold, metric, window or unit. A trigger given
another unit ends what it started and starts it again in the new one. A value the
forecast drops before its range ends is kept until then; a range the forecast moves
later keeps the item going; and an item whose range has passed is not started again for
a day after, so a night that is over never gives a second alarm. A forecast that
crosses the threshold back and forth before the night does give a start each time it
crosses back past it, with a `forecast_changed` end between. A copy of the gridpoint
older than the forecast held, as a cache can serve, is ignored. A `started` refused
until its range has ended is still sent on its next try, and its `ended` follows it, if
the trigger reports `ended` and that try comes before the next poll; once a poll has
queued its `ended`, the two are dropped together, as for an alert. Where the trigger
reports no `ended`, the late `started` is dropped: nothing would follow it, and alone it
would be an alarm for a night that is over.

A value below -68 °C or above 60 °C, about -90 and 140 °F, is left out like one that
cannot be read. Nowhere the NWS forecasts has been as cold or as hot, and the gridpoint has
given -100 °F as a night's low beside a high of 62 °F, which looks like what stands there for no
value. So it starts no trigger, and does not take the place of a real value held for the
same night, which goes on as it was. Versions up to 0.2.0 took it for the low: an item one of
them held with such a value, and what a trigger started for it, ends with
`forecast_changed` at the first good poll, unless that brings the real value.

A forecast with no low that can be read, or no high, while an enabled trigger reads
that one, fails the poll and changes nothing: the gridpoint always carries a week of
each, and an empty one taken as a good fetch would look exactly like mild weather. It
counts towards staleness like any other failed fetch.

The point is looked up at the first poll, again daily, and again when the gridpoint
answers 301 or 404; the gridpoint is fetched every 15 minutes with `If-Modified-Since`,
and a 304 counts as a good fetch. Neither URL is logged. The state file,
`nws-forecast.json`, holds the items, those recently ended, the deliveries not yet made,
what each trigger has started, and when the newest forecast taken was updated: an item
the forecast no longer lists may have been kept from another cell, whose time may be the
later, so that time cannot be worked out from the items. `nws-forecast.point` holds the
point the state was kept for and, on a second line, the grid cell whose forecast it
holds; both files are owner-only, and the cell is written nowhere else. With it, a
forecast from another cell is read though it is the older of the two, whether the point
moved cell while stormhook ran or while it was stopped; without it, the new cell's
forecast would be taken for a stale copy until its office issued a newer one. Both files
also carry the same random mark for that cell, in the point file on a third line, so
that after a restart stormhook can tell whether the two were saved for the same cell.
The forecast is polled only while an enabled trigger reads it, or until it has finished
what the state file holds for a trigger disabled or removed while stormhook was stopped,
so that trigger still ends what it started, and has saved that it did. Then it stops
fetching, and no longer counts towards `/health` or the staleness email.

## The callback

Every delivery from a trigger with `expect_callback` carries one, except the `ended` it
sends with `trigger_changed` when it is disabled or pointed at another target. The
automation answers with `POST {callback.url}`, and the body says how it went:

| Body | Means |
| --- | --- |
| none, or `{"status": "succeeded"}` | The automation ran and, as far as it can tell, everything in it succeeded. |
| `{"status": "failed", "reason": "..."}` | The automation ran and found that something it relied on failed. `reason` is optional, plain text, kept to its first 500 characters. |

With an MQTT broker set, the automation can publish the same JSON to
`callback.mqtt_topic` instead, which is `<topic>/callback/` and the token. An empty message
says nothing there, so `{"status": "succeeded"}` has to be written out. Publish it with
QoS 1 and retained: the broker then keeps it for a stormhook that is starting again just
then, and stormhook clears it once it has it. One call is enough, whichever way it comes,
and a second finds the token used up. Messages for one token are read in the order they
came, so one that cannot be read does not take the place of one before it that can.
stormhook takes them as they come, whether or not its sensors can be published.

A broker may refuse to send them to stormhook's login. Mosquitto does not say so: it agrees to
a topic its access list keeps from the login, and passes nothing on. So stormhook also
publishes a message to `<topic>/callback/check` on each connection, which the broker does not
keep. If that does not come back, the log and the status page say so, the sensors go on, and
`mqtt_topic` is left out where a `url` is set.

A receiver given both ways uses the topic first, as the blueprints do. So where a `url` is
set, stormhook leaves `mqtt_topic` out once it has not been able to listen to the broker for
two minutes: a callback published where nobody listens is lost, and the `url` still works.
With no `url` the topic always goes, since the broker keeps the callback until stormhook is
back. At a start, a source with a callback still due waits up to five seconds before its
first poll for what the broker kept, so that a saved delivery whose callback came meanwhile
is not sent again.

Silence until the timeout is a failure too. An explicit `failed` is optional: it only
makes a known failure immediate and says why. The failure email goes out at once and
carries the reason, as plain text, never rendered as markup.

stormhook answers a `POST` as below. Over MQTT nothing can be answered, so what would be a
404 or a 422 goes in its log, without the token:

| Status | When |
| --- | --- |
| 204 | Accepted, in time or late. The token is used up. |
| 404 | No such token, it was already used, or it came more than 24 hours after the timeout. |
| 422 | A body stormhook cannot read. The token is not used up, so a corrected call still counts. |

After the timeout, the failure email has already gone. A late `succeeded` is recorded as
late and sends the all-clear; a late `failed` is recorded and sends a short follow-up
carrying the reason. A late callback is taken for 24 hours after the timeout; after that
its token answers 404, as a used one does.

The token is derived from `delivery.id` with a key stormhook keeps in `callback.key`, so
every try of one delivery carries the same token, and a callback for a try whose answer
was lost still counts. Each try's `expires_at` is that try's `sent_at` plus
`callbacks.timeout_seconds`, both by the time sources are judged by, and the timeout
runs from the try that was answered. A callback that comes while the delivery is still
being tried stops the tries: sending again could run the automation twice. It stays on
disk until the outbox is saved without the delivery, so a restart in between does not
send it either. What is awaited is kept in `callbacks.json`, so a restart neither
forgets a wait nor turns away its callback, and one whose timeout passed while stormhook
was stopped is emailed at the first good poll, by the time sources are judged by. If the
outbox itself was lost, by a changed location or a state file that could not be read, a
try that was under way is still waited for, and its miss says it is not known whether
the receiver answered. Within a run every deadline counts on the monotonic clock, so NTP
putting the clock right moves none of them. A `base_url` ending in `/` gives the same
URL as one without. The token is never logged, and uvicorn's access log shows a
callback's path as `/callbacks/[redacted]`.

A minimal Home Assistant automation, for illustration only (check the syntax against
the Home Assistant version in use):

```yaml
rest_command:
  stormhook_confirm:
    url: "{{ url }}"
    method: post

automation:
  - alias: Tornado warning from stormhook
    triggers:
      - trigger: webhook
        webhook_id: !secret stormhook_tornado_webhook
        allowed_methods: [POST]
        local_only: true
    actions:
      # ... first, whatever the automation is for. Check the result of anything
      # whose failure matters, such as a third-party notification service's
      # response, and stop if it failed.
      - if: "{{ trigger.json.delivery.callback is not none }}"
        then:
          - action: rest_command.stormhook_confirm
            data:
              url: "{{ trigger.json.delivery.callback.url }}"
```

With a broker, the last action can publish the callback instead. It publishes only to a
topic in stormhook's own shape, here under the default `stormhook`: the request names the topic, so
whoever knows the webhook id could otherwise have Home Assistant publish anywhere on its
broker.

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

The `else`, and with it the `rest_command`, is for a `base_url` set beside the broker, as
the Home Assistant app always has: a request has only the `url` while stormhook has not
been able to listen to the broker for two minutes. Without a `base_url` it can go.

To report a failure explicitly, publish `{"status": "failed", "reason": "..."}` there, or
give the `rest_command` it as a JSON payload, from the branch that detected the failure,
then stop.

The callback is the automation's last action and means it ran and, as far as it can
tell, everything in it succeeded. Two things make that work in Home Assistant:

- An action that raises an error stops the automation by default, so the callback is
  never reached and the missing callback reports the failure. An action marked
  `continue_on_error: true` defeats this, and should not be used before the callback
  on anything that matters.
- Some services report success without having delivered anything. Where an action
  returns a response (`response_variable`), the automation should check it before
  calling back. stormhook can only take the callback at its word.

`callbacks.timeout_seconds` has to cover the automation's whole run, including any
delays or retries inside it.

## The failure email

stormhook emails its owner only about its own health, through the SMTP server in
`[email]`, to the `to` address in `secrets.toml`. It reports:

- a source not fetched and read whole for longer than its `[staleness]` limit, naming
  the part that went unread where the rest was fetched, then again each time another
  part, or the whole source, goes unread while it is stale, or the source is fetched
  again with a part still unread, and an all-clear once it is current again;
- a delivery to a callback-expecting trigger's target that could not be made after its
  retries, a callback that did not come in time or reported a failure, and a callback
  that came late.

An email goes a minute after the first event and carries every event in that minute,
oldest first, so an outage is one email. It is plain text, with each event's time in
UTC, and never carries the location, a target URL, a callback token or the contact
address. A send that fails is tried again after one minute and after five more; one that
still fails is logged by its error's type and counted in `/health` as `failed_emails`.
The all-clear says when the last good fetch before the source went stale was, since an
outage that took the source out of reach may have kept the stale email from going.
Reports wait in memory, so a restart drops those not yet sent, with a log line.
Staleness is checked after each poll, and besides that every 30 seconds for NWS alerts
and every 60 for the other sources, so a poll that hangs is still reported.
`stormhook --test-email` sends one test email with the saved settings, says whether it
worked, and exits; **Send a test email** on the settings page does the same in the
background. With `security = "none"` and a login, stormhook warns at start that the
password would be sent unencrypted. `username` and `password` are set together or not at
all; one alone is refused at start, since it would skip the login without saying so.

## Delivery rules

- **Retries** happen only when the request itself fails: connection refused, timeout, or
  a 5xx, 408 or 429. Three attempts: at once, then after 30 seconds and after 90 more.
  Any other 4xx is a configuration error and is not retried; a 405 or 400 from Home
  Assistant means a wrong method or a proxy misconfiguration.
- **A 2xx means only "the receiver answered".** Without a callback, that is all
  stormhook ever claims.
- **Order** is kept per item, trigger and target: an `updated` is never sent before its
  `started`, and nothing of a run is sent after its `ended`. An item can start again
  after it ended, which begins a new run. Each item, trigger and target goes at its own
  pace, so a target that does not answer holds up no other, not even the new target of a
  trigger pointed elsewhere.
- **A trigger starts for an alert when it first matches it**, including an alert already
  in force when the trigger is added, enabled or given another target, and it sends
  `ended` only for an alert it started, to the target it started it at. A trigger that
  stops reporting an alert still in force (pointed at another target, disabled, removed,
  no longer watching the event, or the alert updated into an event it does not watch)
  sends that target `ended` with `"end_reason": "trigger_changed"`, so the receiver can
  stand down, if the trigger reported both `started` and `ended` when it started the
  alert: a receiver that hears only ends would take one for the all-clear. stormhook
  remembers a removed trigger's name and what it reported for this. A saved `started` or
  `updated` is dropped once the trigger no longer reports the alert to that target, or
  no longer reports that transition, or has started the item again since with no `ended`
  between the two, as one that reports only `started` does when its day or unit is
  changed. A `started` that fails does not stop the `updated` and `ended` after it.
- **After a restart** stormhook reconciles rather than replays: items that vanished
  while it was down get their `ended`, items that appeared get their `started`, and
  nothing whose outcome was saved is sent again. A delivery is saved in its source's
  state file (`nws-alerts.json` for NWS alerts) before its first request, by target id
  and never by URL, so one a restart interrupted is sent again with the same
  `delivery.id`; a receiver may get it twice, and the id is how it can tell. One made
  while the state cannot be saved goes out anyway, and may be sent again under a new id
  after a restart. After a restart, saved deliveries wait for the first good poll, which
  judges the alerts by a clock that can be trusted. A `started` known not to have
  reached its receiver is held while the response has not listed its alert: one
  cancelled while stormhook was down is still tracked until a second response leaves it
  out. Once the alert is over it is dropped with everything after it to that target, its
  `ended` included, so the receiver does not get an alarm for weather that is over; once
  the alert is listed it is sent. Known means never tried, or refused at every try
  before any of the request was sent: the delivery is marked in flight in the state file
  before each request, and the mark is cleared only while every try so far was refused
  that way. An error status does not clear it, since a proxy in front of the receiver
  can answer 502 or 504 after passing the request on. A `started` that may have arrived
  is sent again with its own id before its `ended`. The same hold covers a `started` a
  trigger sends to catch up, and without any restart, a `started` refused at every try
  before any of it was sent is dropped with its `ended` if that `ended` is queued while
  it waits to be tried again, and for a trigger that reports no `ended`, with what
  follows it if the alert is over by then. If the save before a request fails as well,
  the file still says it was never tried, and a restart may then drop a `started` that
  arrived.
- **`/health`** names the sources that are stale in `stale_sources`, as items name their
  source, and answers 503 while any is. It counts the deliveries that failed since the
  start, in `failed_deliveries`, and the callbacks that did not come within the timeout,
  in `missed_callbacks`; a callback that reports a failure is emailed but not counted
  there. Neither changes its status: the service itself is still working. If email is
  set up it also counts, in `failed_emails`, the failure emails that could not be sent
  after their retries, which does not change the status either. Where the app has
  Home Assistant's token, `home_assistant_reached` is null until a notification has been
  tried, false once Home Assistant has not taken one, or while the notifier itself
  fails, and true once it takes one again. That does not change the status either. It
  is there with nothing polled as well, for the dismissals made then.

## The MQTT sensors

A broker also gives automations another way to call back: see "The callback" above. With
a broker in `[mqtt]`, stormhook publishes the triggers as Home Assistant binary
sensors, found by MQTT discovery. Every message is QoS 1 and, but for `online`, retained,
and `<topic>` is the configured one, `stormhook` unless changed:

| Topic | Holds |
| --- | --- |
| `<topic>/status` | `online`, not retained and said again every 10 seconds; or `offline`, when stormhook connects, when it stops and, by its last will, when its connection is lost |
| `<topic>/trigger/<trigger id>` | the trigger's sensor |
| `<topic>/health` | the sources' sensor |
| `<topic>/callback/<token>` | nothing of stormhook's: an automation's callback, until stormhook has taken it |
| `<discovery prefix>/binary_sensor/<topic>/.../config` | the discovery message for each |

A trigger's message:

```json
{
  "available": true,
  "state": "ON",
  "attributes": {
    "trigger": "tornado-warning",
    "source": "nws.alerts",
    "count": 1,
    "items": [{"source": "nws.alerts", "event": "Tornado Warning", "...": "..."}]
  }
}
```

`state` is `ON` while the trigger has an item it started and has not ended, whichever
transitions it reports, `OFF` while it has none, and `null` while `available` is `false`:
until the trigger's source has been read since the start, while that source is stale,
while the trigger is off, and, for a trigger that has nothing started, while the source
has an alert, a discussion or a value of the trigger's metric that could not be read,
since it may be the one, or, for an outlook, while no file covers the trigger's day yet,
from local midnight until SPC's next issue. Each of `items` is as the payload's `item`,
without an alert's `description` and `instruction`. The health message has the same shape: `ON` while a
source is stale, with `stale_sources`, `failed_deliveries`, `missed_callbacks` and, with
email set up, `failed_emails`.

Changes are published within about two seconds, and every state again each minute. The
sensors expire after three minutes without that (`expire_after`). The broker keeps
`offline` and never `online`, so an old state it kept does not pass for a new one after a
power cut, or when Home Assistant starts, while stormhook is down. The sensors are a view, not a delivery:
nothing is retried, confirmed or kept in the history, and a change that comes and goes
while the broker is unreachable is never seen there. A lost connection is tried again
after 5 seconds, then less often, up to once a minute. `/health` has `mqtt_connected`
while a broker is set; it does not change the status.

`username` and `password` are set together or not at all. With `security = "tls"` the
broker's certificate is checked against the system's store, and a broker that offers no
TLS is refused rather than used in the clear. A broker with access rules has to let the
login publish and read `<topic>/#` and `<discovery prefix>/binary_sensor/<topic>/#`;
stormhook listens for all it publishes, and says so if any of it does not come back. The
broker's address and login are never logged.

## Configuration

Three kinds of thing, all written by the UI to two local files a person can still read.
Both live in the data directory, which is the app's own data folder in Home Assistant
(`--data-dir` names it to the program). The directory also holds `nws-alerts.json`,
the alerts stormhook is tracking, those that ended recently, any later message an ending
waits on and the deliveries not yet made, which stormhook alone writes, and
`nws-alerts.point`, the point that state was kept for. Both are owner-only. When the
configured location no longer matches the point recorded, the state is emptied and the
new point recorded, so alerts tracked at the old point are not reported ended at the new
one. If the point file cannot be read the state is kept, since that is not a move; one
made at the same time is then not seen, and the old point's alerts end at the new one.
Each other source keeps its own pair the same way, named `nws-forecast`, `spc-outlook`
and `spc-md`. The directory also holds `callback.key`, the key callback tokens are made
with; `callbacks.json`, the callbacks still awaited or still taken late; and
`history.json`, the newest delivery outcomes. All of these are owner-only too. A
directory that does not exist stops stormhook at start; missing files are an empty first
run.

- `config.toml` holds everything that is neither a secret nor personal data. It is safe
  to back up anywhere and to share when asking for help.
- `secrets.toml` holds the rest: target URLs, the SMTP and MQTT credentials, the contact
  and email addresses, and the location, which is the user's home. It is written readable by
  the service's user only, and nothing stormhook logs or displays prints it in full.

Each setting lives in exactly one of the two; a setting in the wrong file is a
configuration error, not a value to merge. The UI owns both files and rewrites them
whole, so hand edits made while stormhook is stopped are read, but their comments and
layout do not survive the next save. For the location, examples use a public place,
never a home.

### Global

In `config.toml`:

```toml
[callbacks]
# How the receiver reaches stormhook. Required if any trigger expects a callback, unless
# there is an [mqtt] broker to call back through.
base_url = "http://192.0.2.10:5002"
timeout_seconds = 300

[email]
smtp_host = "smtp.example.com"
smtp_port = 587
security = "starttls"   # "starttls", "tls" or "none"

[mqtt]
# Optional. The broker the triggers are published to as Home Assistant sensors, and
# automations can call back through.
host = "192.0.2.20"
port = 1883
security = "none"       # "none" or "tls"
# The first level of every topic, and the device's name. One word, lower case; a second
# copy of stormhook on the same broker needs its own.
topic = "stormhook"
# Change only if Home Assistant's MQTT discovery prefix is changed too.
discovery_prefix = "homeassistant"

[units]
# US customary by default; a trigger can still name its own unit.
temperature = "F"
# Speed and length are saved, but not used yet.
speed = "mph"
length = "in"

[staleness]
# How long a source may go without being fetched and read whole before the failure
# email.
# At least 3 for NWS alerts: two failed fetches in a row are not a stale source.
# At most 10080 (a week) for any source.
nws_alerts_minutes = 10
nws_forecast_minutes = 180
spc_outlook_minutes = 120
spc_md_minutes = 30
```

In `secrets.toml`:

```toml
[location]
latitude = 35.2226
longitude = -97.4395

[contact]
# Required before any source is polled. Sent only to sources that ask (the NWS API).
email = "someone@example.com"

[email]
to = "someone@example.com"
from = "stormhook@example.com"
username = "stormhook@example.com"
password = "..."

[mqtt]
# Leave the section out for a broker that needs no login.
username = "stormhook"
password = "..."

[targets.ha-tornado]
url = "http://192.0.2.20:8123/api/webhook/..."
```

### Targets

A target's name lives in `config.toml` and its URL in `secrets.toml`, joined by id:

```toml
[[targets]]
id = "ha-tornado"
name = "Home Assistant: tornado automation"

[[targets]]
id = "ha-prep-reminders"
name = "Home Assistant: severe weather prep reminders"

[[targets]]
id = "ha-freeze"
name = "Home Assistant: freeze warning"
```

with a URL for each under `[targets.<id>]` in `secrets.toml`.

The settings pages ask for no id. They make a new target's from its name, with a number after it
where that id is taken, and do not show it. Each target needs a name of its own there, ignoring
case. The files need no such thing: two targets that share a name still load.

### Triggers

On the settings pages a trigger's name is letters A to Z, digits and spaces, up to 63 of them,
and a new trigger's id is that name in lower case with hyphens for the spaces: "Tornado alert" is
`tornado-alert`. The id is neither shown nor typed, and stays when the trigger is renamed, since
sensors, the history and automations written by hand know the trigger by it. A name is refused
if another trigger has it, or has the id that goes with it. In the files a name can be any text,
and so can one saved by the pages of a version before 0.3.0. Such a name still loads, and the
trigger keeps it through any other change made from its page; only a new name is checked.

```toml
[[triggers]]
id = "tornado-warning"
name = "Tornado warning at home"
enabled = true
target = "ha-tornado"
expect_callback = true
report = ["started", "updated", "ended"]
source = "nws.alerts"
events = ["Tornado Warning"]  # NWS event names, matched ignoring case

[[triggers]]
id = "severe-tomorrow"
name = "Enhanced risk or higher tomorrow"
enabled = true
target = "ha-prep-reminders"
expect_callback = false
report = ["started", "ended"]
source = "spc.outlook"
product = "categorical"
day = "tomorrow"          # "today", "tomorrow" or "day_after_tomorrow"
at_least = "ENH"

[[triggers]]
id = "freeze-24h"
name = "Freeze in the next 24 hours"
enabled = true
target = "ha-freeze"
expect_callback = false
report = ["started"]
source = "nws.forecast"
metric = "min_temperature"
below = 32
unit = "F"
within_hours = 24

[[triggers]]
id = "tornado-tomorrow"
name = "Ten percent tornado risk tomorrow"
enabled = true
target = "ha-prep-reminders"
expect_callback = false
report = ["started", "updated", "ended"]
source = "spc.outlook"
product = "tornado"       # "tornado", "wind" or "hail"
day = "tomorrow"          # "today" or "tomorrow"
at_least_percent = 10
require_conditional_intensity = false

[[triggers]]
id = "md-here"
name = "Mesoscale discussion covering home"
enabled = true
target = "ha-prep-reminders"
expect_callback = false
report = ["started", "ended"]
source = "spc.md"
min_watch_probability_percent = 40
```

`day = "tomorrow"` means the SPC period that starts at 12Z on tomorrow's local date,
as decided; the payload's `valid_from` and `valid_to` say exactly which.

A probability trigger's condition holds while the hazard's probability at the point
is at least `at_least_percent`. Any whole percent is accepted, since SPC's levels
differ by hazard (tornado 2, 5, 10, 15, 30, 45, 60; wind and hail from 5). With
`require_conditional_intensity` it also needs the point inside a conditional
intensity group, CIG1 or higher, which SPC's maps draw as hatching. It is a yes or no
rather than a minimum group, because only CIG1 has been seen in live data so far.
`day = "day_after_tomorrow"` is refused for these products, because SPC publishes no
single-hazard probability for Day 3, and there is no trigger on Day 3's combined
probability: the categorical trigger already covers that day.

A mesoscale discussion trigger starts when a discussion's area covers the point and ends
when the discussion expires, or when a correction moves its area off the point.
`min_watch_probability_percent` is optional; with it, a discussion matches only if it
states a watch probability at least that high, so one that states none, such as one
about a watch already in force, does not match.

A trigger on the NWS forecast or on an SPC outlook can have up to five more conditions,
each a table under `or` in the trigger. They are of the trigger's own kind. For a
probability trigger each is a hazard, a day and a percent; for a categorical trigger a day
and a level; for a forecast trigger a low or high, a threshold and a window, in the
trigger's one `unit`. On the settings pages, **Add another** under what the trigger
watches adds one. A trigger with none is saved as it always was.

```toml
[[triggers]]
id = "storms-tomorrow"
name = "Severe storms tomorrow"
target = "ha-prep-reminders"
report = ["started", "updated", "ended"]
source = "spc.outlook"
product = "tornado"
day = "tomorrow"
at_least_percent = 2

[[triggers.or]]
product = "hail"
day = "tomorrow"
at_least_percent = 10
```

An item that meets any one condition starts for the trigger, and each condition is judged
alone. The trigger above starts for tomorrow's tornado period at 2 percent, and for
tomorrow's hail period at 10 percent. Those are two items, each with a `started`, an
`updated` and an `ended` of its own. The payload does not say which condition was met:
`item` says what the weather is. The settings pages write each condition as a
`[[triggers.or]]` table of its own. Written by hand on one line, as `or = [{ ... }]`, it
is the same thing.

An outlook period is held to the conditions of the day it started under. Take "a tornado
risk of 10 percent today, or of 2 percent tomorrow". Tomorrow's period starts at 5
percent, and is kept past midnight, when it becomes today's. Today's period, started at 10
percent, ends with `forecast_changed` when a later issue lowers it to 5, though tomorrow's
condition asks for less. A trigger that no longer has a condition for a period's hazard and
the day it started under ends the period with `trigger_changed`, as a trigger moved to
another day does.

One case moves a period to another day's conditions. Take "an Enhanced risk tomorrow, or a
Slight risk today". Tomorrow's period starts at Enhanced and becomes today's at midnight.
A later issue then lowers it to Slight, which is below what it started under and is what
today asks. The period goes on, with an `updated` where the trigger reports those, and is
held to today's condition from then. An `ended` there would be a false all-clear, since
the next poll would start the same period again. Lowered before midnight, it ends: it is
still tomorrow's period, and today's condition is asked of another one.

NWS alerts and mesoscale discussion triggers take no `or`. `events` lists several event
names already, and of two watch probabilities the lower would be the whole condition.

A test from the settings pages is made up for the trigger's own condition, the one that
is not under `or`.

The settings pages have no password of their own. A `[ui]` table with a
`password_hash`, left in a `secrets.toml` by a stormhook from before, is still read, so
that settings copied from one load, and is used for nothing.

Not specified yet, so `stormhook/config.py` refuses them until their shape is agreed:
forecast metrics other than the minimum and maximum temperature.

## Decisions this rests on

Settled by the author on 2026-12-04, 2026-12-05, 2026-12-18, 2026-12-19, 2026-12-26 and
2026-12-29, and recorded in `AGENTS.md`:

1. **One trigger shape**, a condition with started, updated and ended transitions, each
   trigger choosing which it reports, in place of two kinds of trigger.
2. **One target per trigger.** One delivery, one callback; a Home Assistant automation
   can fan out to several actions itself.
3. **Secrets and personal data in a separate file**, `secrets.toml`, so `config.toml`
   can be backed up and shared freely.
4. **US customary units by default**, with a per-trigger `unit`.
5. **"Delivery"** is the name for one sent request and its outcome.
6. **No coordinates in the payload.**
7. **An explicit failure callback is allowed and optional.** Silence still means
   failure.
8. **Mesoscale discussion triggers** start when a discussion covers the point, end
   when it expires, and can require a minimum watch probability.
9. **Probability triggers** for tornado, wind and hail, at a minimum percent, with an
   optional yes or no requirement for a conditional intensity group (the hatched
   area), and none on Day 3's combined probability.
10. **The data directory** is `--data-dir`: the app's data folder, `/data` inside it.
11. **No previous probability in the payload**, unlike the categorical outlook's
    `previous_category`.
12. **A probability trigger on tomorrow holds its state** while tomorrow is only in the
    Day 3 file, until the Day 2 outlook covers it, usually about an hour after local
    midnight.
13. **Delivery is at least once**: saved before its first request, sent again after a
    restart with the same `delivery.id`, and sent even when the save fails.
14. **Retries** at once, after 30 seconds and after 90 more, only when the request
    itself fails.
15. **A trigger catches up** with `started` for an alert in force when it is added,
    enabled or retargeted, and still sends `updated` and `ended` after a failed
    `started`.
16. **A callback's token is derived from the delivery's id** with a key of its own, so
    every try carries the same token and none is stored. The timeout runs from the try
    that was answered, a callback between tries stops them, and a late one is taken for
    24 hours.
17. **After a restart, saved deliveries wait for the first good poll.** A `started`
    known not to have arrived waits until its alert is listed, and is dropped with its
    `ended` if the alert is over first; one that may have arrived is sent again.
18. **A trigger that stops reporting an alert in force ends it** at the target it
    started it at, with `"end_reason": "trigger_changed"`, where it reported both the
    start and the end when it started the alert.
19. **The failure email comes before callbacks**, so a callback-expecting trigger goes
    live with a missed callback emailed from the start. It gathers events for a minute,
    sends an all-clear when a stale source is current again, and is tried three times;
    one that still fails is counted in `/health`, whose status it does not change.
20. **`stormhook --test-email`**, and **Send a test email** on the settings page, check
    the email settings before a real failure depends on them.
21. **uvicorn's access log stays on**, with a callback's token rewritten to
    `[redacted]`, rather than turned off for the one path that carries a secret.
22. **A forecast item is one low or high from the raw gridpoint**, named by the local
    date of the middle of its range, with that range as `valid_from` and `valid_to`
    in place of a single time, and no `url`.
23. **A forecast trigger's threshold is strict and in whole degrees**, as the NWS
    shows them; it updates only when the degree it reports changes, and a later
    forecast back past the threshold ends it with `forecast_changed`.
24. **The local date needs the `tzdata` package** where the host has no time zone
    database, as on Windows.
25. **An outlook trigger's day is checked only to start it**: what it started lasts
    until the period is over or a later issue lowers the category below its level, so
    tomorrow's risk is not ended at midnight when it becomes today's. A lowered
    category ends it with `forecast_changed`, as for forecasts.
26. **The triggers show on Home Assistant dashboards through MQTT**, rather than by
    writing to Home Assistant's API, as a second exception to the one action.
27. **A trigger can have several conditions of its own kind**, any one of which an item
    can meet, for the forecast and both kinds of outlook trigger. It stays one shape:
    each item starts and ends on its own, and an outlook period is held to the conditions
    of the day it started under, or once it meets none of those, of the day it is by then.
28. **stormhook is a Home Assistant app, with no other use intended**, decided on
    2026-12-29. The documents describe the app only, and the code serves nothing else:
    the pages' own password and setup code are gone, since Home Assistant signs people
    in, and nothing is released to PyPI or Docker Hub.
29. **Home Assistant shows a notification while stormhook itself is failing**, as a third
    exception to the one action: for a stale source until it is read again, and for an
    automation not confirmed to have run. The app asks for Home Assistant's API for that
    alone.
