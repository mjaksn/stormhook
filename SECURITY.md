# Security

## Reporting a vulnerability

Please report a vulnerability privately, through **Report a vulnerability** on this
repository's Security tab, rather than in a public issue or pull request. Say what
the problem is, how to reproduce it and what it lets an attacker do. Leave out any
real location, webhook URL or other personal data, yours or anyone else's.

This is a one-person hobby project, so a report is answered as time allows. Fixes go
into the next release; only the newest release is supported.

## Running stormhook safely

stormhook is meant to run on a home network, beside Home Assistant. Its design
assumes that network is trusted.

- **The UI and the callback endpoint are plain HTTP.** stormhook serves no TLS, so
  the password, the session cookie and callback tokens cross the network unencrypted.
  Do not forward port 5002 from the internet. To reach it from outside, use a VPN, or
  put it behind a reverse proxy that serves HTTPS and limits who can reach it.
- **Set the password promptly.** Until a password is set, the UI shows only the page
  that sets one, and that page asks for a one-time setup code printed in stormhook's
  log at start. Anyone who can read that log can claim the UI.
- **`secrets.toml` holds your home location, your webhook URLs, your email and MQTT
  credentials and the settings UI's password hash.** A Home Assistant webhook id is the whole of its
  authentication, so treat each URL as a password. Whoever is signed in to the settings UI
  can have it show a target's Webhook ID, on a press of a button. Every file stormhook writes in the
  data directory except `config.toml`, which holds nothing private, is readable by its
  owner only, and the image's `/data` volume is its user's alone; keep backups as
  private as the files themselves.
- **In the Home Assistant app the UI has no password of its own.** Home Assistant signs
  people in, only its administrators can open the pages, and stormhook shows them only to
  the address Home Assistant's proxy has on its internal network. The health check and the
  callbacks, each with its token, answer everything on that network. The app opens no port
  on yours. Home Assistant lets other apps be installed on that internal network, so
  install only ones you trust. Home Assistant turns away a user who is not an
  administrator, from Supervisor 2026.10.2 on. So does stormhook, which goes by the groups
  the Supervisor names, from 2026.10.4 on. Keep the Supervisor at 2026.10.4 or later; it
  updates itself unless you have turned that off. With an older one stormhook's pages open
  for nobody, and that is no safeguard, since an older Supervisor also passes on a made-up
  answer to who is asking. Home Assistant's backups hold `secrets.toml` with everything
  else, so keep them private.
- **The MQTT sensors can be read by anyone who can sign in to the broker.** They carry no
  coordinates, but an alert names the counties around your home, as a webhook's payload
  does. Give the broker a login, and use `tls` if it is not on a network you trust:
  without it the login and the sensors cross the network unencrypted. An automation that
  calls back over MQTT publishes the token to the broker, which anyone who can read
  `<topic>/callback/` there sees as it is used.
- **A callback token is single-use authentication for one delivery.** It is never
  logged; keep it out of anything you share, such as a screenshot of an automation
  trace.
- **Before you share a log, a screenshot or a payload** in an issue, check it for your
  location, county or zone names, webhook URLs and email addresses.
