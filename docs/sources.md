# How weather data becomes a trigger transition

Flow charts of the reading side of stormhook: the four sources it polls for one
location, what each fetches, how each turns what it fetched into items with a stable
identity, and how the one trigger engine turns a change in those items into `started`,
`updated` and `ended` for each trigger. Every chart stops where a delivery is queued;
what happens to a delivery after that, the outbox, retries, callbacks and the failure
email, is drawn in [deliveries.md](deliveries.md). Where one chart hands over to
another, it names it by number.

They draw stormhook as it is in `main`, checked against commit `4a7d795`. The process
around the pollers, from startup to shutdown, is drawn in
[program-flow.md](program-flow.md). A change to how a source reads its data, or to how
a trigger decides, should change the chart that draws it in the same commit.

## 1. The big picture

Four pollers, one per source, each on its own timer. NWS alerts are always polled once
a location and a contact address are set; the other three only while an enabled
trigger reads them, or until they have finished what their state file holds for a
trigger that no longer does. Each poller compares what it fetched with what it held,
and hands the changes to the same planning function, `delivery.plan`, which every
trigger on that source reads.

```mermaid
flowchart TD
    subgraph NWS["api.weather.gov (User-Agent carries the contact address)"]
        NA["GET alerts/active<br/>for the point, actual messages only"]
        NP["GET points/lat,lon<br/>grid cell and time zone"]
        NG["GET gridpoints/...<br/>raw forecast, minTemperature and maxTemperature"]
        NL["GET products/types/SWO/locations/MCD<br/>and products/id, the discussion texts"]
    end
    subgraph SPC["www.spc.noaa.gov (no contact address sent)"]
        SC["day1, day2, day3 otlk_cat<br/>categorical GeoJSON"]
        SH["day1, day2 otlk_torn, wind, hail<br/>and otlk_cigtorn, cigwind, cighail"]
    end

    PA["AlertsPoller, poller.py<br/>every 30 s after the last request"]
    PF["ForecastPoller, forecast_poller.py<br/>every 15 min, lookup daily"]
    PS["SpcOutlookPoller, spc_poller.py<br/>every 5 min, time zone lookup daily"]
    PM["SpcMdPoller, md_poller.py<br/>every 2 min, texts 4 at a time"]

    NA --> PA
    NP --> PF
    NG --> PF
    NP -->|"time zone only"| PS
    SC --> PS
    SH -->|"only hazards a trigger reads<br/>or one has started"| PS
    NL --> PM

    PA --> IA["nws.alerts items<br/>id KXYZ.TO.W.0060.2026<br/>one per VTEC event, or per message without VTEC"]
    PF --> IF["nws.forecast items<br/>id min_temperature/2026-12-05<br/>one per low or high, by local date"]
    PS --> IO["spc.outlook items<br/>id categorical/2026-12-05T12:00Z<br/>or tornado/..., wind/..., hail/...<br/>one per product and 12Z period"]
    PM --> IM["spc.md items<br/>id 2026-2484<br/>one per discussion covering the point"]

    IA --> DA["tracking.diff<br/>charts 2c and 2d"]
    IF --> DF["nws_forecast.diff<br/>chart 3b"]
    IO --> DO["spc_outlook.diff<br/>charts 4 and 5"]
    IM --> DM["spc_md.diff<br/>chart 6b"]

    DA & DF & DO & DM --> CH["changes: started, updated, ended<br/>end reasons expired or gone"]
    CH --> PL[["delivery.plan, the one trigger engine: chart 7<br/>each trigger on that source decides its own transitions<br/>end reasons add trigger_changed and forecast_changed"]]
    PL --> ST[("state file per source, owner-only:<br/>nws-alerts.json, nws-forecast.json,<br/>spc-outlook.json, spc-md.json,<br/>each with a .point file naming the location")]
    PL --> SE[["Sender, one per source:<br/>deliveries.md"]]

    CLK["TrustedClock.judge: the server's Date plus any Age<br/>stands in for the wall clock from when they differ<br/>by more than 5 minutes until they agree within 1"] -.-> PA & PF & PS & PM
    STALE["staleness check after each poll and on a timer:<br/>log line and failure email past the limit<br/>10, 180, 120 and 30 minutes by default"] -.-> PA & PF & PS & PM
```

A source's state file is kept for one location. When the configured location no longer
matches the one its `.point` file names, the state is emptied and the new location
recorded, so items tracked at the old place are not reported ended at the new one. A
point file that cannot be read is not taken for a move: the state is kept.

## 2. NWS alerts

### 2a. One poll

The alerts poller has its own loop rather than the shared one in `polled.py`, because
an alert's ending needs more than one response to judge. A failed fetch changes
nothing; only a good response counts towards an alert ending.

