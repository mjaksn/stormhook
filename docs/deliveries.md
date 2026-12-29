# How a transition reaches its receiver, and the settings UI

Each transition a trigger reports becomes one delivery: a JSON `POST` to the trigger's
target, saved before it is first sent, kept in order with the others for the same
trigger, item and target, and tried up to three times. A trigger that expects a callback
then waits for the receiving automation to say it ran, and the failure email tells the
owner when it does not. The settings UI sits beside all of this on the same port: its
pages edit both configuration files, send a made-up test to a trigger's target, and list
the newest outcomes. The first three sections follow a delivery from the poll that
planned it to its outcome, through a restart and its callback. Then comes the failure
email, and last the settings UI: signing in, saving, and sending a test.

Two things hold throughout. A target URL is a secret, since a Home Assistant webhook id
is the whole of its key, and so is a callback token: a delivery stores its target's id,
never the URL, and nothing logs either one; an error whose text could quote one is
logged by its type alone. And every time a payload or an email carries comes from the
time stormhook trusts: the wall clock, or, while that is more than 5 minutes off the
time a source's server gave, the server's time carried forward on the monotonic clock
until the two agree within a minute.

How each source plans its deliveries is drawn in [sources.md](sources.md), and the
process they all run in, from startup to shutdown, in [program-flow.md](program-flow.md).

The charts draw stormhook as it is in `main`. They were checked in full against commit
`4a7d795`; a change made since is drawn with the commit that made it. The first release,
0.1.0 (tag `v0.1.0`), is later than that commit and includes those changes.

## 1. The payload and the delivery

**From a poll to the lanes**

Each source's poller plans deliveries only from a good poll; a failed fetch changes
nothing. A delivery is saved in the source's state file before anything can send it, and
each lane, one for each trigger, item and target, sends one delivery at a time in the
order they were queued: an `updated` is never sent before its `started`, and nothing of
a run is sent after its `ended`. That is the order of sending, not a promise that the
receiver hears every step: a trigger reports only the transitions it chose, a `started`
that fails does not hold back what follows it, and an item can start again after it
ended, as an outlook that crosses its threshold again or a corrected discussion can,
which begins a new run. Lanes run side by side, so one target that does not answer holds
up no other.

```mermaid
flowchart TD
    P(["A good poll of one source:<br/>NWS alerts, the NWS forecast,<br/>SPC outlooks or SPC discussions"]) --> J["Judged by the trusted clock"]
    J --> CMP["Compared with what was tracked:<br/>items started, updated and ended"]
    CMP --> PLAN["plan(): a Delivery for each transition<br/>a trigger reports. id dlv_ and 20 random<br/>characters; the target by its id, never its URL"]
    PLAN --> ADD["Sender.add: staged, not yet sendable"]
    ADD --> FIRST{"First good poll<br/>since the start?"}
    FIRST -->|"yes"| CB["Time the callbacks kept from<br/>before the start: section 3"]
    FIRST -->|"no"| SET
    CB --> SET["Sender.settle: hold or drop a start known<br/>not to have arrived: section 2"]
    SET --> SAVE["Save the source's state file, owner-only,<br/>when anything changed: items, what each<br/>trigger started, the outbox"]
    SAVE -.->|"disk refuses"| WARN["Logged once. The deliveries still go,<br/>and a restart before a good save may<br/>plan them again under new ids"]
    SAVE --> WAKE["Sender.wake: release what is staged<br/>and not held"]
    WARN --> WAKE
    WAKE --> RUN["Sender.run: start a lane task for each<br/>trigger, item and target with something<br/>released and no task already"]
    RUN --> LANE["The lane takes its oldest delivery"]
    LANE --> ONE[["One delivery: the next chart"]]
    ONE -->|"done: sent, failed or dropped"| LANE
    LANE -->|"nothing left"| QUIT(["The lane task ends"])
```

**One delivery in its lane**

The payload holds `schema` (`stormhook.delivery/1`), `delivery` (`id`, the same on
every try; `attempt`, 1 on the first; `sent_at`; `test`, false; and `callback`, a URL, an
MQTT topic and `expires_at`, or null), `trigger` (`id` and `name`), `transition` and `item`, which
carries `end_reason` on an `ended`. Every time is UTC to the second with a `Z`, and the
configured location is never in it. There are three attempts, at once, then after 30
seconds and after 90 more, and only for a failure another try could fix; a 2xx means
only that the receiver answered. Time passing alone does not make a forecast start or
update obsolete when its trigger reports `ended`.

