# Home Assistant webhooks and dependency viability

Read 2026-12-03. Home Assistant core tag `2026.12.0` (commit 7574142), user docs branch
`current` (commit 1b0c35d), frontend `20261125.4`, aiohttp `3.14.5` (the version that
release pins). Package metadata from the PyPI JSON API, piwheels, the npm registry and
the Docker Hub tag API.

## Home Assistant webhook triggers

### Conclusions

1. **URL and defaults.** `POST {base}/api/webhook/<webhook_id>`. An automation trigger
   accepts POST and PUT by default (`DEFAULT_METHODS = (METH_POST, METH_PUT)`), and
   `local_only` defaults to true for automation triggers
   (`config.get(CONF_LOCAL_ONLY, True)` in `webhook/trigger.py`).
2. **HA answers 200 almost always.** `webhook/__init__.py`: "Always respond successfully
   to not give away if a hook exists or not." 200 is returned for an unknown id, a
   remote request to a local-only hook, an unparseable remote address, any exception in
   the handler (which includes invalid JSON), any HEAD request, and success. Only a
   disallowed method on an id that exists gets 405. A proxy sending X-Forwarded-For when
   HA is not configured for proxies, or an untrusted proxy, gets 400
   (`http/forwarded.py`).
3. **The response does not wait for the automation.** `trigger.py` starts it with
   `hass.async_run_hass_job(trigger.job, {"trigger": result})` and returns None. So a 200
   means only that HA received the request: not that the id exists, the request counted
   as local, the body parsed, or anything ran.
4. **Content-Type matters.** `trigger.json` is filled only when the Content-Type header
   contains `json`; otherwise the body goes through `request.post()`, which yields an
   empty mapping for anything but form data. The automation sees `trigger.json` (or
   `trigger.data`), `trigger.query`, `trigger.webhook_id` and `trigger.platform`. **There
   is no `trigger.headers`**, so a custom header such as a shared secret is invisible to
   the automation.
5. **"Local"** (`util/network.py`) is loopback, `10.0.0.0/8`, `172.16.0.0/12`,
   `192.168.0.0/16`, `fc00::/7` and link-local. CGNAT and Tailscale addresses
   (`100.64.0.0/10`) and global IPv6 are not local: with the default `local_only`, a
   request from them gets a silent 200 and triggers nothing. A Docker bridge source
   (`172.17.x.x`) counts as local. Requests through Nabu Casa's cloud are always
   non-local (`cloud/client.py` sets `remote=None`); the docs say the same of "Home
   Assistant Link", which appears to be the same service (UNCONFIRMED).
6. **The webhook id is the whole credential, and HA logs it**: at INFO for an unknown id
   (with the first 64 body bytes at DEBUG), and at WARNING for a disallowed method or a
   remote request to a local-only hook. The UI generates `<alias>-<24 url-safe
   characters>` from 144 random bits; the server helper uses `secrets.token_hex(32)`.
   The docs: "Treat a webhook ID like a password".
7. **Body limit** is 16 MiB (`MAX_CLIENT_SIZE` in `http/server.py`). An oversize body is
   probably answered 200 through the same catch-all rather than 413 (UNCONFIRMED).
   stormhook's payloads will be a few KB.

### Consequences for stormhook

- Always send `Content-Type: application/json`.
- Report a delivery as "sent, HA answered 200", never as "the automation ran". Treat 405
  and 400 as configuration errors, other non-2xx as failures, and connection, TLS and
  timeout errors as HA not reached.
- A "test target" button cannot prove an automation exists. It can prove HA is reachable
  and the method is allowed; anything more needs the automation to do something the
  user can see.
- If stormhook's requests reach HA from an address that is not a private one (Tailscale,
  cloud), the user has to set `local_only: false` in the trigger, or every call is
  silently dropped. The UI and docs should say so where a target is configured.
- Mask target URLs everywhere stormhook shows or logs them.

## Python dependencies on linux/arm/v7