```mermaid
flowchart TD
    A0(["AlertsPoller built at start"]) --> A1["load nws-alerts.json if nws-alerts.point names this location,<br/>or cannot be read; if it names another or none, or the state<br/>cannot be read, start from nothing.<br/>Saved deliveries wait for the first good poll"]
    A1 --> A2["nws_alerts.fetch: GET /alerts/active<br/>point to 4 decimal places, status actual,<br/>User-Agent stormhook/version (contact address).<br/>Whole request within 25 s, each read within 20 s"]
    A2 -.->|"timeout, request error, not 200,<br/>not JSON, not a FeatureCollection"| AF["FetchError: nothing changes.<br/>Logged once per cause, never with the URL"]
    A2 --> A3["clock.judge: check the wall clock against<br/>the response's Date plus any Age"]
    A3 --> A4[["nws_alerts.parse: chart 2b<br/>known = tracked alerts, and ended ones still remembered"]]
    A4 --> A5{"anything left out?"}
    A5 -->|"alerts that could not be read,<br/>or further VTEC events inside other alerts"| A6["warning, once per new pattern<br/>(not again for the same list in another order)"]
    A5 -->|no| A7
    A6 --> A7[["tracking.diff: charts 2c and 2d<br/>complete = no alert was unreadable;<br/>listed = tracked events another alert lists in force"]]
    A7 --> A8["log each alert newly held back<br/>as ended and listed again"]
    A8 --> A9[["delivery.plan for nws.alerts triggers: chart 7"]]
    A9 --> A10["first good poll only: time the callbacks<br/>saved before a restart"]
    A10 --> A11["Sender.settle: hold or drop a start known<br/>not to have arrived (deliveries.md)"]
    A11 --> A12{"anything to save?"}
    A12 -->|yes| A13["write nws-alerts.json, owner-only:<br/>items, ended, waiting, outbox, sent"]
    A13 -.->|"OSError"| A14["warning once; tried again every poll"]
    A12 -->|no| A15
    A13 --> A15["Sender.wake: deliveries go out (deliveries.md),<br/>whether or not the save worked"]
    A14 --> A15
    A15 --> A16["record nws-alerts.point, only once<br/>the state for this location is on disk"]
    A16 --> S1
    AF --> S1["check staleness: no good fetch for over<br/>nws_alerts_minutes (10 by default, at least 3).<br/>Log and email once on going stale, once on coming back"]
    S1 --> W1["wait 30 s from the end of the last request"]
    W1 --> A2
    T1["timer every 30 s, beside the loop"] -.->|"so a poll that hangs is still reported"| S1
```

### 2b. Reading one alert

`nws_alerts.parse` reads each feature on its own, so one malformed alert cannot hide
the others. An alert's identity is its VTEC event, office, phenomena, significance and
number, plus the year the event was first issued, which stays the same across the
messages that update it.

```mermaid
flowchart TD
    F0(["each feature in the response"]) --> F1{"status Actual?"}
    F1 -->|no| FN(["not an item"])
    F1 -->|yes| F2["read sent, expires and ends;<br/>VTEC strings from parameters<br/>(a bare string is one string)"]
    F2 -.->|"any exception: a missing field,<br/>a time without a zone, out of range"| FU(["left out, its exception type counted;<br/>the response is not complete (chart 2c)"])
    F2 --> F3{"VTEC strings in the form read?<br/>class O, E or X, action, office, phenomena,<br/>significance, number, begin and end"}
    F3 -->|"yes, but every one is CAN, EXP or UPG"| FN
    F3 -->|"none read, and one starts /T."| FT(["test product: not an item"])
    F3 -->|"none read, and CAP messageType Cancel"| FN
    F3 -->|"none read"| F4["AlertItem built the same way, but its identity<br/>is its own message id; significance, office<br/>and vtec_action null; it ends at expires_at"]
    F3 -->|"live events"| F5{"more than one live event?"}
    F5 -->|yes| F6["_choose: the event its name describes,<br/>last word for significance, the rest for phenomena<br/>(Winter Storm Warning is WS.W), then a fixed order.<br/>ends_at from that event's own VTEC end, null for none"]
    F6 --> F7["the others, if their own VTEC end is still to come,<br/>are listed for chart 2c and left out as extra"]
    F5 -->|no| F8["ends_at = ends, or the VTEC end<br/>if the message gives no ends"]
    F7 --> Y0
    F8 --> Y0{"action NEW?"}
    Y0 -->|yes| Y1["year it was sent,<br/>or the year it begins if earlier"]
    Y0 -->|no| Y2{"a tracked event of this office, phenomena,<br/>significance and number whose message<br/>this one names in references or expiredReferences?"}
    Y2 -->|yes| Y3["that event's year"]
    Y2 -->|no| Y4{"exactly one tracked event of that number<br/>from a year a named message was sent in?"}
    Y4 -->|yes| Y5["that year"]
    Y4 -->|no| Y6{"one VTEC event in the message?"}
    Y6 -->|yes| Y7["the year a NEW would get, or the earliest year<br/>a named message was sent in, if earlier"]
    Y6 -->|no| Y8["the year a NEW would get"]
    Y1 & Y3 & Y5 & Y7 & Y8 --> F9["AlertItem: id OFFICE.PH.S.NNNN.YEAR, event, significance,<br/>headline, times, area, description, instruction;<br/>tags: tornado detection, hail in inches, gust in mph only if stated in MPH"]
    F4 --> F10
    F9 --> F10{"its own end time passed?<br/>ends_at, or expires_at without VTEC;<br/>no end at all is never over"}
    F10 -->|yes| F11["into over, keeping one per identity by newer():<br/>sent later, then ends later, then message id"]
    F10 -->|no| F12["into found, kept the same way,<br/>so of two segments sent together the later end wins"]
    F11 --> F13{"a message in over sent after the live one in found,<br/>and nothing known was sent at that time or later?"}
    F12 --> F13
    F13 -->|yes| F14["the live one leaves found:<br/>the event's own later word says it is over"]
    F13 -->|no| F15(["found: alerts in force, by identity;<br/>over: messages whose end has passed"])
    F14 --> F15
```

