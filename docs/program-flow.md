# How the service runs, from startup to shutdown

Eight flow charts of stormhook's own life: the process starting and exiting, the
service built for each serve, the loops that run while it serves, one poll of a source,
the staleness check, the clock guard, `GET /health`, and the orderly stop, which is
also how a save in the settings UI starts everything again in the same process. Where
one chart hands over to another, it names it by number. How each source turns what it
fetches into trigger transitions is drawn in [sources.md](sources.md), and how a
transition reaches its receiver, with callbacks, the failure email and the settings
UI, in [deliveries.md](deliveries.md).

The charts draw stormhook as it is in `main`. They were checked in full against `main`
at commit `4a7d795`, and against the versions of uvicorn, Starlette and FastAPI that
`requirements.lock` pins, so library behaviour such as signal handling and uvicorn's
exit code 3 is as those versions do it. A change made since is drawn with the commit
that made it: a change to the lifecycle should change the chart that draws it in the
same commit.

stormhook runs as a Home Assistant app, which is built on stormhook's own image, and the
charts draw it there. `home-assistant/start.sh` starts it as
`stormhook --home-assistant --host 0.0.0.0 --data-dir /data`. Before that, as root,
`python -m stormhook.home_assistant` takes in settings copied from another stormhook and
saves the app's callback address if none is set; a copied file that is not valid ends
the start with exit 1. stormhook is not PID 1 there, so a SIGTERM ends it by that signal,
and `start.sh`, which waits for it, then exits 0: Home Assistant shows any other code as
a failure. The service has a notifier if Home Assistant gave the app its token. The
HEALTHCHECK asks only whether the port answers. Home Assistant opens the pages once it
has passed, and restarts the app for a failing one, or for an exit, only if its
**Watchdog** is on.

## 1. From process start to exit

The whole life of the process: the arguments, the configuration and the callback key,
each serve with uvicorn, what ends a serve, the exit codes, and what Home Assistant does
with them. `main()` reads `callback.key` before the first serve, so that one that cannot
be read stops the start even while nothing polls. Each serve's service reads the key
again (chart 2), so after a save a key file that has
become unreadable stops the restart, and a missing one is made again.