```mermaid
flowchart TD
    H(["The head of a lane"]) --> ST1{"Overtaken or obsolete?"}
    ST1 -->|"overtaken: a started known not to have<br/>arrived, and its ended is queued, or with<br/>no ended queued, the item is no<br/>longer tracked"| OVT["Drop it and the lane up to its end,<br/>save the state file"] --> SKIP
    ST1 -->|"obsolete: not an ended, and the trigger is<br/>removed, disabled, on another source, target<br/>or day, no longer reports the transition,<br/>or no longer watches the item. Time passing<br/>alone does not count for a forecast start<br/>or update when the trigger reports ended"| SKIP["history: skipped. Its callback record<br/>forgotten. Logged as a warning"]
    ST1 -->|"no"| CONF{"Did its automation call<br/>back between tries?"}
    CONF -->|"yes"| SKIP2["history: skipped, not sent again"]
    CONF -->|"no"| EXP["Expects a callback only while its trigger<br/>is enabled, expects one, reads this source<br/>and still points at this target; otherwise<br/>any record saved for it is forgotten"]
    EXP --> URL{"The target's URL<br/>in secrets.toml?"}
    URL -->|"none, for an ended to a target the<br/>trigger has left, since removed"| GONE["history: skipped, nobody to tell"]
    URL -->|"none otherwise"| FAIL
    URL -->|"yes"| MARK["attempts plus 1 and in_flight true,<br/>then save the state file"]
    MARK --> STAMP["sent_at from the trusted clock"]
    STAMP --> ISCB{"Expects a callback?"}
    ISCB -->|"yes"| REC["callbacks.json record: sending,<br/>expires_at = sent_at + timeout_seconds,<br/>saved before the request. The url is<br/>base_url/callbacks/ and the token, and with a<br/>broker mqtt_topic is topic/callback/ and it"] --> AGAIN
    ISCB -->|"no"| AGAIN{"Overtaken, obsolete or called<br/>back during those saves?"}
    AGAIN -->|"overtaken or obsolete"| SKIP
    AGAIN -->|"called back"| SKIP2
    AGAIN -->|"no"| POST["Build the payload and POST it as JSON:<br/>10 s for each read or write,<br/>20 s for the whole request"]
    POST --> RES{"Answer?"}
    RES -->|"2xx"| OK["With a callback: the record turns waiting,<br/>its timeout counting from this try"]
    OK --> SENT["history: sent, and the receiver answered,<br/>or sent and waiting for the callback.<br/>Logged as delivered"]
    RES -->|"5xx, 408 or 429, no answer in 20 s,<br/>refused, reset or timed out"| RETRY{"3 attempts counted?<br/>a restart always allows<br/>one more"}
    RES -->|"any other status, or a URL<br/>the client will not use"| FAIL
    RETRY -->|"yes"| FAIL
    RETRY -->|"no"| CLR{"Every try so far refused before<br/>any of the request was sent?"}
    CLR -->|"yes"| UNM["in_flight false, save"] --> WAIT
    CLR -->|"no: it may have arrived,<br/>even with an error status"| WAIT["Wait 30 s after the first try,<br/>90 s after the second"]
    WAIT --> AGAIN2{"Overtaken, obsolete or called<br/>back during the wait?"}
    AGAIN2 -->|"overtaken or obsolete"| SKIP
    AGAIN2 -->|"called back"| SKIP2
    AGAIN2 -->|"no"| MARK
    H -.->|"an error in stormhook itself"| FAIL
    FAIL["failed_deliveries plus 1, history: failed,<br/>logged with the status or error type"] --> FEMAIL{"Expects a callback?"}
    FEMAIL -->|"yes"| EM["Record turns failed,<br/>failure email: section 4"] --> OUT
    FEMAIL -->|"no"| OUT
    SKIP & SKIP2 & GONE & SENT --> OUT(["Leaves the outbox, the state file is saved,<br/>and the lane takes its next"])
```

`failed_deliveries` is the count `/health` and the status page show, over every source,
since the service started. A delivery that is skipped is not counted: it was rightly not
sent.

## 2. After a restart

A delivery interrupted by a stop is still in its source's outbox, with the attempts and
the in-flight mark as last saved, and nothing in the outbox is sent before the source's
first good poll, which judges the items by a clock that can be trusted. A `started` that
may have reached its receiver goes again with the same `delivery.id`, which is how the
receiver can tell a repeat. One known not to have arrived is held while the response
does not list its item. Once its `ended` is queued it is dropped with what follows it up
to and including that `ended`, and once the item is no longer tracked, with everything
after it in the lane, so the receiver does not get an alarm for weather that ended while
stormhook was down. A later `started` queued after that `ended` begins a new run and is
decided on its own. The same hold covers a `started` a trigger sends to catch up,
restart or not. If the save before a request fails, the file still says the delivery was
never tried, and a restart may then drop a `started` that did arrive. Every save in the
settings UI is such a restart.

```mermaid
flowchart TD
    R(["stormhook starts, or starts again<br/>after a save in the settings UI"]) --> LOAD["Each source loads its state file"]
    LOAD --> PT{"Kept for this point,<br/>and readable?"}
    PT -->|"another point, none recorded,<br/>or a state file that cannot be read"| EMPTY(["Tracking from nothing: the outbox is lost,<br/>and items a trigger matches start again"])
    PT -->|"yes, or a point file<br/>that cannot be read"| STAGE["The outbox is staged in order, with<br/>attempts and in_flight as saved"]
    STAGE --> WAITP["Nothing is sent until the source's<br/>first good poll"]
    WAITP --> POLL["First good poll: new deliveries are planned<br/>and staged after the saved ones"]
    POLL --> CBS["The callbacks kept from before are<br/>timed: section 3"]
    CBS --> LN["Sender.settle, lane by lane"]
    LN --> UN{"A started known not to have arrived?<br/>never tried, or every try refused<br/>before any of it was sent"}
    UN -->|"no, or it may have arrived"| REL["Released: sent again with the same<br/>delivery.id, attempt counting on,<br/>and its ended after it"]
    UN -->|"yes"| ENDQ{"Its ended queued<br/>behind it?"}
    ENDQ -->|"yes"| DROPE["Drop the start and what follows it,<br/>up to and including its ended. A later<br/>started in the lane is a new run,<br/>decided on its own"]
    ENDQ -->|"no"| TR{"Item still tracked?"}
    TR -->|"no"| DROP["Drop the start and everything<br/>after it in the lane"]
    DROPE --> DREC
    TR -->|"yes"| LS{"Listed in this<br/>response itself?"}
    LS -->|"yes"| REL
    LS -->|"no: perhaps cancelled while stormhook was<br/>down, still tracked until a second<br/>response leaves it out"| HOLD["Held: the lane stays staged<br/>through the wake"]
    HOLD -.->|"the next good poll"| LN
    DROP --> DREC["history: skipped, it ended or its trigger stopped<br/>reporting it there before its start could be sent.<br/>Callback records forgotten. Logged as a warning"]
    DREC --> SV["Save the state file, then wake"]
    REL --> SV
    SV --> LANES[["The lanes: section 1"]]
```

Known not to have arrived means the in-flight mark is clear. It is saved before each
request and cleared only while every try so far failed to connect, timed out connecting
or waiting for a connection, or was refused by a proxy or the client before anything
went out. An error status never clears it, since a proxy in front of the receiver can
answer 502 or 504 after passing the request on.

## 3. The callback

A delivery from a trigger with `expect_callback` carries `delivery.callback`: a URL
holding a token, and the `expires_at` of that try. The token is `cb_` and the
HMAC-SHA256 of `delivery.id` under the key in `callback.key`, in URL-safe base64, so
every try of one delivery carries the same token and a callback for a try whose answer
was lost still counts. The automation's last action posts to it. With an MQTT broker set
there is also a topic holding the token, to publish to instead. Where both are set, the
topic is left out once stormhook has not been able to listen to the broker for two
minutes. What is awaited is kept in `callbacks.json`, owner-only, so a restart neither
forgets a wait nor turns away its callback.

