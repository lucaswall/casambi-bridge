"""Settings from the environment (.env through compose). Credentials are read here and nowhere
else, and never logged."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

_ADDRESS = re.compile(r"^[0-9a-fA-F]{2}(:[0-9a-fA-F]{2}){5}$")


@dataclass(frozen=True)
class Config:
    casambi_address: str  # lower case, colons
    casambi_password: str = field(repr=False)
    hci_dev: int | str = 0  # an index (the N of hciN) or the adapter's address
    hci_dev2: int | str | None = None  # a second adapter, for the standby session (docs/radio.md)
    http_port: int = 8097
    http_bind: str = "0.0.0.0"
    http_extra_hosts: tuple[str, ...] = ()
    mqtt_host: str = ""
    mqtt_port: int = 1883
    mqtt_user: str = ""
    mqtt_password: str = field(default="", repr=False)
    state_dir: Path = Path("/state")
    build: str = "unknown"
    standby: bool = True  # hold a standby session through a second unit (docs/radio.md)

    @property
    def mqtt_enabled(self) -> bool:
        return bool(self.mqtt_host)


def from_env(env: dict[str, str] | None = None) -> Config:
    """Raises ValueError naming the setting that is missing or malformed."""
    e = dict(os.environ) if env is None else env
    address = e.get("CASAMBI_ADDRESS", "").strip()
    if not _ADDRESS.match(address):
        raise ValueError(
            "CASAMBI_ADDRESS must be the network's Bluetooth address, six colon-separated hex bytes"
        )
    password = e.get("CASAMBI_PASSWORD", "")
    if not password:
        raise ValueError("CASAMBI_PASSWORD is empty")

    def number(name: str, default: int, lo: int, hi: int) -> int:
        raw = e.get(name, "").strip()
        if not raw:
            return default
        if not raw.isascii() or not raw.isdigit() or not lo <= int(raw) <= hi:
            raise ValueError(f"{name} must be a number from {lo} to {hi}")
        return int(raw)

    def adapter(name: str, default: int) -> int | str:
        # The kernel numbers adapters in the order they appear: an address survives a replug.
        raw = e.get(name, "").strip()
        if _ADDRESS.match(raw):
            return raw.lower()
        if raw and not (raw.isascii() and raw.isdigit() and int(raw) <= 0xFFFF):
            raise ValueError(f"{name} must be an adapter's index (the N of hciN) or its address")
        return int(raw) if raw else default

    extra = tuple(h.strip().lower() for h in e.get("HTTP_EXTRA_HOSTS", "").split(",") if h.strip())
    hci_dev = adapter("HCI_DEV", 0)
    hci_dev2 = adapter("HCI_DEV2", -1)
    if hci_dev2 == hci_dev:
        raise ValueError("HCI_DEV2 must name another adapter than HCI_DEV")
    return Config(
        casambi_address=address.lower(),
        casambi_password=password,
        hci_dev=hci_dev,
        hci_dev2=None if hci_dev2 == -1 else hci_dev2,
        # Not below 1024: the container holds no CAP_NET_BIND_SERVICE.
        http_port=number("HTTP_PORT", 8097, 1024, 65535),
        http_bind=e.get("HTTP_BIND", "0.0.0.0").strip() or "0.0.0.0",
        http_extra_hosts=extra,
        mqtt_host=e.get("MQTT_HOST", "").strip(),
        mqtt_port=number("MQTT_PORT", 1883, 1, 65535),
        mqtt_user=e.get("MQTT_USER", ""),
        mqtt_password=e.get("MQTT_PASSWORD", ""),
        state_dir=Path(e.get("STATE_DIR", "/state")),
        build=e.get("CASAMBI_BUILD", "unknown"),
        standby=number("STANDBY", 1, 0, 1) == 1,
    )
