# Home Assistant interface

MQTT with discovery. The topics and unique ids are pinned by `tests/test_topics.py` and are not
free to change: Home Assistant keys every entity, automation and dashboard on them.

## Entities

| Entity | Unique id | Device |
|---|---|---|
| A light per unit | `casambi_<unit uuid, no dashes>` | one device per unit, named as in the Casambi app |
| A light per channel of a multi-channel unit (CBU-PWM4 2xDIM) | `casambi_<uuid>_ch<n>`, n from 0 | the unit's device |
| Battery (sensor, %, diagnostic) for a unit with a battery control (Xpress) | `casambi_<uuid>_battery` | the unit's device |
| Overheat (problem, diagnostic) for a unit with an overheat control (CBU-TED) | `casambi_<uuid>_overheat` | the unit's device |
| A light per Casambi group, named as the group | `casambi_group_<group id>` | Casambi Bridge |
| All lights | `casambi_bridge_all` | Casambi Bridge |
| A scene per Casambi scene | `casambi_scene_<scene id>` | Casambi Bridge |
| Mesh link (connectivity) | `casambi_bridge_link` | Casambi Bridge |
| Gateway signal, link drops, last reconnect, link up since, last boot, network revision, serving unit | `casambi_bridge_<key>` | Casambi Bridge |

Lights use the JSON schema. A unit with one dimmer has brightness; a relay is on/off; a unit with
several dimmers gets one light per channel. A unit with neither a light control nor a battery or
overheat control (a sensor) gets no entity; a battery switch gets a device with its Battery sensor.
Units fade with the network's fade times, set under Control options in the Casambi app; on restores
the last level with the bytes the app's own toggle sends, so it should take the toggle fade. No
public source shows how to send a per-command fade over Bluetooth, so lights offer no transition
(nor flash), and Home Assistant drops a transition it is given.

A group light, and All lights, is on when any member light is, at the mean level of the members
that are on (a dimmer's level, a multi-channel unit's highest channel, 255 for an on/off light),
and available when any member is: Home Assistant's own group-light rules. It dims when any
member does.

Battery reads the official app's conversion of the raw byte, unknown when the byte says no reading.
Overheat is on when the unit's overheat field is not 0; the field's own value (1 or 2, whose meaning
no public source gives) is its `overheat` attribute. The Xpress reports itself offline in every
public record, so its Battery stays available while the service and the mesh are; Overheat follows
its unit like a light. Both are sent only once the unit has reported since the service started;
until then the value from before the restart stands.

Serving unit names the unit whose connection carries the session (from its handshake), unknown
while the link is down: a far unit explains a weak link.

Last boot is when the service started and link up since when the session came up, both from the
host's clock; link up since is unknown while the link is down. Gateway signal is the live link's,
unknown while it is down; the page keeps the last advertisement heard from the network, with its
age. The Casambi Bridge device's "Visit" link opens the service's page,
`http://<host>:<HTTP_PORT>/`.

## Topics

| Topic | Direction | Payload |
|---|---|---|
| `casambi/bridge/availability` | bridge → | `online`; `offline` when the service stops, or by last will; retained |
| `casambi/bridge/link` | bridge → | `online` while the mesh session is up, retained |
| `casambi/bridge/mesh` | bridge → | `online` while the session is up and for 15 s after it drops, retained |
| `casambi/bridge/state` | bridge → | the bridge sensors as one JSON document, retained |
| `casambi/light/<id>/state` | bridge → | `{"state", "brightness", "color_mode", "online"}`, retained |
| `casambi/light/<id>/set` | → bridge | `{"state": "ON"\|"OFF", "brightness": 0..255}` |
| `casambi/unit/<unit id>/state` | bridge → | `{"battery": percent or null, "battery_raw", "overheat", "online"}`, the readings the unit has, retained |
| `casambi/group/<group id>/state`, `casambi/all/state` | bridge → | as a light's state, retained |
| `casambi/group/<group id>/set`, `casambi/all/set` | → bridge | as a light's set |
| `casambi/scene/<id>/set` | → bridge | `ON` |
| `homeassistant/status` | → bridge | `online` re-announces everything |

`<id>` is the unit id, or `<unit id>c<channel>` for a channel (`3c1`). A light, a group light and
Overheat are available while the service is up, `casambi/bridge/mesh` says `online` and the unit
(for a group, any member) is online; a scene and Battery, while the service is up and that topic
says `online`. The Mesh link sensor follows `casambi/bridge/link` and shows every drop.

## Behaviour