**A callback arrives: `POST /callbacks/{token}`**

```mermaid
flowchart TD
    C(["POST /callbacks/{token}<br/>from the automation's last action"]) --- RED["uvicorn's access log shows the path as<br/>/callbacks/[redacted], percent-encoded<br/>forms included"]
    C --> T{"A test's token,<br/>still awaited?"}
    T -->|"yes"| BODY
    T -->|"no"| K{"A delivery's token? compared in<br/>constant time with every record"}
    K -->|"unknown, used up, already confirmed,<br/>or 24 h past its deadline once that is timed.<br/>A record kept from before a restart has none<br/>until the source's first good poll"| E404["404, whatever the body"]
    K -->|"yes"| BODY["Read the body, up to 16 KiB"]
    BODY --> PARSE{"Readable? empty, or JSON with<br/>status succeeded, or failed<br/>with an optional text reason"}
    PARSE -->|"no, or over 16 KiB"| E422["422: the token is not used up,<br/>so a corrected call still counts"]
    PARSE -->|"yes, for a test"| PROBE["The test ends: section 7"] --> E204T["204, or 404 if the test<br/>ended while the body was read"]
    PARSE -->|"yes"| STATE{"The record's state?"}
    STATE -->|"sending, or kept from before a<br/>restart and not yet checked<br/>against the outbox"| CONFD["confirmed: the sender makes no more tries,<br/>since sending again could run the automation<br/>twice. Kept until the outbox is saved<br/>without the delivery"]
    STATE -->|"waiting: in time"| USE["Record removed, token used up"]
    STATE -->|"missed or failed: late,<br/>the failure email went already"| USE
    CONFD --> SAID
    USE --> SAID{"What did it say?"}
    SAID -->|"failed, in time or late"| FE["Failure email: the automation failed,<br/>with its reason as plain text"]
    SAID -->|"succeeded, late"| LE["Failure email: the automation<br/>ran after all"]
    SAID -->|"succeeded, in time"| SV
    FE --> SV
    LE --> SV
    SV["Logged without the token or the reason; its<br/>history entry says how it ended, or the entry made<br/>when the receiver answers does;<br/>callbacks.json saved"] --> E204["204"]
```

**A callback arrives over MQTT**

The publisher that keeps the sensors listens under `<topic>/callback/` too, and takes
each message as it comes, in the order they came, whether or not the sensors can be
published. From there on the call is the same one. At a start, a source with a callback
still due gives the broker up to five seconds, before its first poll, to pass on what it
kept.

```mermaid
flowchart TD
    M(["A message on topic/callback/token,<br/>kept by the broker or not"]) --> SH{"Named like a token,<br/>and not empty?"}
    SH -->|"no: another device's, or<br/>stormhook's own clearing"| LEFT(["Left alone"])
    SH -->|"yes"| W{"A test or a delivery<br/>waits for the token?"}
    W -->|"no: unknown, or used up"| LN["Logged, without the token"] --> CLR
    W -->|"yes"| P{"JSON with status succeeded or<br/>failed, in 16 KiB at most?"}
    P -->|"no"| LU["Warning in the log: the token is<br/>not used up, so a corrected<br/>message still counts"] --> KEPT(["Left in the broker, so that no correction on<br/>its way is cleared with it: what counts later<br/>clears it, or the next connection after the<br/>token is no longer waited for"])
    P -->|"yes"| SAME["Taken as the POST above"] --> CLR["Cleared from the broker once callbacks.json is<br/>saved. A stop or a failed save before that has<br/>it come again, and a used token is turned away"]
```

**A record's life within one run**

The timeout runs from the try that was answered, on the monotonic clock, so NTP
putting the wall clock right moves no deadline.

```mermaid
flowchart TD
    S(["Each try of a delivery that expects a callback"]) --> SEND["sending: expires_at = sent_at + timeout_seconds,<br/>300 by default, saved before the request.<br/>No timer yet, so a delivery waiting to be<br/>tried again is not reported as missed"]
    SEND --> ANS{"How do the tries end?"}
    ANS -->|"a try answered 2xx"| WAIT["waiting: the timer runs from the<br/>monotonic time that try was sent"]
    ANS -->|"every try failed"| FAILED["failed: failure email saying the<br/>delivery failed, so it is not known<br/>whether the automation ran"]
    ANS -->|"the callback came between tries"| CONF["confirmed: no more tries"]
    ANS -->|"the delivery was dropped, or its trigger<br/>no longer expects a callback"| FORGET(["Record forgotten"])
    WAIT --> CB{"Callback before<br/>the timer?"}
    CB -->|"yes"| GONE(["Record removed, token used up"])
    CB -->|"no"| MISS["missed: missed_callbacks plus 1,<br/>warning logged, failure email saying<br/>no callback came in time; the history<br/>entry says so"]
    MISS --> LATEW{"A callback within 24 h<br/>of the deadline?"}
    FAILED --> LATEW
    LATEW -->|"yes"| LATE["Taken late, 204, and emailed: the automation<br/>ran after all, or failed, with its reason"] --> GONE
    LATEW -->|"no"| DROPPED(["Record dropped; the token now answers 404"])
    CONF --> SETTLED(["Removed once the source's outbox<br/>is saved without the delivery"])
```

**Across a restart**

A record is taken back at start, and its callback is taken at once, but nothing is timed
until the source's first good poll, by the time stormhook trusts, since a Raspberry
Pi's clock can be far off until NTP syncs. The records kept for a source that no poller
reads this run are timed at the first good poll of any source, leaving alone those still
being sent or confirmed, since their delivery may still be in that source's outbox.