### 2c. Tracking an alert the response lists

`tracking.diff` compares the alerts found with those tracked. Several of its rules guard
against a response that is briefly behind, such as an older cached copy: an older
message never rolls an alert back, and an alert that has ended and is listed again with
the same or an older message starts only once two good responses in a row list it.

```mermaid
flowchart TD
    C0(["tracking.diff, after a good response"]) --> C1["first, for each tracked alert with a later message of its own<br/>that is over and waited on (waiting): count it as listed in over;<br/>a live message of the alert sent before it leaves the response"]
    C1 --> C2(["each alert the response lists in force"])
    C2 --> C3{"tracked?"}
    C3 -->|no| C4{"ended and still remembered?<br/>a day, or until its message expires if later"}
    C4 -->|no| START["started"]
    C4 -->|yes| C5{"the version that ended was sent later<br/>and its end has passed?"}
    C5 -->|yes| HOLD1["held back, not started: an older message<br/>cannot outrank its later word.<br/>Memory renewed to a day once 12 h or less is left"]
    C5 -->|no| C6{"listed message newer than the one that ended,<br/>or held back at the previous response too?"}
    C6 -->|"neither: first sighting"| HOLD2["held back as returning;<br/>a second good response in a row starts it"]
    C6 -->|yes| C7{"the version that ended newer<br/>than the message listed?"}
    C7 -->|yes| START2["started, as the version that ended,<br/>which is still the latest word"]
    C7 -->|no| START
    C3 -->|yes| C8{"listed message newer() than the one tracked?"}
    C8 -->|yes| UPD["updated: a newer message,<br/>or a segment sent with it that ends later"]
    C8 -->|no| C9{"listed message sent before the tracked one,<br/>the tracked one's end has passed, and no other<br/>alert lists the event in force?"}
    C9 -->|no| KEEP["kept as it was:<br/>the same or an older message changes nothing"]
    C9 -->|yes| C10["count a miss"]
    C10 --> SURE{"sure? the response was complete,<br/>or 10 misses in a row (about 5 minutes)"}
    SURE -->|yes| EXP["ended, expired, as the version tracked;<br/>remembered for a day, or until its message expires"]
    SURE -->|no| KEEP2["kept, miss counted:<br/>an unreadable alert may be its latest update"]
```

### 2d. An alert the response leaves out

An alert the response does not list ends as `expired` once its own end has passed, or
as `gone` once two good responses in a row have left it out. A response holding an
alert that cannot be read ends a VTEC event in neither way until ten responses have
counted against it.

```mermaid
flowchart TD
    G0(["each tracked alert the response does not list"]) --> G1["count a miss"]
    G1 --> G2{"a message of its own in over,<br/>sent after the tracked one?"}
    G2 -->|yes| G3{"sure? complete response,<br/>or 10 misses in a row"}
    G3 -->|yes| G4["ended, expired, as that later message"]
    G3 -->|no| G5["kept, and that message remembered in waiting,<br/>saved across a restart, so a response that is behind<br/>cannot roll the alert forward to an older one"]
    G2 -->|no| G6{"another alert's message lists it<br/>with an end still to come?"}
    G6 -->|yes| G7["kept, in force, and its misses start again:<br/>that message may have extended it"]
    G6 -->|no| G8{"the tracked copy's own end has passed?"}
    G8 -->|yes| G9{"sure, or a product without VTEC?"}
    G9 -->|yes| G10["ended, expired"]
    G9 -->|no| G11["kept, miss counted"]
    G8 -->|no| G12{"missing from 2 good responses in a row,<br/>and sure?"}
    G12 -->|yes| G13["ended, gone"]
    G12 -->|no| G11
    G4 & G10 & G13 --> G14["remembered as ended for a day,<br/>or until its message expires if later"]
    O0(["each VTEC event in over that is neither<br/>tracked nor listed in force"]) --> O1{"remembered already?"}
    O1 -->|"no, or this message is later"| O2["remembered as if it had ended with this message,<br/>so an older message the feed still lists<br/>cannot start the event"]
    O1 -->|"yes, by the same or a later message"| O3["memory renewed to a day<br/>once 12 h or less is left"]
```

## 3. NWS forecast

### 3a. One poll

The forecast poller and the two SPC pollers share their loop, state file and staleness
check in `polled.py`; this chart draws the forecast's own fetch. The point is looked up
in `/points` at the first poll, again daily, and again when the gridpoint answers that
the point has moved. A failed daily lookup keeps the gridpoint already known. A
forecast from another cell is read though it is older, with the cell kept on the point
file's second line and the newest forecast time in the state file, tied together by a
random mark for the cell that both files carry. A forecast with no low, or no high,
fails the poll when an enabled trigger reads that one.

