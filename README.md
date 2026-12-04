# stormhook

Watches publicly accessible weather data for one location and, when a configured
trigger fires, calls that trigger's target: an HTTP request carrying a JSON payload,
usually to a Home Assistant webhook. It is meant to run in Docker on a Raspberry Pi.

**Status: early development.** The service currently answers a health check and does
nothing else. `AGENTS.md` records the design decisions so far, and `docs/research/`
records what the data sources and Home Assistant actually do.

## Running it

```
pip install --require-hashes -r requirements.lock
pip install --require-hashes -r requirements-build.lock
pip install --no-deps --no-build-isolation .
stormhook --port 5002
```

or in a container:

```
docker build -t stormhook .
docker run --publish 5002:5002 stormhook
```

`GET /health` answers `{"status": "ok", "version": "..."}`.