```mermaid
flowchart TD
  A(["Home Assistant starts the app, and start.sh,<br/>once /data is the service user's, runs<br/>stormhook --home-assistant --host 0.0.0.0 --data-dir /data"]) --> B["main(): parse arguments<br/>--host (default 127.0.0.1), --port (default 5002),<br/>--data-dir (default the current directory), --test-email, --version, and --home-assistant, which changes nothing"]
  B -->|"--version"| V(["print 'stormhook' and the version, exit 0"])
  B -->|"--data-dir is not a directory, or an unknown argument"| AE(["argparse prints the problem, exit 2"])
  B --> C["logging at INFO; load_settings(): config.load reads<br/>config.toml and secrets.toml. A missing file counts as empty,<br/>so a first run starts with nothing set"]
  C -->|"ConfigError: unreadable, not UTF-8, not valid TOML,<br/>or a setting that fails validation"| CE(["exit 1 with 'stormhook: FILE: problem',<br/>naming the setting, never its value"])
  C --> C2["log 'Read FILES from DIR', naming the files present,<br/>or 'No configuration in DIR yet; starting with nothing set';<br/>log each of settings.problems() as a warning"]
  C2 --> T{"--test-email?"}
  T -->|yes| TE["send_test_email(): compose a test failure email<br/>and send it once with the saved settings"]
  TE -->|sent| TE0(["print 'Sent a test email to the address in secrets.toml.', exit 0"])
  TE -->|"email not set up, or the send failed"| TE1(["exit 1 with 'stormhook: email is not set up ...',<br/>or the error's type and a hint,<br/>such as 'the server refused the username or password'"])
  T -->|no| RL["remove_leftovers(): remove the temporary files an earlier write left in the data directory,<br/>those written more than a minute from now, and log how many. One that cannot be removed,<br/>or a directory that cannot be listed, is a warning"]
  RL --> K["load_key(): read callback.key, or make a 32-byte key and write it<br/>owner-only. A write that fails is a warning, and the key lasts this run only"]
  K -->|"CallbackKeyError: the file exists but cannot be read,<br/>or does not hold a 32-byte key in hex"| CK(["exit 1 with 'stormhook: callback.key ...'"])
  K --> ST["HomeAssistant: the token in SUPERVISOR_TOKEN, if there is one,<br/>and the app's own address. Made once and kept<br/>for the life of the process"]
  ST --> S[["serve(): build the service, the settings pages and the app, chart 2"]]
  S --> U["uvicorn.Server(app, host, port).run():<br/>installs its own SIGINT and SIGTERM handlers<br/>for as long as it runs"]
  U --> LS[["lifespan startup: polling starts, chart 3"]]
  LS -->|"startup fails"| X3(["uvicorn logs 'Application startup failed. Exiting.', exit 3"])
  LS --> BIND["uvicorn binds host:port"]
  BIND -->|"OSError, such as the port in use"| BF(["uvicorn runs the lifespan shutdown (chart 8), then exits 3"])
  BIND --> RUN[["serving: the loops in chart 3, polls in charts 4 to 6,<br/>GET /health in chart 7, POST /callbacks/{token}, the settings pages"]]
  U -.->|"Server.run returns without having served:<br/>a backstop, since uvicorn exits 3 itself for the failures known"| XN(["exit 1 with 'stormhook: the server did not start'"])
  RUN --> W{"what ends the serve?"}
  W -->|"SIGINT or SIGTERM"| G
  W -->|"a save in the settings UI calls restart(),<br/>1 s after answering"| G
  W -->|"polling ended on its own: on_stop() calls stop() (chart 3)"| G
  G["server.should_exit: uvicorn stops accepting connections<br/>and waits for open requests to finish.<br/>No graceful timeout is set, so a request that never ends holds this<br/>until Home Assistant, having waited 10 s for the app to stop, sends SIGKILL, which skips chart 8"]
  G -->|"a Ctrl+C once should_exit is set: a second one,<br/>or the first after stop() or restart()"| FX["force exit: uvicorn skips its own lifespan shutdown,<br/>but asyncio's teardown cancels the lifespan task,<br/>so its finally blocks (chart 8) still run"]
  G --> SD[["lifespan shutdown: chart 8"]]
  SD --> R{"why did it stop?"}
  R -->|"stop() was called: polling stopped"| XP(["exit 1 with 'stormhook: polling stopped;<br/>exiting so it can be restarted'"])
  R -->|"restart() was called"| RS["main(): log 'Starting again with the saved settings';<br/>load_settings() again. The same callback.key and HomeAssistant"]
  RS -->|"ConfigError"| CE
  RS --> S
  R -->|"SIGINT (Ctrl+C)"| PI(["uvicorn re-raises it after the shutdown, so Server.run ends<br/>with KeyboardInterrupt, which serve() suppresses; main() returns, exit 0"])
  FX --> PI
  R -->|"SIGTERM, which start.sh passes on"| PT(["uvicorn re-raises SIGTERM with the default handler,<br/>so the process ends by that signal,<br/>and start.sh, which waited for it, exits 0"])
  CE -.->|"start.sh exits with the same code. Home Assistant<br/>starts the app again only if its Watchdog is on"| A
  CK -.-> A
  X3 -.-> A
  BF -.-> A
  XP -.-> A
  XN -.-> A
  HC["The app's HEALTHCHECK: every 30 s, and every 2 s in the 60 s start period,<br/>5 s timeout, 3 retries. It asks only whether port 5002 answers, never /health,<br/>so a stale source does not fail it. Home Assistant opens the pages once it has passed"]
  NB["Between two serves uvicorn's handlers are not installed, so a SIGTERM<br/>then ends the process at once. One that arrives during a restart's<br/>shutdown is re-raised after it, and ends the process then"]
```

## 2. Building the service for one serve

What `serve()` does before uvicorn starts: decide whether anything can be polled,
build the service and its pollers, each loading its own state, then the settings pages
and the app. It runs again after every settings save.