```mermaid
flowchart TD
    H0(["ForecastPoller exists while an enabled forecast trigger reads it,<br/>or nws-forecast.json holds deliveries or started items to finish"]) --> H1{"gridpoint known,<br/>and looked up within 24 h?"}
    H1 -->|no| H2["nws_forecast.fetch_point: GET /points/lat,lon<br/>to 4 decimal places, with the contact address"]
    H2 -.->|"fails: not 200, no forecastGridData on api.weather.gov,<br/>no time zone, or one this host does not know"| H3{"a gridpoint already known?"}
    H3 -->|yes| H4["keep it, warn once, look up again next poll"]
    H3 -->|no| HF(["FetchError: the poll fails, nothing changes"])
    H2 --> H5["forget If-Modified-Since:<br/>a new cell's forecast is a new document"]
    H5 --> H6a{"the state file's mark differs from the point<br/>file's? (newest_ahead, worked out at load:<br/>the state was saved for a new cell<br/>before the point file could name it)"}
    H6a -->|"yes, and this lookup gives<br/>the cell the point file names"| H7a["forget the newest forecast time held:<br/>it is the other cell's"]
    H6a -->|"yes, another cell"| H6b["take this cell for the state's: it goes on the<br/>point file's second line under the state's own<br/>mark once the state is saved, so the two files<br/>agree again"]
    H6a -->|no| H6{"the point file's second line<br/>names another cell?"}
    H6 -->|yes| H7["forget the newest forecast time held,<br/>so another office's older forecast is read,<br/>also when the cell moved while stopped"]
    H6 -->|no| H8
    H7a --> H8
    H6b --> H8
    H7 --> H8
    H4 --> H8
    H1 -->|yes| H8["nws_forecast.fetch_grid: GET the gridpoint<br/>with If-Modified-Since, whole request within 25 s"]
    H8 -->|"304"| H9["no news: counts as a good fetch,<br/>items compared with nothing new"]
    H8 -.->|"301 or 404"| H10["GridMoved: the gridpoint is forgotten<br/>and looked up again next poll"]
    H10 --> HF
    H8 -.->|"any other status, not JSON, no properties"| HF
    H8 -->|"200"| H11["nws_forecast.parse: each value in minTemperature<br/>and maxTemperature is one item, degC or degF;<br/>id metric/local date of the middle of its range,<br/>in the point's time zone; of two on one date, the more extreme.<br/>Values that cannot be read, or that no place<br/>can have (past -68 or 60 °C), are left out"]
    H11 --> H13{"a metric an enabled trigger reads<br/>has no item at all?"}
    H13 -->|yes| H14(["FetchError: an empty forecast would look like mild weather.<br/>Counts towards staleness"])
    H13 -->|no| H15{"updateTime older than the newest held?"}
    H15 -->|yes| H16["a cache that is behind: ignored as no news, logged"]
    H15 -->|no| H12["values left out logged once per new pattern"]
    H12 --> H17["taken: newest time recorded, Last-Modified kept;<br/>the gridpoint URL goes on the point file's<br/>second line after the next save, and nowhere else.<br/>A new cell gets a new random mark: the state file<br/>is saved with it first, then the point file with it<br/>on a third line"]
    H9 --> CMP
    H16 --> CMP
    H17 --> CMP[["compare: chart 3b, then delivery.plan: chart 7"]]
    CMP --> H18["save nws-forecast.json if anything changed: items, ended,<br/>outbox, sent, and the newest forecast time with<br/>its cell's mark"]
    H18 --> H21["staleness: no good poll for over<br/>nws_forecast_minutes (180 by default)"]
    HF --> H21
    H14 --> H21
    H21 --> H19{"no enabled trigger reads it, nothing started,<br/>nothing queued, and the state saved?"}
    H19 -->|yes| H20(["no longer polled: it stops counting<br/>towards /health and the staleness email"])
    H19 -->|no| H22["wait 15 min from the end of the last request"]
    H22 --> H1
```

### 3b. Lows and highs, and a forecast trigger's window

`nws_forecast.diff` tracks each low or high over its range, and a trigger matches one
while its whole-degree value is strictly past the threshold and its range overlaps the
next `within_hours`. A trigger with more conditions under `or` matches one that any of
them does, each with its own metric, threshold and window. A `started` whose retry comes
after its range has ended still goes where the trigger reports `ended`, so its `ended`
follows.

```mermaid
flowchart TD
    D0(["nws_forecast.diff, after a good poll"]) --> D1(["each item tracked"])
    D1 --> D2["latest version: the response's if it lists the item,<br/>otherwise the one held (a value the forecast drops<br/>is kept until its range ends)"]
    D2 --> D3{"latest range has passed?"}
    D3 -->|yes| D4["ended, expired; remembered until<br/>a day after the later of the two ranges"]
    D3 -->|no| D12{"a value no place can have,<br/>held by 0.2.0 or before?"}
    D12 -->|yes| D13["ended, forecast_changed; not remembered,<br/>so its real value can start"]
    D12 -->|no| D5{"value or range changed?"}
    D5 -->|yes| D6["updated, carrying the version before"]
    D5 -->|no| D7["replaced silently by the newer forecast"]
    D0 --> D8(["each item in the response not tracked"])
    D8 --> D9{"remembered as ended, or its range over?"}
    D9 -->|yes| D10["ignored: a night that is over<br/>never gives a second alarm"]
    D9 -->|no| D11["started"]
    D4 & D6 & D7 & D11 & D13 --> M0[["delivery.plan: chart 7"]]
    M0 --> M1{"forecast trigger matches? By any one of its conditions:<br/>its metric; value in the trigger's unit, or the [units] default,<br/>rounded as the NWS shows it, halves up;<br/>strictly below or above (below = 32 is 31 or lower);<br/>range ends after now and begins before now plus within_hours"}
    M1 -->|"first matches, even with no change,<br/>as the window reaches a range"| M2["started"]
    M1 -->|"still matches, item updated"| M3{"whole-degree value in the<br/>unit it started in changed?"}
    M3 -->|yes| M4["updated"]
    M3 -->|no| M5["nothing sent"]
    M1 -->|"item ended"| M6["ended, with the item's reason"]
    M1 -->|"no longer matches after an update,<br/>trigger unchanged, and it matched the version before<br/>(judged at its last moment if that range has passed)"| M7["ended, forecast_changed:<br/>back past the threshold, or out of the window"]
    M1 -->|"no longer matches because the trigger changed:<br/>a threshold, metric or window, or a condition taken away"| M8["ended, trigger_changed"]
    M1 -->|"another unit"| M9["ended, trigger_changed, in the old unit,<br/>then started again in the new one if it still matches"]
    M2 -.->|"a try failed, and the retry comes<br/>after its range has ended"| M10{"trigger reports ended?"}
    M10 -->|yes| M11["still sent, and the ended<br/>the next poll queues follows it; but once that ended<br/>is queued, a start known not to have arrived<br/>is dropped with it"]
    M10 -->|no| M12["dropped: alone it would be<br/>an alarm for a night that is over"]
```

