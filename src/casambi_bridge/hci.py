"""The host's Bluetooth adapter over the HCI user channel: commands, events, scanning, LE
connections, L2CAP and an ATT client. No BlueZ: the channel gives this process the adapter
exclusively, and bluetoothd must not be holding it.

Single-threaded by design: only the radio thread calls in. Events are handled as they are read,
inside whatever call is waiting, so nothing here may block on the adapter from a handler; replies
a handler owes (L2CAP, ATT) are queued and flushed by the next read.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import fcntl
import os
import select
import socket
import struct
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from .log import uptime_ms

AF_BLUETOOTH = 31
BTPROTO_HCI = 1
HCI_CHANNEL_USER = 1
HCIGETDEVLIST = 0x800448D2  # _IOR('H', 210, int), include/net/bluetooth/hci_sock.h
HCIGETDEVINFO = 0x800448D3  # _IOR('H', 211, int)
HCI_MAX_DEV = 16

PKT_CMD, PKT_ACL, PKT_EVENT = 1, 2, 4

EV_DISCONNECT = 0x05
EV_CMD_COMPLETE = 0x0E
EV_CMD_STATUS = 0x0F
EV_HW_ERROR = 0x10
EV_COMPLETED_PACKETS = 0x13
EV_LE_META = 0x3E
LE_CONN_COMPLETE = 0x01
LE_ADV_REPORT = 0x02
LE_CONN_UPDATE = 0x03

CID_ATT, CID_SIGNAL, CID_SMP = 4, 5, 6
# Over USB, events and ACL data come on different endpoints: the peer's first packets can reach this
# process before the LE Connection Complete that names their handle. Kept this many, and this long.
EARLY_ACL = 8
EARLY_ACL_MS = 2000

# The status a connection that never formed reports (Core 5.4 Vol 1 Part F).
CONN_FAILED_TO_ESTABLISH = 0x3E
# Disconnect reasons as HCI names them.
REASONS = {
    0x08: "supervision timeout: the radio lost the gateway",
    0x13: "the gateway closed the connection",
    0x16: "closed by this controller",
    0x1F: "unspecified error",
    0x22: "link-layer response timeout",
    0x23: "link-layer procedure collision",
    0x28: "instant passed: a parameter update failed on a weak link",
    0x2A: "different transaction collision",
    0x3A: "controller busy",
    0x3B: "connection parameters refused",
    0x3D: "message integrity failure",
    0x3E: "the connection was never established",
}


def reason_name(code: int) -> str:
    return REASONS.get(code, "other")


class HciError(Exception):
    """The adapter is gone or misbehaving: the caller reopens it."""


class HciNoAnswer(HciError):
    """A command the controller never answered. Under the user channel the kernel neither counts
    command credits nor times commands out, so nothing else would clear it: the adapter is reset."""


class LinkLost(Exception):
    def __init__(self, reason: int) -> None:
        super().__init__(f"link dropped (0x{reason:02x}): {reason_name(reason)}")
        self.reason = reason


def format_address(raw: bytes) -> str:
    """HCI carries addresses least significant byte first; people read them the other way."""
    return ":".join(f"{b:02x}" for b in reversed(raw))


def parse_address(text: str) -> bytes:
    return bytes(reversed(bytes.fromhex(text.replace(":", ""))))


@dataclass
class AdvReport:
    event_type: int  # 0 ADV_IND, 1 ADV_DIRECT_IND, 2 ADV_SCAN_IND, 3 ADV_NONCONN_IND, 4 SCAN_RSP
    address_type: int  # 0 public, 1 random
    address: str
    data: bytes
    rssi: int
    at: int = 0  # uptime ms

    @property
    def connectable(self) -> bool:
        return self.event_type in (0, 1)

    @property
    def scan_response(self) -> bool:
        return self.event_type == 4

    def ad_structures(self) -> list[tuple[int, bytes]]:
        out, i = [], 0
        while i + 1 < len(self.data):
            n = self.data[i]
            if n == 0 or i + 1 + n > len(self.data):
                break
            out.append((self.data[i + 1], self.data[i + 2 : i + 1 + n]))
            i += n + 1
        return out

    def manufacturer_data(self) -> bytes:
        """Company id first, as the radio delivers it; empty when none."""
        for t, v in self.ad_structures():
            if t == 0xFF:
                return v
        return b""

    def local_name(self) -> str:
        for t, v in self.ad_structures():
            if t in (0x08, 0x09):
                return v.decode("utf-8", "replace")
        return ""


@dataclass
class Link:
    handle: int
    address: str
    interval: int  # 1.25 ms units
    latency: int
    timeout: int  # 10 ms units
    mtu: int = 23
    lost: bool = False
    reason: int = 0
    param_requests: int = 0
    last_request: tuple[int, int, int, int] = (0, 0, 0, 0)
    notifications: deque[tuple[int, int, bytes]] = field(default_factory=deque)  # (uptime ms, handle, value)
    # Reassembly of one L2CAP frame from ACL fragments.
    rx: bytearray = field(default_factory=bytearray)
    rx_len: int = 0
    att_reply: bytes | None = None
    timeout_asked: int = 0  # the supervision timeout this side asked for


@dataclass
class ConnParams:
    """Bluetooth units: intervals 1.25 ms, timeout 10 ms, scan interval and window 0.625 ms."""

    interval_min: int = 24
    interval_max: int = 32
    latency: int = 0
    timeout: int = 400
    scan_interval: int = 96
    scan_window: int = 96


def adapters() -> dict[int, str]:
    """The host's adapters, index: address. Listing them needs neither a bind nor a privilege."""
    with socket.socket(AF_BLUETOOTH, socket.SOCK_RAW | socket.SOCK_CLOEXEC, BTPROTO_HCI) as s:
        # struct hci_dev_list_req: a u16 count, then {u16 dev_id; u32 dev_opt} from byte 4.
        req = bytearray(struct.pack("<H", HCI_MAX_DEV) + bytes(2 + 8 * HCI_MAX_DEV))
        fcntl.ioctl(s, HCIGETDEVLIST, req)
        found = {}
        for i in range(struct.unpack_from("<H", req)[0]):
            dev = struct.unpack_from("<H", req, 4 + 8 * i)[0]
            # struct hci_dev_info, 92 bytes: dev_id, name[8], then the address at byte 10.
            info = bytearray(struct.pack("<H", dev) + bytes(90))
            try:
                fcntl.ioctl(s, HCIGETDEVINFO, info)
            except OSError:
                continue  # gone between the two calls
            found[dev] = format_address(bytes(info[10:16]))
        return found