```mermaid
flowchart TD
  S0(["serve(args, settings, home_assistant)"]) --> N1["needs_polling: does any enabled trigger read a source?<br/>(NWS alerts, NWS forecast, SPC categorical or probability, SPC discussions)"]
  N1 --> M0{"make_service():<br/>a location and a contact address<br/>both set in secrets.toml?"}
  M0 -->|no| M1["warn 'Not polling any source until a location<br/>and a contact address are set'; service is None.<br/>With Home Assistant's token, a notifier of the application's own<br/>dismisses what Home Assistant still shows about a source"]
  M0 -->|yes| M2["make_mailer(): a Mailer only if [email]<br/>is in both config.toml and secrets.toml;<br/>home_assistant.notifier(): a Notifier only with Home Assistant's token"]
  M2 --> M3["Service(): a TrustedClock that starts from the system clock (chart 6);<br/>Callbacks: load_key (again, after main()'s), read callbacks.json<br/>(unreadable or invalid: warn, start with no callbacks due);<br/>History: read history.json, the newest 200 (unreadable: warn, start it again)"]
  M3 -->|"CallbackKeyError"| MX(["exit 1 (chart 1)"])
  M3 --> P1["AlertsPoller: always, whatever the triggers"]
  P1 --> P2{"an enabled forecast trigger, or<br/>has_unfinished(nws-forecast.json)?"}
  P2 -->|yes| P2a["ForecastPoller"]
  P2 -->|no| P3
  P2a --> P3{"an enabled SPC categorical or probability trigger,<br/>or has_unfinished(spc-outlook.json)?"}
  P3 -->|yes| P3a["SpcOutlookPoller"]
  P3 -->|no| P4
  P3a --> P4{"an enabled SPC discussion trigger,<br/>or has_unfinished(spc-md.json)?"}
  P4 -->|yes| P4a["SpcMdPoller"]
  P4 -->|no| PM
  P4a --> PM["make_publisher(): a Publisher of the MQTT sensors only if [mqtt] is in config.toml;<br/>it connects once the loops run (chart 3)"]
  PM --> PL["log 'Polling nws.alerts, nws.forecast, spc.outlook, spc.md',<br/>naming only the sources built"]
  HU["has_unfinished: the point file names this point (one that cannot be read<br/>counts as this point; a missing one or another point does not),<br/>and the state file's outbox or sent is not empty.<br/>So a trigger disabled while stormhook was stopped still ends what it started"]
  P2 -.- HU
  subgraph LD["Each poller, as it is built"]
    L0["_same_point(): read its .point file"]
    L0 -->|"names this point"| L3
    L0 -->|"cannot be read (OSError, not UTF-8)"| L1["warn 'Could not read X.point (Error); keeping the NAME state';<br/>the point file is written again at a poll once the state is saved"]
    L1 --> L3
    L0 -->|"names another point, or does not exist"| L2["if the state file exists: warn that it was kept for another location<br/>or has no recorded location, and write it empty;<br/>then write the point file. Start from nothing, outbox included"]
    L3["read its state file: items, ended, outbox, sent<br/>(the forecast also its newest forecast time and its cell's mark,<br/>the discussions the newest product per discussion)"]
    L3 -->|"missing"| L4["start from nothing"]
    L3 -->|"unreadable, wrong version or invalid"| L5["warn 'Could not read X.json (Error); tracking ... from nothing'"]
    L3 -->|read| L6["the outbox is staged in the sender:<br/>nothing in it goes before the first good poll (chart 4)"]
    L2 --> L7["join service.sources"]
    L4 --> L7
    L5 --> L7
    L6 --> L7
  end
  P1 -.- L0
  DATA["The data directory (--data-dir, /data in the app):<br/>config.toml, secrets.toml, callback.key, callbacks.json, history.json,<br/>nws-alerts.json and .point, nws-forecast.json and .point,<br/>spc-outlook.json and .point, spc-md.json and .point.<br/>Every write is atomic, and every file but config.toml is owner-only.<br/>The forecast's point file names its grid cell on a second line,<br/>with a random mark for it on a third"]
  PL --> UI4
  M1 --> UI4
  UI4["UiContext: the HomeAssistant made in main(), restart(),<br/>a new boot token for /ui/boot, the service"]
  UI4 --> APP["create_app(service, on_stop=stop, needs_polling, ui):<br/>FastAPI with no /docs, /redoc or /openapi.json;<br/>the settings pages and /static mounted, for Home Assistant's proxy alone;<br/>GET /health and POST /callbacks/{token}"]
  APP --> UV["uvicorn.Server(Config(app, host, port)); then redact_access_log(),<br/>so a callback's path is logged as /callbacks/[redacted]"]
  UV --> E(["server.run() (chart 1)"])
```

## 3. The loops that run while it serves