The late `started` is decided in the sender, so its whole path is drawn in
[deliveries.md](deliveries.md); it appears here because it is a forecast rule.

## 4. SPC categorical outlook

Every 5 minutes the Day 1, 2 and 3 categorical files are fetched, each asking only for a
copy newer than the last one seen. A forecast period is the SPC's own day, 12Z to 12Z,
and keeps one identity as it moves from the Day 3 file through Day 2 to Day 1's updates.
Which period is today's depends on the local date at the point, so its time zone is
looked up in `/points` once a day. A risk area whose shape is empty, has lost a part or
has a ring that is shorter than 4 positions or does not end where it starts, and a
feature naming no category, fail the poll.

```mermaid
flowchart TD
    K0(["SpcOutlookPoller exists while an enabled outlook trigger reads it,<br/>or spc-outlook.json holds something to finish"]) --> K1{"time zone known,<br/>and looked up within 24 h?"}
    K1 -->|no| K2["fetch_point: GET /points/lat,lon for its time zone"]
    K2 -.->|"fails, with a zone already known"| K3["keep the zone, warn once, try again next poll"]
    K2 -.->|"fails, with none known"| KF(["FetchError: the poll fails, nothing changes"])
    K1 -->|yes| K4
    K2 --> K4
    K3 --> K4["for Day 1, 2 and 3: GET dayNotlk_cat.lyr.geojson<br/>with If-None-Match and If-Modified-Since,<br/>whole request within 25 s"]
    K4 -->|"304"| K5["that file unchanged: its period as last read"]
    K4 -.->|"not 200, not JSON, not a FeatureCollection<br/>with at least one feature"| KF
    K4 -->|"200"| K6["spc_outlook.parse, each feature:<br/>ISSUE and EXPIRE, category from LABEL, or DN<br/>(TSTM 2, MRGL 3, SLGT 4, ENH 5, MDT 6, HIGH 8)"]
    K6 --> K7{"category named?"}
    K7 -->|"neither label nor number"| KX["ValueError"]
    K7 -->|"named but not known"| K8["left out: never higher than those known"]
    K7 -->|known| K9{"geometry.is_area: a polygon, multipolygon<br/>or collection, every ring closed (ending where it starts)<br/>and at least 4 positions long?"}
    K9 -->|"no, missing, empty, partly lost or not closed"| KX
    K9 -->|yes| K10["geometry.contains: even-odd test of the point;<br/>keep the highest category whose area holds it"]
    K10 --> K11{"all features read:<br/>every one on the same issue and expiry?"}
    K11 -->|no| KX
    KX -.-> KF
    K11 -->|yes| K12["OutlookItem: id categorical/start, valid 12Z to 12Z,<br/>local_date, outlook_day, issued_at,<br/>category with level 0 to 5, or null outside every area"]
    K5 --> K13
    K8 --> K11
    K12 --> K13["newest: of two files' copies of one period,<br/>the later issue, then the lower day number"]
    K13 --> K14(["spc_outlook.diff, each period"])
    K14 --> K15{"tracked, and past 12Z at its end?"}
    K15 -->|yes| K16["ended, expired; remembered a day"]
    K15 -->|"tracked, not over"| K17{"a copy in the files,<br/>issued no earlier than the one held?"}
    K17 -->|no| K18["kept as held: a period that leaves the files,<br/>or an older copy from a cache, changes nothing"]
    K17 -->|"yes, category level changed"| K19["updated, previous_category =<br/>the category held"]
    K17 -->|"yes, same level"| K20["replaced silently, keeping previous_category"]
    K15 -->|"not tracked, not remembered, not over"| K21["started, previous_category null"]
    K16 & K19 & K20 & K21 --> KT[["delivery.plan: chart 7"]]
    KT --> KM{"categorical trigger matches? By any one of its conditions:<br/>level at or above its at_least;<br/>to start, local_date is today, tomorrow or the day<br/>after by its day; once started, the conditions<br/>of the day it started under decide, and once it meets<br/>none of them, those of the day it is by then"}
    KM -->|"first matches"| KS["started"]
    KM -->|"level changed, still at or above"| KU["updated"]
    KM -->|"period over at 12Z"| KE1["ended, expired"]
    KM -->|"a later issue lowers it below at_least"| KE2["ended, forecast_changed"]
    KM -->|"lowered below the day it started under,<br/>still at or above the day it is now"| KU2["updated, and held to that day from then"]
    KM -->|"no condition left for the day<br/>it started under"| KE3["ended, trigger_changed; a period of a day<br/>the trigger has now starts if it matches"]
    KM -->|"pointed at another target"| KE4["ended, trigger_changed at the old one,<br/>started at the new one, even after midnight"]
```

