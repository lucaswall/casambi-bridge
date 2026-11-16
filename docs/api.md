# The HTTP API

The service answers on `HTTP_PORT` (8097 by default) of the host it runs on, `http://<HOST>:8097/`.
The page at `/` is for people; everything under it is for scripts and agents. The service serves
its own machine-readable description:

- `GET /api` lists every endpoint with a one-line summary.
- `GET /openapi.json` is the full OpenAPI 3.0 description, with parameters and reply shapes.
  The page links it with `<link rel="service-desc">`.

`src/casambi_bridge/api_routes.py` and `src/casambi_bridge/openapi.py` are the source of both, and
`tests/test_api.py` holds them and `src/casambi_bridge/web.py` to the same list of routes.

## Ground rules

- **Name the host by its own name.** The `Host` must be one of the host's IP addresses, its
  hostname bare or with `.local`, `.lan`, `.home`, `.home.arpa`, `.internal` or `.localdomain`,
  `localhost`, `127.0.0.1`, `[::1]`, or a name listed in `HTTP_EXTRA_HOSTS` (any port). Anything
  else gets a plain-text 403: that is what stops a DNS-rebinding page from reading the API.
- **No authentication.** Anything on the local network can read and act. A browser `POST` from
  another origin gets a JSON 403.
- **JSON everywhere** except `/`, `/log`, `/errors` and the plain-text 403. Light state and
  measurements that do not exist yet are `null`, not `0`: a light that has not reported has `on`
  and `brightness` `null`, a group none of whose lights has reported has `on` and `lights_on`
  `null`, and an unheard RSSI is `null`. A few fields use a sentinel instead:
  `link.gateway_unit` is `-1` when unknown, `link.via_unit` is `-1` for the network address and `-2`
  for none, `heard[].unit` is `-1` for the network's own advertisement. Link figures (`session_s`,
  `mtu`, `interval_ms`, ...) read `0` while the link is down, and the latency counters `0` before
  the first confirmation.
- **Each request on its own thread.** Poll every second or two, not in a tight loop. A request has
  30 s in all, from its first byte to the end of the reply, and 32 are served at once: one more
  gets a bare 503 and is closed. A request that fails inside the service answers 500
  `{"ok": false, "error": ...}` and logs why under Errors. `HEAD` answers as `GET` without the body.
- **What the replies carry is private.** Unit and scene names, addresses and the adapter's address
  come back in plain text. Never paste a reply into an issue, a commit or a tracked file without
  scrubbing it ([RULE 0](../CLAUDE.md)).

## Reading

| Endpoint | What it gives |
|----------|---------------|
| `GET /api/health` | `{ok, phase, ready, down_s, mqtt_down_s, uptime_s, network, build}` for the host's health monitor. `down_s` is how long the service has gone without a ready session, counted across restarts (a crash loop keeps counting), 0 while ready. A stop by signal (a deploy, `make stop`, the host shutting down) is not counted: the count resumes where it stood. After a crash or a kill it can overstate the outage by up to 60 s, the interval at which a ready session is recorded; keep thresholds above that. 200 while the server runs; with `?max_down_s=N` it answers 503 (and `ok: false`) once `down_s` is above N, so a monitor sees the session's absence, not only the process. `mqtt_down_s` is how long since the MQTT broker was last connected (since the start when it never was), 0 while connected, null with MQTT off; with `?max_mqtt_down_s=N` it answers 503 once that is above N, or while MQTT is off. `network` says a network is loaded, `phase` is `link.phase` |
| `GET /api/status` | The live picture: `link` (phase, target, handshake, RSSI, counters, drops by reason, confirmation counts), `heard[]` (every advertiser), `answerers[]` (other devices that answered an active survey), `network`, `lights[]`, `groups[]`, `scenes[]`, `faults[]` (fixture faults of the last hour), `switch_events[]` (below), `device` (the service) |
| `GET /api/units` | `{units: [...]}`: every unit, light or not, with raw state bytes, flags, priority (`priority_name`), condition (`con`, `condition`, `problem`), active scene (`sid`), battery, overheat, report age |
| `GET /api/faults` | Faults the units report about themselves (below); 503 while any, or while nothing could be read |
| `GET /api/network` | The network's structure: units with their fixture, kind, channels and control layout; groups with their members; scenes. Never its keys or its id |
| `GET /api/commands` | `{commands: [...]}`: the last 64 commands and what became of each; `?ticket=N` for one |
| `GET /api/log` | The log as JSON lines; `?since=N` for newer lines only; `?errors=1` for the fault ring |
| `GET /api/debug` | Everything in one document, for a bug report (below) |
| `GET /log`, `GET /errors` | The same rings as plain text |

