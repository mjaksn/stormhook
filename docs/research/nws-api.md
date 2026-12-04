# NWS API: alerts, points and forecasts

Fetch window 2026-12-04 01:06Z to about 01:16Z. API version 3.12.2 (openapi.json). UA weather-research-client/0.1 on every request, about 50 requests. Norman had no alerts, so synthetic points inside and outside live Louisiana polygons were used (32.2817,-92.2874 inside SVR 0313; 32.4211,-92.3898 outside, same parish LAC073; 31.9,-93.7). Raw responses were kept outside the repository.

## Conclusions
1. Poll `/alerts/active?point=LAT,LON&status=actual`. Point query matches polygon warnings by polygon and county-based watches (TO.A, SV.A, `geometry: null`) by county. Live: inside point got SVR 0313 + SPS + Tornado Watch 0707; outside point got the watch only. `zone=LAZ014` (forecast zone) returned only the SPS; county `LAC073` returned the warning for the whole county. Geolocation Guide (weather.gov/media/documentation/docs/NWS_Geolocation.pdf): "County-based alerts (both polygon warnings and non-polygon watches) do not map to NWS public forecast or fire weather zones"; point query "Resolves both the county and zone UGC codes intersecting the coordinate point".
2. Identity: VTEC office.phenomena.significance.ETN plus year (ETNs reset yearly), e.g. KSHV.TO.W.0060. Not `id` (new per message). `messageType` and `references` unreliable: over 500 land alerts, NEW/Alert 94, CON/Update 92, CON/Alert 7, EXT/Update 38, EXT/Alert 1, CAN/Cancel 38, EXP/Update 19, EXP/Alert 9, UPG/Cancel 14, EXB/Alert 14, EXA/Alert 6. Final EXP of TO.W.0060 came as `Alert` with `references: []` and prior refs in `parameters.expiredReferences`. Products without VTEC (Special Weather Statement, Test Message) keyed by `id`, end at `expires`. A feature can carry more than one VTEC string. Watch ETNs are national (TO.A.0707 from KHGX, KLCH, KSHV).
3. Ends: CAN/EXP/UPG messages exist but appear absent from /alerts/active (one unexpired CAN absent 24 s before its expiry; two snapshots had only NEW/CON/EXT/EXB/EXA; NWS staff in discussion #385: active "automatically removes out-of-date products once an updated one has been issued"). So "ended" = key no longer in the point result. `/alerts?point=&start=` history includes end messages for the reason. UNCONFIRMED, re-check during an event.
4. Partial cancels: CAN and CON segments in one product, same polygon, UGC lists split. A Cancel does not mean ended at the point.
5. Upgrades seen only on winter products (UPG as Cancel plus EXB/NEW). SVR to TOR upgrade never seen (UNCONFIRMED; probably a separate NEW TO.W).
6. Conditional requests: alerts have weak ETag, `max-age=5`, no Last-Modified; If-None-Match and If-Modified-Since both returned 200 full body. Forecast and raw gridpoint have Last-Modified and returned 304.
7. User-Agent required: none gave 403 Access Denied (Akamai). OpenAPI: "We require that all consumers of the API include a User-Agent header ... We recommend setting the value to something that identifies your application and includes a contact email ... no limits imposed based on the User-Agent string. This mechanism will be replaced with a more typical API key system at a later date." Generic UA accepted.
8. Rate: "The rate limit is not public information"; retry "typically within 5 seconds"; alerts docs: "We recommend you make requests of the server no more than every 30 seconds"; push CAP "typically less than 45 seconds from creation". Lag for pull not measured.
9. Points `/points/35.2226,-97.4395`: cwa OUN, grid 100,83, forecast/forecastHourly/forecastGridData/observationStations URLs, forecastZone OKZ029, county OKC027, fireWeatherZone OKZ029, timeZone America/Chicago, radarStation KTLX, relativeLocation (distance 0, untrustworthy), astronomicalData, nwr. Max 4 decimal places (more gives 301 AdjustPointPrecision); alerts point param is not rounded. Mapping "may occasionally change"; zones updated about twice a year by SCN. Refresh daily and on gridpoint 404/301. Cache-Control max-age=40489.
10. /alerts/active includes `status: Test` KEEPALIVE "Test Message" (not in /alerts/types). Filter status=actual; don't reject unknown event names.

## Lifecycle example KSHV.TO.W.0060 (CST)
15:43 Alert NEW (4 UGCs); 15:51 one product: .002.1 Update CON (De Soto, Sabine) and .001.1 Cancel CAN (Natchitoches, Shelby), headline "The Tornado Warning has been cancelled."; 16:00 CON; 16:11 CON plus CAN; 16:20 CON; 16:37 Alert EXP, NWSheadline "TORNADO WARNING HAS EXPIRED FOR EAST CENTRAL DE SOTO PARISH", ends 16:30 (past), expires 16:47. CAP Cancel: msgType Cancel, responseType AllClear, urgency Past.

## Suggested state machine (per VTEC key in point result)
absent then present: started; present both with new id: updated (check action, polygon, ends, tags); present then absent: ended. Ignore segments whose action is CAN/EXP/UPG or whose `ends` is past. Fetch history for the reason if needed.

## Fields
Always: event, severity, urgency, certainty, status, category, response, headline, description, instruction (nullable), areaDesc, geocode.SAME, geocode.UGC, affectedZones, senderName, eventCode. Times: sent, effective, onset (nullable), expires (product expiration), ends (event ending; null for some flood warnings "until further notice", VTEC end 000000T0000Z). Superseded alert has replacedBy/replacedAt.
parameters (all optional, arrays of strings): TOR: eventMotionDescription, tornadoDetection ("RADAR INDICATED"), maxHailSize, NWSheadline, WEAHandling ("Imminent Threat"), CMAMtext, CMAMlongtext, VTEC, eventEndingTime, AWIPSidentifier, WMOidentifier. SVR: windThreat, maxWindGust ("60 MPH"), hailThreat, maxHailSize, tornadoDetection ("POSSIBLE"). FFW: flashFloodDetection. SPS: no VTEC, often polygon, maxWindGust/maxHailSize. Tornado Watch: only AWIPSidentifier, WMOidentifier, VTEC, eventEndingTime, BLOCKCHANNEL, EAS-ORG. tornadoDamageThreat, thunderstormDamageThreat, flashFloodDamageThreat NOT seen (UNCONFIRMED).
Typical: SVR Severe/Observed/Immediate/Shelter; FFW Severe/Likely/Immediate/Avoid; Tornado Watch Extreme/Possible/Future/Monitor.
/alerts/types: 111 names. Follow-ups keep the warning's event name.

## Formats and caching
Active: geo+json default, ld+json, atom+xml; single alert also cap+xml. /alerts/{id} max-age 86400; forecast and gridpoint max-age 3600 with Last-Modified (304 works); observations/latest max-age 300; AFD latest max-age 60. "Please don't use cache busting techniques". Unknown query params give 400. /alerts covers the past seven days.

## Reliability
Gridpoints backend "in desperate need of replacement" (staff, #688, Dec 2023). #385 duplicated Freeze Watch without replacedBy. #469 past bug: fire-zone alerts missing from point queries; HWO "purposefully dropped" from the API. KOUN latest observation 85 minutes old with nulls.

## Catalogue
Forecast (12 h periods), forecast/hourly, raw gridpoint (about 60 SI time series: temperature, min/max, apparentTemperature, heatIndex, windChill, windGust, potentialOf20..60mphWindGusts, probabilityOfPrecipitation, probabilityOfThunder, QPF, snowfallAmount, iceAccumulation, visibility, redFlagThreatIndex, etc.; don't read alerts from the `hazards` grid). Observations latest (qualityControl, many nulls). Products: AFD, LSR, NPW, ZFP, RVF, PFM, TAF at OUN; no HWO.

## Triggers this source could support
While an alert of event X covers the point (started/updated/ended); new alert filtered by event/severity/urgency/certainty/significance; threat tag escalation (tornadoDetection, gust, hail, damage threat); watch starts/ends for the county; extended in time or area, or watch/advisory upgraded to warning; ends within N minutes or cancelled early; WEA Imminent Threat; strong-storm SPS. Forecast low below 32F within 24 h; high, heat index, wind chill thresholds; PoP or thunder >= X% within N h; gust thresholds; snow or ice totals; observed values crossing a threshold with staleness guard; new AFD or LSR, optionally keyword.

## Open questions
SVR to TOR via UPG?; EXP in active?; cancel exclusion re-check during an event; damage-threat parameter names; rate-limit size and code (403 or 429); issuance-to-API lag; alert ETags ever honoured?; points over water or on boundaries; HWO.