Tomorrow's risk is not ended at local midnight when it becomes today's: the day is
checked only to start, so a receiver's reminders run until the weather is over. A
trigger added or enabled after midnight does not start a period that is no longer its
day.

A trigger with more conditions under `or` can ask for one level tomorrow and another
today. A period starts under a condition on its day, and from then on that day's
conditions decide. So a period that started as today's, at the level asked of today, ends
when it is lowered below that level, though less is asked of tomorrow. One case moves a
period to another day's conditions: started as tomorrow's, it becomes today's at
midnight, and if it is then lowered below what tomorrow asked but still meets what today
asks, it goes on with an `updated` and is held to today's condition from then.

## 5. SPC probabilities

Days 1 and 2 also have a probability file and a conditional intensity file for each of
tornado, wind and hail. They are fetched only for the hazards a trigger reads, and a
hazard that fails holds up neither the categorical outlook nor the other hazards. An
empty or partly lost risk area fails the read, by the same test as chart 4. The
staleness log line and email name the hazards that went unread, say so again when more
goes unread, and have an all-clear of their own.

```mermaid
flowchart TD
    Q0(["each poll, after the categorical files (chart 4)"]) --> Q1["hazards(): those an enabled probability trigger reads<br/>in any of its conditions, or one a trigger has started<br/>(an item id starting tornado/, wind/ or hail/ in its memory)"]
    Q1 --> Q2["a hazard no longer wanted: its files and readings are dropped;<br/>its periods stay tracked until they end at 12Z"]
    Q2 --> Q3(["each hazard wanted"])
    Q3 --> Q4["fetch all four files first:<br/>day1 and day2 otlk_torn, wind or hail,<br/>and otlk_cigtorn, cigwind or cighail,<br/>each with If-None-Match and If-Modified-Since"]
    Q4 -.->|"any fetch fails: both days<br/>keep what they held"| QH["hazard unread this poll: a day not read keeps<br/>what it held; all four files asked for in full next time"]
    Q4 --> Q5(["Day 1, then Day 2, where either file changed"])
    Q5 --> Q6{"both files on the same issue and expiry?"}
    Q6 -->|"no: one written, the other not yet"| Q7["NotTogether: that day keeps what it held,<br/>and so does Day 2 when Day 1 disagrees"]
    Q7 --> QH
    Q6 -->|yes| Q8["percent: the highest DN, or LABEL as a fraction,<br/>whose area holds the point, 0 outside every area.<br/>Group: the highest CIG1 to CIG3 holding it, or null"]
    Q8 -.->|"unreadable feature or lost area (ValueError)"| QH
    Q8 --> Q9["OutlookItem: id hazard/start,<br/>probability percent and conditional_intensity,<br/>no previous value"]
    Q9 --> Q10["hazard read: its time of last good read noted"]
    Q10 --> Q11[["spc_outlook.diff as in chart 4:<br/>updated when the percent or group changes"]]
    QH --> Q11
    Q11 --> Q12["listed for Sender.settle: every period not over,<br/>except a hazard unread this poll, so a start saved<br/>before a restart waits until its files are read again"]
    Q12 --> QT[["delivery.plan: chart 7"]]
    QT --> QM{"probability trigger matches? By any one of its conditions:<br/>its hazard; percent at or above at_least_percent;<br/>with require_conditional_intensity, CIG1 or higher;<br/>day today or tomorrow, checked only to start;<br/>once started, the hazard's conditions<br/>of the day it started under decide, and once it meets<br/>none of them, those of the day it is by then"}
    QM -->|"first matches"| QS["started"]
    QM -->|"percent or group changed, still matches"| QU["updated"]
    QM -->|"a later issue drops it below"| QE["ended, forecast_changed"]
    QM -->|"period over, no condition left for the hazard<br/>and day it started under, lowered but still meeting<br/>the day it is now, or pointed at another target"| QO["as for a categorical trigger in chart 4"]
    QM -->|"tomorrow is only in the Day 3 file,<br/>about an hour after local midnight"| QW["no hazard item for tomorrow yet:<br/>nothing starts or ends until Day 2 is issued"]
    QH --> QST{"hazard unread for over<br/>spc_outlook_minutes (120 by default)?"}
    QST -->|yes| QSE["source stale: the log line and email<br/>name the hazards' probabilities as unread,<br/>and are said again when more goes unread;<br/>the all-clear says no hazard's probabilities are overdue any more"]
```

`day_after_tomorrow` is refused for a probability trigger when the configuration is
loaded, since the SPC publishes no single-hazard probability for Day 3. That goes for a
condition under `or` as well.

A probability trigger with conditions on two hazards reads both, and each hazard's period
is an item of its own. A tornado risk and a hail risk that both meet their conditions are
two `started`s. The trigger counts as read only as lately as the hazard read longest ago,
and its sensor is unavailable while a file for any one of its conditions is unread or does
not cover that condition's day yet, unless it is on already for another of them: a tornado
risk that is known still shows while the hail files cannot be read.