The lifespan starts one task, `polling`, and everything stormhook does on its own runs
under it: each source's polls and deliveries, the staleness timers, the failure email,
the MQTT sensors, the notifications in Home Assistant and the callback deadlines. Any one
of them ending stops them all, and the process then exits so that it is started again. The history's delayed save is not under it:
it runs beside the tasks on the event loop, so its ending stops nothing, and
`history.aclose()` writes whatever is left at shutdown (chart 8).

```mermaid
flowchart TD
  LS(["lifespan startup"]) --> Q{"service?"}
  Q -->|"None"| QN(["nothing polls; /health and the settings pages still answer (chart 7)"])
  Q -->|yes| PT["create the task 'polling': service.run(),<br/>with ended() as its done callback"]
  PT --> SR["Service.run(): run_together() over one task per source,<br/>plus mailer.run() if email is set up,<br/>publisher.run() if an MQTT broker is,<br/>and notifier.run() in the Home Assistant app"]
  SR --> R1
  SR --> E1
  SR --> Q1
  SR --> N1
  subgraph SRC["Each source's run(): NWS alerts, and the forecast, SPC outlook and discussions if built"]
    R1["run_together() over sender.run() and _poll(),<br/>and the staleness timer set"]
    R1 --> POLL["_poll(): first, with an MQTT broker and a callback of this source's still due,<br/>up to 5 s for the callbacks the broker kept; then<br/>poll_once() (chart 4), then the staleness check (chart 5)"]
    POLL --> RET{"a source other than the alerts,<br/>no longer needed: no enabled trigger reads it,<br/>nothing sent or pending, the sender idle, the state saved?"}
    RET -->|yes| RT["log 'No trigger reads X any more; no longer polled';<br/>retired, so never stale again; waits for ever with its sender running,<br/>since returning would stop the service"]
    RET -->|no| SL["sleep the interval, counted from when the last request ended:<br/>alerts 30 s, forecast 15 min, SPC outlook 5 min, discussions 2 min"]
    SL --> POLL
    R1 --> TM["staleness timer: every 30 s for the alerts, 60 s for the others.<br/>Rescheduled before each check, so a check that fails<br/>does not end it, and a poll that hangs is still caught (chart 5)"]
    R1 --> SND["sender.run(): wakes when a poll releases deliveries,<br/>one task per lane (trigger, item, target), oldest first.<br/>Each request: 10 s timeout per connect or read, 20 s for the whole;<br/>a failure worth retrying is tried again after 30 s and 90 s, three tries in all"]
  end
  subgraph EM["mailer.run(), if email is set up"]
    E1["wait for a report: stale, current again, a failed delivery<br/>for a trigger that expects a callback, a callback missed,<br/>late, or saying it failed"] --> E2["sleep until 60 s after the first report, gathering the rest"]
    E2 --> E3["send them as one email on a thread of its own:<br/>30 s socket timeout, 120 s deadline;<br/>tried again after 60 s and 300 s, three tries in all;<br/>after the last, log it and count it in failed_emails"]
    E3 --> E1
  end
  subgraph MQ["publisher.run(), if an MQTT broker is set"]
    Q1["connect on a thread of its own, 20 s at most, leaving 'offline'<br/>with the broker as the last will"] -->|connected| Q2["ask for the sensors' topics; say 'offline', retained;<br/>publish every sensor's discovery message and state, retained;<br/>clear what the broker kept for removed triggers, if stormhook wrote it; then say 'online', not retained.<br/>All of it has to come back from the broker"]
    Q1 -->|"connected, and beside the sensors<br/>until the connection is lost"| QC["ask for the callbacks' topic and take each callback as it comes, and clear it once it is saved.<br/>Every 60 s, see that a message there comes back. If it does not in 30 s,<br/>or the broker refuses, the log and the status page say so, and it is asked again"]
    Q2 --> Q3["every 2 s: read what the pollers hold and publish what changed;<br/>every 10 s: 'online' again; every 60 s: every state too"]
    Q3 --> Q3
    Q1 -->|"unreachable or refused"| Q4
    Q2 -->|"something refused, or not back for 30 s"| Q5["say 'offline'; log the reason if it is a new one;<br/>wait as below, on the same connection"]
    Q3 -->|"something not back for 30 s"| Q5
    Q5 --> Q2
    Q3 -->|"connection lost, or something not answered for in 30 s"| Q4["log the reason if it is a new one; wait 5 s, doubled each time<br/>up to 60 s, and back to 5 s once a connection has lasted 60 s"]
    Q4 --> Q1
  end
  subgraph NT["notifier.run(), in the Home Assistant app with its token"]
    N1["every 5 s: for each source, a notification wanted while it is stale,<br/>none once it is read whole again or read by nothing;<br/>and one for each trigger whose automation an event said is not confirmed"] --> N2["ask Home Assistant, through the Supervisor, to make or dismiss<br/>each one that differs from what it last took, 10 s at most;<br/>a stale source's is made again every 10 minutes"]
    N2 -->|"taken"| N1
    N2 -->|"not taken"| N3["log it if that is new; wait 30 s"]
    N3 --> N1
  end
  subgraph TMR["Timers and saves beside the tasks, on the event loop"]
    C1["a callback deadline, timed once the receiver answers a try:<br/>callbacks.timeout_seconds after that try was sent. At expiry it is missed:<br/>logged, counted in missed_callbacks, reported by email<br/>and as a notification in Home Assistant.<br/>A late callback is still taken for 24 h after the deadline"]
    C2["callbacks.json saved at each change, some before the step goes on;<br/>history.json saved 1 s after an outcome,<br/>so a burst of outcomes is one write"]
  end
  SRC --> X
  EM --> X
  MQ --> X
  NT --> X
  X["any one task ends, by an error or by returning"] --> X1["run_together(): callbacks.stop() cancels the deadline timers,<br/>the rest are cancelled and awaited, then the error is raised"]
  X1 --> X2["the polling task is done; ended(): unless shutting down,<br/>log 'Polling stopped (ErrorType)' and call on_stop()"]
  X2 --> X3(["serve()'s stop(): /health answers 'polling stopped' (503),<br/>uvicorn shuts down (chart 8), exit 1 (chart 1)"])
  NOTE["_poll() catches every Exception, each lane, the mailer, the publisher and the notifier catch their own,<br/>and a retired source waits rather than returning,<br/>so only a fault outside those ends a task"]
```