```mermaid
flowchart TD
    L(["Start: callback.key and callbacks.json read"]) --> KEY{"callback.key?"}
    KEY -->|"missing"| NEWK["Make a 32-byte key, saved in hex,<br/>owner-only. One that cannot be saved<br/>is used until the next start, a save's<br/>restart included, with a warning"]
    KEY -->|"unreadable, or not a<br/>32-byte key in hex"| STOP(["stormhook exits, naming the file:<br/>a new key would turn away every<br/>callback still due"])
    KEY -->|"good"| REC
    NEWK --> REC["Records loaded; an unreadable<br/>callbacks.json is logged and<br/>counts as none"]
    REC --> FIRST["Each source's first good poll, before anything<br/>is sent: Callbacks.start with its outbox's ids"]
    FIRST --> IN{"Delivery still<br/>in the outbox?"}
    IN -->|"yes"| BACK(["Back to sending, or stays confirmed.<br/>Tried again with the same token"])
    IN -->|"no"| DL["Its deadline from the saved expires_at,<br/>turned into a monotonic one"]
    DL --> WHAT{"Saved state?"}
    WHAT -->|"confirmed"| RM(["Removed"])
    WHAT -->|"sending: the outbox was lost,<br/>by a new point or a state file<br/>that could not be read"| UNK["waiting, marked not known<br/>to have been answered"] --> PAST
    WHAT -->|"waiting"| PAST{"More than 24 h past<br/>the deadline?"}
    WHAT -->|"missed or failed"| LW(["Taken late until 24 h past<br/>the deadline, then removed"])
    PAST -->|"yes"| MISSNOW(["Failure email for the miss,<br/>then removed"])
    PAST -->|"no"| TIMER(["Timer for what is left, so one whose<br/>timeout passed while stormhook was<br/>down is emailed now"])
```

## 4. The failure email

stormhook emails its owner only about its own health, through the SMTP server in
`[email]`, to the `to` address in `secrets.toml`. An email never reports the weather for
its own sake: at most it names the item a delivery was about, and never an SPC outlook's
risk or a forecast's temperature. It never carries the location, a target URL, a
callback token or the contact address, and no trigger can choose it. Reports wait in
memory, so a stop drops those not yet sent, with a log line; every save in the settings
UI is such a stop.

**What raises an event, and how it is sent**

```mermaid
flowchart TD
    subgraph EV["What raises an event"]
        ST["A source goes stale, more of it goes<br/>unread, or it is current again"]
        DF["A delivery to a callback-expecting<br/>trigger's target failed"]
        CM["No callback within the timeout"]
        CF["A callback said failed, in time or late"]
        CL["A late callback said succeeded"]
    end
    ST & DF & CM & CF & CL --> SET{"[email] in config.toml<br/>and in secrets.toml?"}
    SET -->|"no"| NONE(["No email: the log, and Home Assistant's<br/>notification where one applies (below)"])
    SET -->|"yes"| Q["Mailer.report: queued in memory,<br/>noting when the first was reported"]
    Q --> G["Wait until 60 s after the first event"]
    G --> B["Take everything queued as one batch.<br/>A later event waits for the next email,<br/>60 s after its own first"]
    B --> COMP["compose(): plain text, oldest first, each event<br/>its time in UTC, a title and the detail.<br/>Subject: stormhook: and the title, or the<br/>number of reports and the first title.<br/>Ends saying it emails only about its own health"]
    COMP -.->|"an error in stormhook"| CERR["failed_emails plus 1, logged,<br/>the batch not emailed"]
    COMP --> TRY["Send on a thread of its own: TLS, STARTTLS or none,<br/>certificates checked, a server without STARTTLS<br/>refused, a login when username and password are set.<br/>30 s for each socket operation, 120 s for the try"]
    TRY -->|"sent, or taken with only<br/>the goodbye failing"| OK(["Logged: sent the failure email"])
    TRY -->|"failed"| RT{"Third try?"}
    RT -->|"no"| W["Wait 60 s after the first try,<br/>300 s after the second"] --> TRY
    RT -->|"yes"| GIVE(["failed_emails plus 1, logged<br/>by the error's type"])
```

**When a source goes stale, and comes back**

A source is stale when it has had no good poll for longer than its `[staleness]` limit
(an NWS alert that cannot be read is left out and logged, and does not count): by
default 10 minutes for NWS alerts, 180 for the forecast, 120 for SPC outlooks and 30 for
SPC discussions, measured on the monotonic clock. `/health` answers 503 while any polled
source is. Only SPC outlooks and SPC discussions can name a part, such as one hazard's
probabilities or a discussion's text, while the rest is fetched. A discussion's text
that was fetched but cannot be read counts as unread, as one that cannot be fetched
does.

```mermaid
flowchart TD
    W(["After each poll, and every 30 s for NWS<br/>alerts or every 60 s for the other sources"]) --> RET{"Retired? no trigger reads it and<br/>nothing is left to finish. NWS<br/>alerts never retire"}
    RET -->|"yes"| QUIET(["Never stale, nothing said"])
    RET -->|"no"| STL{"Stale now?"}
    STL -->|"yes"| NEWLY{"Stale at the<br/>last check?"}
    NEWLY -->|"no"| NOTE["Note when it was last read whole"] --> UNREAD
    NEWLY -->|"yes"| UNREAD["What is unread now:<br/>the whole source, or named parts"]
    UNREAD --> MORE{"Anything named now that was not<br/>named at the last check? another part,<br/>the whole source, or a part still unread<br/>once the source is fetched again"}
    MORE -->|"no"| QUIET2(["Nothing said: one part of several<br/>read again is not news while<br/>the source is still stale"])
    MORE -->|"yes"| STALE["Warning logged and a stale email: no successful<br/>fetch of the source for over N minutes, or the<br/>part named, such as the tornado probabilities have<br/>not been read for over N minutes. Weather they<br/>cover may go unreported until they are current"]
    STL -->|"no"| WAS{"Stale at the<br/>last check?"}
    WAS -->|"no"| QUIET3(["Nothing to say"])
    WAS -->|"yes"| CURRENT["The all-clear: fetched successfully again, with the<br/>last good fetch before it went stale and how many<br/>minutes earlier; or, where a part was named, that<br/>nothing is overdue now and when everything was last<br/>read. That matters when the outage also kept<br/>the stale email from going"]
```

**The notifications in Home Assistant**