## 6. SPC mesoscale discussions

The SPC publishes no GeoJSON for discussions, so they are read from their product text
through the NWS API. The text format drawn here has not been checked against live data:
the exact wording of the watch probability line, how longitudes west of 100 W are
written, and the list's address all want checking against the live API before this is
relied on.

### 6a. One poll: the list and the texts

Every 2 minutes the list is fetched, and each recent discussion's text is fetched once.
A product id is used only when the whole id is safe in a URL, and "recent" is counted
back from the server's time. A text that cannot be read counts towards staleness until
it is 12 hours old, and the staleness log line and email name the texts as what went
unread.

```mermaid
flowchart TD
    L0(["SpcMdPoller exists while an enabled discussion trigger reads it,<br/>or spc-md.json holds something to finish"]) --> L1["spc_md.fetch_list: GET /products/types/SWO/locations/MCD<br/>with the contact address, within 25 s"]
    L1 -.->|"not 200, not JSON, no @graph"| LF(["FetchError: the poll fails, nothing changes"])
    L1 --> L2["each entry: its id, only if it is letters, digits<br/>and hyphens, 1 to 80 of them, with nothing after,<br/>and its issuanceTime; any other entry left out"]
    L2 --> L3["cutoff: 12 h back from the later of the server's time<br/>(the trusted clock without one) and the newest product listed"]
    L3 --> L4["wanted: products issued at or after the cutoff,<br/>not read this run, not found unreadable"]
    L4 --> L5["fetch their texts 4 at a time: GET /products/id, productText"]
    L5 -.->|"fails"| L6["logged once; tried again next poll;<br/>failing since its first failure"]
    L5 --> L7["spc_md.read: Mesoscale Discussion NNNN,<br/>Valid DDHHMMZ - DDHHMMZ, LAT...LON block"]
    L7 -.->|"no number, window or area,<br/>or fewer than 3 points"| L8["logged once, not fetched again this run;<br/>counts towards staleness while issued after the cutoff,<br/>from when it first failed to fetch if it had"]
    L7 --> L9["each point LLLLOOOO: latitude LLLL/100;<br/>longitude west OOOO/100, plus 100 degrees<br/>when OOOO is under 5000"]
    L9 --> L10["window: each DDHHMM in the month issued or either side,<br/>whichever is nearest; an end at or before its start is a day later"]
    L10 --> L11["key YYYY-NNNN, the year the window starts"]
    L11 --> L12{"geometry.contains: the area holds the point?"}
    L12 -->|no| L13["read: this key, does not cover the point"]
    L12 -->|yes| L14["read: DiscussionItem with number, concerning,<br/>valid_from, valid_to, url, and the watch probability<br/>from Probability of Watch Issuance...NN percent,<br/>null if absent or over 100"]
    L13 --> L15
    L14 --> L15["forget products that left the list; failing texts<br/>count only while issued after the cutoff"]
    L6 --> L15
    L8 --> L15
    L15 --> L16[["compare and diff: chart 6b"]]
    L16 --> L17{"list unfetched, or a text failing or unreadable,<br/>for over spc_md_minutes (30 by default)?"}
    LF --> L17
    L17 -->|"yes, the list"| L18["stale: no successful fetch"]
    L17 -->|"yes, only texts"| L19["stale: the text of one or more discussions<br/>could not be fetched, or read"]
    L17 -->|no| L20["wait 2 min from the end of the last request"]
    L18 --> L20
    L19 --> L20
    L20 --> L1
```

### 6b. Corrections, and what each discussion does

A corrected discussion is a new product under the same number, and the newest one
decides. The state file keeps when the newest product read for each discussion was
issued, so after a restart an older product does not decide before the newest one's
text is read again. An `ended` carries the window a correction closed, rather than the
one first given.

```mermaid
flowchart TD
    R0(["SpcMdPoller.compare"]) --> R1["per key, the newest product read this run"]
    R1 --> R2{"the saved winner for this key<br/>was issued later?"}
    R2 -->|yes| R3["not decided yet: the discussion held, if any,<br/>stays as it was until the newest text is read again"]
    R2 -->|no| R4["if the winner changed: recorded, saved in spc-md.json,<br/>and the discussion marked newer"]
    R4 --> R5{"newest product covers the point?"}
    R5 -->|yes| R6["current"]
    R5 -->|no| R7["withdrawn"]
    R3 & R6 & R7 --> R8(["spc_md.diff, each discussion tracked"])
    R8 --> R9{"withdrawn?"}
    R9 -->|yes| R10["ended, gone; not remembered,<br/>so a later issue can cover the point again"]
    R9 -->|no| R11{"the newest version's window has closed?"}
    R11 -->|yes| R12["ended, expired, carrying the newest version,<br/>so it names the window that closed;<br/>remembered a day after the later window end"]
    R11 -->|no| R13{"newest version differs from the one held?"}
    R13 -->|yes| R14["updated: a correction can change the window,<br/>what it concerns or the watch probability"]
    R13 -->|no| R15["kept"]
    R8 --> R16(["each discussion current, not tracked before, window open"])
    R16 --> R17{"remembered as ended?"}
    R17 -->|no| R18["started"]
    R17 -->|"yes, and marked newer"| R19["started again for the rest of its window:<br/>a correction whose text came after the first end"]
    R17 -->|"yes, not newer"| R20["ignored"]
    R10 & R12 & R14 & R15 & R18 & R19 --> R21["listed for Sender.settle: only discussions whose<br/>newest product was read this run, so a start saved<br/>before a restart waits for the text to be read again"]
    R21 --> RT[["delivery.plan: chart 7"]]
    RT --> RM{"discussion trigger matches?<br/>without min_watch_probability_percent, any discussion;<br/>with it, a stated probability at or above it"}
    RM -->|"first matches"| RS["started"]
    RM -->|"corrected, still matches"| RU["updated"]
    RM -->|"window closed, or moved off the point"| RE["ended, expired or gone"]
    RM -->|"a correction lowers the probability below the minimum"| RF["ended, forecast_changed"]
```