class Hci:
    def __init__(self, dev: int | str) -> None:
        """dev: an index, or an address to find the adapter by (docs/radio.md)."""
        self.dev = dev if isinstance(dev, int) else -1
        self.sock: socket.socket | None = None
        self.address = dev if isinstance(dev, str) else ""
        self.hci_version = 0
        self.manufacturer = 0
        self.acl_mtu = 27
        self.acl_buffers = 1
        self._credits = 1
        self._in_flight: dict[int, int] = {}  # ACL packets per handle the controller has not completed
        self._cmd_free = True
        self._cmd_queue: deque[bytes] = deque()
        self._cmd_result: dict[int, bytes] = {}
        # (handle, what is left of the frame, whether its first fragment is still to go)
        self._acl_queue: deque[tuple[int, bytes, bool]] = deque()
        self._conn_result: tuple[int, int, str, int, int, int] | None = None
        self._early_acl: deque[tuple[int, bytes]] = deque(maxlen=EARLY_ACL)  # (uptime ms, packet)
        self._connecting = False  # only then is data for an unknown handle kept
        self._asked_timeout = 400  # the supervision timeout the pending connection asked for
        self._conn_link: Link | None = None  # the link the pending connection formed
        self.links: dict[int, Link] = {}
        self.on_adv: Callable[[AdvReport], None] | None = None
        # Called on every pass of a wait: the caller's heartbeat, so a long wait is not a stall.
        self.on_wait: Callable[[], None] | None = None
        self.scanning = False

    # ---------------------------------------------------------------- the socket

    def locate(self) -> int:
        """The adapter's index now. Once its address is known it is followed by that: an adapter
        replugged while a socket still holds its index comes back under a new one."""
        if not self.address:
            return self.dev
        try:
            found = adapters()
        except OSError as e:
            if self.dev < 0:
                raise HciError(f"{self.address}: the host's adapters could not be listed: {e}") from e
            return self.dev
        for dev, address in found.items():
            if address == self.address:
                return dev
        raise HciError(f"adapter {self.address} is not on the host")

    def open(self) -> None:
        self.dev = self.locate()
        s = socket.socket(AF_BLUETOOTH, socket.SOCK_RAW | socket.SOCK_CLOEXEC, BTPROTO_HCI)
        # Python's socket.bind cannot express sockaddr_hci's channel field.
        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        addr = struct.pack("<HHH", AF_BLUETOOTH, self.dev, HCI_CHANNEL_USER)
        if libc.bind(s.fileno(), addr, len(addr)) != 0:
            err = ctypes.get_errno()
            s.close()
            hint = " (is bluetoothd or another tool holding it?)" if err == 16 else ""
            raise HciError(f"hci{self.dev}: {os.strerror(err)}{hint}")
        self.sock = s
        self._cmd_free = True
        self._cmd_queue.clear()
        self._cmd_result.clear()
        self._acl_queue.clear()
        self._early_acl.clear()
        self._connecting = False
        self._conn_result = None
        self._in_flight.clear()
        self.links.clear()
        self.scanning = False
        self.cmd(0x03, 0x0003, timeout=8.0, what="reset")
        # Disconnection, encryption change, hardware error, completed packets, buffer overflow, LE meta.
        self.cmd(0x03, 0x0001, bytes.fromhex("9080040200000020"), what="event mask")
        self.cmd(0x08, 0x0001, bytes.fromhex("0f00000000000000"), what="LE event mask")
        r = self.cmd(0x04, 0x0001, what="read local version")
        self.hci_version = r[1]
        self.manufacturer = struct.unpack_from("<H", r, 5)[0]
        r = self.cmd(0x04, 0x0009, what="read address")
        self.address = format_address(r[1:7])
        r = self.cmd(0x08, 0x0002, what="LE buffer size")
        mtu, n = struct.unpack_from("<HB", r, 1)
        if mtu == 0:
            r = self.cmd(0x04, 0x0005, what="buffer size")
            mtu, _, n = struct.unpack_from("<HBH", r, 1)
        self.acl_mtu, self.acl_buffers = mtu, max(1, n)
        self._credits = self.acl_buffers

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            finally:
                self.sock = None
        self.links.clear()
        self.scanning = False
        self._connecting = False

    def _send(self, packet: bytes) -> None:
        if self.sock is None:
            raise HciError("the adapter is closed")
        try:
            self.sock.send(packet)
        except OSError as e:
            raise HciError(f"write to hci{self.dev}: {e}") from e

    # ---------------------------------------------------------------- reading and dispatch

    def pump(self, timeout: float) -> bool:
        """Handle at most one packet, waiting up to timeout. True when one was handled."""
        self._flush()
        if self.sock is None:
            raise HciError("the adapter is closed")
        try:
            r, _, _ = select.select([self.sock], [], [], max(0.0, timeout))
            if not r:
                return False
            p = self.sock.recv(4096)
        except OSError as e:
            raise HciError(f"read from hci{self.dev}: {e}") from e
        if not p:
            raise HciError(f"hci{self.dev} closed")
        if p[0] == PKT_EVENT:
            self._event(p)
        elif p[0] == PKT_ACL:
            self._acl(p)
        self._flush()
        return True

    def wait(self, done: Callable[[], bool], timeout: float) -> bool:
        end = time.monotonic() + timeout
        while not done():
            left = end - time.monotonic()
            if left <= 0:
                return False
            if self.on_wait is not None:
                self.on_wait()
            self.pump(min(left, 0.05))
        return True

    def _event(self, p: bytes) -> None:
        code = p[1]
        if code == EV_CMD_COMPLETE:
            op = struct.unpack_from("<H", p, 4)[0]
            self._cmd_done(op, p[6:], p[3])
        elif code == EV_CMD_STATUS:
            op = struct.unpack_from("<H", p, 5)[0]
            self._cmd_done(op, bytes([p[3]]), p[4])
        elif code == EV_COMPLETED_PACKETS:
            n = p[3]
            for i in range(n):
                handle, done = struct.unpack_from("<HH", p, 4 + 4 * i)
                handle &= 0x0FFF
                self._in_flight[handle] = max(0, self._in_flight.get(handle, 0) - done)
                self._credits += done
            self._credits = min(self._credits, self.acl_buffers)
        elif code == EV_DISCONNECT:
            _, handle, reason = struct.unpack_from("<BHB", p, 3)
            # The controller drops what it had not sent for a closed handle without completing it
            # (Core Vol 4 Part E 4.3): those buffers are free again.
            self._credits = min(self.acl_buffers, self._credits + self._in_flight.pop(handle, 0))
            link = self.links.pop(handle, None)
            if link is not None:
                link.lost, link.reason = True, reason
        elif code == EV_HW_ERROR:
            raise HciError(f"hci{self.dev} reported hardware error 0x{p[3]:02x}")
        elif code == EV_LE_META:
            self._le_meta(p[3], p[4:])

    def _cmd_done(self, op: int, result: bytes, credits: int) -> None:
        if op:
            self._cmd_result[op] = result
        if credits:
            self._cmd_free = True

    def _le_meta(self, sub: int, d: bytes) -> None:
        if sub == LE_ADV_REPORT:
            if self.on_adv is None:
                return
            now = uptime_ms() & 0xFFFFFFFF
            i = 1
            for _ in range(d[0]):
                et, at = d[i], d[i + 1]
                addr = format_address(d[i + 2 : i + 8])
                n = d[i + 8]
                data = bytes(d[i + 9 : i + 9 + n])
                rssi = struct.unpack_from("b", d, i + 9 + n)[0]
                i += 10 + n
                # 127: the controller could not measure it.
                self.on_adv(AdvReport(et, at, addr, data, rssi if rssi != 127 else 0, now))
        elif sub == LE_CONN_COMPLETE:
            st, handle, _role, _pt = struct.unpack_from("<BHBB", d, 0)
            itv, lat, to = struct.unpack_from("<HHH", d, 11)
            self._conn_result = (st, handle, format_address(d[5:11]), itv, lat, to)
            # Registered at once, not when the caller polls: a disconnection handled before then
            # (a link that never established drops within a few intervals) must find its link.
            if st == 0 and self._connecting:
                formed = Link(handle, self._conn_result[2], itv, lat, to, timeout_asked=self._asked_timeout)
                self.links[handle] = formed
                self._conn_link = formed
                self._take_early_acl(handle)
        elif sub == LE_CONN_UPDATE:
            st, handle, itv, lat, to = struct.unpack_from("<BHHHH", d, 0)
            link = self.links.get(handle)
            if link is not None and st == 0:
                link.interval, link.latency, link.timeout = itv, lat, to

    # ---------------------------------------------------------------- commands

    def _flush(self) -> None:
        while self._cmd_free and self._cmd_queue:
            self._cmd_free = False
            self._send(self._cmd_queue.popleft())
        # One fragment per credit: a frame longer than the controller's buffers goes out as credits
        # come back, and frames stay in order.
        while self._credits > 0 and self._acl_queue:
            handle, frame, first = self._acl_queue[0]
            if handle not in self.links:
                self._acl_queue.popleft()
                continue
            part, rest = frame[: self.acl_mtu], frame[self.acl_mtu :]
            pb = 0x0000 if first else 0x1000
            self._send(struct.pack("<BHH", PKT_ACL, handle | pb, len(part)) + part)
            self._credits -= 1
            self._in_flight[handle] = self._in_flight.get(handle, 0) + 1
            if rest:
                self._acl_queue[0] = (handle, rest, False)
            else:
                self._acl_queue.popleft()

    def cmd_nowait(self, ogf: int, ocf: int, params: bytes = b"") -> None:
        op = (ogf << 10) | ocf
        self._cmd_queue.append(struct.pack("<BHB", PKT_CMD, op, len(params)) + params)

    def issue(self, ogf: int, ocf: int, params: bytes = b"", timeout: float = 3.0, what: str = "") -> bytes:
        """The command's answer, status byte first. A command never answered leaves the controller's
        command slot taken for good, so it raises HciNoAnswer and the caller resets the adapter."""
        op = (ogf << 10) | ocf
        self._cmd_result.pop(op, None)
        self.cmd_nowait(ogf, ocf, params)
        if not self.wait(lambda: op in self._cmd_result, timeout):
            raise HciNoAnswer(f"no answer to {what or hex(op)}")
        return self._cmd_result.pop(op)

    def cmd(self, ogf: int, ocf: int, params: bytes = b"", timeout: float = 3.0, what: str = "") -> bytes:
        """The return parameters; raises HciError when the adapter does not answer or refuses."""
        r = self.issue(ogf, ocf, params, timeout, what)
        if r and r[0] != 0:
            raise HciError(f"{what or hex((ogf << 10) | ocf)} refused: status 0x{r[0]:02x}")
        return r

    def try_cmd(self, ogf: int, ocf: int, params: bytes = b"", timeout: float = 3.0) -> bytes | None:
        """As cmd, but a refusal is None rather than an error. No answer still raises HciNoAnswer."""
        r = self.issue(ogf, ocf, params, timeout)
        return r if r and r[0] == 0 else None

    # ---------------------------------------------------------------- scanning

    def scan_start(self, active: bool, interval: int = 96, window: int = 96) -> None:
        if self.scanning:
            self.scan_stop()
        prm = struct.pack("<BHHBB", 1 if active else 0, interval, window, 0, 0)
        self.cmd(0x08, 0x000B, prm, what="scan parameters")
        # Duplicates kept: every report refreshes the RSSI.
        self.cmd(0x08, 0x000C, b"\x01\x00", what="scan enable")
        self.scanning = True

    def scan_stop(self) -> None:
        if self.scanning:
            self.try_cmd(0x08, 0x000C, b"\x00\x00")
            self.scanning = False

    # ---------------------------------------------------------------- connections

    def connect(
        self, address: str, address_type: int, p: ConnParams, timeout: float
    ) -> tuple[Link | None, int]:
        """(link, 0) when the controller reports the connection, else (None, HCI status): the
        controller's refusal, or the connection's failure, -1 for no connection in time. A link can
        still turn out never established: it drops with 0x3E."""
        st = self.connect_start(address, address_type, p)
        if st:
            return None, st
        if not self.wait(lambda: self._conn_result is not None, timeout):
            self.connect_cancel()
            return None, -1
        got = self.connect_poll()
        assert got is not None
        return got

    def connect_start(self, address: str, address_type: int, p: ConnParams) -> int:
        """Asks the controller to link to the address at its next advertisement, without waiting:
        0 when it took the request (then connect_poll, or connect_cancel), else its refusal. One
        at a time; links already up carry on meanwhile."""
        self.scan_stop()
        self._conn_result = None
        self._conn_link = None
        self._early_acl.clear()
        self._connecting = True
        self._asked_timeout = p.timeout
        prm = struct.pack(
            "<HHBB6sBHHHHHH",
            p.scan_interval,
            p.scan_window,
            0,
            address_type,
            parse_address(address),
            0,
            p.interval_min,
            p.interval_max,
            p.latency,
            p.timeout,
            0,
            0,
        )
        try:
            r = self.issue(0x08, 0x000D, prm, what="LE create connection")
        except BaseException:
            self._connect_done()
            raise
        if not r or r[0] != 0:
            self._connect_done()
            return r[0] if r else 0x1F
        return 0

    def connect_poll(self) -> tuple[Link | None, int] | None:
        """None while the connection asked for is pending; then (link, 0) or (None, status). The
        link may already be lost: it was tracked from its connection event on."""
        got, link = self._conn_result, self._conn_link
        if got is None:
            return None
        self._conn_result = self._conn_link = None
        self._connect_done()
        if got[0] != 0 or link is None:
            return None, got[0] if got[0] else 0x1F
        return link, 0

    def connect_cancel(self) -> None:
        """Gives up the pending connection; one that formed meanwhile is hung up."""
        self.try_cmd(0x08, 0x000E)  # the controller then reports status 0x02
        self.wait(lambda: self._conn_result is not None, 2.0)
        stray = self._conn_link
        self._conn_result = self._conn_link = None
        self._connect_done()
        if stray is not None:
            self.disconnect(stray)

    def _connect_done(self) -> None:
        self._connecting = False
        self._early_acl.clear()

    def _take_early_acl(self, handle: int) -> None:
        now = uptime_ms() & 0xFFFFFFFF
        early, self._early_acl = list(self._early_acl), deque(maxlen=EARLY_ACL)
        for at, p in early:
            if ((now - at) & 0xFFFFFFFF) < EARLY_ACL_MS and struct.unpack_from("<H", p, 1)[
                0
            ] & 0x0FFF == handle:
                self._acl(p)

    def disconnect(self, link: Link, reason: int = 0x13) -> None:
        if link.lost or link.handle not in self.links:
            return
        self.try_cmd(0x01, 0x0006, struct.pack("<HB", link.handle, reason))
        # The disconnect can take a whole supervision timeout on a bad link.
        self.wait(lambda: link.lost, link.timeout / 100 + 1.0)
        self.links.pop(link.handle, None)
        link.lost = True

    def read_rssi(self, link: Link) -> int:
        r = self.try_cmd(0x05, 0x0005, struct.pack("<H", link.handle))
        if r is None or len(r) < 4:
            return 0
        return struct.unpack_from("b", r, 3)[0]

    def update_params(self, link: Link, lo: int, hi: int, latency: int, timeout: int) -> None:
        self.cmd_nowait(0x08, 0x0013, struct.pack("<HHHHHHH", link.handle, lo, hi, latency, timeout, 0, 0))

    # ---------------------------------------------------------------- L2CAP and ATT

    def send_l2(self, link: Link, cid: int, payload: bytes) -> None:
        self._acl_queue.append((link.handle, struct.pack("<HH", len(payload), cid) + payload, True))

    def _acl(self, p: bytes) -> None:
        if len(p) < 5:
            return
        hf, n = struct.unpack_from("<HH", p, 1)
        link = self.links.get(hf & 0x0FFF)
        if link is None:
            if self._connecting:
                self._early_acl.append((uptime_ms() & 0xFFFFFFFF, p))
            return
        data = p[5 : 5 + n]
        if (hf >> 12) & 3 == 2:
            if len(data) < 4:
                return
            link.rx_len = struct.unpack_from("<H", data)[0]
            link.rx = bytearray(data)
        else:
            link.rx += data
        if len(link.rx) < link.rx_len + 4:
            return
        ln, cid = struct.unpack_from("<HH", link.rx)
        pdu = bytes(link.rx[4 : 4 + ln])
        link.rx, link.rx_len = bytearray(), 0
        if cid == CID_ATT and pdu:
            self._att(link, pdu)
        elif cid == CID_SIGNAL and len(pdu) >= 4:
            self._signal(link, pdu)
        elif cid == CID_SMP and pdu:
            # Pairing not supported: Casambi seals its own packets.
            self.send_l2(link, CID_SMP, b"\x05\x05")

    def _signal(self, link: Link, pdu: bytes) -> None:
        code, ident, _ = struct.unpack_from("<BBH", pdu)
        if code == 0x12 and len(pdu) >= 12:
            lo, hi, lat, to = struct.unpack_from("<HHHH", pdu, 4)
            link.param_requests += 1
            link.last_request = (lo, hi, lat, to)
            # Accepted with the gateway's interval and latency and the longer timeout: a refusal has
            # never met a Casambi unit, and nRF5's ble_conn_params ends a link whose requests fail.
            to = max(to, link.timeout_asked)
            self.send_l2(link, CID_SIGNAL, struct.pack("<BBHH", 0x13, ident, 2, 0))
            self.update_params(link, lo, hi, lat, to)
        elif code not in (0x01, 0x13) and code % 2 == 0:
            # A request we do not handle: Command Reject, "command not understood".
            self.send_l2(link, CID_SIGNAL, struct.pack("<BBHH", 0x01, ident, 2, 0))

    def _att(self, link: Link, pdu: bytes) -> None:
        op = pdu[0]
        if op == 0x1B and len(pdu) >= 3:
            link.notifications.append(
                (uptime_ms() & 0xFFFFFFFF, struct.unpack_from("<H", pdu, 1)[0], pdu[3:])
            )
        elif op == 0x1D and len(pdu) >= 3:
            link.notifications.append(
                (uptime_ms() & 0xFFFFFFFF, struct.unpack_from("<H", pdu, 1)[0], pdu[3:])
            )
            self.send_l2(link, CID_ATT, b"\x1e")
        elif op == 0x02:
            self.send_l2(link, CID_ATT, struct.pack("<BH", 0x03, 247))
        elif op in (0x04, 0x06, 0x08, 0x0A, 0x0C, 0x0E, 0x10, 0x12, 0x16, 0x18, 0x20):
            # Nothing is served here: every request of the peer finds nothing.
            self.send_l2(link, CID_ATT, struct.pack("<BBHB", 0x01, op, 0, 0x0A))
        elif op in (0x52, 0xD2):
            pass
        else:
            link.att_reply = pdu

    def att_request(self, link: Link, pdu: bytes, want: int, timeout: float = 10.0) -> bytes:
        """The response, or the ATT error response (opcode 01) for this request. Raises LinkLost or
        TimeoutError."""
        link.att_reply = None
        self.send_l2(link, CID_ATT, pdu)

        def answered() -> bool:
            if link.lost:
                raise LinkLost(link.reason)
            r = link.att_reply
            return r is not None and (r[0] == want or (r[0] == 0x01 and len(r) >= 2 and r[1] == pdu[0]))

        if not self.wait(answered, timeout):
            raise TimeoutError(
                f"no ATT answer to 0x{pdu[0]:02x} (ACL credits {self._credits} of {self.acl_buffers}, "
                f"{len(self._acl_queue)} queued, {len(link.notifications)} notifications waiting)"
            )
        assert link.att_reply is not None
        return link.att_reply

    def att_write_command(self, link: Link, handle: int, value: bytes) -> None:
        self.send_l2(link, CID_ATT, struct.pack("<BH", 0x52, handle) + value)
