"""The network document: what the Casambi cloud says about the network, reduced to what the bridge uses,
and the one format kept on disk. Fetched once, stored as-is and loaded into the model at every start, so
the bridge runs without the internet.

  {"network": {id, name, revision, protocolVersion, keyStore: {keys: [{id, type, role, key}]},
               units: [{deviceID, uuid, name, type, firmware}],
               scenes: [{sceneID, name, hidden, siteSceneID}],
               grid: {cells: [{type, groupID, name, cells: [{type, unit}]}]}},
   "fixtures": [{id, model, stateLength, readOnlyLength,
                 controls: [{type, offset, length, default, readonly}]}]}

The keys are the network's credentials: nothing serves the document, logs it or publishes it.

Every read follows the firmware's ArduinoJson `value | default`: the value when it is an integer within
the default's type (never a bool, a float or a numeric string), a string or a bool as the default is, else
the default; then narrowed into the C++ field (`& 0xFF` for a uint8_t), as the firmware's assignments do.
"""

from __future__ import annotations

from typing import Any

from .casambi_model import (
    FIRMWARE_LEN,
    MAX_CONTROLS,
    MAX_GROUPS,
    MAX_KEY,
    MAX_SCENES,
    MAX_STATE,
    MAX_TYPES,
    MAX_UNITS,
    MODEL_LEN,
    NAME_LEN,
    NETWORK_ID_LEN,
    UUID_LEN,
    Control,
    ControlType,
    FixtureType,
    Group,
    Network,
    Scene,
    Unit,
)
from .casambi_protocol import MIN_PROTOCOL

# The stored document's format: raised whenever network_filter or fixture_filter keeps more. A document
# stored by an older version lacks those keys and answers UPTODATE at its revision, so the whole network
# is fetched once instead.
# 2: scenes' hidden and siteSceneID, fixtures' readOnlyLength.
DOC_FORMAT = 2

_I16 = (-(1 << 15), (1 << 15) - 1)
_I32 = (-(1 << 31), (1 << 31) - 1)
_U32 = (0, (1 << 32) - 1)


def _is_int(v: Any, limits: tuple[int, int]) -> bool:
    return type(v) is int and limits[0] <= v <= limits[1]


def _int(v: Any, limits: tuple[int, int], default: int) -> int:
    return v if _is_int(v, limits) else default


def _str(v: Any) -> str:
    return v.split("\0", 1)[0] if isinstance(v, str) else ""  # a C string ends at its first NUL


def _bool(v: Any) -> bool:
    return v is True


def _get(v: Any, key: str) -> Any:
    return v.get(key) if isinstance(v, dict) else None


def _arr(v: Any) -> list[Any]:
    return v if isinstance(v, list) else []


def doc_current(doc: Any) -> bool:
    return _int(_get(doc, "format"), _I32, 0) >= DOC_FORMAT


def _prune(value: Any, keep: Any) -> Any:
    # ArduinoJson's filter: a list's first element filters every element, and a value of another shape
    # than its filter stays as null.
    if keep is True:
        return value
    if isinstance(keep, dict):
        if not isinstance(value, dict):
            return None
        return {k: _prune(v, keep[k]) for k, v in value.items() if k in keep}
    if not isinstance(value, list):
        return None
    return [_prune(v, keep[0]) for v in value]


# The full network answer is ~45 KB, most of it per-unit settings and layout this bridge never reads.
_NETWORK_KEEP: dict[str, Any] = {
    "network": {
        "id": True,
        "name": True,
        "revision": True,
        "protocolVersion": True,
        "keyStore": {"keys": [{"id": True, "type": True, "role": True, "key": True}]},
        "units": [{"deviceID": True, "uuid": True, "name": True, "type": True, "firmware": True}],
        "scenes": [{"sceneID": True, "name": True, "hidden": True, "siteSceneID": True}],
        "grid": {
            "cells": [{"type": True, "groupID": True, "name": True, "cells": [{"type": True, "unit": True}]}]
        },
    },
    "status": True,
}

_FIXTURE_KEEP: dict[str, Any] = {
    "id": True,
    "model": True,
    "stateLength": True,
    "readOnlyLength": True,
    "controls": [{"type": True, "offset": True, "length": True, "default": True, "readonly": True}],
}


def network_filter(doc: Any) -> Any:
    """The cloud's network answer pruned to what the stored document keeps; None when it is no object."""
    return _prune(doc, _NETWORK_KEEP)


