# casambi-bridge

A service that puts a Casambi Evolution lighting network on Home Assistant. It holds the Bluetooth
session with the network itself — handshake, encryption, unit states, commands — through the
host's own Bluetooth adapter, driven over the HCI user channel (no BlueZ), and serves a page and an
API for people and agents. It is the successor of `casambi-controller`, the ESP32 firmware it was
ported from: the protocol, the API and the page are the same, the radio is a standard adapter.

See `README.md` for what it does, `docs/protocol.md` for the Casambi Evolution protocol as
implemented, `docs/api.md` for the HTTP API, `docs/home-assistant.md` for the MQTT interface,
`docs/radio.md` for the adapter and how a target is chosen.

---

## RULE 0 — WRITE EVERYTHING AS IF THE REPOSITORY WERE PUBLIC

It is private and may be made public. Write every file and commit message as if it already were —
a value pushed once cannot be recalled. This rule outranks convenience.

**Never commit, in any file or commit message:**

- MQTT usernames or passwords, API tokens
- **The Casambi network's password, its keys, and the network document** (`network.json` in the
  state directory, or the cloud's answer it came from). The keys are the credentials of every
  light in a house: whoever has them controls the lights from the street
- The network's Bluetooth address, any unit's address or uuid, unit and scene names, the
  adapter's address
- IP addresses of real hosts — use `<HOST>` or RFC 5737 addresses (`192.0.2.x`); MAC-shaped
  examples use RFC 7042's documentation range (`00:00:5e:00:53:xx`)
- Hostnames of real machines, the home network's topology, Home Assistant URLs or tokens, paths
  under a real home directory
- Personal names, email addresses, anything identifying the house — **except the copyright line
  in `LICENSE`**

**Where site-specific values go instead:** `local/` (gitignored except its README) and `.env`
(gitignored; `.env.example` carries placeholders). Test fixtures are synthetic: made-up keys,
documentation-range addresses, invented names. `make check` catches the common shapes, plus each
extended regex in the gitignored `local/secret_patterns`, and refuses any binary file (a capture or
a screenshot hides what no pattern sees); the commit-msg hook `make setup` installs, and CI, run the
same patterns over commit messages. None of it can tell a real key from a fixture, so read your own
diff.

**Before the repository goes public:** every commit's author and committer carry the owner's own
email address. Rewrite them to the GitHub noreply address while the history is small (a history
rewrite and a force push: the owner's call), and set that address in this clone's git config.

---

## RULE 1 — THE AGENT MAY SWITCH THE LIGHTS

A light cannot hurt anyone, so testing on the real lights is part of the work: the agent may switch
lights and recall scenes through any path (`POST /api/light`, `/api/group`, `/api/scene`, the
MQTT set topics, Home Assistant's `light.*` and `scene.*` services) to verify the command path end
to end. The owner lifted the read-only phase on 2026-11-13. People live under these lights: test on
lights that are off where you can, keep what changes brief, and put every light back as it was.

## Where this is in its life

- **The live path for the house.** Home Assistant's lights, groups and scenes are this service's,
  over MQTT discovery (`docs/home-assistant.md`); its earlier integration is gone. Every Home
  Assistant automation, dashboard, voice assistant and Apple Home accessory that drives the lights
  goes through it, so a stop or a broken deploy is the house without lights: deploy only from a
  green `make verify`, and check `/api/health` ready and MQTT connected (`/api/status`
  `device.mqtt`) after.
- **The entity ids are the house's.** Home Assistant automations, scripts and light groups name the
  lights by entity id, and HomeKit and Google key them by unique id: never change a unique id or the
  discovery object ids, and announce a renamed light through Home Assistant, not by a new id.

## RULE 2 — ONE PROCESS OWNS THE ADAPTER

The HCI user channel gives the adapter to one process exclusively. While the service runs, nothing
else can use it, and it cannot start while anything else holds it (bluetoothd, a raw-HCI test
tool). To use the adapter for anything else, `make stop` first and `make deploy` (or
`docker start casambi-bridge`) after.

---

## The API

`docs/api.md` is the reference; the service describes itself at `GET /api` and
`GET /openapi.json`. To check it: `/api/health`, `/api/status`, `/api/debug`, and
`/api/log?since=N&boot=B` to follow the log. To act: light, group and scene commands reply with a
ticket; follow `GET /api/commands?ticket=N` until `final`, and say a light changed only on
`confirmed` or `already`. `POST /api/restart` restarts the service cleanly. Replies carry unit
names and addresses: scrub them before they reach any tracked file or issue (RULE 0).

## Two things that must not change

1. **The MQTT topics and unique ids** in `src/casambi_bridge/topics.py`. Home Assistant keys every
   light, automation and dashboard on them. `tests/test_topics.py` pins them. New ones may be added.
2. **The network document stays in the state directory.** Nothing serves it, logs it or publishes
   it: not the page, not `/api/*`, not MQTT, not the log. Only the network's name, revision, and
   its unit list (with each unit's model and control layout), scene list and group list may be
   shown.

## Commands

`make help` lists everything.

| Task | Command |
|---|---|
| Venv with dev tools | `make setup` |
| Unit tests | `make test` |
| Lint, format check, types | `make lint` |
| RULE 0 scan | `make check` |
| All three | `make verify` |
| Ship `origin/main` and restart | `make deploy` (push first) |
| Is it up, what is deployed | `make status` |
| Free the adapter | `make stop` |

The service runs as the `casambi-bridge` container from a deploy clone, never from the working
copy: `make deploy` refuses a dirty or unpushed tree. Never run `make logs` (it follows) from a
tool call; read `docker logs --tail N casambi-bridge` or `/api/log`.

## Where the work happens

Machine-specific context — which host, which paths, what is reachable — is in the gitignored
`CLAUDE.local.md`. **Read it first.** If it is missing, say so rather than guessing.

## Conventions

**`docs/code-standards.md` is binding on every change.** The rules broken most often:

- **Minimal.** Smallest thing that works. Comments explain **why**, not what.
- **No dead things.** Delete in the same commit that makes them dead.
- **Test first** for anything with a definable input and output. Pure logic lives in modules that
  import neither `hci` nor `mesh`, and is tested by `make test`; the radio path is verified on the
  adapter.
- **Never leave the repo dirty.** Commit and push a finished set of changes before moving on.
- No git tags. Use the commit log to find a working state.
