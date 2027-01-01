# Security

## Reporting a vulnerability

Please report a vulnerability privately, through **Report a vulnerability** on this
repository's Security tab, rather than in a public issue or pull request. Say what
the problem is, how to reproduce it and what it lets an attacker do. Leave out any
real location, webhook URL or other personal data, yours or anyone else's.

This is a one-person hobby project, so a report is answered as time allows. Fixes go
into the next release; only the newest release is supported.

## Running stormhook safely

stormhook is a Home Assistant app, and runs inside Home Assistant on a home network.

- **The pages have no password of their own.** Home Assistant signs people in, only its
  administrators can open the pages, and stormhook shows them only to the address Home
  Assistant's proxy has on its internal network. The health check and the callbacks, each
  with its token, answer everything on that network. The app opens no port on yours. Home
  Assistant lets other apps be installed on that internal network, so install only ones
  you trust. Home Assistant turns away a user who is not an administrator, from Supervisor
  2026.10.2 on. So does stormhook, which goes by the groups the Supervisor names, from
  2026.10.4 on. Keep the Supervisor at 2026.10.4 or later; it updates itself unless you
  have turned that off. With an older one stormhook's pages open for nobody, and that is
  no safeguard, since an older Supervisor also passes on a made-up answer to who is
  asking.
- **The app can use Home Assistant's own API**, which Home Assistant allows it as it
  would an administrator. stormhook uses it for one thing: to make and dismiss the
  notifications about its own failures. It reads nothing there and calls nothing else.
  The token for it is Home Assistant's, given to the app as it starts, and is never
  logged or saved.
- **`secrets.toml` holds your home location, your webhook URLs and your email and MQTT
  credentials.** A Home Assistant webhook id is the whole of its authentication, so treat
  each URL as a password. An administrator who opens stormhook's pages can have them show
  a target's Webhook ID, on a press of a button. Every file stormhook writes in its data
  folder except `config.toml`, which holds nothing private, is readable by its own user
  only. Home Assistant's backups hold all of it, so keep them as private as the files
  themselves.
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