## 4. One poll of a source

`poll_once()` as `PolledSource` does it for the forecast, the SPC outlook and the
discussions. The alerts poller takes the same steps in its own code, with three
differences: its comparison is `nws_alerts.parse` and `tracking.diff`, where an alert
ends only after good responses leave it out, an alert it could not read is logged once
per new pattern, and it never retires.

```mermaid
flowchart TD
  P0(["_poll(): poll_once()"]) --> F["fetch(), the source's own:<br/>alerts: active alerts for the point;<br/>forecast: /points looked up daily, the gridpoint with If-Modified-Since;<br/>SPC outlook: the time zone daily, each file with If-None-Match and If-Modified-Since;<br/>discussions: the list, then each new text of the last 12 h, 4 at a time.<br/>20 s timeout per connect or read, 25 s for the whole request"]
  F -->|"FetchError, or any other exception"| FL["answered = now (monotonic); _failed(): count it,<br/>log it only when the cause differs from the last;<br/>nothing tracked changes"]
  F -->|"answered; a 304 brings no body,<br/>and the copy held stands"| J["answered = now (monotonic);<br/>now = clock.judge(the server's time) (chart 6)"]
  J --> CMP["compare(now): what changed, what is tracked now,<br/>what ended, which ids this answer itself lists"]
  CMP -.->|"an unexpected error after the fetch:<br/>'Polling X failed (ErrorType)'"| FL
  CMP --> TR["items and ended updated; last_success = now;<br/>last_read = what this read held, for the status page's Latest line, and last_bodies = the text of this read, masked for alerts and forecast, for its Most Recent Data dialog (last_read is set here by the alerts poller only, and last_bodies by it after plan(); the other three set both at the end of fetch, and a body that cannot be kept for display is logged by type and skipped);<br/>fresh again for staleness. Anything changed marks the state unsaved"]
  TR --> PLN["plan(): each enabled trigger's transitions become deliveries,<br/>staged in the sender, not yet sent"]
  PLN --> FG{"this source's first good poll since the start?"}
  FG -->|yes| CBS["service.start_callbacks(): time what this source waited for<br/>before the restart, by the clock just checked. The first call of all<br/>also times what is kept for sources nothing polls now.<br/>A fault is logged, and sending goes on"]
  FG -->|no| SET
  CBS --> SET["sender.settle(): an unannounced start whose end is queued too,<br/>or whose item is no longer tracked, is dropped with what follows it<br/>in its lane, and logged; one whose item this answer does not list is held"]
  SET --> REP["log each delivery:<br/>'Trigger T reports started to target X: ... (delivery ID)'"]
  REP --> UNS{"unsaved?"}
  UNS -->|yes| SV["_save(): wait for the callbacks.json saves under way,<br/>then, under the save lock, write the state file,<br/>outbox included, atomic and owner-only, on a thread"]
  SV -->|"OSError"| SVF["stays unsaved; warn once; tried again at every poll.<br/>A restart before it succeeds may report these changes again"]
  SV -->|written| SVO["callbacks.settled(outbox): a confirmed callback<br/>whose delivery has gone may now be forgotten"]
  UNS -->|no| WK
  SVF --> WK
  SVO --> WK["sender.wake(): release what is staged and not held;<br/>the lanes start sending (chart 3)"]
  WK --> PTF{"the point file still to write,<br/>and the state saved?"}
  PTF -->|yes| PW["write the .point file: the point, and for the forecast<br/>its grid cell on a second line and the cell's mark on a third,<br/>the same mark the state was saved with.<br/>OSError: warn once"]
  PTF -->|no| OK
  PW --> OK["_succeeded(): after failures, log<br/>'Polling X works again after N failed attempts'"]
  OK --> SC[["staleness check: chart 5"]]
  FL --> SC
  SC --> SL(["retire if no longer needed (chart 3), otherwise<br/>sleep the interval less the time since answered, then poll again"])
```