## 7. How any trigger decides its transitions

`delivery.plan` runs once per good poll for one source, with that poll's changes, the
items now tracked and what each trigger has started (`sent`, kept in the source's state
file). Every trigger on the source takes part: a trigger starts for an item when the
item first matches it, ends it at the target it started it at, and tells that target to
stand down when the trigger itself stops reporting an item still in force. Triggers are
read when the service starts; a save in the settings UI starts it again in the same
process.

```mermaid
flowchart TD
    P0(["plan(changes, tracked, sent, triggers, source)"]) --> P1["configured: triggers on this source;<br/>active: those enabled"]
    P1 --> P2(["each trigger in sent that is no longer active:<br/>disabled, removed, or now reading another source"])
    P2 --> P3["its name and report as configured,<br/>or as remembered if it was removed"]
    P3 --> P4{"each item it started"}
    P4 -->|"the item ended this poll"| P5["ended with the item's own reason,<br/>if its report includes ended"]
    P4 -->|"still tracked"| P6["ended, trigger_changed, only if it reported<br/>both started and ended when it started the item"]
    P4 -->|"neither"| P7["nothing to send"]
    P5 & P6 & P7 --> P8["its memory is then dropped"]
    P8 --> P26
    P1 --> P9(["each active trigger, each change this poll"])
    P9 --> P10{"which change?"}
    P10 -->|"ended"| P11{"started by this trigger?"}
    P11 -->|yes| P12["ended, expired or gone, to the target<br/>it started at, if it reports ended"]
    P11 -->|no| P13["nothing: no end without a start"]
    P10 -->|"started or updated,<br/>not started by this trigger"| P14{"matches? (per source:<br/>event name ignoring case; charts 3b, 4, 5, 6b;<br/>by any one condition, where there are several)"}
    P14 -->|yes| START[["start: remember target, whether it reports<br/>both started and ended, a forecast's unit,<br/>the day of the outlook condition it met;<br/>send started if it reports it"]]
    P14 -->|no| P13
    P10 -->|"started or updated,<br/>started by this trigger"| P15{"still matches, judged as started<br/>(an outlook by the conditions of the day<br/>it is held under, whichever day it is by now)?"}
    P15 -->|"yes, same target, day and unit"| P16["updated, if it reports updated<br/>(a forecast only when its whole degree changed)"]
    P15 -->|"yes, but moved: another target, no condition left<br/>for an outlook's day, a forecast's unit"| RESTART["ended, trigger_changed at the old target,<br/>then start again if it matches there<br/>(the day is checked again only for a new day)"]
    P15 -->|"no, but an outlook period that meets a condition<br/>for the day it is now"| P15K["held to that day from now: updated, if it changed<br/>and the trigger reports updated. Pointed at another target<br/>as well: ended, trigger_changed at the old one<br/>and started at the new one, in the same poll"]
    P15 -->|"no, and no such condition"| P17{"a forecast, outlook or discussion, trigger not moved,<br/>and the trigger as it is matched the version before?"}
    P17 -->|yes| P18["ended, forecast_changed:<br/>the item's own end for this trigger"]
    P17 -->|"no: its events, a threshold or its conditions were edited,<br/>or an alert was updated into another event"| P19["ended, trigger_changed"]
    P9 --> P20(["then each tracked item with no change this poll"])
    P20 --> P21{"started by this trigger?"}
    P21 -->|"no, and it matches"| CATCH["catch up: start, as when the trigger is added,<br/>enabled or retargeted, or a forecast range enters its window"]
    P21 -->|"yes, but no longer matches"| P19
    P21 -->|"yes, but moved"| RESTART
    CATCH --> START
    P19 --> P22{"reported both started and ended<br/>when it started the item?"}
    RESTART --> P22
    P22 -->|yes| P23["the trigger_changed ended goes to the target it started at"]
    P22 -->|"no: a receiver that hears only ends<br/>would take it for the all-clear"| P24["not sent"]
    P12 & P16 & P18 & P23 & START --> P25["forget items it remembers that are no longer tracked"]
    P25 --> P26(["deliveries queued, each with a fresh id:<br/>Sender, deliveries.md.<br/>Memory saved as sent: name, report, and per item<br/>target, expects_end, unit, day"])
```

A trigger that was removed is remembered by name and report only long enough to end
what it started: its entry in `sent` is used at the first good poll after the change and
then dropped. A `started` or `updated` saved before the change is not sent if the
trigger no longer reports it to that target; that check is made in the sender, and drawn
in [deliveries.md](deliveries.md).