In the Home Assistant app, the same events show as persistent notifications, titled
"Stormhook Issue" (`stormhook/notifications.py`). They do not depend on the email being
set up. A source's notification is worked out from what the source says now and not from
its events, so one left by an earlier start is dismissed too. One about an automation is
made once and left to the person.

```mermaid
flowchart TD
    T(["Every 5 s, with the token Home Assistant<br/>gives the app"]) --> S(["Each of the four sources:<br/>stormhook.nws.alerts.problem and the like"])
    S --> P{"Polled this run?"}
    P -->|"no"| D["Wanted: none"]
    P -->|"yes"| TR{"Stale at its last check?"}
    TR -->|"yes"| C["Wanted: one, in the failure email's words,<br/>replaced when more goes unread"]
    TR -->|"no"| RD{"Read whole since the start,<br/>or read by nothing now?"}
    RD -->|"yes"| D
    RD -->|"no"| L(["Left as it is: one from before<br/>a restart may still be true"])
    E(["For a trigger that expects a callback: a delivery failed,<br/>a callback was missed, or one said failed"]) --> W["Wanted: stormhook.callback.TRIGGER.problem,<br/>in the email's words, in place of the one before.<br/>stormhook never dismisses it"]
    C & D & W --> DIFF{"Differs from what Home Assistant last took,<br/>or a stale source's taken 10 minutes ago?"}
    DIFF -->|"no"| REST(["Nothing asked"])
    DIFF -->|"yes"| ASK["POST persistent_notification create or dismiss,<br/>through the Supervisor, 10 s at most.<br/>The message is escaped, so Markdown shows it as written"]
    ASK -->|"taken"| OK(["Remembered as said"])
    ASK -->|"an error status, or no answer"| RETRY(["Logged once, by the status or the error's type.<br/>Everything still due is tried again 30 s later;<br/>the status page and /health say so"])
```

A late callback that says success dismisses nothing: the notification stays for the person
to read, and the email's all-clear says the rest. A stop drops the notifications about
automations not yet made, with a log line, as it drops emails not yet sent.

**`stormhook --test-email`**

It sends one email with the saved settings, says whether it worked, and exits, without
starting the server. It prints neither address.

```mermaid
flowchart TD
    T(["stormhook --test-email"]) --> LD["Read config.toml and secrets.toml"]
    LD -->|"refused by the loader"| X1(["Exit, naming the file and the setting"])
    LD --> SET{"[email] in both files?"}
    SET -->|"no"| X2(["Exit: email is not set up"])
    SET -->|"yes"| SEND["Compose the test email, subject stormhook: test email,<br/>and send it once, with no retries, by the same<br/>send as the failure email"]
    SEND -->|"sent"| OK(["Says it was sent to the address<br/>in secrets.toml, exit 0"])
    SEND -->|"failed"| X3(["Exit naming the error's type and what to check:<br/>the login refused or needed, an address refused,<br/>the certificate, TLS and the port, the server's<br/>name, no answer in time, not reachable"])
```

**Send a test email**, on the settings page, takes the same send with the settings
saved at the click, on a thread a restart does not wait for. `POST /settings/email/test`
starts it, or says to save the email settings first; while it sends, a click says one
is already going, and the page asks `GET /settings/email/test` each second until it
shows "Sent" or "Not sent" with the same type and hint as above. It is never batched,
never counted in `failed_emails` and never in the delivery history.

## 5. The settings UI: first run and signing in

One local user signs in with a password. Until one is set, the pages lead only to
`/setup`, which also asks for a one-time code that stormhook writes to its log, so
whoever reaches the port first on the network cannot claim it. Every page is read from
the files on disk at each request, on a thread and two reads at a time at most, so that
a slow disk holds up no poll or delivery, and carries a strict Content Security Policy,
`no-store` and a refusal to be framed. An error shows as a page to a browser and as JSON
to anything else.

In the Home Assistant app the signing in is Home Assistant's: `/setup`, `/login`,
`/logout` and `/account` do not exist, and every request but those for `/health` and
`/callbacks/{token}` is refused with a 403 unless it comes from Home Assistant's proxy
and the proxy names the administrators' group among those of the person asking. A form
there passes the checks below, except that an `Origin` of `null` is let through, which
Home Assistant's own headers make a browser send, and Home Assistant may show the pages
in its frame.

**At each start, and on every page**

```mermaid
flowchart TD
    S(["Each start of the server: the first,<br/>and each after a save"]) --> PW{"[ui] password_hash<br/>in secrets.toml?"}
    PW -->|"yes"| NOCODE(["No setup code"])
    PW -->|"no"| CODE{"A code from an earlier start<br/>of this same process?"}
    CODE -->|"no"| NEW["A new code: ten random digits,<br/>written as two groups of five"] --> LOG
    CODE -->|"yes, kept"| LOG(["Logged as a warning: open /setup on the<br/>port and enter the setup code. Whoever can<br/>read the log is trusted with the service already"])
    REQ(["GET a page: /, /settings, /targets,<br/>/triggers and a trigger's own page,<br/>/history, /account"]) --> G1{"Password set?"}
    G1 -->|"no"| TOSETUP["303 to /setup"]
    G1 -->|"yes"| G2{"Session cookie signed for the<br/>stored hash and not expired?"}
    G2 -->|"no"| TOLOGIN["303 to /login"]
    G2 -->|"yes"| PAGE["200, setting the CSRF cookie to the<br/>browser's own token or a new one:<br/>HttpOnly, SameSite Strict, Secure over HTTPS"]
    FRAG(["The parts a page fetches in place:<br/>/status/sources, /status/sources/{source}/data,<br/>/probes/{id}, /settings/email/test,<br/>/targets/{id}/webhook-id"]) --> FS{"Signed in?"}
    FS -->|"no"| F403["403"]
    FS -->|"yes"| F200["200"]
    OPEN(["Never behind the login: /health,<br/>/callbacks/{token}, /ui/boot,<br/>/static, /setup, /login, /logout"])
```

**Every form**

Every form that changes anything passes these checks first, the login and setup forms
included, since anyone who can reach the port can post them. Each page then checks the
session itself where it needs one, as the charts below show.

