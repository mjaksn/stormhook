# AGENTS.md

Instructions for AI coding agents working in this repository. Every agent that reads
an `AGENTS.md` gets these, which is why they live here and not in a vendor-specific
file. `CLAUDE.md` is a one line pointer to this file and holds nothing of its own.

## What this project is

stormhook watches publicly accessible weather data for one location and, when a
condition the user has configured is met, sends an HTTP request carrying a JSON payload
that describes what happened. It is meant to run in Docker on a Raspberry Pi, with Home
Assistant webhook automations as the usual receiver.

**Status: design stage. There is no code yet.** The research round is done and recorded
in `docs/research/`; the first code comes next. Until then this file records decisions made,
not behaviour that exists; nothing below has a command or a test behind it.

## The one action

**The only thing stormhook ever does in response to data is send an HTTP request with
a JSON payload to a configured URL.** This rule exists to stop scope creep and is a
boundary, not a starting point. stormhook does not drive a sign, send a phone
notification, remind anyone of anything or call any other service's API directly.
Outcomes are decided by whatever receives the request, usually a Home Assistant
automation, which is where that complexity belongs.

A feature that needs stormhook to do anything else is out of scope. Say so rather than
building it, and suggest how the receiver could do it from the payload instead.

## What things are called

| Term | Meaning |
| --- | --- |
| **trigger** | A configured condition on the data, such as "a tornado warning covers my location" or "the forecast calls for freezing temperatures in the next 24 hours". A trigger **fires** when its condition is met and **calls** its target. Triggers can be enabled and disabled. |
| **target** | The webhook URL a trigger calls, configured once and referred to by name. |

Two collisions to keep straight:

- Home Assistant also says "webhook trigger" for the receiving end of the request. In
  this repository, prose and code, "trigger" always means stormhook's configured
  condition. Payload field names should make clear which side they describe.
- **alert, watch, warning, advisory, outlook** are data terms from the National Weather
  Service and the Storm Prediction Center. Do not use any of them as names for
  stormhook's own concepts.

Still open: whether a trigger may have more than one target, and what one sent request
with its outcome is called in a history view.

## Decisions so far

- **Location is a latitude and longitude supplied by the user.** Everything else the
  service needs about the place (forecast office, zones, county, time zone) is looked
  up from that point rather than asked for.
- **Sources produce items with an identity and a lifecycle**: issued, updated or
  extended, cancelled, expired. Triggers act on changes to those items, not on raw poll
  responses, so that an update is not mistaken for a new event and a restart does not
  fire anything a second time.
- **Both trigger shapes are needed.** Some follow a state for as long as it lasts (a
  warning in effect) and the payload must say which transition it reports: started,
  updated or ended. Others fire once when a threshold is crossed (an outlook category
  reaching a level).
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
  day.
- **Point-in-polygon is done locally**, on the products' own GeoJSON, by a small
  hand-written even-odd test. No geometry library (shapely has no 32-bit arm wheel) and
  no dependence on NOAA's ArcGIS point query service.
- **Testing a target sends a realistic payload flagged as a test**: shaped exactly like
  the trigger's real payload, with a test marker the receiver can check. The UI says
  only that the receiver answered, because Home Assistant answers 200 whether or not an
  automation exists or ran.
- **A contact address is required before any source is polled.** NWS asks for one in
  the User-Agent. It is personal data: it lives only in local configuration, and it is
  sent only to sources whose policy asks for it, never to targets.
- **The payload is a fixed, documented, versioned schema.** Users do not template it;
  the receiver reshapes it. It carries the item's stable identity and expiry so the
  receiver can manage its own state, and an idempotency key per request so a retry can
  be recognised.
- **Target URLs are secrets.** A Home Assistant webhook id is the whole of its
  authentication. Never log one in full, never put one in a fixture, and keep them out
  of anything a test or an example prints.
- **Failing quietly is the worst failure.** A source that stops updating looks exactly
  like calm weather, so staleness has to be detected and reported.
- **It runs on the same Raspberry Pi as readerboard, or one at least as new.** Every
  runtime dependency must publish wheels for each architecture the image targets; this
  is the constraint most likely to rule a library out.
- The user interface for configuring triggers and targets is central to the project.
  How it is built is not yet decided.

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
- The repository is private now and is planned to go public once a working release
  exists. Making it public publishes the whole history, not only the tree as it stands
  then, so write every commit as if it were already public.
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

## Commands

None yet. When code lands, every command added here must have been run in this
checkout first, and one that has not is marked `UNVERIFIED`.

## Out of bounds

- Do not push, open or edit pull requests or issues, or take any other action that
  leaves this machine, without explicit permission.
- Do not commit a real location, a webhook URL, an API key or a captured payload.
