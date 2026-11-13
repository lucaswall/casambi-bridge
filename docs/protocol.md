# Casambi Evolution, as this service speaks it

Casambi publishes no protocol. This is the casambi-bt library's reverse engineering
(github.com/lkempf/casambi-bt, version 0.4.0b5), extended by the public evidence listed under
"State of the art" at the end: the official Android app as decompiled in the rankjie fork,
implementations tested on hardware, Casambi's own documentation, and field logs. Every byte
layout below is pinned by a test whose expected values came from running that library's code or
from the evidence that table names.

## The network

A network is known by a Bluetooth address, a role Casambi moves between units: whichever unit
holds it advertises under it — service `0xFE4D`, manufacturer data (company 963) of 7 to 21 bytes
starting with the network id — and accepts the connection. Each unit also advertises under its own
address, in at least 23 bytes: the network id at bytes 12–17, its unit id at 18 and
`variant:3 | protocol:5` at 19 (`parse_advert`, `test_adverts_tell_the_network_from_its_units`;
the official Android app's layout, as the rankjie fork's `select_gateway` reads it). The official
app 3.21.1 reads the rest of that form too: the unit's address at 0–5, fixture type 6–7, vendor 8,
firmware 9–10, an update state at 11, a per-unit byte at 20, and flags at 21–22, big-endian
(`0010` Evolution, `0080` the protocol field is valid, `0001` the unit has crashed). The variant is
the unit's product line (Legacy, Normal, DGW, DC, DG, Plus, PlusMinus), not a flag. The network
id starts as the configured address and is learned from the short advertisement at that address
only (`network_id_from`), as the official app takes it; a difference is logged once and shown on
the page. A short advertisement at any other address is listed as "network data from" it and never
dialled: other devices repeat it byte for byte (a TV did, in casambi-bt-hass#53).

Any unit of the network takes the session and reaches the whole mesh through it. Casambi's support
article 12000103988 says the app connects to the first unit it sees, usually the strongest; the
official Android app 3.21.1 itself dials whichever device first sent the network's short
advertisement, with no signal comparison, and a unit's own address only when no short
advertisement came after more than 10 matching adverts (its own addresses serve per-unit work:
pairing, configuration). It connects with Android's autoConnect, redials the same device about
1 s after any failure with no retry limit, and drops it once its advert has been silent for 60 s.
The rankjie fork authenticated through a chosen unit's own address on a real network, the first
read confirming that unit, and heard as many units as through the network address. This service
does what the app does, and keeps the units' own addresses for when the network address fails.
Before each attempt it chooses from what its scans heard (`NodePolicy` in `connect_policy.py`,
pinned by `test_connect_policy`), first rule that applies:

1. **Connect via** on the page or `POST /api/connect`: that unit's own address, or the network
   address, for one attempt, whatever the signal, the failures or a cool-down say.
2. **The network address**, heard connectable in the last 30 s, unless its last 3 attempts in a
   row failed.
3. **The strongest unit's own address**: heard twice in the last 30 s, at least 23 bytes, protocol
   10 or more, connectable, a light (battery units such as the Xpress switch do not repeat, by
   Casambi's installer guide), neither cooling down nor distrusted. Any attempt through a unit,
   failed or not, sends the next choice back to the network address.
4. **The failing network address** again, when no unit is usable.
5. Nothing: the service scans and chooses again. A scan listens 2 s at least, then until a rule
   applies, 6 s at most. The first scan after start, and one Listen asks for, run the full 6 s.

A failed attempt is redialled after 1, 1, 2, 5, 10, then 15 s for each failure in a row, the
first about as soon as the app redials; every third failure in a row scans before choosing.

A unit's own address is cooled down for 5 minutes after a failure it caused: no connection, no
characteristic, no first read, a link drop during the handshake, a key exchange that failed once
the form is locked (session step 4), or a session ended within 30 s of ready. Never for a denied
key (access role 0 in the network's answer) or a key exchange the unlocked form may have caused.
A first read naming another unit than the advertisement did keeps the session (keys are
network-wide), but that advertisement is not trusted again until the service restarts. Signal
strengths are smoothed, a quarter of each new report, and start over after 30 s unheard. Every
choice, cool-down and mismatch is logged with its reason, and the page shows the reason beside the
target.

The cloud document's unit addresses are never dialled: akumap/esp32-casambi found the connected
address matching none of them, and the Homey implementation found the cloud unit address differing
from the connectable one.

Everything about a network — its units, their fixture types, scenes, and the keys — lives in the
Casambi cloud. The service asks for it once and keeps it in its state directory, mode 600 (see
`network_doc.py`):

| Request | Purpose |
|---|---|
| `GET /network/uuid/<address without colons>` | the network id |
| `POST /network/<id>/session` `{password, deviceName}` | a session token |
| `PUT /network/<id>/` `{formatVersion: 1, deviceName, revision}` + `X-Casambi-Session` | the network, or `UPTODATE` when `revision` is current |
| `GET /fixture/<type id>` | a fixture type's controls (no session needed) |

The service asks at start (a minute after start when it already holds a network) and then daily.
A failed check is retried after a minute, the wait doubling up to 6 hours (10 minutes while no
network is stored); "Fetch from cloud" on the page asks at once. A fetch gets 90 s in all, in a
thread of its own: the radio and the page carry on meanwhile.
The stored key denied twice in a row (access role 0, session step 5) asks the cloud too, at most once an
hour: Casambi revokes keys on any password or role change, and casambi-bt stayed refused after
one until its cache was deleted (casambi-bt#20).
A full answer at the revision already held counts as up to date, where casambi-bt goes by the
`UPTODATE` status alone: loading it means a restart, and the same answer after it would be a loop.
A held network whose id is not the one the address looks up (the address now names another
network) is downloaded whole, whatever its revision; the document keeps the looked-up id.
A fixture type the cloud answers 404 for, or one beyond what the model holds, leaves its units
without a light; any other fixture failure fails the whole fetch, so the gap is never stored.

The session authenticates with the key of the highest role in the key store (the first of equals).
A network with an empty key store is refused: casambi-bt takes it for an open network and skips
authentication, a path with no library-generated vectors here.

## The session

One GATT characteristic, `c9ffde48-ca5a-0001-ab83-8f519b482f77` in service `0xFE4D`, carries
everything in both directions. It is looked for in that service first and then, as the firmware
did, across every handle; its notification descriptor across every page of the descriptor list.

1. **Read it**, up to three times 0.5 s apart as casambi-bt does: a unit can answer ATT error
   `0x0E` right after connecting. `01 <version> <mtu> <unit:2 BE> <flags:2 BE> <nonce:16>`, and
   some units append two more bytes. `<unit>` is the unit serving this session. The version byte
   reads as `flags:3 | protocol:5`: protocol 11 networks answer `2B`. casambi-bt requires the
   exact value and broke when a firmware update changed it; this service accepts any protocol of
   10 or more.
2. **Subscribe** to its notifications. The device sends `02 <x:32 LE> <y:32 LE>`, its P-256 key.
3. **ECDH.** Reverse the shared X coordinate to little-endian, SHA-256 it, fold the hash:
   `key[i] = h[i] ^ h[16+i]`. That 16-byte key is the session's AES key.
4. **Write** our key, in one of two forms: the official app's `02 <our x:32 LE> <our y:32 LE> 0D 01`
   (67 bytes: Android 3.21.0 as decompiled in the rankjie fork, accepted there by a real network)
   or casambi-bt's `02 <x> <y> 01` (66 bytes). What `0D` means is unknown. Each run starts with
   the app's form. Until a session in one form has been ready for 30 s, any attempt that sent the
   reply and did not get there (a refusal, no answer, a dropped link, a refused key, a session
   that ended early) sends the other form next; a session that gets there locks its form for the
   run. Reconnect changes nothing. Both forms work on real
   networks, so a flip costs one attempt at most. The device acknowledges with `03`; like the
   official app 3.21.1, the service takes any type-3 notification as the ack, whatever its length.
5. **Authenticate**: packet 1 is `01000000 04 <key id> SHA-256(network key ‖ nonce ‖ session key)`,
   sealed as below. The device answers with one sealed packet. Its MAC is keyed on the session
   key alone, so it verifies whatever network key was sent; the body says whether the key was
   taken: `05 <role> <proof:32>`, as the official Android app 3.21.1 reads it. The role is the
   access the network grants the key: `00` denied, `01` user, `02` manager, `03` admin (every
   public answer: `03`, for key ids `02`, `03` and `19`). Denied fails the attempt as a refused
   key. The proof is SHA-256(network key ‖ our public key as sent, x then y little-endian ‖
   session key): only a gateway holding the network key can produce it. The app ends a session
   whose proof does not match, and so does this service: an answer without a matching proof
   fails the attempt (a short `05 03` included: the MAC alone proves nothing, so without the
   proof any device that runs the key exchange would be taken for the network), and
   `link.auth.gateway_proof` shows the result. A real gateway's proof matched this formula from the
   first sessions on, in all 34 bytes. `06` is a unit-state packet in the app, not a refusal: a
   packet that verifies but is not the answer (unit states first, say) is kept, up to 64, and read
   after the answer has proved the gateway; without a `05` carrying a matching proof there is no
   session. The proof is never logged or shown.
6. **The state burst.** The units report their states (type 6, below) after the answer: the
   first within 0.8 s of it (2.1 s once, during Home Assistant's startup), in a burst whose gaps
   reach 375 ms, and not always every unit (casambi-bt-hass#33, #35, #41, #94). The session is ready, and held commands go out, once every unit
   has reported, or 600 ms pass without a report after one, or 4 s after the answer. Held commands are judged at the
   answer, so the wait does not age them. One log line per session says how many units reported,
   which did not, and how many the session before had.

## Sealing

`header(4) ‖ AES-CTR(body) ‖ AES-CMAC(header ‖ ciphertext)`, header in clear.

- CTR: the 16-byte nonce with a 32-bit little-endian block counter in bytes 12–15, from zero.
- Outgoing nonce: the device nonce with bytes 4–7 replaced by our packet counter (little-endian).
  Packet 1 is the authentication; operations count up from 2.
- Incoming nonce: the packet's own 4 header bytes, then bytes 4–15 of the device nonce.

A write the gateway answers with an ATT error is tried again, three times in all, 0.5 s apart, as
casambi-bt's `send()` does. A write left unanswered for 10 s fails, and the session with it: a
second request while the first can still be answered would pair answers with the wrong writes.

## Operations

`<counter:4 LE> 07 <op>`, sealed, where `<op>` is

`<flags:2 BE> <opcode> <origin:2 BE> <target:2 BE> <age:2 BE> <payload>`

- flags: `lifetime << 11 | payload length`, lifetime 5 as casambi-bt sends it (the Android app
  reads it as seconds the mesh keeps re-flooding the op)
- age: 10 ms ticks, 0 when sent
- origin: 1..255, high byte 0, continuing across sessions (defensive; see "State of the art")
- target: `id << 8 | kind` — unit 1, group 2, scene 4; `0` is every unit

| What | Opcode | Payload |
|---|---|---|
| Level 0–255 (0 is off) | `SetLevel` 1 | `<level>` |
| On at the last level | `SetLevel` 1 | `FF 05` (restore last level, use full time) |
| Recall a scene | `SetLevel` 1, scene target | `FF` |
| A unit's whole state | `SetState` 48 | the state bytes |

Every operation goes out written with response, as the official app 3.21.1 writes them. The app
sends a unit's changes as `SetState` only, with the bits below the first writable control as 0
(the fixture's `readOnlyLength` when it has one); its other opcodes go to groups or every unit:
`SetTemperature` 3 (one byte, `round((K − max(0, K − 8950) / 2) / 50)`), `SetVertical` 4,
`SetWhite` 5 and `SetWhiteColorBalance` 6 (one byte each), `SetColorHS` 7 (hue × 1023 LE u16, then
saturation), `SetColorXY` 54 (x and y × 65535, LE u16 each), `ResumeAutomation` 41 and
`ActivateTimers` 46 (no payload). `SetLevel` to a scene target with a level below `FF` recalls the
scene at that level, `00` turns it off. No operation asks the units for their states; they report
on their own (type 6). The service sends none of these.

## Incoming packets

After decryption the first byte is the type: 6 unit states, 7 invocation frames, 9 the network's
configuration. Of type 9 the service logs only the length and first two bytes of the first one per
session, and shows them on the page: the rest is the network's configuration, never logged or
served. The official app 3.21.1 reads type 9 as a sync table (a varint revision, then pairs of
entry id and `version << 1 | flag` varints, ended by entry 0), and knows three more: 10, the node
saying it was unpaired (logged as an error), 12, a signature-authentication answer of one byte,
the access role (logged), and 255, the node's own debug log as UTF-8 text (its first five lines per
session logged).

Each packet's 4-byte counter must be greater than the last one's, counting from the
authentication answer; an older one is dropped as a replay, counted as a bad packet, and the
first per session is logged with both counters. casambi-bt does not check it.

A unit-state body is a run of records: `id`, `flags`, a byte whose high nibble is the state
length minus one and whose low nibble is the priority, then `con` (flag `04`), `sid` (flag `08`)
and `extra` (flag `10`; `FF` when absent), the state, and `(flags >> 6) & 3` padding bytes. Flag
`01` is on, `02` online. The three optional bytes' names are the official app's, as the rankjie
fork's parser reads them; casambi-bt steps over them. As the official app 3.21.1 reads them:

- `con` is the unit's condition: bits 7–6 the mode (`80` condition, `40` condition-X, `C0` test),
  bits 5–4 ignored, bits 3–0 the status: 0 ok, 1 overheated, 2 ballast failure, 3 driver failure,
  4–6 configuration failure, 7 startup state, 9 current limit, 10 short circuit, 11 open circuit.
  `40` alone is a power failure, `FE` offline, `FF` undefined, `A0` a vendor's ok and `A1`–`AF` a
  vendor's own errors. A problem is `40`, `A1`–`AF`, or status 1–11 in condition mode other than
  7 and 8. `/api/units` shows the name (`condition`) and `problem`.
- `sid` is the active scene, 0 when none; the app marks a scene active when any unit reports it.
- `extra` is the unit's last ON level, which the app restores when it turns a unit on.
- The priority nibble says who set the state: 0 undefined, 1 emergency, 2 control system high,
  3 manual, 4 automation highest, 5 and 6 override (date) timer, 8 presence, 11 date timer,
  12 timer, 14 automation lowest, 15 startup (`/api/units` `priority_name`). The app does not
  command a unit held at 1 or 2.
- The app never reads flag `01`: a unit is on when its level is above 0, the level being the mean
  of its dimmers (a 2xDIM shows one percentage).

In every public record `con` is `80` and `sid` 1, 4 or 26. The service keeps the three per unit and
shows them under Raw unit states; they alone never count as a change of state, so a scene recall
that moves `sid` republishes nothing.

A type-7 body is a stream of invocation frames, laid out as casambi-bt's `parse_invocation_stream`
reads it (the official app's `C1775b.Q`), and ending when fewer than 9 bytes remain:

`<flags:2 BE> <opcode> <origin:2 BE> <target:2 BE> <age:2 BE> [<handle>] <payload>`

- flags: lifetime `(flags >> 11) & 15`, a handle byte when `0200` is set, payload length `flags & 3F`
- origin: the emitting unit in the high byte and its own counter in the low (rankjie fork); a high
  byte of 0 is a client: this service, the app, another controller
- target: `unit << 8 | type`; the app names opcodes 29–36 ButtonEvent 0–7 (target type 6) and
  64–71 NotifyInput 0–7 (type 18)

A button event a switch sends itself (byte 0 bit 7 set while the button is down) becomes an event
(`switch_events.py`, docs/api.md "Switch events"). On the house's Xpress (2026-11-13) each press and
release came as op 29+n from the switch to itself, and 0.1-0.3 s later a NotifyInput n (type 18)
came from the light the button controls to the switch: the light answering, not a person, so it is
not an event. The numbering held against the physical buttons: ButtonEvent 2 was its third button
and ButtonEvent 3 its fourth, so the API and Home Assistant number them n + 1. Every frame is also
logged, for a capture of what a Casambi switch sends. Each frame from a unit is taken once: the same origin, opcode, target and payload seen
again within max(5 s, twice the lifetime) is a copy, counted and not logged (a release arrived
twice, 1.35 s apart and its age grown, in fdebrus/casambi-ha PR #50). At most 16 frame lines per
10 s; the rest are counted in a line of their own. Frames from clients are counted apart, and only
the first per session is logged. A stream that does not parse is logged in hex once per session.

## State bytes

A fixture type lists controls by bit offset and length, little-endian across the state bytes.
A CBU-TED's 2-byte state is a 2-bit read-only overheat field and then an 8-bit dimmer at bit 2,
so dimmer 200 over overheat `10` is `22 03`. A command that changes one control rewrites only that
control's bits and sends the whole state, so read-only and unknown fields survive it.

An Xpress's 3-byte state is an 8-bit read-only battery byte and a 16-bit revision. The battery byte
reads as the official app reads it (provisional, see "State of the art"): 0 is no reading, 1 to
100 a percentage, and anything above is clamped to 169–203 and looked up in an 11-step curve,
`100 96 88 79 68 57 46 35 24 12 1` at index `round((203 − v) / 3.4)`.

## State of the art

Where this service departs from casambi-bt 0.4.0b5, and on what evidence. A difference in the bytes
sent to the mesh, or in the address dialled, is either proven on hardware by its source or falls
back to casambi-bt's behaviour by itself, logged; the rules are in `docs/code-standards.md`. Every
source is restated, never copied; one without a licence gives facts only.

| Here | casambi-bt | Source | Licence |
|---|---|---|---|
| **Node selection.** The network address first, as the official app dials it; after 3 failed attempts in a row through it, the strongest light's own advertisement for one attempt, by the rules under "The network", logged. The network id is read from the configured address's own short advertisement only | dials the network address only, and reads no network id from it | the official Android app 3.21.1, decompiled here: it dials the device that sent the short advertisement and redials it about 1 s after a failure; Casambi support article 12000103988; the rankjie fork authenticated through a unit's own address on a real network | Casambi documentation; Apache-2.0 |
| **State-burst settle.** The session is ready once the units have reported after the authentication answer, 4 s at most (session step 6); held commands are judged at the answer, so the wait does not age them | ready at the answer | the state packets after authentication logged in casambi-bt-hass#33, #35, #41 and #94. Nothing sent changes | none, facts only |
| **Authentication answer.** `05` with a role above 0 and a matching 32-byte gateway proof is accepted; role 0 (denied) fails the attempt as a refused key; a missing or mismatched proof, or any other type, fails it; packets before the answer (`06` included) are kept and read after it, and the answer waited for. Byte 1 is shown as the access role, and not checked against the key id | reads nothing past the MAC | the official Android app 3.21.1, decompiled here: the role names, the proof and `06` as unit state. lian/esp32-casambi, on hardware: `05` and `06`. Ten decrypted answers in casambi-bt-hass#33, #41, #53, #94, #146 and casambi-bt#9, all `05 03` and 32 bytes, for key ids `02`, `03` and `19` | MIT; none, facts only |
| **Read-only state bits.** A `SetState` sends the bits below the fixture's first writable control (an overheat flag) as 0; the tracked state keeps the unit's own value until it reports | casambi-bt-hass sends the state as last reported | the official Android app 3.21.1, decompiled here: it zeroes that prefix before every `SetState`, and clears overheat with a separate operation | none, facts only |
| **Key exchange.** The official app's 67-byte reply `02 x y 0D 01` first; after any attempt that sent it and did not last 30 s, the other form, until a session in one form lasts and locks it for the run (session step 4) | 66 bytes, `02 x y 01` | the official Android 3.21.0 app, decompiled in the rankjie fork, and accepted by a real network there. Falls back to casambi-bt's form by itself, logged | Apache-2.0 |
| **Origin.** 1..255 with the high byte 0, continuing across sessions | counts up from 1 in each session | the official app reads `origin >> 8` as the emitting unit (rankjie fork's notes); casambi-bt's Classic context wraps at 255. Defensive: the values are the ones casambi-bt sends in a session's first 255 commands | Apache-2.0 |
| **Unit-state optional bytes.** Read as `con`, `sid` and `extra`, kept per unit and shown; `extra` probably mirrors the level. They never count as a change of state | stepped over | the official app's parser, as the rankjie fork's `_parseUnitStates` restates it; the values in casambi-bt-hass#41 and #94. The offsets are casambi-bt's, nothing sent changes | Apache-2.0; none, facts only |
| **Type-7 frames.** Each frame from a unit is logged once: the same origin, opcode, target and payload within max(5 s, twice the lifetime) is a copy, counted. Frames from clients (origin high byte 0) are counted apart. No events are decoded yet | decodes button events, a copy suppressed within 0.5 s | casambi-bt's `parse_invocation_stream` (the frame layout); the rankjie fork's notes (`origin >> 8` the emitting unit, the opcode names, copies within 3 s or the lifetime); fdebrus/casambi-ha PR #50 (a release arrived twice, 1.35 s apart) | Apache-2.0; Apache-2.0; none, facts only |
| **32-bit fixture ids.** Fixture and unit type ids are 32-bit | Python integers | Casambi's fixture endpoint: an EnOcean PTM215B/216B is type 200005 (casambi-bt#42), a dimmer when cut to 16 bits. A bug fix: it matches casambi-bt | Casambi's own answer; none, facts only |
| **Proportional scaling.** A control not 8 bits wide scales to the nearest step: `(v × 255 + max / 2) / max`, and back `(b × max + 127) / 255`, where `max = 2^length − 1`; the identity at 8 bits | shifts by 8 − length, and raises on a control wider than 8 bits | the rankjie fork's `_unit.py`, restated | Apache-2.0 |
| **Battery.** Provisional: the battery byte reads as a percentage by the official app's curve ("State bytes") | an unimplemented control: its bits kept, not read | the official Android app 3.21.1, decompiled here: the same curve; first restated in rankjie/casambi-bt-hass `diagnostic_sensor.py`. Not yet checked against an Xpress | none: only the numbers are restated |
| **Overheat.** A CBU-TED's 2-bit read-only overheat field is read: 0 is normal, anything else a problem | an unimplemented control: its bits kept, not read | Casambi's fixture endpoint, fixture 526 (CBU-TED): `overheat`, offset 0, length 2, read-only. The official Android app 3.21.1: 0 normal, 1 was overheated, 2 is overheated, both shown as overheating | Casambi's own answer; none, facts only |
| **Command confirmation.** Each light command is checked against its target's next report showing the commanded state, within 2 s: latency, misses and no-op commands are counted, and a light row is marked. Nothing is resent | sends and forgets | the Homey implementation's exact-state confirmation (`network.js`), on hardware | Apache-2.0 |
| **Groups and All lights.** A Casambi group, and every unit, is one `SetLevel` to the group target or to target 0; each online member light not already in the commanded state that does not report it within 2 s then gets its own unit command | offers both targets (`_getTarget`, and `setLevel(None)`: "all units in the network"); casambi-bt-hass's group lights send the group operation alone, and nothing there sends target 0 | casambi-bt 0.4.0b5; casambi-bt-hass `light.py`, behaviour only. No public hardware report of target 0, so the per-unit commands follow by themselves, logged with how many members reached the state | Apache-2.0; none, facts only |
| **A refused key asks the cloud.** The stored key refused twice in a row asks the cloud for the network, at most once an hour | keeps its cached network until the cache is deleted | casambi-bt#20: refused after a password change until the cache was deleted. Casambi's security whitepaper: cloud tokens are revoked on a password change or role assignment | none, facts only; Casambi documentation |
| A unit state that runs past the packet end is refused | hands it on truncated | the record's own length field, as casambi-bt reads it. Nothing sent changes | Apache-2.0 |
| The first read's version byte is accepted when its low five bits are 10 or more | must equal the network's protocol, or `2B` for 10 and 11 | the official app reads the same byte of a unit's advert as `& 31` (rankjie fork); casambi-bt#28 and #71 show firmware updates moving it | Apache-2.0; none, facts only |
| An incoming packet counter that does not rise is refused | not checked | the Homey implementation, on hardware; the rankjie fork saw consecutive counters | Apache-2.0 |
| A network with an empty key store is refused | takes it as open and skips authentication | no public vectors for the keyless path. Nothing is sent | n/a |
| A full cloud answer at the revision held counts as up to date | only an `UPTODATE` status does | the answer's own revision: the service loads a network by restarting, and the same answer after it would loop | n/a |
| A unit with several dimmers reads as on while any of them is lit | reads its last dimmer | each channel's light is on at a non-zero level. Only the confirmation of group commands reads it, nothing sent changes | n/a |

## Waiting for a capture

Changes the evidence points at but does not yet prove. Each waits for what is named.

From the first run's page and log:

- **End a session silent for longer than the network's natural idle gap**: the longest silence per
  session, overnight.
- **A 6 s supervision-timeout floor** instead of 4 s: drops by reason, supervision timeouts above
  all.
- **LE Data Length Extension** on each connection: the same write times and the state burst's
  duration; it only helps where packets are split on air.
- **Resend a light command once** when its target does not report the state within 2 s: commands
  confirmed against unconfirmed.
- **End a session at once on a plaintext NodeInfo mid-session**: a "failed its MAC" line whose
  packet starts `01` at a NodeInfo's length.
- **Demote a unit whose state burst shows fewer online units than the network address's** (a mesh
  island): the state burst line through that unit and through the network address, both dialled
  with Connect via.

From Raw unit states:

- **"On at a level" also closes the on/off control** of a fixture with both an on/off control and a
  dimmer: the official app 3.21.1 sets a 1-bit control to level > 0 when the control's cloud
  `flags` (bits 9–11, the element function) say it is a dimmer. Waits for such a fixture.
- **A problem sensor from `con`** in Home Assistant: decoded and shown in `/api/units`; waits for
  the Home Assistant test.

From a switch or the app, with the serial log running:

- **Xpress presses as Home Assistant events**: the frames of each button pressed short and held.
  The official app 3.21.1 decodes a button event as button = opcode − 29, byte 0 bit 7 pressed; it
  has no long-press field, so a hold would come from timing.
- **Keep the network's clock from NTP**, as the official app 3.21.1 does at each session and every
  `parameters["time.syncInterval"]` minutes (default 120, at least 15; 0 or less turns it off).
  Its encoding, read from the app: a packet on characteristic `c9ffde48-ca5a-0002-…`, sealed like
  the operations but with its own counter from 1 per connection, written with response; body (28
  bytes, big-endian) `07`, local year:16, month, day, hour, minute, second, the UTC offset in
  minutes (s16), the next DST change (u32 packed from bit 0: date type 2 bits = 1, year − 2000 8,
  month 4, day 5, time type 2 = 0, hour 5, minute 6; `00000001` when there is none), the DST shift
  in minutes (s8), longitude and latitude × 65536 (s32 each), `00 00`, microseconds within the
  second (u24). It needs the network's `timeZone`, `latitude`, `longitude` and `parameters`, which
  the stored document drops. Waits for a decision to write the network's clock, then one session
  whose units still report afterwards.
- **Confirm delivery with the respond flag** (`0x40` in the operation flags): the app sets it only
  on operations with a reply (parameters, DALI, identify) and matches the answer, an opcode-0 frame
  whose handle byte (`0x200`) is the low byte of its origin. Put it on one unit `SetState` and log
  the frames that carry our origin.
- **Clear a unit's overheat flag**: the app's `ClearOverheat` (opcode 18, no payload, unit target),
  offered for a unit whose overheat control reads non-zero.

From the Home Assistant test:

- **Coalesce a burst of per-light commands**, as the official app 3.21.1 does: it keeps the latest
  state per unit, flushes every 125 ms, and sends units whose states match (read-only bits zeroed)
  as one `SetState` with target `stateLength << 8 | 11`, flag `0x80`, payload `state ‖ lowest unit
  id ‖ bitmap` (unit `id` is bit `(id − base) % 8` of byte `(id − base) / 8`, the payload kept at 32
  bytes at most); a single unit keeps its unit target. It also packs every queued operation into
  one type-7 packet, up to the gateway's first-read MTU byte less 24. Waits for the log lines
  saying how many members of an All lights command reached the state in time.
- **2xDIM channels as child devices**, named from the cloud's per-channel labels: the official app
  3.21.1 reads a unit's `labels` as `N<control bit offset>` for controls and `B<n>` for buttons
  (casambi-bt-hass#177 too). Waits for the channel lights as they are, first.
- **Device manufacturer from the fixture's vendor, model id from the fixture id**: the entities as
  they are, first.