`link.phase` is one of `idle`, `scanning`, `connecting`, `handshake`, `reading the state burst`,
`ready`, `waiting to retry`, `paused`. Commands go out only in `ready` (`link.ready`).
`link.standby` and `link.promotions` describe the standby session (below).
`link.auth` is the last authentication answer, kept after the attempt ends until the next answer
is due: its first byte (`code`), length, the access `role` granted and its name (`access`:
`denied`, `user`, `manager`, `admin`), and `gateway_proof`: `matched` or `mismatched` against the
network key (`docs/protocol.md`), `null` when the answer carried none. Only a matched proof leads
to a session.

`device` describes the service: `build`, `started` (UTC), `uptime_s`, `pid`, `rss_kb` (resident
memory), `python`, `restart_cause` (below), `boot_id`, `p256_self_test`, `address_ok`,
`network_loaded`, `network_current` (the stored network is in this version's format; false until
the one full fetch that brings it up to date), `mqtt` (`enabled`, `connected`, `state`,
`publish_age_s`, `reconnects`, `down_s` (since the broker was last connected, 0 while it is);
`connected` and `down_s` are `null` and `state` is `off` while MQTT is disabled),
`adapter` (the one the main session is on: `dev`, the HCI index, -1 for one named by an address
not yet found; `address`, `hci_version`,
`manufacturer`, `acl_mtu`, `acl_buffers`, all `null` until the adapter is open; `hci_errors`,
failures that reopened it), `second_adapter` (the other one, as `adapter`; `null` without
`HCI_DEV2`; a takeover swaps the two, [docs/radio.md](radio.md)) and `errors_logged`.

### Switch events

`switch_events[]` in `/api/status` lists the last 16 button events of the network's switches and
remotes, newest first: the `unit` and its `name`, `kind` (`button`), `number` (from 1, the app's
button event 0 as 1), `type`, `held_ms` and `s_ago`. A button gives `press` when it goes down and,
when it comes up, `short_release` or `long_release` (held 500 ms or more), or `release` when its
press was not heard. A press the mesh repeats, or both sessions hear, is one press. The "notify
input" frames that follow a press come from the light the button controls, not from a person: they
are logged, never events. Home Assistant gets the same
as event entities ([docs/home-assistant.md](home-assistant.md)).

### Fixture faults

`GET /api/faults` runs three checks over the units' own reports, each its own with `?kind=`:

| `kind` | A fault | Read from |
|--------|---------|-----------|
| `overheat` | the overheat flag set | units with an overheat control, while online (an offline unit is unpowered) |
| `battery_low` | a battery at or below 20 % | units with a battery, from their last report (they sleep, and read offline between presses) |
| `condition` | a problem in the unit's condition byte, as the official app flags it | online units; a power failure alone is what a light cut at the wall says, and is not one |