```mermaid
flowchart TD
    F(["A form posted to any page"]) --> SF{"Sec-Fetch-Site sent, and not<br/>same-origin or none?"}
    SF -->|"yes"| X403A["403: this form came from another site"]
    SF -->|"no"| OR{"Origin sent, and its host not<br/>the request's Host?"}
    OR -->|"yes"| X403A
    OR -->|"no"| SZ{"A body over 64 KiB? A declared length<br/>over it is refused at once, a longer body<br/>as it arrives, before it is all held"}
    SZ -->|"yes"| X413["413: this form is too big"]
    SZ -->|"no"| RDF["Read as a form: at most 200 fields, no files"]
    RDF --> CS{"The form's csrf field equals the<br/>stormhook_csrf cookie?<br/>compared in constant time"}
    CS -->|"no, or either missing"| X403B["403: this form has expired,<br/>reload the page and try again"]
    CS -->|"yes"| GO(["On to the page's own handling"])
```

**Setting the first password: `POST /setup`**

```mermaid
flowchart TD
    P(["POST /setup: code, password, again"]) --> FC["The form checks pass"]
    FC --> LK["Take the save lock, so tries sent all at once<br/>go one at a time and are held back as they come"]
    LK --> TW{"This address, or every address<br/>together, made to wait?"}
    TW -->|"yes"| X429["429: too many wrong tries,<br/>wait N seconds"]
    TW -->|"no"| RD["Read the files"]
    RD --> HAS{"A password set already?"}
    HAS -->|"yes"| TOL["303 to /login"]
    HAS -->|"no"| CODE{"The setup code, still unspent?<br/>only the digits entered count,<br/>compared in constant time"}
    CODE -->|"no"| BAD["Counted as a wrong try, logged<br/>without what was entered"] --> X400A["400: that is not the setup code,<br/>it is in stormhook's log"]
    CODE -->|"yes"| PWP{"Both passwords the same,<br/>10 to 256 characters?"}
    PWP -->|"no"| X400B["400, saying which"]
    PWP -->|"yes"| HASH["scrypt off the event loop: N = 16384, r = 8,<br/>p = 1, a 16-byte salt, a 32-byte hash"]
    HASH --> SAVE["Write secrets.toml with [ui] password_hash,<br/>then config.toml, each atomically"]
    SAVE -.->|"disk refuses"| X500["500: the password could not be saved"]
    SAVE --> DONE["The setup code is spent; this address's and<br/>the total's wrong tries are cleared.<br/>No restart: nothing polled has changed"]
    DONE --> IN["303 to /, with a session cookie"]
```

**Signing in: `POST /login`**

```mermaid
flowchart TD
    L(["POST /login: password"]) --> FC["The form checks pass"]
    FC --> WHO["Who is trying: the client address,<br/>or for IPv6 its /64, which one host may fill"]
    WHO --> TW{"Made to wait? the longer of this<br/>address's wait and the total's"}
    TW -->|"yes"| X429["429: too many wrong tries,<br/>wait N seconds"]
    TW -->|"no"| HAS{"A password set?"}
    HAS -->|"no"| TOS["303 to /setup"]
    HAS -->|"yes"| CNT["Counted as a wrong try before it is checked,<br/>so tries sent all at once are held back as they come"]
    CNT --> SEM["Wait for one of two check slots: each scrypt<br/>takes 16 MiB and runs off the event loop,<br/>so polling goes on"]
    SEM --> CHK{"Matches the stored hash?<br/>over 256 characters never does"}
    CHK -->|"no"| X400["400: that password is not right,<br/>logged without it"]
    CHK -->|"yes"| CLR["This address's tries and the total cleared"]
    CLR --> COOK["Session cookie stormhook_session: an expiry<br/>7 days on, signed with HMAC-SHA256 over the<br/>stored hash and the expiry, by a key derived<br/>from callback.key. HttpOnly, SameSite Strict,<br/>Secure over HTTPS"]
    COOK --> R303["303 to /"]
    subgraph THR["The throttle: in memory, kept across saves, forgotten when the process restarts"]
        T1["From the 5th wrong try from one address:<br/>a wait of 2 s, doubling with each one more,<br/>up to 15 minutes"]
        T2["From the 25th from all addresses<br/>together: the same, for everyone"]
    end
```

**A new password, and signing out: `POST /account` and `POST /logout`**

```mermaid
flowchart TD
    A(["POST /account: current, password, again"]) --> FC["The form checks pass"]
    FC --> LK["Take the save lock, so tries waiting on it<br/>are held back once earlier ones fail"]
    LK --> RD["Read the files"]
    RD --> TW{"Made to wait? looked at after the read,<br/>so a login's try counted meanwhile holds this one back"}
    TW -->|"yes"| X429["429"]
    TW -->|"no"| SI{"Signed in?"}
    SI -->|"no"| X403["403: sign in first"]
    SI -->|"yes"| CNT["Counted as a wrong try, then the current<br/>password checked in a check slot"]
    CNT -->|"wrong"| X400A["400: the current password is not right"]
    CNT -->|"right"| CLR["Tries cleared"] --> NP{"New password the same twice,<br/>10 to 256 characters?"}
    NP -->|"no"| X400B["400, saying which"]
    NP -->|"yes"| SAVE["Hash it, write both files"]
    SAVE -.->|"disk refuses"| X500["500: not saved"]
    SAVE --> OTHERS["Every older session cookie was signed<br/>over the old hash, so every other browser<br/>is signed out at its next request"]
    OTHERS --> NEWC["303 to /, with a new session cookie<br/>for this browser. No restart"]
    LO(["POST /logout"]) --> LFC["The form checks pass"] --> DEL["Delete the session cookie,<br/>303 to /login"]
```

## 6. Editing settings, targets and triggers

The settings page sets the location and contact address, the failure email, the MQTT
broker, the callbacks, the units and the staleness limits; the targets page adds, renames and
deletes webhooks; the triggers page adds, edits, turns on and off and deletes triggers.
Every form is checked by the same models that load the files, so the page cannot save
what the loader would refuse, and a save starts everything again in the same process.

**A save from any of these forms**

