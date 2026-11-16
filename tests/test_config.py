"""Settings are checked at start, by name, rather than failing later in a thread."""

from __future__ import annotations

import pytest

from casambi_bridge import config

BASE = {"CASAMBI_ADDRESS": "00:00:5e:00:53:01", "CASAMBI_PASSWORD": "pw"}


@pytest.mark.parametrize("name,value", [("MQTT_PORT", "0"), ("HTTP_PORT", "70000"), ("HTTP_PORT", "8x")])
def test_a_port_out_of_range_is_refused_by_name(name: str, value: str) -> None:
    with pytest.raises(ValueError, match=name):
        config.from_env({**BASE, name: value})


def test_the_defaults() -> None:
    cfg = config.from_env(BASE)
    assert (cfg.http_port, cfg.mqtt_port) == (8097, 1883)


def test_a_privileged_page_port_is_refused() -> None:
    # The container holds no CAP_NET_BIND_SERVICE.
    with pytest.raises(ValueError, match="HTTP_PORT"):
        config.from_env({**BASE, "HTTP_PORT": "80"})


def test_a_second_adapter_is_optional_and_another_one() -> None:
    assert config.from_env(BASE).hci_dev2 is None
    assert config.from_env({**BASE, "HCI_DEV2": "1"}).hci_dev2 == 1
    with pytest.raises(ValueError, match="HCI_DEV2"):
        config.from_env({**BASE, "HCI_DEV": "1", "HCI_DEV2": "1"})


def test_an_adapter_may_be_named_by_its_address() -> None:
    cfg = config.from_env({**BASE, "HCI_DEV": "00:00:5E:00:53:A0", "HCI_DEV2": "00:00:5e:00:53:a1"})
    assert (cfg.hci_dev, cfg.hci_dev2) == ("00:00:5e:00:53:a0", "00:00:5e:00:53:a1")
    with pytest.raises(ValueError, match="HCI_DEV2"):
        config.from_env({**BASE, "HCI_DEV": "00:00:5e:00:53:a0", "HCI_DEV2": "00:00:5E:00:53:A0"})
    with pytest.raises(ValueError, match="HCI_DEV"):
        config.from_env({**BASE, "HCI_DEV": "hci0"})