def fixture_filter(doc: Any) -> Any:
    """A fixture definition pruned to what the stored document keeps; None when it is no object."""
    return _prune(doc, _FIXTURE_KEEP)


def copy(cap: int, s: str) -> str:
    """`s` cut to cap - 1 UTF-8 bytes, between characters: Home Assistant drops a discovery payload that is
    not valid UTF-8."""
    b = s.encode("utf-8", "replace")[: cap - 1]
    n = i = len(b)
    while i and (b[i - 1] & 0xC0) == 0x80:
        i -= 1
    if i:
        lead = b[i - 1]
        need = 4 if lead >= 0xF0 else 3 if lead >= 0xE0 else 2 if lead >= 0xC0 else 1
        if i - 1 + need > n:
            b = b[: i - 1]
    return b.decode()


def hex_nibble(c: str) -> int:
    if "0" <= c <= "9":
        return ord(c) - ord("0")
    if "a" <= c <= "f":
        return ord(c) - ord("a") + 10
    if "A" <= c <= "F":
        return ord(c) - ord("A") + 10
    return -1


_CONTROL_TYPES = {
    "dimmer": ControlType.Dimmer,
    "onoff": ControlType.OnOff,
    "battery": ControlType.Battery,
    "overheat": ControlType.Overheat,
}


def parse_fixture(j: Any) -> FixtureType | None:
    """One fixture definition, or None when the model cannot hold it. Ids go past 16 bits."""
    t = FixtureType(
        id=_int(_get(j, "id"), _U32, 0),
        model=copy(MODEL_LEN, _str(_get(j, "model"))),
        state_len=_int(_get(j, "stateLength"), _I32, 0) & 0xFF,
        read_only_len=_int(_get(j, "readOnlyLength"), _I16, -1),
    )
    if t.id == 0 or t.state_len == 0 or t.state_len > MAX_STATE:
        return None
    # The official app 3.21.1 places each control right after the one before; a control without an
    # offset is placed that way here too.
    following = 0
    for c in _arr(_get(j, "controls")):
        if t.controls == MAX_CONTROLS:
            return None
        kind = _str(_get(c, "type"))
        offset = _get(c, "offset")
        ctl = Control(
            type=_CONTROL_TYPES.get(kind.lower() if kind.isascii() else kind, ControlType.Other),
            # as<uint16_t>() reads 0 for an integer outside 0..65535
            offset=(offset if 0 <= offset <= 0xFFFF else 0) if _is_int(offset, _I32) else following,
            length=_int(_get(c, "length"), _I32, 0) & 0xFF,
            def_=_int(_get(c, "default"), _I32, 0) & 0xFFFFFFFF,
            readonly=_bool(_get(c, "readonly")),
        )
        following = (ctl.offset + ctl.length) & 0xFFFF
        t.control.append(ctl)
        if ctl.length == 0 or ctl.length > 32 or ctl.offset + ctl.length > t.state_len * 8:
            return None
    return t


def fixture_usable(j: Any) -> bool:
    """Whether a fixture definition fits the model: at most MAX_STATE bytes of state and MAX_CONTROLS
    controls, each inside the state."""
    return parse_fixture(j) is not None