```mermaid
flowchart TD
    F(["POST /settings/location, /settings/email,<br/>/settings/mqtt, /settings/general, /targets, /targets/{id}/delete,<br/>/triggers, /triggers/{id}/enabled or<br/>/triggers/{id}/delete"]) --> FC["The form checks pass"]
    FC --> LK["Take the save lock: one save at a time,<br/>since each reads both files and writes them back"]
    LK --> RD["Read both files from disk"]
    RD -.->|"a file the loader refuses"| X500A["500: the configuration cannot be read,<br/>naming the file and the setting"]
    RD --> SI{"Signed in?"}
    SI -->|"no"| X403["403: sign in first"]
    SI -->|"yes"| DATA["Both files as plain data, secrets included"]
    DATA --> CH["Apply the form to one file or both. A trigger's<br/>fields are gathered as text, for the models<br/>to check, a number included"]
    CH --> REF{"Refused by the page's own rule?"}
    REF -->|"a name another has, one that no longer<br/>exists, a target a trigger still uses,<br/>a new target with no URL, or the SMTP<br/>or MQTT password not entered again"| X400
    REF -->|"no"| VAL{"Accepted by the models that load<br/>config.toml and secrets.toml?"}
    VAL -->|"no"| X400["400: the form again with what was typed<br/>kept, never a password or a URL; each<br/>problem named by its setting, never by<br/>the value given, which may be a secret"]
    VAL -->|"yes"| SAVE["config.save() on a thread, off the event loop:<br/>secrets.toml, then config.toml,<br/>each written to a temporary file, synced and<br/>renamed. URLs for targets no longer configured<br/>are left out; comments and layout are not kept"]
    SAVE -.->|"disk refuses"| X500B["500: the settings could not be saved"]
    SAVE --> RS["Ask for a restart 1 s later, so the browser can<br/>fetch the script that waits for it: the chart after next"]
    RS --> SAVED["200: the saved page, carrying this start's<br/>boot id and the page the form was on"]
```

Removing a trigger needs nothing more: an item it started still gets its `ended`, with
`trigger_changed`, if it reported both `started` and `ended` when it started the item,
as for any removed trigger.

**Secrets on the forms**

A saved password can be replaced from the page, never read back. A target's Webhook ID can
be shown, on a press of its button and only then.

```mermaid
flowchart TD
    subgraph SHOW["What the pages show"]
        TU["A target URL: its scheme, host and port and<br/>the last four characters. Its Webhook ID only in<br/>answer to POST /targets/{id}/webhook-id"]
        SP["The SMTP and MQTT passwords: never, only<br/>a note that one is saved"]
    end
    TF(["POST /targets: name, URL"]) --> TB{"URL field blank?"}
    TB -->|"no"| TR["The new URL replaces the saved one"]
    TB -->|"yes, and one is saved"| TK["The saved URL is kept"]
    TB -->|"yes, and none is saved"| TX["400: enter a URL"]
    EF(["POST /settings/email"]) --> OFF{"Email turned off?"}
    OFF -->|"yes"| EOFF["[email] taken out of both files"]
    OFF -->|"no"| UN{"Username given?"}
    UN -->|"no"| NOLOG["No login: username and<br/>password both left out"]
    UN -->|"yes"| PB{"Password field blank?"}
    PB -->|"no"| PNEW["The new password is saved"]
    PB -->|"yes"| SAME{"The same SMTP host, port,<br/>security and username as saved?"}
    SAME -->|"yes"| PKEEP["The saved password is kept"]
    SAME -->|"no"| PX["400: enter the password again for a new<br/>server, port, security or username, so a<br/>session cannot send the saved password<br/>somewhere new, or in the clear"]
```

The MQTT form, `POST /settings/mqtt`, treats its login the same way: a blank password
keeps the saved one only for the same broker, port, security and username. Turning the
sensors off, or changing the broker, the port, the topic or the discovery prefix, also
has the running service clear its sensors from the broker as it stops. In the Home
Assistant app, `POST /settings/mqtt/home-assistant` asks Home Assistant for its broker and
login, and saves those.

**Starting again in the same process, and the page that moves on**

A save asks for a restart rather than changing the running service. The process stays,
and so do the setup code and the login throttle; everything else starts as at a real
start, section 2 included.

```mermaid
flowchart TD
    R(["A save succeeded: ui.restart(),<br/>1 s after the saved page is answered"]) --> EX["The server is told to exit: uvicorn stops<br/>taking connections and lets open requests<br/>finish, the saved page among them"]
    EX --> LS["The lifespan ends: tests under way are stopped,<br/>polling is cancelled, reports not yet emailed are<br/>dropped with a log line, the MQTT sensors are left<br/>unavailable or cleared, clients are closed,<br/>saves of callbacks.json finished, history.json<br/>written. A delivery being tried stays in its outbox"]
    LS --> LOOP{"main(): asked to start again?"}
    LOOP -->|"no: stopped by a signal"| QUIT(["Return"])
    LOOP -->|"polling stopped by itself"| ERR(["Exit with an error, so a<br/>restart policy starts it again"])
    LOOP -->|"yes"| RL["Logged: starting again with the saved<br/>settings. Both files read again"]
    RL -.->|"refused by the loader"| X(["Exit, naming the file and the setting"])
    RL --> NEW["A new service and pollers: outboxes, callbacks.json<br/>and history.json read again, the counts in /health<br/>from 0, and a new boot id"]
    NEW --> BIND["A new server on the same port"]
    PG(["Meanwhile, the saved page<br/>in the browser"]) --> JS["restart.js asks GET /ui/boot<br/>after 0.5 s, then 0.7 s after each answer"]
    JS --> BOOT{"A boot id other than<br/>the one on the page?"}
    BOOT -->|"no answer, or the same"| T30{"30 s gone?"}
    T30 -->|"no"| JS
    T30 -->|"yes"| SAY(["It says stormhook has not come back<br/>after 30 seconds, and that its log says why"])
    BOOT -->|"yes"| BACK(["Back to the page the form was on"])
    BIND -.->|"answers /ui/boot"| BOOT
```

## 7. Send a test

