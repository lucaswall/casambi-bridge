# casambi-bridge

A Linux service that puts a Casambi Evolution lighting network on Home Assistant. It holds the
Bluetooth session with the network itself — handshake, encryption, unit states, commands — from
the host's own Bluetooth adapter, and talks to Home Assistant over MQTT. Every light, every channel
of a multi-channel unit, every Casambi group and every scene appears in Home Assistant through MQTT
discovery.

It is the successor of [casambi-controller](https://github.com/lucaswall/casambi-controller), an
ESP32 firmware with the same protocol, API and page; the ESP32 it was tested on could not keep
links, while a standard laptop adapter at the same spot held full sessions every time.

- **The whole Evolution protocol**: ECDH handshake, AES-CTR and CMAC sealing, unit states,
  level/state/group/scene commands, and the gateway's proof that it holds the network key.
  casambi-bt's protocol plus what the official app and hardware-tested implementations show, each
  difference sourced in `docs/protocol.md`, with the bytes pinned by tests generated from
  casambi-bt's and the rankjie fork's own code.
- **Connects as the official app does**: through the network address, redialled about a second
  after a failure, and through the strongest unit's own address only when the network address
  keeps failing or is not heard.
- **No BlueZ**: the adapter is driven over the kernel's HCI user channel from a container, so the
  host needs neither bluetoothd nor root.
- **Groups and All lights**: each Casambi group, and the whole network, is one light in Home
  Assistant and one operation on the mesh; a member that does not follow gets its own command.
- **Diagnostics**: which unit serves the session and why, every unit heard and how strongly, each
  command checked against the unit's next report, drops by reason, write times, the frames a
  battery switch sends, battery and overheat readings, condition and priority, raw unit states.
- **Needs the cloud once**: the network's keys, units and fixture types are fetched from the
  Casambi cloud and stored; after that only the adapter.
- **A page for a phone** at `http://<host>:8097/`: the link, every light with its controls,
  groups, scenes, what the radio hears, the log.
- **An API for scripts and agents** ([docs/api.md](docs/api.md)), described by the service itself
  at `/openapi.json`: the full state, a debug document, a log that can be followed, a ticket for
  every command that ends confirmed by the light's own report or says why not, a health check and
  a clean restart.

## Setup

Needs Docker and a Bluetooth adapter no other process uses (no bluetoothd holding it).

1. `cp .env.example .env`, `chmod 600 .env`, and fill in the network's Bluetooth address and
   password (single-quoted), the adapter (`HCI_DEV`, and `HCI_DEV2` for a second one), and MQTT
   when Home Assistant should see the
   lights. Set `STATE_DIR_HOST` to a directory under your home: it will hold the network's keys,
   and `make` creates it mode 700.
2. `make setup && make verify` to run the tests (`make setup` also installs the commit-msg hook).
3. Push, then `make install-service` once, copy `.env` into the deploy clone it names, and
   `make deploy`. The service fetches the network, connects, and serves the page on port 8097.

Before pointing it at the broker Home Assistant already uses, read "First connection" in
`docs/home-assistant.md`. `make help` lists the rest.

Classic (pre-Evolution) networks are not supported. Colour, white balance and tunable white are
not modelled; such units still get their dimmer.

## Credit

Protocol facts from these sources are restated, never copied; `docs/protocol.md` says which
difference each one supports.

- **casambi-bt** by lkempf (github.com/lkempf/casambi-bt, Apache-2.0): the reverse engineering
  this service is built on.
- **rankjie/casambi-bt** (Apache-2.0): notes on the official Casambi Android app 3.21.0.
- **akumap/esp32-casambi** (MIT): measurements on ESP32 hardware.
- **lian/esp32-casambi** (MIT).
- **tomshinsky/casambi-lighting-homey** (Apache-2.0): hardware notes.
- Field reports and the battery conversion in **lkempf/casambi-bt-hass**,
  **rankjie/casambi-bt-hass** and **fdebrus/casambi-ha** (facts only: none has a licence).
- Casambi's published documentation.

This is not affiliated with or endorsed by Casambi.
