# Research round, December 2026

What the public sources and Home Assistant actually do, checked against live responses
and current source code on 2026-12-03, before any of stormhook is written. Each page
gives its evidence; anything not confirmed live is marked UNCONFIRMED. Requests used a
generic User-Agent and a public test location in Norman, Oklahoma.

| Page | Covers |
| --- | --- |
| [nws-api.md](nws-api.md) | api.weather.gov alerts, points, forecasts and observations |
| [spc.md](spc.md) | Storm Prediction Center outlooks, mesoscale discussions, watches |
| [other-sources.md](other-sources.md) | A shallow catalogue of everything else, with terms of use |
| [home-assistant-and-dependencies.md](home-assistant-and-dependencies.md) | HA webhook behaviour, Python wheels on arm/v7, htmx |

## What it means for the design

**NWS alerts**

- Poll `/alerts/active?point=<lat>,<lon>&status=actual`, no more than every 30 seconds.
  A point query matches polygon warnings by polygon and county-based watches by county;
  a zone query silently drops both.
- A warning's identity is its VTEC office, phenomena, significance and event number,
  plus the year. Not the message `id`, and not `messageType` or `references`, which
  disagree with the VTEC action often enough to be useless as the link. The re-check
  on 2026-12-06 found `references` and `expiredReferences` good for one narrower
  thing, the year an event was first issued, which is all stormhook takes from them.
- A warning **ends by disappearing** from the active feed. Cancel, expiry and upgrade
  messages exist but were not seen in it in this round; a re-check on 2026-12-06 found
  a few listed, one of them older than live messages of its own event, so they are
  still not what ends a warning. Products without VTEC (Special Weather Statements)
  are keyed by message `id` and end at `expires`.
- Conditional requests do not work for alerts (always 200), so every poll costs a full
  body. They do work for forecasts.
- A User-Agent is required (none gets 403). A contact email in it is recommended, not
  required; a generic string was accepted throughout.

**SPC outlooks**

- Poll the per-day categorical GeoJSON with conditional GET every 5 to 10 minutes.
  Identity of a forecast period is its EXPIRE time (always 12Z); ISSUE is the version.
- Use the layered (`.lyr`) files, test the point against every polygon, and take the
  highest category. The DN values are not the 1 to 5 ladder (MRGL is 3, ENH is 5).
- **"Tomorrow" needs defining.** An SPC day runs 12Z to 12Z, which in Central time is
  06:00 one morning to 06:00 the next. "Tomorrow's outlook" is the period whose EXPIRE is
  12Z on the day after tomorrow, found in the Day 2 file for most of the day and the
  Day 3 file for the first local hour.

**Geometry** needs no library. shapely has no 32-bit arm wheel, and a hand-written
even-odd test was run against live outlooks and was sufficient. Many NOAA products also
offer an official ArcGIS point query, which would avoid geometry altogether at the cost
of depending on a second service.

**Home Assistant**

- A 200 from a webhook proves only that HA received the request. It answers 200 for an
  unknown id, a blocked remote request and a malformed body, and it does not wait for
  the automation.
- The payload must be sent as `application/json`, or the automation sees nothing.
- With HA's default `local_only`, a request from a Tailscale or other non-private
  address is silently dropped.

**Stack**: FastAPI, plain uvicorn, Jinja2, httpx, pydantic, aiosqlite and bcrypt all
have wheels for arm/v7, arm64 and amd64 on `python:3.13-slim`. argon2, cryptography,
shapely and Alpine are out. htmx can be vendored as one file under 0BSD.

## Decisions taken from it

Settled by the author on 2026-12-03 and recorded in `AGENTS.md`:

1. **First version sources**: NWS alerts, NWS gridpoint forecasts, SPC convective
   outlooks for Days 1 to 3, and SPC mesoscale discussions.
2. **"Tomorrow"** is the SPC period starting 12Z that date, with the exact valid window
   in the payload, not an approximated calendar day.
3. **Point-in-polygon is local**, on the product GeoJSON, with no ArcGIS dependency.
4. **Only sources usable without a key or conditions.** Blitzortung, Open-Meteo's free
   tier and AirNow are out.
5. **Testing a target** sends a realistic payload flagged as a test, and the UI claims
   only that the receiver answered.
6. **A contact address is required** before polling, sent only to sources that ask
   for one.
