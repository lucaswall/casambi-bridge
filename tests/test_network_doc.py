"""The network document, from a synthetic cloud answer shaped like the real one (field names and nesting
from api.casambi.com's network PUT and fixture GET). No real network's data is here."""

from __future__ import annotations

import json
from typing import Any

from casambi_bridge.casambi_model import (
    MAX_GROUPS,
    ControlType,
    LightKind,
    Network,
    is_light,
    light_kind,
    read_only_prefix,
)
from casambi_bridge.network_doc import (
    DOC_FORMAT,
    doc_current,
    fixture_filter,
    fixture_usable,
    load_network,
    missing_fixtures,
    network_filter,
    parse_fixture,
)

CLOUD = r"""{
  "status": "FETCHED", "revision": 160, "role": 3,
  "network": {
    "id": "abcdefghijklmnopqrstuvwxyz012345", "name": "Test", "revision": 160, "protocolVersion": 11,
    "uuid": "000000000000", "grade": 1, "photos": [{"big": "blob"}],
    "grid": {"cells": [{"cells": [{"cells": [{"cells": [{"layers": [[1]]}]}]}]},
      {"type": 2, "groupID": 3, "name": "Hall", "position": 1, "cells": [
        {"type": 1, "unit": 12, "position": 0}, {"type": 1, "unit": 99},
        {"type": 3, "cells": [{"type": 1, "unit": 33}]}, {"type": 1, "unit": 3}]},
      {"type": 2, "groupID": 7, "name": "Garden", "cells": [{"type": 1, "unit": 33}]}]},
    "keyStore": {"revision": 4, "nextKeyID": 4, "keys": [
      {"id": 3, "type": 0, "role": 1, "name": "visitor", "key": "00112233445566778899aabbccddeeff"},
      {"id": 2, "type": 0, "role": 3, "name": "manager", "key": "303132333435363738393a3b3c3d3e3f"},
      {"id": 5, "type": 0, "role": 3, "name": "second manager", "key": "ffffffffffffffffffffffffffffffff"}]},
    "units": [
      {"deviceID": 12, "uuid": "01234567-89ab-cdef-0123-456789abcdef", "name": "Ceiling", "type": 526,
       "firmware": 12800, "address": "aabbccddeeff", "position": 3, "settings": {"x": 1}},
      {"deviceID": 3, "uuid": "11111111-2222-3333-4444-555555555555", "name": "Strip \"two\"", "type": 4031,
       "firmware": 12800, "address": "a1a2a3a4a5a6"},
      {"deviceID": 33, "uuid": "99999999-8888-7777-6666-555555555555", "name": "Switch", "type": 239,
       "firmware": 9985}],
    "scenes": [{"sceneID": 11, "name": "Evening", "units": [{"unit": 12}], "icon": 4},
               {"sceneID": 2, "name": "Morning"}]
  }
}"""

TED = """{"id": 526, "model": "CBU-TED", "vendor": "Casambi", "stateLength": 2,
  "controls": [{"type": "overheat", "offset": 0, "length": 2, "default": 0, "readonly": true},
               {"type": "dimmer", "offset": 2, "length": 8, "default": 255, "readonly": false}]}"""

TWO = """{"id": 4031, "model": "CBU-PWM4 2xDIM", "stateLength": 2,
  "controls": [{"type": "dimmer", "offset": 0, "length": 8, "default": 255, "readonly": false},
               {"type": "dimmer", "offset": 8, "length": 8, "default": 255, "readonly": false}]}"""

# Fixture 200005 cut to 16 bits is 3397, a dimmer.
DIMMER_3397 = """{"id": 3397, "model": "a dimmer", "stateLength": 1,
  "controls": [{"type": "dimmer", "offset": 0, "length": 8, "default": 255, "readonly": false}]}"""

EN_OCEAN = """{"id": 200005, "model": "EnOcean PTM215B/PTM216B", "stateLength": 3,
  "controls": [{"type": "pushButtonState", "offset": 0, "length": 8, "default": 0, "readonly": true},
               {"type": "revision", "offset": 8, "length": 16, "default": 0, "readonly": true}]}"""


def add_fixture(doc: dict[str, Any], fixture: str) -> None:
    one = fixture_filter(json.loads(fixture))
    assert one is not None
    doc.setdefault("fixtures", []).append(one)


def stored(with_fixtures: bool = True) -> dict[str, Any]:
    """What the cloud fetch stores: the filtered network answer with the fixtures added beside it."""
    doc = network_filter(json.loads(CLOUD))
    assert isinstance(doc, dict)
    if with_fixtures:
        for f in (TED, TWO):
            add_fixture(doc, f)
    return doc


def loaded(doc: Any) -> Network:
    net, why = load_network(doc)
    assert why is None
    assert net is not None
    return net


def refused(doc: Any) -> str:
    net, why = load_network(doc)
    assert net is None
    assert why is not None
    return why