The service looks at the units twice a second, so a flag raised and cleared between two reads is
still caught: a fault counts while it is reported (`active: true`) and for `within_s` after it was
last seen (3600 by default, the host monitor's period). Each fault carries the unit's `unit` id,
`name`, `detail` (`battery 12 %`), `first_s_ago` and `last_s_ago`. `checks[]` says how many units
each check `watched` and how many it could read (`reported`). The answer is 200 when every check
read its units and found nothing; 503 when there is a fault, or when a check could read none of its
units (`determined: false`: right after a start, before the units' first report, or with no network
loaded). Only this run is remembered; a unit still at fault reports it again in the next session's
state burst. `/api/status` carries the same list under `faults`.

### Following the log

Every line has a `seq`, and every reply the `boot` it came from. Pass the reply's `next` as
`since=` and its `boot` as `boot=` on the following call to read only what is new:

```sh
next=0 boot=0
while sleep 2; do
  r=$(curl -s "http://<HOST>:8097/api/log?since=$next&boot=$boot") || continue
  echo "$r" | jq -r '.lines[] | "\(.uptime_s)s \(.text)"'
  n=$(echo "$r" | jq -e .next) && b=$(echo "$r" | jq -e .boot) && next=$n boot=$b
done
```

A line repeated back to back is collapsed into one with a count, and moves to a new `seq`, so a
repeat comes back with its new `repeats`. `gap: true` means lines after your `since` left the ring
before you read them; the log holds 512 lines and the fault ring 64. `restarted: true` means the
service restarted since your last call (your `boot` differs, or your `since` is past every line),
and the lines start over from the oldest held. The sequence numbers start again at every start, so
pass `boot=`: without it, a restart that logged more lines than your `since` goes unnoticed.

### The debug document

`GET /api/debug` is one document:

| Section | Contents |
|---------|----------|
| `device` | As in `/api/status` |
| `settings` | `link`: what this build asks of the link (interval, supervision, MTU, scan and survey times, timeouts, backoff); `policy`: settle, network-first and cool-down constants; `commands`: hold, confirmation and journal sizes; `log`: ring sizes |
| `status`, `network` | As their endpoints |
| `units`, `commands` | The arrays `/api/units` and `/api/commands` carry |
| `log`, `errors` | Both rings, as `/api/log` returns them from the start |

**`restart_cause`** names a restart the service did on purpose: `asked for over the web API`,
`the first network was fetched`, `the network changed in the cloud`, `the stored network was
refreshed for this version`, `the radio thread stalled` or `the radio thread died`. It is `null`
after anything else: the
container or the host restarted, or the process crashed (`docker inspect` and the container's log
say which).

## Acting

| Endpoint | Parameters |
|----------|------------|
| `POST /api/light` | `id` (unit), `state=on\|off`, optional `brightness` 0–255, optional `ch` for one channel of a multi-channel unit |
| `POST /api/group` | `id` (group id) or `id=all`, `state`, optional `brightness` |
| `POST /api/scene` | `id` |
| `POST /api/reconnect` | none: end the Bluetooth session and start over |
| `POST /api/connect` | `via=<unit id>` heard as a node, or `via=network` |
| `POST /api/survey` | optional `active=1`: listen for every advertiser for a few seconds (`settings.link.survey_ms`), beside the session or on the next attempt; read `heard[]` after. Active, it sends each a scan request and counts the answers (below) |
| `POST /api/refresh` | none: ask for the network from the Casambi cloud on the next check (not within 10 s of the last). A changed network restarts the service to load it |
| `POST /api/probe` | `via=<unit id>\|network` or `address=` (with `type=public\|random`), and optional connection parameters (below) |
| `POST /api/radio` | `sessions` and `standby`, each 0 or 1 (below) |
| `POST /api/failover` | none: end the main link as a drop would, for the standby to take over (below) |
| `POST /api/restart` | none (below) |

Parameters go in the query string. Light, group and scene commands reply

```json
{"ok": true, "ticket": 42, "state": "sent", "message": "sent"}
```

with 200 `sent` while the link is up, or 202 `held` (the link is down) or `settling` (it is back,
and the units' first reports are being read, 4 s at most). The other actions reply 202 with
`"ticket": null` (`POST /api/radio`: 200). A refusal is `{"ok": false, "ticket": null, "error":
"..."}` with 400 (bad parameter), 403 (another origin), 404 (no such light, group, scene or
ticket), 409 (a probe is already waiting) or 503 (no network is loaded yet, so the radio has not
started). A light, group or scene command's 503 carries its ticket, which reads `refused`.

### Does a unit hear the adapter?

`POST /api/survey?active=1` sends every advertiser a scan request, which changes nothing on a
unit. After it, `heard[].scan_responses` counts each unit's answers, `link.scan_responses_units`
and `link.scan_responses_other` the totals from this network and from every other device, and
the log sums it up. A connectable advertisement must be answered, so a unit that answers proves
it hears the adapter. Units heard loudly that never answer, while other devices do, are not
hearing it, and a connection request then fails the same way (HCI status `0x3e`, "the connection
was never established"). All of them are `null` until an active survey has run, and again after a
passive one. `answerers[]` lists up to 12 devices outside the network that answered (address,
type, RSSI, count, company id, name), strongest first: a control to probe.

Survey before a session, not during one. Beside a session the scan gets 30 ms of every 100 ms,
the serving unit advertises non-connectable and the network address goes quiet, so units' answers
are rare: none in a measured 10 s, against 10 from all three advertisers in a 6 s full-duty scan.
To queue one before the next attempt: `POST /api/radio?sessions=0`, then
`POST /api/survey?active=1`, then `POST /api/radio?sessions=1`.

### Does a link form?

`POST /api/probe` dials one address, notes whether the link formed and whether it held for
`hold_ms` (3000), and hangs up. Nothing is read or written over the link, so no light changes. It
runs at once while the link is down, after the session otherwise. Every parameter is optional and
in Bluetooth's own units; one left out is the service's own: `interval_min` and `interval_max`
(1.25 ms), `latency`, `timeout` (10 ms), `scan_interval` and `scan_window` (0.625 ms).
`link.probe` in `/api/status` carries the result: `error` (hex: the controller's HCI status when it
did not connect, else the disconnect reason if it dropped), `ms` (the last dial's time to a link, or
to giving up), and the interval, latency and timeout the link settled on; the log says it in a line. A probe that links where the session's dial does not
points at the parameters; one that fails the same way points elsewhere. One waits at a time: a
second answers 409.

`repeat=N` (1-50) dials N times in a row and counts the links: `link.probe` carries `tries`,
`links` and `outcomes`, a letter a dial (`L` linked and held, `d` linked then dropped during the
hold, `x` never established, `t` timed out, `?` other). Long runs are fine: the probe keeps the
service's stall watchdog fed, and a stop ends it between dials.

### Test settings

`POST /api/radio?sessions=0` ends the session and dials none, so probes run at once; set it back
to 1 after. `standby=0` drops the standby session and holds none (`STANDBY` in `.env` sets it at
start). Neither is kept across restarts. `link.radio` shows them. An engine that cannot apply it
answers 503 with the reason.

### The standby session

The service holds a second session through another unit beside the main one
([docs/radio.md](radio.md)); when the main link drops, the standby takes over with nothing missed.
`link.standby` shows it: `state` (`off`, `waiting`, `searching`, `dialling`, `up`), the `unit`
serving it and its `unit_name`, `rssi`, `session_s`, the `adapter` it searches, dials or runs on
(the HCI index, `null` while it waits or is off), the `dials`, `failures` and `drops` so far,
and `last`, what last happened to it in words. `link.promotions` counts the takeovers; a drop the
standby took over still counts in `link.drops`. `POST /api/failover` tests it: 202 when a standby
is up, and the main link ends as a drop would; then `link.promotions` grows, `link.session_s` and
`link.via_unit` are the standby's, and a new standby is dialled. 409 when no standby is up. No
light changes.

### Did the light change?

`sent` means the command was handed to the radio thread while the link was up, not that the light
changed. `held` means it waits for the link, 15 s at most. Either way, follow the ticket to a
final outcome:

```sh
r=$(curl -s -X POST "http://<HOST>:8097/api/light?id=12&state=on&brightness=128")
t=$(echo "$r" | jq -e .ticket) || { echo "$r"; exit 1; }
for i in $(seq 60); do
  r=$(curl -s "http://<HOST>:8097/api/commands?ticket=$t")
  [ "$(echo "$r" | jq '.final == true or .ok == false')" = true ] && break
  sleep 0.5
done
echo "$r" | jq '{outcome, latency_ms, tracked, reached, error}'
```

| `outcome` | Final | Meaning |
|-----------|-------|---------|
| `held` | no | Waiting for the link, the units' first reports after a reconnect, or its turn |
| `awaiting` | no | Written; waiting for the target's own state report, 2 s at most |
| `confirmed` | yes | Every tracked unit reported the commanded state or was already in it; `latency_ms` is write to the last report |
| `already` | yes | Written, but every tracked unit already showed that state |
| `partial` | yes | A group: `reached` of `tracked` members showed it. Each member that missed and that no newer command or scene has named since gets its own command (`children`), with its own ticket naming this one as `parent` |
| `unconfirmed` | yes | A light: no matching report within 2 s; the page marks it |
| `sent` | yes | Written with nothing to check it against: a scene, or units offline by their last report |
| `superseded` | yes | Replaced before it was written by a newer command for the same light, or by a group or All command covering it |
| `replaced` | yes | Written, then a newer command took over the units it was still waiting for; `reached` counts the ones that had shown it |
| `expired` | yes | Held for 15 s without the link coming back (judged within a few seconds of that, the adapter missing included) |
| `overflow` | yes | Pushed out of a full queue (256 waiting for the radio thread, or the held queue), or, for a single light, out of the full confirmation table |
| `session_ended` | yes | Written, but the session ended before the reports |
| `invalid` | yes | Named nothing this network has |
| `refused` | yes | Never taken: no network is loaded yet |

Only `confirmed` and `already` mean the light was seen in that state. `children` also counts the
on/off-only lights a group switches off one by one, whatever the group's outcome. Home
Assistant's commands appear here too, with `source: mqtt`. The journal keeps 64; when full it
drops finished commands from Home Assistant and group members first, then unfinished ones, and an
API ticket last.

### Restarting

`POST /api/restart` answers 202 and the service restarts within a second. The Bluetooth
session is ended first, so the unit frees its connection slot at once rather than after a
supervision timeout; that can take a few seconds on a poor link, 8 s at most. The process then
exits and the container's restart policy starts it again. When it is back, `device.restart_cause`
reads `asked for over the web API` and `/api/log` answers `restarted: true` to the old `boot`.

## For an agent

1. `GET /api` (or `/openapi.json`) to learn the endpoints, `GET /api/network` to learn the units,
   groups and scenes, and `GET /api/status` for the state.
2. Before testing the link, note `link.sessions`, `link.drops` and the `drops_*` counters, then
   read the change.
3. Act only as this repository's `CLAUDE.md` allows (RULE 1), and follow every ticket to a final
   outcome rather than trusting `sent`.
4. Follow `/api/log?since=` while you work, and read `GET /api/debug` when something looks wrong.