## 5. The staleness check

A source that has had no good poll for longer than its `[staleness]` limit looks exactly
like calm weather, so it is checked after every poll and on a timer, logged, reported by
email and shown in `/health`. A good poll is one whose fetch was answered and compared:
an NWS alert the response holds but stormhook cannot read is left out and logged, and
does not make the alerts stale. Only the SPC outlook and the discussions also count a
part the poll could not read, a hazard's probabilities or a discussion's text, against
the limit. The alerts poller's own check says only when it turns stale and when it turns
current again. The other sources' check also names the part that went unread, says so
again when more goes unread, and words its all-clear to match.

```mermaid
flowchart TD
  Z0(["_check_staleness(): after each poll, and on the staleness timer<br/>(a check the timer runs that fails is logged as 'Checking X for staleness failed')"]) --> Z1{"retired?"}
  Z1 -->|yes| Z1a(["not stale; nothing to say"])
  Z1 -->|no| Z2{"stale?<br/>on the monotonic clock, longer than the limit since the last good poll<br/>(defaults: alerts 10, forecast 180, outlook 120, discussions 30 minutes);<br/>or a hazard whose probabilities a trigger reads, or a discussion text<br/>of the last 12 h that could not be fetched or read, gone longer than the limit"}
  Z2 -->|no| Z3{"stale at the last check?"}
  Z3 -->|no| ZE(["nothing to say"])
  Z3 -->|yes| Z4["log 'X are current again'; an email event 'current'<br/>giving the last good read before it went stale and, if a part was named,<br/>the all-clear's opening, such as<br/>'no hazard's probabilities are overdue any more'"]
  Z2 -->|yes| Z5["unread(): the part gone unread while fetches succeed:<br/>the outlook's hazards by name, or the discussions' texts.<br/>None means the source as a whole has not been fetched"]
  Z5 --> Z6{"stale for the first time since it was current?"}
  Z6 -->|yes| Z7["remember last_good(): the last read of all that is now stale;<br/>forget the parts named before"]
  Z6 -->|no| Z8
  Z7 --> Z8{"names something the last check did not?<br/>another part, the source as a whole, or a part still unread<br/>once the source is fetched again"}
  Z8 -->|"no: one part of several read again is not news"| ZE
  Z8 -->|yes| Z9["log 'X are stale: CLAUSE for over N minutes',<br/>such as 'the tornado probabilities have not been read'<br/>or 'no successful fetch'; an email event 'stale' with the clause"]
  Z4 --> ZM{"email set up?"}
  Z9 --> ZM
  ZM -->|yes| ZR(["mailer.report(event): gathered with others<br/>and sent a minute after the first (chart 3)"])
  ZM -->|no| ZL(["the log line, and /health, which works staleness out when asked (chart 7)"])
  Z5 --> ZT["the source's trouble is what is unread now, worded as the email is,<br/>at every check while it is stale"]
  Z4 --> ZC["the source's trouble is cleared"]
  ZT --> ZN(["the notifier reads it within 5 s and makes or replaces<br/>Home Assistant's notification (chart 3)"])
  ZC --> ZN2(["the notifier dismisses the notification, once every part<br/>the source reads has been read since the start (chart 3)"])
```