Each trigger on the triggers page has a **Send a test** button. A test sends that
trigger's payload once, made up and flagged with `delivery.test`, to its target. Without
a callback, a pass means only that the receiver answered: Home Assistant answers 200
whether or not an automation ran. With one, the test waits for the automation to call
back on a token of its own, held in memory only, so a test never touches the outbox,
`callbacks.json`, the failure email or `failed_deliveries`. Its times come from the
system clock.

**One test**

```mermaid
flowchart TD
    B(["Send a test: POST /triggers/{id}/test,<br/>sent by htmx"]) --> FC["The form checks pass"]
    FC --> SI{"Signed in?"}
    SI -->|"no"| X403["403: sign in first"]
    SI -->|"yes"| TG{"The trigger exists?"}
    TG -->|"no"| X404["404: no such trigger"]
    TG -->|"yes"| FULL{"20 tests remembered, none finished?<br/>A finished one is forgotten after 10 minutes,<br/>or sooner, oldest first, to make room"}
    FULL -->|"yes"| BUSY["200: too many tests are waiting on a<br/>callback; try again once one ends"]
    FULL -->|"no"| START["Start the test in the background"]
    START --> FRAG["200: the test's line, which asks<br/>GET /probes/{id} a second after each<br/>answer until the test has ended"]
    START --> URL{"The target's URL?"}
    URL -->|"none"| FNO["Failed: the target has no URL"]
    URL -->|"yes"| CBQ{"The trigger expects a callback?"}
    CBQ -->|"yes, and there is no way to call back:<br/>no base_url, and nothing polls, so<br/>nothing listens to the MQTT broker"| FNW["Failed: the test was not sent"]
    CBQ -->|"yes"| TOK["A random token, in memory only, good for one call.<br/>The wait is timeout_seconds, at most 300 s,<br/>and starts before the request, so a fast<br/>automation's callback counts"]
    CBQ -->|"no"| PAY
    TOK --> PAY["samples.sample_payload(): a made-up item the trigger<br/>would match, saying it is a test, as a started<br/>with attempt 1 and a fresh delivery id, and<br/>delivery.test true. Its dates are the point's,<br/>in its time zone once a poller has looked<br/>that up, in UTC until then"]
    PAY --> POST["POST once, no retries: 10 s for each<br/>read or write, 20 s in all"]
    POST -->|"no answer in 20 s"| FT["Failed: the receiver did<br/>not answer in time"]
    POST -->|"refused, reset, or<br/>a URL it will not use"| FR["Failed: the receiver could not be<br/>reached, naming the error's type"]
    POST -->|"not 2xx"| FS["Failed: the receiver answered HTTP N;<br/>for 400, 404 or 405, check the URL<br/>and the automation's allowed methods"]
    POST -->|"2xx, no callback"| OKN["Passed: the receiver answered.<br/>That shows it got the test,<br/>not that an automation ran"]
    POST -->|"2xx, callback awaited"| WT{"POST /callbacks/{token}, or a message<br/>on its topic, before the deadline the payload's<br/>expires_at gave? The wait after the<br/>response is only what is left of it.<br/>A token that is not ASCII is turned away"}
    WT -->|"succeeded"| OKC["Passed: the automation ran<br/>and called back"]
    WT -->|"failed"| FCB["Failed: the automation said it failed,<br/>with up to 300 characters of its reason"]
    WT -->|"no callback"| FNC["Failed: no callback within N seconds"]
    STOPPED(["stormhook stops, or a save<br/>restarts it, during the test"]) -.-> FST["Failed: stopped, stormhook started again"]
    FNO & FT & FR & FS & OKN & OKC & FCB & FNC & FST --> FIRST["The first answer stands: a callback<br/>that comes before the response is<br/>not overwritten by it"]
    FIRST --> HIST["history: an entry marked as a test,<br/>sent if it passed, failed otherwise. A failure<br/>the automation reported is kept without its<br/>reason, which could quote anything"]
```

**The history**

The history page lists the newest deliveries and tests and how each ended. An entry is
written when a delivery ends, not at each try. A delivery sent again after a restart
moves its entry to the front with the new time and outcome, rather than adding a
second.

```mermaid
flowchart TD
    D(["A delivery ends: sent, failed, or not sent<br/>and rightly so, such as a start for weather<br/>that ended before it could go"]) --> EARLY{"Its callback already came,<br/>before the receiver answered?"}
    EARLY -->|"yes"| EOUT["The outcome is the callback's"] --> AGAIN
    EARLY -->|"no"| AGAIN{"An entry for the delivery already?<br/>sent again after a restart"}
    AGAIN -->|"no"| E["An entry: when, the trigger and its name,<br/>the target's id, the transition, the item<br/>named, the outcome in words, and sent,<br/>failed or skipped"]
    AGAIN -->|"yes"| UPD["That entry moves to the front with the new<br/>time and outcome; one whose callback already<br/>said how it ended stays as it is"] --> NEWEST
    T(["A test ends"]) --> E2["The same, marked as a test"]
    CB(["The delivery's callback wait ends (section 3)"]) --> SETL{"An entry for the delivery yet?"}
    SETL -->|"yes"| SETY["It now says how: called back, called<br/>back late, called back to say it failed,<br/>or no callback in time"] --> NEWEST
    SETL -->|"no: the receiver has not answered"| KEEP["Kept in memory, the newest 200,<br/>for the entry the answer makes"] -.-> EARLY
    E & E2 --> NEWEST["Newest first; the newest 200 kept"]
    NEWEST --> DELAY["Written 1 s after the first new entry,<br/>so an outage's burst is one write"]
    DELAY --> FILE["history.json, written one save at a time,<br/>so an older write cannot land after a newer one.<br/>A stop waits for a write under way, then writes<br/>last. Owner-only. Never a target URL,<br/>a callback token or a payload"]
    FILE -.->|"disk refuses"| MEM["Logged; left unsaved, so the next write,<br/>or the one at a stop, tries again.<br/>Carries on in memory meanwhile"]
    NEWEST --> PAGE["GET /history: each entry with its target's<br/>name. Sent means only that the receiver<br/>answered; only a callback shows that<br/>an automation ran"]
    STOP(["A stop, or a save's restart"]) --> FLUSH["Anything not yet written is written"] --> FILE
    FILE --> LOADB(["Read back at the next start"])
```
