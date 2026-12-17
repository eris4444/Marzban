# User activity

A globe button on every user in the dashboard opens **Activity**, for the last 6 hours up to 4 days:

- **Upload / download** per hour and per node (real bytes, without node usage ratios).
- **Sites** and addresses the user connected to, with connection counts and the node.
- **IPs** the user connected from (behind a CDN this is the client IP Xray gets from `X-Forwarded-For`).
- **Apps**: the app and device (Android, iPhone, Windows, Linux, macOS ...) from every subscription
  update, read from its user agent, with the IP it updated from.

Turn it on in `.env` and restart the panel:

```
USER_ACTIVITY_LOG = True
# USER_ACTIVITY_DB = "/var/lib/marzban/activity.sqlite3"
# USER_ACTIVITY_DAYS = 4
# USER_ACTIVITY_CALL_TRAFFIC = True
```

How it works:

- The panel reads the access log lines Xray already prints, from its own core and from every node
  (REST and RPyC), the same stream as the log viewer. Nothing new is installed on nodes. The core
  config must leave `log.access` unset (or `""`); a file path or `"none"` hides the lines.
- Upload and download come from the same user stats the usage counter reads, kept apart.
- Only hourly counts are stored, in their own SQLite file, so the panel's database is never changed.
  New counts are written every minute; rows older than `USER_ACTIVITY_DAYS` are deleted every hour.
- Calls: UDP to Meta and Telegram call servers and STUN ports. The start is the first such packet's log line.
  With `USER_ACTIVITY_CALL_TRAFFIC` (default on) the panel adds an outbound `ACTIVITY_CALLS` (a copy of the
  first outbound, only when that one is `freedom`) and routing rules for that traffic, so Xray counts call bytes
  apart: the call ends when they stop (about ±30 s, the node stats interval) and the rate tells voice from video.
  Nothing is added to the config file itself; turn it off if your rules must handle that traffic.
  Deleting a user deletes their activity.
- `GET /api/user/{username}/activity?start=&end=` returns the same data (default: the last 24 hours).

Mind your users' privacy and the law where you run the service, and tell your users what is kept.