## 6. The clock guard

A Raspberry Pi has no clock of its own to start from, so until NTP first syncs its
system clock can be far off. `TrustedClock.judge()` checks it against the time each
source's server sends with a good answer, its `Date` plus any `Age`, the NWS API's or
the SPC's, and gives the poll the time to judge its items by. Its two log lines speak of
the sources' servers, since the time can come from any of them.

```mermaid
flowchart TD
  K0(["clock.judge(api): after a good fetch, with the server's time,<br/>its Date plus any Age, if it sent one"]) --> K1["wall = the system clock"]
  K1 --> K2{"a server time given?"}
  K2 -->|yes| K3{"more than 5 minutes apart,<br/>and the system clock still trusted?"}
  K3 -->|yes| K4["warn 'The system clock is N minutes off the time a source's<br/>server gave; judging by the server's time'; clock off"]
  K3 -->|no| K5{"within 1 minute,<br/>and the system clock not trusted?"}
  K5 -->|yes| K6["log 'The system clock agrees with the sources' servers again';<br/>clock trusted"]
  K5 -->|"no: between 1 and 5 minutes apart,<br/>whichever is in use stays in use"| K8
  K4 --> K8{"clock off?"}
  K6 --> K8
  K8 -->|yes| K9["now = the server's time;<br/>anchored to the monotonic clock as it is now"]
  K8 -->|no| K10["now = the system clock; any anchor dropped"]
  K2 -->|no| K11["now = clock.now(): while the clock is off, the last server time<br/>carried forward on the monotonic clock; otherwise the system clock"]
  K9 --> K12{"now behind the last time judged<br/>by more than 0 and at most 5 minutes?"}
  K10 --> K12
  K11 --> K12
  K12 -->|yes| K13["keep the last time judged: an alert that has just ended<br/>must not come back into force and start again"]
  K12 -->|"no: a larger step back is a clock put right, and is followed"| K14
  K13 --> K14["remember it as the last time judged, and return it"]
  K14 --> K15(["the poll judges its items by it (chart 4)"])
  NOW["clock.now() is also what stamps each delivery's sent_at,<br/>and with it a callback's expires_at, and the failure email's Date and event times,<br/>so all of them tell the same time as the polls"]
  NEW["Kept only while a service runs: a restart, in place or not,<br/>makes a new TrustedClock that trusts the system clock again"]
```

## 7. `GET /health`

It answers whoever can reach the port. The status says whether stormhook is doing its job; the counters
say how deliveries, callbacks and emails have gone since this start, and never change
the status. A restart in place sets the counters back to 0, as any start does.

```mermaid
flowchart TD
  H0(["GET /health"]) --> H1{"service?"}
  H1 -->|"None: no location or contact address"| H2{"needs_polling:<br/>an enabled trigger reads a source?"}
  H2 -->|yes| H3["503, status 'not polling', and the version"]
  H2 -->|no| H4["200, status 'ok', and the version:<br/>nothing to stop or go stale"]
  H3 --> HH
  H4 --> HH
  H1 -->|yes| H5{"the polling task done?"}
  H5 -->|yes| H6["503, status 'polling stopped'<br/>(serve() is already shutting down to exit 1)"]
  H5 -->|no| H7{"any source stale, worked out now? (chart 5)"}
  H7 -->|yes| H8["503, status 'stale'"]
  H7 -->|no| H9["200, status 'ok'"]
  H6 --> HB
  H8 --> HB
  H9 --> HB
  HB["the body: status; version;<br/>stale_sources, the stale ones by name, sorted, such as 'spc.outlook';<br/>failed_deliveries, over every source's sender;<br/>missed_callbacks"]
  HB --> HE{"email set up?"}
  HE -->|yes| HF["also failed_emails"]
  HE -->|no| HM
  HF --> HM{"an MQTT broker set?"}
  HM -->|yes| HN["also mqtt_connected, true while the sensors are being published"]
  HM -->|no| HH
  HN --> HH{"the Home Assistant app, with its token?"}
  HH -->|yes| HI(["also home_assistant_reached: null until a notification was tried,<br/>false once Home Assistant has not taken one or while<br/>the notifier itself fails, true once it takes one again"])
  HH -->|no| HG(["answered"])
  DK["The app's HEALTHCHECK does not call this: it asks only whether the port answers.<br/>So a 503 here restarts nothing. Only the exit after<br/>'polling stopped' can bring a restart (chart 1)"]
```