Assumed base `python:3.13-slim` (Debian trixie, glibc), whose manifest includes arm/v7,
arm64 and amd64. Alpine is ruled out: orjson, bcrypt and cryptography publish no
musllinux armv7l wheels.

| Package | Kind | Usable version (7 days old or more) | armv7l wheel | Notes |
| --- | --- | --- | --- | --- |
| pydantic / pydantic-core | pure / Rust | 2.14.4 / 2.50.5 | yes | |
| fastapi | pure | 0.165.0 | yes | 0.165.1 too new; 0.165.0 hard-requires opentelemetry-api (use 1.45.2) |
| starlette | pure | 1.10.0 | yes | |
| uvicorn | pure | 0.54.0 | yes | 0.55.0 too new. Never the `standard` extra: uvloop, httptools, PyYAML have no armv7l wheels |
| httpx | pure | 0.28.1 | yes | 0.29.0 only just past seven days |
| jinja2 / markupsafe | pure / C | 3.1.6 / 3.0.4 | yes | |
| orjson | Rust | 3.13.0 | yes (manylinux only) | |
| aiosqlite, apscheduler 3.11.3, python-multipart, itsdangerous | pure | | yes | |
| bcrypt | Rust | 5.0.0 | yes | 5.1.0 too new; no dependencies |
| cryptography | Rust | 50.0.2 | wheel yes | requires cffi, so avoid |
| cffi, argon2-cffi-bindings | C | | **no**, in any release | rules out argon2 |
| shapely, pyproj | C | | **no** | |

- **The web stack works on all three architectures**: FastAPI, Starlette, plain uvicorn,
  Jinja2, httpx, pydantic, orjson, aiosqlite, APScheduler 3.x, python-multipart,
  itsdangerous. The only compiled pieces are pydantic-core, markupsafe, orjson and
  bcrypt, each with cp313 armv7l manylinux wheels.
- **UI password hashing**: bcrypt 5.0.0, or the standard library's `hashlib.scrypt`
  (not verified this round). Sessions can be signed with itsdangerous.
- **Geometry**: shapely has never published an armv7l wheel. piwheels builds exist but
  are tagged `linux_armv7l`, are tied to one Raspberry Pi OS release's GEOS, lag behind
  (2.2.0 has no cp313 build), and would add a second index for one architecture. A
  hand-written even-odd point-in-polygon test on GeoJSON is the recommendation; the SPC
  research ran one against live outlooks and it was sufficient.
- Not yet verified: that pip in a `docker buildx` arm/v7 build actually selects these
  wheels. A per-platform `pip download --only-binary=:all:` dry run would settle it.

## htmx without npm

- `htmx.org` dist-tags: `latest` 2.0.11 (published 2026-09-22), `next` 4.0.2.
- Licence 0BSD (registry field and the tarball's `LICENSE`).
- Vendor `package/dist/htmx.min.js` from
  `https://registry.npmjs.org/htmx.org/-/htmx.org-2.0.11.tgz`, after checking the
  tarball against the registry integrity value
  `sha512-Thx/WtpeOQqSrqBCw/A1cwGJGg4UrVa3+sW0GmrM3p4gJgO89ecH4qtbnyzDDWFvBTqjnIMCgELTNt636dtamA==`.
- `htmx.min.js` 2.0.11 is 52,182 bytes, SRI
  `sha384-2OatzQy1H+Zd/IIrjr1TcuDGqLXeHhbooAyJY1KdQMKnr4LZ22k31GBLdYKHmVjg`, sha256
  `d6fdc75f204e6bdefa99b69bf1e6d4ac69b8a364f77929f45c13476b4000f717`. The jsDelivr copy is
  byte-identical.

## Open questions

1. Whether buildx arm/v7 installs pick the manylinux armv7l wheels.
2. Oversize body status, and the status for methods outside GET, HEAD, POST, PUT.
3. Whether HA's access log records the webhook id at the default level.
4. Size or timeout limits on the Nabu Casa relay.
5. What a "test target" button should promise, given point 3 above.
