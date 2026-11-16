# The radio

## The adapter

Any Bluetooth 4.0 or later adapter Linux drives with `btusb` or a built-in controller: the service
speaks plain HCI to it and needs nothing vendor-specific. It takes the adapter over the kernel's
HCI user channel (`HCI_CHANNEL_USER`), which gives one process the whole controller:

- **No bluetoothd.** While BlueZ holds the adapter the channel refuses to open (`Device or resource
  busy`); the service logs that and tries again every 30 s. On a host that uses Bluetooth for
  anything else, give the service a second adapter and set `HCI_DEV`.
- **No root on the host.** Opening the channel needs `CAP_NET_ADMIN`. The container drops every
  other capability but the three it needs to write its state directory as the host user's
  (`CHOWN`, `DAC_OVERRIDE`, `FOWNER`), runs read-only with no new privileges, and shares the host's
  network namespace, where the Bluetooth sockets live; the host user needs only Docker.
- **One process at a time.** Raw-HCI tools, `btmgmt` and the service exclude each other: stop the
  service (`make stop`) before using the adapter for anything else.
- **Name it by address where it can move.** The kernel numbers adapters in the order they appear,
  and an adapter unplugged while the service holds it comes back under a new index (the old one
  stays taken until the service lets it go). `HCI_DEV` and `HCI_DEV2` take an index (`0` for
  `hci0`) or the adapter's address; an adapter opened once is found again by its address either
  way, so a replug is picked up at the next reopen with no restart.

The adapter is reset when the service starts, and reopened when it errors, disappears or leaves
a command unanswered (`device.adapter.hci_errors` counts those): under the user channel the kernel
neither counts command credits nor times commands out, so a lost answer would otherwise hold the
command queue for good. Its address, HCI version and manufacturer are in `/api/status` under
`device.adapter`. ACL data goes out one fragment per buffer the controller has free, so an adapter
with small buffers takes a long frame as they come back; data that reaches the service ahead of
the connection event naming its handle (events and data travel on separate USB endpoints) is kept
for that link.

## The link

| Setting | Value | Why |
|---|---|---|
| Scan | 60 ms interval, 60 ms window, passive | nothing shares the radio; duplicates kept, so every advertisement refreshes the RSSI |
| Connection interval asked | 30–40 ms, latency 0 | casambi-bt's; the gateway then asks for 20–40 ms |
| Supervision timeout | 4 s | the gateway asks for 1 s; the longer one is kept, as the firmware did |
| ATT MTU | 247 asked | units answer 158 |
| Connect timeout | 8 s | then the request is cancelled |
| Redial | 1, 1, 2, 5, 10, 15 s after failures in a row | the official app redials about 1 s after any failure |

The gateway asks for its own parameters over L2CAP right after connecting; they are accepted
with the longer timeout. A refusal has never met a Casambi unit, and nRF5's `ble_conn_params`
ends a link whose requests keep failing.

## How the target is chosen

The rules are in `connect_policy.py` and listed under "The network" in `docs/protocol.md`. In
short: the network address, as the official app dials it; after three failures in a row there, the
strongest unit's own address for one attempt; a unit that fails is cooled down for 5 minutes. The
page's Connect via and `POST /api/connect` override the choice for one attempt.

## The standby session

Beside the main session the service holds a second one, through another unit's own address: the
adapter carries both links, and the mesh tells every session every unit's state. When the main link
drops, the main session carries on through the standby's link at once: commands still waiting for
their confirmation keep waiting on it, one cut off by the drop goes out again on it, and a new
standby is dialled. Measured on this host (2026-11-13): two sessions held together through
different units, every one of ten state changes switched by hand reached both, 0 to 447 ms apart;
the standby held when the main session was hung up, and the main redialled in 1 s while it held.

- **Another unit, always.** A unit takes one link from an adapter: a second link to the unit
  serving the main session forms and drops during service discovery. The network address is the
  serving unit's own identity, so the standby goes to another unit's own address, heard
  advertising beside the session during this search (a passive full-duty scan of 30 s at most;
  one advertisement is enough, since beside a session that has run a while units advertise about
  once in 15 s), the strongest that the rules under "How the target is chosen" would dial.
- **When.** A second after the main session is ready, while the units still advertise readily,
  when no command is waiting and no survey runs. Beside a session a unit's next advertisement
  can be 15 s or more away (measured: 6.4 s once, more than 8 s three times), so the controller
  is asked to link at it and waits up to 45 s while the main session carries on. Once linked, the
  handshake and the state burst block the radio thread a second or two: the main session's
  reports are read meanwhile, and a command that arrives waits for them. A failed search, dial or a dropped standby is tried again after 15 s, 30 s, 1, 2,
  then 5 min; a unit whose dial failed is not dialled for it again for 5 min.
- **What counts.** A drop the standby took over is a drop in `link.drops`, logged as a line, not
  a fault; `link.promotions` counts takeovers. `POST /api/failover` ends the main link on purpose,
  to test it. `STANDBY=0` in `.env`, or `POST /api/radio?standby=0`, holds none.
- **Two adapters.** With `HCI_DEV2` set, the standby searches, dials and runs on the second
  adapter, so the two links do not share a radio: its full-duty scan and its setup no longer take
  the main link's air time, and each link can drop without the other's radio. The radio thread
  reads the second adapter between passes of the session loop (20 ms at most apart), and the main
  one while the standby's setup waits on the second. A takeover swaps them: the session goes on on
  the standby's adapter, and the next standby is dialled on the one the main link left. If the
  second adapter fails or will not open, only the standby ends: standbys share the main adapter,
  as with one, until it opens again (tried every 30 s, logged once as an error and once on its
  return). If the main session's adapter will not open, the session goes on the second one, and
  the failed one is tried again as a failed second adapter is. Probes, surveys and new sessions
  use the adapter the main session is on.
  `device.adapter` is that adapter, `device.second_adapter` the other, and `link.standby.adapter`
  the one the standby is on. The rule above still holds: the standby goes to another unit even
  though its link would come from another adapter.

## What was measured

On the host this was built on, an Intel laptop adapter in the same room as an ESP32 that could not
link at all: 15 to 16 of 20 link-layer dials linked to each unit tried, and 5 of 5 full sessions
through the network address reached ready, every unit reporting within 0.07 s of the
authentication answer, the gateway's proof of the network key matching. Those sessions ran while
another controller (Home Assistant's casambi_bt, on another host) held its own session with the
same network.