## 8. Shutdown, and the restart in place

Runs once uvicorn has stopped accepting connections and the open requests have
finished, whether the serve ended by a signal, by polling stopping, or by a save in the
settings UI. Apart from the history's delayed save, nothing needs writing at the end,
since every change was saved when it happened.

```mermaid
flowchart TD
  D0(["the lifespan shutdown begins (the finally blocks after yield)"]) --> D1{"settings pages mounted?"}
  D1 -->|yes| D2["probes.aclose(): cancel every Send a test still under way;<br/>each records in the history how it ended"]
  D2 --> D2E["email_test.aclose(): stop waiting on a test email;<br/>its thread, which nothing waits for, ends by itself"]
  D2E --> D3{"service?"}
  D3 -->|"None"| D4["save the history the pages kept while nothing polled"]
  D3 -->|yes| D5
  D4 --> D5
  D1 -->|no| D5{"service?"}
  D5 -->|"None"| D5N["the application's own notifier, if Home Assistant gave a token:<br/>cancelled, awaited and closed"]
  D5N --> DX
  D5 -->|yes| D6["shutting_down = true, so the polling task's end is not taken<br/>for a failure; cancel it (already done if polling stopped) and wait"]
  D6 --> D7["Service.run()'s run_together(): callbacks.stop() cancels<br/>every deadline timer; each source, the mailer, the publisher<br/>and the notifier cancelled and awaited"]
  D7 --> D8["each source: its staleness timer cancelled; its lanes cancelled<br/>mid-request or mid-wait; its poll cancelled where it is,<br/>mid-fetch or mid-sleep. A state file write already on its thread<br/>runs to the end, and is atomic"]
  D7 --> D9["the mailer: reports not yet emailed are dropped, with<br/>'Stopping with N report(s) not emailed', or, if a send is on its thread,<br/>which nothing waits for, 'Stopping during a send; N report(s) may not have been emailed'"]
  D7 --> D9M["the publisher, if connected: say 'offline', or clear every sensor if the settings page<br/>turned them off or moved them; at most 2 s for the broker to answer and 2 s to disconnect.<br/>Unanswered, it hangs up instead, so the last will says 'offline'"]
  D9M --> D10
  D7 --> D9N["the notifier: notifications about an automation not yet made are dropped, with<br/>'Stopping with N notification(s) about an automation not made in Home Assistant';<br/>its client is closed with the service"]
  D9N --> D10
  D8 --> D10["service.aclose(): each source closes its fetch client,<br/>then its delivery client. Every source is closed even if one fails;<br/>the first failure is raised after"]
  D9 --> D10
  D10 --> D11["callbacks.aclose(): the timers stopped,<br/>the callbacks.json saves under way finished"]
  D11 --> D12["history.aclose(): the delayed save cancelled,<br/>history.json written now if anything is unsaved"]
  D12 --> DX["the lifespan shutdown ends; Server.run() returns to serve() (chart 1)"]
  DX --> KEEP["Kept for the next start: each state file as its last poll or delivery saved it.<br/>A delivery cut off mid-request is still in its outbox and goes again,<br/>with the same delivery ID, after the next first good poll.<br/>Callbacks waited for stay in callbacks.json and are timed again then"]
  DX --> WHY{"did restart() ask for it?"}
  WHY -->|"no: a signal, or polling stopped"| STOP(["the process exits as chart 1 says"])
  WHY -->|yes| RS["main() reads both files again and serves again on the same port (chart 2).<br/>Kept: callback.key and the HomeAssistant made in main().<br/>New: the boot token, the trusted clock, the counters in /health,<br/>the settings page's test email, every source's state, read back from disk, except its last_read and last_bodies, which are empty until the first good poll. Unsent emails are gone"]
  RS --> PAGE(["the saved page's restart.js asks /ui/boot after 0.5 s, then 0.7 s after each answer,<br/>and goes back once the boot token changes,<br/>or says after 30 s that stormhook has not come back"])
```