def load_network(doc: Any) -> tuple[Network | None, str | None]:
    """Builds the model: (network, None), or (None, why not)."""
    out = Network()
    n = _get(doc, "network")
    if not isinstance(n, dict):
        return None, "no network object"
    out.id = copy(NETWORK_ID_LEN, _str(n.get("id")))
    out.name = copy(NAME_LEN, _str(n.get("name")))
    out.revision = _int(n.get("revision"), _I32, 0) & 0xFFFFFFFF
    out.protocol = _int(n.get("protocolVersion"), _I32, 0) & 0xFF
    if out.protocol < MIN_PROTOCOL:
        return None, "not an Evolution network (protocol below 10)"

    # The highest role wins, the first of equals: casambi-bt's KeyStore.getKey(). A role outside 0-3
    # counts as 0, as the official app reads it.
    best_role = -1
    best_key: str | None = None
    for k in _arr(_get(n.get("keyStore"), "keys")):
        role = _int(_get(k, "role"), _I32, 0)
        if role < 0 or role > 3:
            role = 0
        if role > best_role and isinstance(_get(k, "key"), str):
            best_role, best_key = role, _str(k["key"])
            out.key_id = _int(_get(k, "id"), _I32, 0) & 0xFF
    # casambi-bt takes an empty key store for an open network and skips authentication; that path has
    # no library-generated vectors here, so such a network is refused.
    if best_key is None:
        return None, "no key in the key store"
    digits = best_key.encode("utf-8", "surrogatepass").decode("latin-1")  # byte-wise, as strlen counts
    if not digits or len(digits) % 2 or len(digits) // 2 > MAX_KEY:
        return None, "key is not hex of a usable length"
    key = bytearray()
    for i in range(0, len(digits), 2):
        hi, lo = hex_nibble(digits[i]), hex_nibble(digits[i + 1])
        if hi < 0 or lo < 0:
            return None, "key is not hex"
        key.append(hi << 4 | lo)
    out.key = bytes(key)

    for f in _arr(_get(doc, "fixtures")):
        if out.ntypes == MAX_TYPES:
            return None, "too many fixture types"
        t = parse_fixture(f)
        if t is None:
            return None, "a fixture definition is malformed"
        out.types.append(t)

    for u in _arr(n.get("units")):
        if out.nunits == MAX_UNITS:
            return None, "too many units"
        device_id = _int(_get(u, "deviceID"), _I32, -1)
        if device_id < 0 or device_id > 255:
            return None, "a unit id is out of range"
        unit = Unit(device_id=device_id, type=-1)
        out.units.append(unit)
        unit.uuid = copy(UUID_LEN, _str(_get(u, "uuid")))
        unit.name = copy(NAME_LEN, _str(_get(u, "name")))
        firmware = _get(u, "firmware")
        if isinstance(firmware, str):
            unit.firmware = copy(FIRMWARE_LEN, _str(firmware))
        else:
            unit.firmware = str(_int(firmware, _I32, 0))  # `| 0L`: a long is 32 bits on the ESP32
        unit.type_id = _int(_get(u, "type"), _U32, 0)
        for i, t in enumerate(out.types):
            if t.id == unit.type_id:
                unit.type = i
        if not unit.uuid:
            return None, "a unit has no uuid"

    # The official app 3.21.1 lists only scenes that are neither hidden nor a site's.
    for s in _arr(n.get("scenes")):
        if _bool(_get(s, "hidden")) or _int(_get(s, "siteSceneID"), _I32, 0) != 0:
            continue
        if out.nscenes == MAX_SCENES:
            return None, "too many scenes"
        scene_id = _int(_get(s, "sceneID"), _I32, -1)
        if scene_id < 0 or scene_id > 255:
            return None, "a scene id is out of range"
        out.scenes.append(Scene(scene_id, copy(NAME_LEN, _str(_get(s, "name")))))

    # As casambi-bt reads the grid: a top-level cell of type 2 is a group, and its cells of type 1 name
    # its units; anything else in it is passed over. A group that does not fit is no reason to refuse
    # the network.
    for c in _arr(_get(n.get("grid"), "cells")):
        if _int(_get(c, "type"), _I32, 0) != 2:
            continue
        group_id = _int(_get(c, "groupID"), _I32, -1)
        if group_id < 1 or group_id > 255 or out.group_index(group_id) >= 0 or out.ngroups == MAX_GROUPS:
            out.groups_skipped = min(out.groups_skipped + 1, 255)
            continue
        g = Group(group_id, copy(NAME_LEN, _str(_get(c, "name"))))
        out.groups.append(g)
        for m in _arr(_get(c, "cells")):
            member = _int(_get(m, "unit"), _I32, -1)
            in_range = _int(_get(m, "type"), _I32, 0) == 1 and 0 <= member <= 255
            i = out.unit_index(member) if in_range else -1
            if i >= 0:
                g.members |= 1 << i
    return out, None


def missing_fixtures(doc: Any, cap: int = MAX_TYPES) -> list[int]:
    """The fixture type ids the units reference but the document does not define yet, each once."""
    out: list[int] = []
    fixtures = _arr(_get(doc, "fixtures"))
    for u in _arr(_get(_get(doc, "network"), "units")):
        type_id = _int(_get(u, "type"), _U32, 0)
        known = type_id in out or any(_int(_get(f, "id"), _U32, 0) == type_id for f in fixtures)
        if not known and type_id != 0 and len(out) < cap:
            out.append(type_id)
    return out
