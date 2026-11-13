"""The state directory: the network document (the network's keys: mode 600, never served), and the
cause of the last restart."""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
from typing import Any

from .log import logerror, logline

NETWORK = "network.json"
RESTART = "restart.json"


class Store:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.owner: tuple[int, int] | None = None

    def begin(self) -> bool:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            os.chmod(self.root, 0o700)
            # The container runs as root for the HCI channel; what it writes belongs to whoever
            # owns the directory on the host, so the host user can read and remove it.
            st = self.root.stat()
            self.owner = (st.st_uid, st.st_gid)
            return True
        except OSError as e:
            logerror("store", f"state directory {self.root} unusable: {e}")
            return False

    def _write(self, name: str, data: bytes) -> bool:
        tmp = self.root / (name + ".tmp")
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.root / name)
            if self.owner is not None and os.geteuid() == 0:
                os.chown(self.root / name, *self.owner)
            return True
        except OSError as e:
            logerror("store", f"cannot write {name}: {e}")
            with contextlib.suppress(OSError):
                tmp.unlink()
            return False

    def present(self) -> bool:
        return (self.root / NETWORK).exists()

    def load(self) -> dict[str, Any] | None:
        path = self.root / NETWORK
        if not path.exists():
            return None
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            logerror("store", f"stored network unreadable: {e}")
            return None
        return doc if isinstance(doc, dict) else None

    def save(self, doc: dict[str, Any]) -> bool:
        data = json.dumps(doc, separators=(",", ":")).encode()
        if not self._write(NETWORK, data):
            return False
        logline("store", f"network saved, {len(data)} bytes")
        return True

    def network_bytes(self) -> int:
        try:
            return (self.root / NETWORK).stat().st_size
        except OSError:
            return 0

    def put_restart_cause(self, cause: str) -> None:
        self._write(RESTART, json.dumps({"cause": cause}).encode())

    def take_restart_cause(self) -> str:
        """Why the last run ended, once; "" when it did not say (a crash, a host reboot, a stop)."""
        path = self.root / RESTART
        try:
            cause = str(json.loads(path.read_text(encoding="utf-8")).get("cause", ""))
            path.unlink()
            return cause
        except (OSError, ValueError, AttributeError):
            return ""