def test_filter_keeps_only_what_is_used() -> None:
    out = json.dumps(stored(False), separators=(",", ":"))
    assert "photos" not in out
    assert "settings" not in out
    assert "address" not in out
    assert "icon" not in out
    assert "position" not in out
    assert '"groupID":3' in out
    assert '"keyStore"' in out
    assert '"status":"FETCHED"' in out


def test_loads_network_units_scenes_and_types() -> None:
    net = loaded(stored())
    assert net.id == "abcdefghijklmnopqrstuvwxyz012345"
    assert net.revision == 160
    assert net.protocol == 11
    assert net.nunits == 3
    assert net.ntypes == 2
    assert net.nscenes == 2
    ceiling = net.units[net.unit_index(12)]
    assert ceiling.name == "Ceiling"
    assert ceiling.firmware == "12800"
    t = net.type_of(ceiling)
    assert t is not None
    assert t.model == "CBU-TED"
    assert light_kind(t) == LightKind.Dimmer
    strip = net.type_of(net.units[net.unit_index(3)])
    assert strip is not None
    assert light_kind(strip) == LightKind.Channels
    assert net.type_of(net.units[net.unit_index(33)]) is None
    assert net.units[net.unit_index(3)].name == 'Strip "two"'
    assert net.scenes[net.scene_index(11)].name == "Evening"
    assert net.unit_index(99) == -1


def test_highest_role_key_first_of_equals() -> None:
    net = loaded(stored())
    assert net.key_id == 2
    assert net.key_len == 16
    assert net.key[0] == 0x30
    assert net.key[15] == 0x3F


def test_fixture_controls() -> None:
    net = loaded(stored())
    t = net.types[0]
    assert t.id == 526
    assert t.state_len == 2
    assert t.control[0].type == ControlType.Overheat
    assert t.control[0].readonly
    assert t.control[1].type == ControlType.Dimmer
    assert t.control[1].offset == 2
    assert t.control[1].def_ == 255


def test_read_only_length_and_offsets_by_order() -> None:
    """The official app 3.21.1: readOnlyLength sets the read-only prefix when present; a control without
    an offset follows the one before it."""
    net = loaded(stored())
    assert net.types[0].read_only_len == -1
    assert read_only_prefix(net.types[0]) == 2

    f = json.loads("""{"id": 7, "model": "X", "stateLength": 2, "readOnlyLength": 4,
      "controls": [{"type": "overheat", "length": 2, "readonly": true},
                   {"type": "dimmer", "length": 8}]}""")
    t = parse_fixture(f)
    assert t is not None
    assert t.control[0].offset == 0
    assert t.control[1].offset == 2
    assert t.read_only_len == 4
    assert read_only_prefix(t) == 4
    f["readOnlyLength"] = 99  # never past the state
    t = parse_fixture(f)
    assert t is not None
    assert read_only_prefix(t) == 16


def test_hidden_and_site_scenes_are_left_out() -> None:
    """The official app 3.21.1 lists only scenes that are neither hidden nor a site's."""
    doc = stored()
    doc["network"]["scenes"][0]["hidden"] = True
    net = loaded(doc)
    assert net.nscenes == 1
    assert net.scenes[0].name == "Morning"
    doc["network"]["scenes"][0]["hidden"] = False
    doc["network"]["scenes"][1]["siteSceneID"] = 4
    net = loaded(doc)
    assert net.nscenes == 1
    assert net.scenes[0].name == "Evening"


def test_missing_fixture_types_are_listed_once() -> None:
    ids = missing_fixtures(stored(False), 8)
    assert len(ids) == 3
    assert ids[0] == 526
    assert ids[1] == 4031
    assert ids[2] == 239
    assert len(missing_fixtures(stored(), 8)) == 1


def test_fixture_ids_above_16_bits_stay_whole() -> None:
    """An EnOcean switch is type 200005 (casambi-bt#42); held in 16 bits it would be a dimmer."""
    doc = stored()
    doc["network"]["units"][2]["type"] = 200005
    ids = missing_fixtures(doc, 8)
    assert len(ids) == 1
    assert ids[0] == 200005

    add_fixture(doc, DIMMER_3397)
    net = loaded(doc)
    sw = net.units[net.unit_index(33)]
    assert sw.type_id == 200005
    assert net.type_of(sw) is None
    assert not is_light(net, 33, -1)

    add_fixture(doc, EN_OCEAN)
    net = loaded(doc)
    t = net.type_of(net.units[net.unit_index(33)])
    assert t is not None
    assert t.id == 200005
    assert light_kind(t) == LightKind.None_
    assert len(missing_fixtures(doc, 8)) == 0

    doc["network"]["units"][2]["type"] = "200005"  # a string is not an id
    assert len(missing_fixtures(doc, 8)) == 0
    net = loaded(doc)
    assert net.units[net.unit_index(33)].type_id == 0