- **On** without brightness restores the unit's last level (as the official app does);
  with brightness it sets that level; **off** is level 0, or the on/off control for a relay.
- Commands go out one at a time, the latest per light replacing one still waiting. Up to 64
  wait, so an area or "all lights" call reaches every light.
- A group light or All lights is one operation on the mesh (casambi-bt's group target, and its
  target 0 for every unit), not a wave of one write per light. It replaces the commands still
  waiting for its member lights, and the latest per group replaces one still waiting. Off also
  sends an on/off-only member its own off, the way casambi_bt turns such a light off.
- Each member light that is online and not already in the commanded state must report it within
  2 s. One that does not gets the command Home Assistant would have sent it, one per channel for a
  multi-channel unit, held like any command from the group command's arrival; one that has had a
  newer command, or any member after a newer scene, is left alone. A session that ends first hands
  them to the next one. The log says, per command, how many members reached the state in time and
  which were sent one by one: whether the group or all-units operation works on a network.
- A command that arrives while the mesh session is down is held for 15 s and sent when the
  session is back. Home Assistant sends nothing to an unavailable entity, so lights and scenes
  stay available for the first 15 s of a drop: a short drop loses no command.
- **Manual control can time out.** With Control hierarchy on (Control options in the Casambi app),
  manual control expires after a timeout, by default 2 hours by day and 30 minutes in the evening,
  and the light fades to whatever automation still applies, or off (Casambi: "Lights go off by
  themselves"). Whether the bridge's commands count as manual control is not known; a light set
  from Home Assistant that fades off by itself after one of those times is most likely this, not
  the bridge.
- **The network's time is not the bridge's.** It never sets it: after a power cut that takes every
  unit down, timers and time-based scenes run on a wrong clock until the app connects or a Cloud
  Gateway reseeds it.
- A changed network (new units, renamed scenes) is picked up at the daily cloud check, or with
  "Fetch from cloud" on the page, and the service restarts by itself to load it. Just before it, the entities the new revision
  no longer has (a removed unit, a unit reprofiled to another number of channels, a removed group,
  a reading a unit no longer has) are removed from Home Assistant. If MQTT is down
  at that moment they stay: delete their retained discovery topics.

## First connection

The first connection to a broker announces everything at once, retained: one discovery config per
light, per channel, per battery or overheat reading, per group and per scene, All lights, and the
Casambi Bridge's Mesh link and sensors, under
`homeassistant/<light|scene|sensor|binary_sensor>/<unique id>/config`. Home Assistant creates the
entities straight away, and the retained configs keep them, unavailable, after the service stops.

**Switches and inputs.** Each button of a Casambi wall switch or remote, and each wired input of a
unit, becomes an event entity on its unit's device the first time it is pressed (`Button 1`,
`Input 2`): Home Assistant subscribes to it then, so it sees the presses after that one. Its
`event_type` is `press` when the button goes down, then `short_release` or `long_release` (held 500
ms or more; `held_ms` says how long), or `release` when the press was not heard; an input's is
`input`, with its bytes in `payload`. Under `casambi/unit/<id>/button/<n>` (or `input/<n>`), not
retained. A Casambi button can then drive anything Home Assistant drives; the switch still does
what the Casambi app set it to do on the lights. The bridge announces again the ones it has heard
this run; an entity whose unit leaves the network is removed.

The broker is set in `.env` (see `.env.example`): `MQTT_HOST`, `MQTT_PORT` (1883 by default),
`MQTT_USER` and `MQTT_PASSWORD`. A refused or unreachable broker is retried after 5 s, then ever less
often up to once a minute; `/api/status` says why the last attempt failed.

- **A dry run** leaves `MQTT_HOST` empty: MQTT stays off, nothing connects, and the page still
  drives every light.
- **Beside another integration for the same lights** (casambi_bt on another host): a whole-unit
  light is named after its device, so its entity id comes from the Casambi unit name, with `_2`
  added where the other integration already holds that id. Automations keep pointing at the old
  entities. Home Assistant remembers an entity id by its unique id, so once the other integration
  is removed, renaming the new entities to the old ids keeps the automations working, and the
  rename survives every re-announce.
- **Backing out**: first stop the service (`make stop`), or empty `MQTT_HOST` in the deploy tree's
  `.env` and `make deploy`, since it re-announces whenever Home Assistant restarts. Then delete
  the Casambi Bridge device and the unit devices in Home Assistant's MQTT integration, which
  clears their retained configs, and clear any left on the broker:
  `mosquitto_pub -r -n -t homeassistant/<component>/<unique id>/config`. The retained
  `casambi/...` topics clear the same way.