def test_groups_keep_only_their_known_units() -> None:
    """casambi-bt's reading: top-level cells of type 2 are groups, their type-1 cells name units."""
    net = loaded(stored())

    def bit_of(unit: int) -> int:
        return 1 << net.unit_index(unit)

    assert net.ngroups == 2
    assert net.groups_skipped == 0
    hall = net.groups[net.group_index(3)]
    assert hall.name == "Hall"
    assert hall.members == bit_of(12) | bit_of(3)  # not 99, unknown, nor 33, nested
    assert net.groups[net.group_index(7)].members == bit_of(33)
    assert net.group_index(4) == -1


def add_group(doc: dict[str, Any], id: int) -> dict[str, Any]:
    g = {"type": 2, "groupID": id, "name": "Group", "cells": [{"type": 1, "unit": 12}]}
    doc["network"]["grid"]["cells"].append(g)
    return g


def test_groups_that_do_not_fit_are_skipped_not_fatal() -> None:
    doc = stored()
    doc["network"]["grid"]["cells"].clear()
    for id in range(1, MAX_GROUPS + 2):
        add_group(doc, id)
    net = loaded(doc)
    assert net.ngroups == MAX_GROUPS
    assert net.groups_skipped == 1
    assert net.group_index(MAX_GROUPS + 1) == -1

    doc["network"]["grid"]["cells"].clear()
    add_group(doc, 0)
    add_group(doc, 256)
    add_group(doc, 5)
    add_group(doc, 5)  # a second entity with the same unique id
    net = loaded(doc)
    assert net.ngroups == 1
    assert net.groups[0].id == 5
    assert net.groups_skipped == 3


def test_no_grid_means_no_groups() -> None:
    doc = stored()
    del doc["network"]["grid"]
    net = loaded(doc)
    assert net.ngroups == 0
    assert net.nunits == 3


def test_refusals() -> None:
    doc = stored()
    doc["network"]["protocolVersion"] = 9
    refused(doc)
    doc = stored()
    doc["network"]["keyStore"]["keys"].clear()
    refused(doc)
    doc = stored()
    doc["network"]["keyStore"]["keys"][1]["key"] = "30313x"
    refused(doc)
    doc = stored()
    doc["fixtures"][0]["controls"][1]["offset"] = 12  # 12 + 8 bits overruns a 2-byte state
    refused(doc)
    doc = stored()
    doc["network"]["units"][0]["deviceID"] = 300
    refused(doc)
    refused(None)  # an empty document


def test_the_stored_form_round_trips() -> None:
    text = json.dumps(stored(), separators=(",", ":"))
    net = loaded(json.loads(text))
    assert net.nunits == 3
    assert len(text.encode()) < 1500


def test_a_document_without_the_current_format_is_stale() -> None:
    doc = stored()
    assert not doc_current(doc)
    doc["format"] = DOC_FORMAT - 1
    assert not doc_current(doc)
    doc["format"] = DOC_FORMAT
    assert doc_current(doc)
    loaded(doc)  # the mark does not disturb loading


def test_a_deep_branch_the_filter_drops_still_counts() -> None:
    # The C++ test's first assertion, ArduinoJson's TooDeep at its default nesting limit, has no
    # counterpart: json.loads has no such limit. The deep branch still filters and loads.
    stored(False)


def test_long_names_are_cut_between_characters() -> None:
    doc = stored()
    a45, a46, a47 = "a" * 45, "a" * 46, "a" * 47
    doc["network"]["units"][0]["name"] = a47 + "ón"  # a 2-byte character across the cut
    doc["network"]["units"][1]["name"] = a47 + "€"  # 3 bytes
    doc["network"]["scenes"][0]["name"] = a45 + "\U0001f600b"  # 4 bytes
    doc["network"]["scenes"][1]["name"] = a46 + "ó"  # fits exactly
    doc["network"]["grid"]["cells"][1]["name"] = a47 + "€"
    net = loaded(doc)
    assert net.units[0].name == a47
    assert net.units[1].name == a47
    assert net.scenes[0].name == a45
    assert net.scenes[1].name == a46 + "ó"
    assert net.groups[0].name == a47


def test_control_types_match_in_any_case() -> None:
    """casambi-bt upper-cases the type before matching it."""
    doc = stored()
    doc["fixtures"][0]["controls"][1]["type"] = "Dimmer"
    doc["fixtures"][1]["controls"][0]["type"] = "ONOFF"
    doc["fixtures"][0]["controls"][0]["type"] = "Overheat"
    doc["fixtures"][1]["controls"][1]["type"] = "battery"
    net = loaded(doc)
    assert net.types[0].control[1].type == ControlType.Dimmer
    assert net.types[1].control[0].type == ControlType.OnOff
    assert net.types[0].control[0].type == ControlType.Overheat
    assert net.types[1].control[1].type == ControlType.Battery
    doc["fixtures"][1]["controls"][1]["type"] = "revision"
    net = loaded(doc)
    assert net.types[1].control[1].type == ControlType.Other


def test_fixture_usable_checks_one_definition() -> None:
    f = json.loads(TWO)
    assert fixture_usable(f)
    f["stateLength"] = 9  # more state than the model holds
    assert not fixture_usable(f)
    f["stateLength"] = 1  # the second dimmer now lies outside the state
    assert not fixture_usable(f)
