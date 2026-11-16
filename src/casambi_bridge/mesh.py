"""The Bluetooth session with the Casambi network, in its own thread: scanning, connecting, the
handshake and every packet after it.

The model (the Network passed to begin) is shared with the web server and MQTT. The radio thread
writes unit states into it; anything else reading it holds model_lock.

"""

from __future__ import annotations

import dataclasses
import enum
import struct
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .advert_table import AdvSlot, note_rssi, slot_for
from .casambi_crypto import (
    HEADER_LEN,
    MAC_LEN,
    auth_digest,
    decrypt_and_verify,
    encrypt_then_mac,
    exchange,
    gateway_proof,
    incoming_nonce,
    outgoing_nonce,
    transport_key,
)
from .casambi_model import (
    MAX_STATE,
    Action,
    ControlType,
    Expect,
    LightKind,
    Network,
    apply_sent_state,
    count_controls,
    expect_of,
    is_light,
    light_kind,
    plan_group,
    plan_light,
    plan_scene,
    reached,
)
from .casambi_protocol import (
    AUTH_ANSWER_LEN,
    AUTH_CHAR_UUID,
    GATEWAY_PROOF_AT,
    SERVICE_UUID,
    AuthAnswer,
    KexForm,
    Packet,
    TargetKind,
    UnitReport,
    access_name,
    auth_answer,
    auth_packet,
    data_packet,
    is_casambi,
    is_key_exchange_ack,
    key_exchange_response,
    network_id_from,
    next_origin,
    operation,
    parse_advert,
    parse_device_pubkey,
    parse_first_response,
    parse_unit_states,
)
from .command_journal import JOURNAL_ENTRIES, CommandJournal, JournalEntry, Outcome
from .command_queue import Command, Gone, PendingCommands
from .confirm import CONFIRM_MS, Confirmations, Sent, Settled, Track, fallback_members, is_group, track
from .connect_policy import (
    COOL_MS,
    STABLE_MS,
    Attempt,
    Choice,
    End,
    LinkPolicy,
    NodePolicy,
    UnitSet,
    Via,
    Why,
    backs_off,
    current,
    reason_text,
    settle_done,
)
from .hci import (
    CONN_FAILED_TO_ESTABLISH,
    AdvReport,
    ConnParams,
    Hci,
    HciError,
    HciNoAnswer,
    Link,
    LinkLost,
    format_address,
    parse_address,
    reason_name,
)
from .invocation import (
    BUTTON_EVENT_OP,
    BUTTON_TARGET,
    INPUT_TARGET,
    NOTIFY_INPUT_OP,
    CopyFilter,
    Frame,
    is_client_frame,
    parse_invocations,
)
from .log import describe, logerror, logline, uptime_ms
from .switch_events import Event as SwitchEvent
from .switch_events import Tracker as SwitchTracker
from .timing import elapsed


class Phase(enum.IntEnum):
    Idle = 0
    Scanning = 1
    Connecting = 2
    Handshake = 3
    Settling = 4
    Ready = 5
    Backoff = 6
    Paused = 7


_PHASE_NAMES = {
    Phase.Idle: "idle",
    Phase.Scanning: "scanning",
    Phase.Connecting: "connecting",
    Phase.Handshake: "handshake",
    Phase.Settling: "reading the state burst",
    Phase.Ready: "ready",
    Phase.Backoff: "waiting to retry",
    Phase.Paused: "paused",
}


def phase_name(p: Phase) -> str:
    return _PHASE_NAMES[p]


@dataclass
class ParamRequest:
    """The gateway's last connection parameter request, in Bluetooth units (1.25 ms, events, 10 ms)."""

    interval_min: int = 0
    interval_max: int = 0
    latency: int = 0
    timeout: int = 0


@dataclass
class Stats:
    phase: Phase = Phase.Idle
    attempts: int = 0
    sessions: int = 0
    drops: int = 0
    drops_timeout: int = 0  # by reason: 0x08 supervision timeout
    drops_closed: int = 0  # 0x13 the gateway ended it
    drops_desync: int = 0  # packets failing their MAC
    drops_other: int = 0
    failures: int = 0  # attempts that never reached ready
    gateway_rssi: int = 0  # the network address's last advertisement, 0 before one is heard
    link_rssi: int = 0  # the live connection, 0 while down
    settled_rssi: int = 0  # the link's after the last state burst, 0 unmeasured
    gateway_unit: int = -1  # the unit serving the session, from the handshake; -1 unknown
    via_unit: int = -2  # the attempt's target: a unit's own address, -1 the network's, -2 none
    via_address: str = ""
    via_reason: str = ""
    via_advert_rssi: int = 0
    network_failures: int = 0  # attempts in a row through the network address that failed
    id_is_address: bool = True
    auth_bytes: int = -1
    auth_code: int = -1
    auth_role: int = -1
    auth_proof: int = -1  # 1 matched, 0 did not, -1 none
    node_bytes: int = 0  # the last first read's length; then its fields, never its nonce
    node_version: int = 0
    node_mtu: int = 0
    node_flags: int = 0
    kex_form: KexForm = KexForm.App
    kex_locked: bool = False
    burst_units: int = -1
    burst_online: int = 0
    burst_first_ms: int = -1
    burst_ms: int = 0
    session_ms: int = 0
    valid_rx_age_ms: int = 0
    longest_gap_ms: int = 0
    longest_session_ms: int = 0
    last_reconnect_ms: int = 0
    interval_us: int = 0
    supervision_ms: int = 0
    mtu: int = 0
    packets_in: int = 0
    packets_out: int = 0
    bad_packets: int = 0
    last_write_ms: int = 0
    max_write_ms: int = 0
    switch_packets: int = 0
    switch_frames: int = 0
    switch_copies: int = 0
    client_frames: int = 0
    config_bytes: int = -1
    config_head: int = 0
    confirm: Any = None  # confirm.ConfirmCounts once a session has run
    param_requests: int = 0
    last_request: ParamRequest = field(default_factory=ParamRequest)
    surveying: bool = False
    active_survey: bool = False
    scan_responses_units: int = 0
    scan_responses_other: int = 0
    pending: int = 0
    pending_dropped: int = 0
    last_failure: str = ""
    last_disconnect: str = ""
    # The standby session (docs/radio.md).
    standby_state: str = "off"  # off, waiting, searching, dialling, up
    standby_unit: int = -1  # the unit serving it, -1 none
    standby_rssi: int = 0
    standby_ready_at: int = 0  # millis when it became ready
    standby_session_ms: int = 0
    standby_dials: int = 0
    standby_failures: int = 0
    standby_drops: int = 0
    standby_last: str = ""  # what last happened to it, in words
    standby_dev: int = -1  # the adapter it searches, dials or runs on; -1 while waiting or off
    promotions: int = 0  # times it took over from the main link


@dataclass
class Advertiser:
    address: str
    rssi: int  # smoothed
    unit: int  # -1: the network's payload, or none heard from the network's address
    len: int  # its manufacturer data after the company id
    protocol: int
    network: bool  # at the network's own address
    connectable: bool
    candidate: bool  # the next choice may dial it
    distrusted: bool
    cooling_ms: int  # left of its cool-down, 0 none
    age_ms: int
    scan_responses: int  # in the last survey, when it was active


MAX_ADVERTISERS = 64


@dataclass
class Probe:
    """A link-layer test: dial one address with these parameters, note whether the link formed and
    held, hang up. Bluetooth units: intervals 1.25 ms, timeout 10 ms, scan 0.625 ms."""

    addr: str = ""  # as people read it, most significant byte first
    type: int = 0  # 0 public, 1 random
    interval_min: int = 24
    interval_max: int = 40
    latency: int = 0
    timeout: int = 400
    scan_interval: int = 96
    scan_window: int = 48
    hold_ms: int = 3000
    repeat: int = 1  # 1-50


@dataclass
class ProbeResult:
    id: int = 0  # 0: none asked for since start
    running: bool = False
    done: bool = False
    asked: Probe = field(default_factory=Probe)
    address: str = ""
    connected: bool = False
    held: bool = False
    error: int = 0  # the HCI status when it did not connect, else the disconnect reason if it dropped
    ms: int = 0
    interval: int = 0
    latency: int = 0
    timeout: int = 0
    tries: int = 0
    links: int = 0
    outcomes: str = ""  # one letter a dial: L linked, x never established (0x3e), t timed out, ? other


@dataclass
class Answerer:
    """A device outside the network that answered a scan request in the last active survey."""

    address: str
    type: int  # 0 public, 1 random
    rssi: int
    answers: int
    company: int  # -1 none
    name: str


MAX_ANSWERERS = 12


@dataclass
class Radio:
    sessions: bool = True  # off: the session up ends and only probes run
    standby: bool = True  # off: no standby session is held


@dataclass
class Adapter:
    dev: int = 0
    address: str = ""
    hci_version: int = 0
    manufacturer: int = 0
    acl_mtu: int = 0
    acl_buffers: int = 0
    hci_errors: int = 0  # socket or command failures that reopened the adapter


@dataclass
class Settings:
    """What this build asks of the link, for the debug document."""

    interval_min_ms: float = 0
    interval_max_ms: float = 0
    supervision_ms: int = 0
    mtu: int = 0
    scan_ms: int = 0
    survey_ms: int = 0
    connect_timeout_ms: int = 0
    step_timeout_ms: int = 0
    backoff_max_ms: int = 0


model_lock = threading.RLock()

# --- what this build asks of the link ---------------------------------------------------------
SCAN_MS = 6000
CHOOSE_SCAN_MS = 2000  # long enough for each unit to advertise twice
SCAN_INTERVAL = 96  # 60 ms, and a window as long: nothing else shares this adapter
SCAN_WINDOW = 96
SURVEY_MS = 10000
SURVEY_INTERVAL = 160  # 100 ms with a 30 ms window: beside a live link
SURVEY_WINDOW = 48
CONNECT_TIMEOUT_MS = 8000
STEP_TIMEOUT_MS = 10000
INTERVAL_MIN = 24  # 30 ms
INTERVAL_MAX = 32  # 40 ms
LATENCY = 0
SUPERVISION = 400  # 4 s
MTU = 247
# The official Android app redials about 1 s after any failure, with no limit (docs/protocol.md).
# Indexed by failures in a row, the first failure at 0.
BACKOFF_MS = (1000, 1000, 2000, 5000, 10000, 15000)
RESCAN_AFTER = 3  # failures in a row before an attempt scans first
RSSI_EVERY_MS = 10000
TRIES = 3  # first reads, and writes answered with an ATT error, 0.5 s apart, as casambi-bt's send()
RETRY_MS = 500
# A write is answered in tens of ms. One unanswered this long ends the session rather than going
# again: a second request while the first can still be answered pairs answers with the wrong writes.
WRITE_TIMEOUT_S = 10.0
# Commands from the web and MQTT threads not yet taken by the radio thread, which takes none while
# it connects or hangs up. Past this the oldest goes, as the pending queue does: a newer command for
# the same light replaces an older one anyway.
# The standby: a second session through another unit, held beside the main one (docs/radio.md).
# Right after the main session forms, while the units still advertise readily: beside a session
# that has run a while they advertise about once in 15 s (measured on the host).
STANDBY_AFTER_MS = 1000
STANDBY_SEARCH_MS = 30000  # listening beside the session for another unit's own address
# Beside a session a unit's next advertisement can be 15 s or more away: the controller waits for
# it while the main session carries on (Hci.connect_start), and only the setup after blocks.
STANDBY_CONNECT_WINDOW_MS = 45000
STANDBY_RETRY_MS = (15000, 30000, 60000, 120000, 300000)  # after a search or dial that failed, or a drop
# A unit is not dialled for the standby again this long after it did not answer at all, or after
# two failures in a row of its own (one link in five fails to establish here, by chance).
STANDBY_AVOID_MS = 300000
# The setup once linked blocks the radio thread: it gives up past this, at once when the main link
# drops, and after a moment when a command waits for the main session.
STANDBY_SETUP_MS = 6000
STANDBY_SETUP_YIELD_MS = 1500
SPARE_RETRY_MS = 30000  # a second adapter that failed is opened again after this, as the main one is
# Packets read from the other adapter per pass of the session loop (every 20 ms or less): a state
# burst is a few dozen, and a full-duty scan hears a few hundred advertisements a second.
PUMP_BURST = 64
# What a session is, for the main engine taking over the standby's (promote).
SESSION_FIELDS = (
    "link",
    "vh",
    "cccd",
    "write_with_response",
    "nonce",
    "key",
    "out_counter",
    "in_counter",
    "via_unit",
    "back_at",
    "valid_at",
    "ready_since",
    "last_rssi",
    "bad_in_row",
    "reported",
    "first_report_ms",
    "report_at",
    "burst_ms_",
    "logged_mac",
    "logged_config",
    "logged_client",
    "logged_stream",
    "logged_replay",
    "logged_requests",
    "node_log_lines",
)
SESSION_STATS = (
    "gateway_unit",
    "via_unit",
    "via_address",
    "via_advert_rssi",
    "auth_bytes",
    "auth_code",
    "auth_role",
    "auth_proof",
    "node_bytes",
    "node_version",
    "node_mtu",
    "node_flags",
    "burst_units",
    "burst_online",
    "burst_first_ms",
    "burst_ms",
    "interval_us",
    "supervision_ms",
    "mtu",
    "link_rssi",
    "settled_rssi",
    "longest_gap_ms",
    "param_requests",
    "last_request",
)
HANDOFF_COMMANDS = 256
# Packets kept while waiting for the authentication answer: a gateway may send unit states (and
# anything else) first. Read once the answer has proved the gateway.
EARLY_PACKETS = 64
SLOW_WRITE_MS = 300
SLOW_CONFIRM_MS = 500  # ten times the 54 ms a field echo took (casambi-bt-hass#41)
FRAME_LINES = 16
FRAME_WINDOW_MS = 10000
DESYNC_AFTER = 8  # packets in a row failing their MAC: the keys no longer match
NODE_LOG_LINES = 5
LOOP_STUCK_MS = 120000
NO_UNIT = -2

CHAR_UUID_LE = bytes(reversed(uuid.UUID(AUTH_CHAR_UUID).bytes))  # ATT carries UUIDs little-endian
CONN_PARAMS = ConnParams(INTERVAL_MIN, INTERVAL_MAX, LATENCY, SUPERVISION, SCAN_INTERVAL, SCAN_WINDOW)


def millis() -> int:
    return uptime_ms() & 0xFFFFFFFF


def age_ms(now: int, then: int) -> int:
    """now - then on the 32-bit clock. A stamp another thread wrote after `now` was read is 0, not a
    wrap to 49 days."""
    d = (now - then) & 0xFFFFFFFF
    return 0 if d >= 0x80000000 else d


# The journal outlives the engine: a command refused before any network is loaded still gets a
# ticket, and the ticket reads as refused.
_journal_lock = threading.Lock()
_journal = CommandJournal()
_tickets = 0


# Switch and input events (switch_events.py): fed by the radio thread, after the copy filter the
# main session and the standby share; read by the web and MQTT.
SWITCH_RECENT = 16
_switch_tracker = SwitchTracker()
_switch_lock = threading.Lock()
_switch_recent: deque[SwitchEvent] = deque(maxlen=SWITCH_RECENT)
_switch_listener: Callable[[SwitchEvent], None] | None = None


def _note_switch(f: Frame, at: int) -> None:
    ev = _switch_tracker.feed(f, at)
    if ev is None:
        return
    with _switch_lock:
        _switch_recent.append(ev)
    held = f", held {ev.held_ms} ms" if ev.held_ms >= 0 else ""
    logline("mesh", f"unit {ev.unit} {ev.kind} {ev.index + 1}: {ev.type}{held}")
    listener = _switch_listener
    if listener is not None:
        try:
            listener(ev)
        except Exception as e:  # a listener's fault never stops the radio
            logerror("mesh", f"switch event listener failed: {describe(e)}")


def set_switch_listener(fn: Callable[[SwitchEvent], None] | None) -> None:
    """Called on the radio thread for each event: it must not block."""
    global _switch_listener
    _switch_listener = fn


def switch_events() -> list[SwitchEvent]:
    """The last SWITCH_RECENT events, oldest first."""
    with _switch_lock:
        return [dataclasses.replace(e) for e in _switch_recent]


def _next_ticket() -> int:
    global _tickets
    with _journal_lock:
        _tickets = (_tickets + 1) & 0xFFFFFFFF or 1
        return _tickets


def form_name(f: KexForm) -> str:
    return "app form" if f == KexForm.App else "casambi-bt form"


def form_bytes(f: KexForm) -> str:
    return "the app's form (67 bytes)" if f == KexForm.App else "casambi-bt's form (66 bytes)"


class _Fail(Exception):
    """An attempt ended; the text is already logged and recorded."""


class _StandbyAbort(Exception):
    """The standby's setup gave way to the main session: no fault of the unit dialled."""


class _Engine:
    def __init__(self, network: Network, address: str, role: str = "") -> None:
        self.role = role  # "standby " for the standby's engine: its lines say so, and are not faults
        self.net = network
        self.address = address.lower()
        self.hci = Hci(0)
        self.hci.on_wait = self.beat
        self.stats_lock = threading.Lock()
        self.s = Stats()
        self.adv: list[AdvSlot] = [AdvSlot() for _ in range(MAX_ADVERTISERS)]
        self.answer_slots: dict[str, Answerer] = {}
        self.net_id = bytes.fromhex(self.address.replace(":", ""))  # as advertisements carry it
        self.id_news = False
        self.id_logged = False
        self.nodes = NodePolicy()
        self.policy = LinkPolicy()
        self.pending = PendingCommands()
        self.confirm = Confirmations()
        self.journal_lock = _journal_lock
        self.journal = _journal
        self.handoff_lock = threading.Lock()
        self.handoff: deque[Command] = deque()
        self.touch = [0] * max(1, len(network.units))
        self.scene_seq = 0
        self.copies = CopyFilter()
        self.changed = 0
        self.heartbeat = millis()
        # Requests from other threads.
        self.pause_flag = threading.Event()
        self.reconnect_flag = threading.Event()
        self.survey_flag = threading.Event()
        self.survey_active = False
        self.probe_waiting = threading.Event()
        self.refresh = False
        self.sessions_on = True
        self.probe_res = ProbeResult()
        self.probe_ids = 0
        self.ready_flag = False
        self.settling_flag = False
        # The attempt in progress.
        self.link: Link | None = None
        self.vh = 0  # the Casambi characteristic's value handle
        self.cccd = 0  # its notification descriptor
        self.write_with_response = True
        self.nonce = b""
        self.key = b""
        self.out_counter = 0
        self.in_counter = 0
        self.origin = 1
        self.reply_written = False
        self.never_linked = False
        self.kex_why = ""
        self.failed_end: End | None = None  # what ended the session, when a step failed on it
        self.why = ""
        self.via_unit = NO_UNIT
        self.timed_out = False
        self.lasting = False
        self.failures_in_row = 0
        self.bad_in_row = 0
        self.back_at = 0
        self.reported = 0
        self.first_report_ms = -1
        self.report_at = 0
        self.burst_ms_ = 0
        self.last_burst = -1
        self.ready_since = 0
        self.valid_at = 0
        self.dropped_at = 0
        self.was_dropped = False
        self.last_rssi = 0
        self.scanned = False
        self.surveying = False
        self.survey_until = 0
        self.survey_asks = False
        self.logged_mac = self.logged_config = self.logged_client = self.logged_stream = False
        self.logged_replay = False
        self.node_log_lines = 0
        self.frame_lines = 0
        self.frame_window_at = 0
        self.frames_unlogged = 0
        self.logged_requests = 0
        self.logged_dropped = 0
        self.adapters: dict[int, Adapter] = {}  # by HCI index, as last opened
        lights = UnitSet()
        for u in network.units:
            if is_light(network, u.device_id, -1):
                lights.add(u.device_id)
        self.nodes.set_lights(lights)
        self.pending.observe(self.on_pending_gone)
        self.confirm.observe(self.on_settled)
        self.standby_on = True
        self.failover_flag = threading.Event()
        self.standby: _Standby | None = None if role else _Standby(self)
        self.thread = threading.Thread(target=self.run, name="mesh", daemon=True)

    # ------------------------------------------------------------------ bookkeeping

    def set_phase(self, p: Phase) -> None:
        with self.stats_lock:
            self.s.phase = p

    def fail(self, text: str) -> None:
        if self.reply_written and not self.policy.locked():
            text += f" ({form_name(self.policy.form())})"
        self.why = text
        if self.via_unit >= 0:
            full = f"via unit {self.via_unit}'s own address: {text}"
        elif self.via_unit == -1:
            full = f"via the network address: {text}"
        else:
            full = text
        with self.stats_lock:
            self.s.last_failure = full
            self.s.failures += 1
        (logline if self.role else logerror)("mesh", f"{self.role}attempt failed: {full}")
        raise _Fail(full)

    def fail_after_reply(self, why: str, what: str) -> None:
        self.kex_why = "link dropped" if self.link is not None and self.link.lost else why
        self.fail(what)

    def beat(self) -> None:
        self.heartbeat = millis()

    def next_ticket(self) -> int:
        return _next_ticket()

    def journal_finish(self, ticket: int, o: Outcome) -> None:
        with self.journal_lock:
            self.journal.finish(ticket, o, millis())

    def on_pending_gone(self, c: Command, why: Gone) -> None:
        o = {Gone.Superseded: Outcome.Superseded, Gone.Expired: Outcome.Expired}.get(why, Outcome.Overflow)
        self.journal_finish(c.ticket, o)

    @staticmethod
    def reached_of(s: Sent) -> int:
        gone = bin(s.expect | s.replaced).count("1")
        return max(0, s.tracked - gone)

    def on_settled(self, s: Sent, how: Settled, latency: int) -> None:
        with self.journal_lock:
            if how == Settled.Confirmed:
                self.journal.confirmed(s.cmd.ticket, millis(), latency)
            else:
                self.journal.replaced(s.cmd.ticket, millis(), self.reached_of(s))

    # ------------------------------------------------------------------ commands in

    def take(self, c: Command) -> None:
        net = self.net
        named = 0
        if c.kind == Command.Kind.All:
            named = net.members(-1)
        elif c.kind == Command.Kind.Group:
            g = net.group_index(c.id)
            if g >= 0:
                named = net.members(g)
        elif c.kind == Command.Kind.Light:
            i = net.unit_index(c.id)
            if i >= 0:
                named = 1 << i

        def names(uid: int) -> bool:
            i = net.unit_index(uid)
            return i >= 0 and bool(named >> i & 1)

        seq = self.pending.push(c, names)
        if c.kind == Command.Kind.Scene:
            self.scene_seq = seq
        for i in range(len(net.units)):
            if named >> i & 1:
                self.touch[i] = seq

    def take_for_unit(self, index: int, group: Command) -> int:
        """What Home Assistant would have sent units[index] for a group command: one per channel."""
        net = self.net
        t = net.type_of(net.units[index])
        if t is None:
            return 0
        channels = count_controls(t, ControlType.Dimmer) if light_kind(t) == LightKind.Channels else 0
        n = 0
        for ch in range(0 if channels else -1, channels):
            c = dataclasses.replace(
                group,
                kind=Command.Kind.Light,
                id=net.units[index].device_id,
                parent=group.ticket,
                source=Command.Source.Fallback,
                channel=ch,
                ticket=self.next_ticket(),
            )
            with self.journal_lock:
                self.journal.received(c, c.at_ms)
            self.take(c)
            n += 1
        return n

    def absorb_commands(self) -> None:
        while True:
            with self.handoff_lock:
                if not self.handoff:
                    break
                c = self.handoff.popleft()
            self.take(c)
        # An outage must not leave a ticket held for as long as it lasts.
        if not self.ready_flag and not self.settling_flag:
            self.pending.prune(millis())
        dropped = self.pending.dropped()
        with self.stats_lock:
            self.s.pending = self.pending.count()
            self.s.pending_dropped = dropped
        if dropped != self.logged_dropped:
            logerror("mesh", f"{dropped - self.logged_dropped} held commands expired or were pushed out")
            self.logged_dropped = dropped

    def interrupted(self) -> bool:
        return self.pause_flag.is_set() or self.reconnect_flag.is_set() or self.probe_waiting.is_set()

    def idle(self, ms: int) -> None:
        """Waits, keeping the radio, the command queue and the stop requests alive."""
        end = time.monotonic() + ms / 1000
        while time.monotonic() < end and not self.interrupted():
            self.beat()
            self.absorb_commands()
            if self.hci.sock is not None:
                self.hci.pump(0.05)
            else:
                time.sleep(0.05)

    def rest(self, ms: int) -> None:
        """Waits with the adapter closed: held commands still expire, and a pause still ends it."""
        end = time.monotonic() + ms / 1000
        while time.monotonic() < end and not self.pause_flag.is_set():
            self.beat()
            self.absorb_commands()
            time.sleep(0.1)

    def adapter_failed(self, e: Exception, doing: str) -> None:
        self.adapter_error(self.hci)
        logerror("mesh", f"the adapter failed {doing}: {e}; reopening it")
        self.hci.close()

    def adapter_opened(self, h: Hci) -> None:
        with self.stats_lock:
            errors = self.adapters[h.dev].hci_errors if h.dev in self.adapters else 0
            # A replugged adapter's count goes with it to the index it came back under.
            for dev in [d for d, a in self.adapters.items() if d != h.dev and a.address == h.address]:
                errors += self.adapters.pop(dev).hci_errors
            self.adapters[h.dev] = Adapter(
                h.dev, h.address, h.hci_version, h.manufacturer, h.acl_mtu, h.acl_buffers, errors
            )
        logline(
            "mesh",
            f"adapter hci{h.dev} {h.address}: HCI version {h.hci_version}, manufacturer {h.manufacturer}, "
            f"ACL {h.acl_mtu} bytes x {h.acl_buffers}",
        )

    def adapter_error(self, h: Hci) -> None:
        with self.stats_lock:
            self.adapters.setdefault(h.dev, Adapter(h.dev)).hci_errors += 1

    def adapter_of(self, dev: int) -> Adapter:
        with self.stats_lock:
            return dataclasses.replace(self.adapters.get(dev) or Adapter(dev))

    # ------------------------------------------------------------------ advertisements

    def on_adv(self, r: AdvReport) -> None:
        exact = r.address == self.address
        md = r.manufacturer_data()
        now = millis()
        if r.scan_response and self.survey_asks:
            self.note_answer(r, exact, md)
        if not exact and not is_casambi(md):
            return
        with self.stats_lock:
            nid = network_id_from(md)
            # From the configured address only: another device can repeat the payload (casambi-bt-hass#53).
            if exact and nid is not None and nid != self.net_id:
                self.net_id = nid
                self.s.id_is_address = nid == bytes.fromhex(self.address.replace(":", ""))
                self.id_news = True
            info = parse_advert(md, self.net_id)
            if info is None and not exact:
                return
            slot = slot_for(self.adv, r.address, now)
            if slot is None:
                return
            if r.scan_response:
                slot.seen = now
                return
            note_rssi(slot, r.rssi, now)
            slot.addr = parse_address(r.address)
            slot.addr_type = r.address_type
            slot.unit = info.unit if info is not None else -1
            slot.len = info.len if info is not None else 0
            slot.protocol = info.protocol if info is not None else 0
            slot.network = exact
            slot.connectable = r.connectable
            if exact:
                self.s.gateway_rssi = r.rssi

    def note_answer(self, r: AdvReport, exact: bool, md: bytes) -> None:
        with self.stats_lock:
            for slot in self.adv:
                if slot.used and slot.text == r.address:
                    slot.scan_responses += 1
                    self.s.scan_responses_units += 1
                    return
            self.s.scan_responses_other += 1
            a = self.answer_slots.get(r.address)
            if a is None:
                if len(self.answer_slots) >= MAX_ANSWERERS:
                    return
                a = Answerer(r.address, r.address_type, r.rssi, 0, -1, "")
                self.answer_slots[r.address] = a
            a.answers += 1
            a.rssi = r.rssi
            if len(md) >= 2:
                a.company = md[0] | md[1] << 8
            name = r.local_name()
            if name:
                a.name = name[:23]

    def ask_for_answers(self, active: bool) -> None:
        self.survey_asks = active
        with self.stats_lock:
            self.s.active_survey = active
            if not active:
                return
            self.s.scan_responses_units = 0
            self.s.scan_responses_other = 0
            for slot in self.adv:
                slot.scan_responses = 0
            self.answer_slots.clear()

    def log_answers(self) -> None:
        if not self.survey_asks:
            return
        self.survey_asks = False
        connectable = answered = others = 0
        who = []
        with self.stats_lock:
            for a in self.adv:
                if not a.used:
                    continue
                if not a.connectable:
                    others += 1
                    continue
                connectable += 1
                if a.scan_responses:
                    answered += 1
                    who.append(f"network({a.rssi} dBm)" if a.network else f"{a.unit}({a.rssi} dBm)")
            units, other = self.s.scan_responses_units, self.s.scan_responses_other
        logline(
            "mesh",
            f"scan requests: {answered} of {connectable} connectable network advertisers answered ({units} answers; "
            f"{others} not connectable); other devices {other} answers",
        )
        if who:
            logline("mesh", "answered: " + " ".join(who))

    def note_network_id(self) -> None:
        with self.stats_lock:
            news = self.id_news and not self.s.id_is_address
            self.id_news = False
            nid = self.net_id
        if not news or self.id_logged:
            return
        self.id_logged = True
        logline(
            "mesh",
            f"the network advertises id {nid.hex(':')}, not its address: units matched on the advertised id",
        )

    def scan(self, full: bool, active: bool) -> None:
        """full: listen the whole 6 s, so the page lists every advertiser. Otherwise until something
        can be dialled. active: ask every advertiser for its scan response."""
        self.set_phase(Phase.Scanning)
        if full:
            self.ask_for_answers(active)
        try:
            self.hci.scan_start(active and full, SCAN_INTERVAL, SCAN_WINDOW)
        except HciNoAnswer:
            raise
        except HciError as e:
            self.fail(f"the scan would not start: {e}")
        if full:
            logline(
                "mesh",
                f"listening for every advertiser for {SCAN_MS // 1000}s"
                + (", asking each for its scan response" if active else ""),
            )
        self.scanned = True
        start = millis()
        try:
            while not self.pause_flag.is_set() and not elapsed(millis(), start, SCAN_MS):
                self.beat()
                self.absorb_commands()
                self.hci.pump(0.05)
                if full:
                    continue
                now = millis()
                with self.stats_lock:
                    enough = elapsed(now, start, CHOOSE_SCAN_MS) and self.nodes.choose(self.adv, now).any
                if enough:
                    break
        finally:
            self.hci.scan_stop()
        self.log_answers()
        self.note_network_id()

    # ------------------------------------------------------------------ the attempt

    def choose_target(self) -> Choice:
        now = millis()
        with self.stats_lock:
            c = self.nodes.choose(self.adv, now)
            self.nodes.dial(c)
            # This dial answers the page's Connect via; its flag must not end it at the settle.
            if c.why == Why.Asked:
                self.reconnect_flag.clear()
            nodes_heard = sum(1 for a in self.adv if current(a, now) and not a.network and a.unit >= 0)
            network_heard = any(current(a, now) and a.network for a in self.adv)
            address = format_address(c.via.addr) if c.any else ""
            reason = reason_text(c)
            self.s.via_unit = c.via.unit if c.any else NO_UNIT
            self.s.via_address = address
            self.s.via_reason = reason
            self.s.via_advert_rssi = c.rssi
        self.via_unit = c.via.unit if c.any else NO_UNIT
        if not c.any:
            self.fail(
                f"nothing usable heard in a {SCAN_MS // 1000}s scan ({nodes_heard} node adverts, network address "
                f"{'heard' if network_heard else 'not heard'})"
            )
        signal = f"{c.rssi} dBm" if c.rssi else "no advert"
        if c.via.unit < 0:
            logline("mesh", f"chose the network address {address} ({signal}): {reason}")
        else:
            logline("mesh", f"chose unit {c.via.unit}'s own address {address} ({signal}, {reason})")
        return c

    def read_conn_info(self) -> bool:
        link = self.link
        if link is None:
            return False
        interval, timeout = link.interval * 1250, link.timeout * 10
        with self.stats_lock:
            changed = interval != self.s.interval_us or timeout != self.s.supervision_ms
            self.s.interval_us = interval
            self.s.supervision_ms = timeout
            self.s.mtu = link.mtu
        return changed

    def connect(self, via: Via, timeout_ms: int = CONNECT_TIMEOUT_MS) -> None:
        self.set_phase(Phase.Connecting)
        with self.stats_lock:
            self.s.attempts += 1
        address = format_address(via.addr)
        start = millis()
        link, status = self.hci.connect(address, via.type, CONN_PARAMS, timeout_ms / 1000)
        if link is None:
            self.never_linked = status in (CONN_FAILED_TO_ESTABLISH, -1)
            what = "no answer in time" if status == -1 else reason_name(status)
            self.fail(f"connect failed (0x{status & 0xFF:02x}) after {age_ms(millis(), start)}ms: {what}")
        assert link is not None
        self.linked(link)

    def linked(self, link: Link) -> None:
        """A link the controller reports formed: the service and characteristic found on it."""
        self.set_phase(Phase.Connecting)
        self.link = link
        try:
            self.discover()
        except LinkLost as e:
            # A link that never carried a packet drops with 0x3e within a few intervals.
            self.never_linked = e.reason == CONN_FAILED_TO_ESTABLISH
            self.fail(
                f"the link dropped during service discovery (0x{e.reason:02x}): {reason_name(e.reason)}"
            )
        except TimeoutError as e:
            self.fail(f"service discovery: {e}")
        self.read_conn_info()

    def discover(self) -> None:
        """MTU, then the Casambi characteristic and its CCCD, found afresh each time: their handles
        differ between units ("Handle: 8" in casambi-bt-hass#41, "Handle: 9" in #94). Looked for in
        service 0xFE4D first and then, as the firmware did, across every handle."""
        link, hci = self.link, self.hci
        assert link is not None
        r = hci.att_request(link, struct.pack("<BH", 0x02, MTU), 0x03)
        if r[0] == 0x03 and len(r) >= 3:
            link.mtu = max(23, min(MTU, struct.unpack_from("<H", r, 1)[0]))
        svc = self.find_service()
        chars = self.find_chars(*svc) if svc is not None else []
        last = svc[1] if svc is not None else 0xFFFF
        if not any(c[3] == CHAR_UUID_LE for c in chars):
            chars, last = self.find_chars(1, 0xFFFF), 0xFFFF
            if svc is not None and any(c[3] == CHAR_UUID_LE for c in chars):
                logline("mesh", "the Casambi characteristic is outside service 0xFE4D")
        for k, (_dh, props, vh, uu) in enumerate(chars):
            if uu != CHAR_UUID_LE:
                continue
            end = chars[k + 1][0] - 1 if k + 1 < len(chars) else last
            cccd = self.find_cccd(vh + 1, end) if vh + 1 <= end else 0
            if not cccd:
                self.fail("the Casambi characteristic has no notification descriptor")
            self.vh, self.cccd = vh, cccd
            self.write_with_response = bool(props & 0x08)
            return
        if svc is None:
            self.fail("connected, but the gateway has no Casambi service")
        self.fail("connected, but the gateway has no Casambi characteristic")

    def find_service(self) -> tuple[int, int] | None:
        """The handle range of service 0xFE4D. A reply too short for its own entry length ends the
        search: the peer's lengths are never trusted to index with."""
        link, hci = self.link, self.hci
        assert link is not None
        start = 1
        while start <= 0xFFFF:
            r = hci.att_request(link, struct.pack("<BHHH", 0x10, start, 0xFFFF, 0x2800), 0x11)
            if r[0] != 0x11 or len(r) < 2 or r[1] < 6:
                return None
            n, top = r[1], start - 1
            for i in range(2, len(r) - n + 1, n):
                first, end = struct.unpack_from("<HH", r, i)
                if r[i + 4 : i + n] == struct.pack("<H", SERVICE_UUID):
                    return first, end
                top = max(top, end)
            if top < start or top >= 0xFFFF:
                return None
            start = top + 1
        return None

    def find_chars(self, lo: int, hi: int) -> list[tuple[int, int, int, bytes]]:
        """(declaration handle, properties, value handle, UUID as ATT carries it) of each
        characteristic declared between lo and hi."""
        link, hci = self.link, self.hci
        assert link is not None
        chars: list[tuple[int, int, int, bytes]] = []
        start = lo
        while start <= hi:
            r = hci.att_request(link, struct.pack("<BHHH", 0x08, start, hi, 0x2803), 0x09)
            if r[0] != 0x09 or len(r) < 2 or r[1] < 7:
                break
            n, top = r[1], start - 1
            for i in range(2, len(r) - n + 1, n):
                dh, props, vh = struct.unpack_from("<HBH", r, i)
                chars.append((dh, props, vh, bytes(r[i + 5 : i + n])))
                top = max(top, dh)
            if top < start or top >= hi:
                break
            start = top + 1
        return chars

    def find_cccd(self, first: int, last: int) -> int:
        """The characteristic's notification descriptor, across every page of the answer and both
        UUID formats; 0 when there is none before the next declaration."""
        link, hci = self.link, self.hci
        assert link is not None
        start = first
        while start <= last:
            r = hci.att_request(link, struct.pack("<BHH", 0x04, start, last), 0x05)
            if r[0] != 0x05 or len(r) < 2 or r[1] not in (1, 2):
                return 0
            size = 4 if r[1] == 1 else 18
            top = start - 1
            for i in range(2, len(r) - size + 1, size):
                h = struct.unpack_from("<H", r, i)[0]
                top = max(top, h)
                if size == 4:
                    u16 = struct.unpack_from("<H", r, i + 2)[0]
                    if u16 == 0x2902:
                        return h
                    if u16 in (0x2800, 0x2801, 0x2803):
                        return 0
            if top < start or top >= last:
                return 0
            start = top + 1
        return 0

    def write(self, data: bytes, timed: bool = False) -> bool:
        """With a response: tried again only when the gateway answers with an ATT error. One left
        unanswered for WRITE_TIMEOUT_S fails, and the session with it."""
        link = self.link
        assert link is not None
        for i in range(TRIES):
            if link.lost:
                return False
            if i:
                self.beat()
                time.sleep(RETRY_MS / 1000)
            start = millis()
            answered = True
            try:
                if self.write_with_response:
                    r = self.hci.att_request(
                        link, struct.pack("<BH", 0x12, self.vh) + data, 0x13, WRITE_TIMEOUT_S
                    )
                    ok = r[0] == 0x13
                else:
                    self.hci.att_write_command(link, self.vh, data)
                    self.hci.pump(0)
                    ok = True
            except LinkLost:
                ok = False
            except TimeoutError:
                ok = answered = False
            if timed:
                self.note_write(age_ms(millis(), start))
            if ok:
                return True
            if not answered:
                return False
        return False

    def note_write(self, ms: int) -> None:
        with self.stats_lock:
            self.s.last_write_ms = ms
            self.s.max_write_ms = max(self.s.max_write_ms, ms)
        if ms > SLOW_WRITE_MS:
            logline("mesh", f"write took {ms} ms")

    def wait_rx(self, timeout_ms: int = STEP_TIMEOUT_MS) -> tuple[int, bytes] | None:
        link = self.link
        assert link is not None
        end = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < end and not self.pause_flag.is_set():
            while link.notifications:
                at, h, v = link.notifications.popleft()
                if h == self.vh:
                    return at, v
            if link.lost:
                return None
            self.beat()
            self.hci.pump(0.05)
        return None

    def handshake(self) -> End:
        """Refused when the network denied the key; raises _Fail otherwise when it went wrong."""
        self.set_phase(Phase.Handshake)
        link, hci, net = self.link, self.hci, self.net
        assert link is not None
        # The last answer stays shown until the next one is due: a refusal or a proof that did not
        # match is otherwise gone before anyone can read it.
        with self.stats_lock:
            self.s.auth_bytes = self.s.auth_code = self.s.auth_role = self.s.auth_proof = -1
        start = millis()
        first = b""
        reads = 0
        try:
            while not first and reads < TRIES and not link.lost and not self.pause_flag.is_set():
                if reads:
                    self.idle(RETRY_MS)
                reads += 1
                r = hci.att_request(link, struct.pack("<BH", 0x0A, self.vh), 0x0B, 5.0)
                if r[0] == 0x0B:
                    first = bytes(r[1:])
        except LinkLost as e:
            self.fail(f"the link dropped before the first read (0x{e.reason:02x}): {reason_name(e.reason)}")
        except TimeoutError:
            pass
        if not first:
            self.fail(f"the first read of the gateway returned nothing ({reads} tries)")
        if reads > 1:
            logline("mesh", f"the first read answered on try {reads}")
        info = parse_first_response(first, net.protocol)
        if info is None:
            self.fail(
                f"unexpected first answer: {first[0]:02x} {first[1] if len(first) > 1 else 0:02x}, "
                f"{len(first)} bytes (protocol {net.protocol} expected)"
            )
        assert info is not None
        self.nonce = bytes(info.nonce)
        with self.stats_lock:
            self.s.gateway_unit = info.unit
            self.s.node_bytes = min(len(first), 255)
            self.s.node_version = first[1]
            self.s.node_mtu = info.mtu
            self.s.node_flags = info.flags
            advertised = self.nodes.target().unit
            mismatch = self.nodes.on_node_info(info.unit)
        if mismatch:
            logline(
                "mesh",
                f"unit {advertised}'s advertisement led to unit {info.unit}: not trusted again this run",
            )
        try:
            r = hci.att_request(link, struct.pack("<BHH", 0x12, self.cccd, 1), 0x13, 5.0)
        except (LinkLost, TimeoutError):
            r = b"\x01"
        if r[0] != 0x13:
            self.fail("subscribing to the gateway's notifications")

        got = self.wait_rx()
        if got is None:
            self.fail("the gateway sent no public key")
        assert got is not None
        peer = parse_device_pubkey(got[1])
        if peer is None:
            self.fail(
                f"expected the gateway's public key, got type {got[1][:1].hex() or '--'}, {len(got[1])} bytes"
            )
        assert peer is not None
        exchanged = exchange(peer[0], peer[1])
        if exchanged is None:
            self.fail("ECDH with the gateway's key failed")
        assert exchanged is not None
        ox, oy, shared = exchanged
        self.key = transport_key(shared)
        # Not casambi-bt's 66 bytes alone: the official app's 67 first, falling back (connect_policy).
        form = self.policy.form()
        answer = key_exchange_response(ox, oy, form)
        # Set before the write: a unit that refuses the bytes may fail the write itself.
        self.reply_written = True
        if not self.write(answer):
            self.fail_after_reply("the write failed", "writing our public key")
        got = self.wait_rx()
        if got is None:
            self.fail_after_reply("no answer", "the gateway did not answer the key exchange")
        assert got is not None
        if not is_key_exchange_ack(got[1]):
            self.kex_why = "refused"
            self.fail(
                f"the gateway refused the key exchange: type {got[1][:1].hex() or '--'}, {len(got[1])} bytes"
            )

        digest = auth_digest(net.key, self.nonce, self.key)
        packet = auth_packet(net.key_id, digest)
        sealed = encrypt_then_mac(self.key, outgoing_nonce(self.nonce, 1), packet)
        if sealed is None or not self.write(sealed):
            self.fail_after_reply("the write failed", "writing the authentication")
        got = self.wait_rx()
        if got is None:
            self.fail_after_reply("no answer", "the gateway did not answer the authentication")
        assert got is not None
        at, rx = got
        body = self.open_answer(rx)
        # The app reads a 06 here as unit state, never as the answer. Whatever verifies and is not
        # the answer is kept and read after it, once the answer has proved the gateway.
        early: list[tuple[int, bytes]] = []
        while body is not None and body[:1] != b"\x05" and len(early) < EARLY_PACKETS:
            early.append((at, rx))
            got = self.wait_rx()
            if got is None:
                self.fail_after_reply(
                    "no answer",
                    f"no authentication answer after {len(early)} other packets (first type "
                    f"{(self.open_answer(early[0][1]) or b'')[:1].hex() or '--'})",
                )
            assert got is not None
            at, rx = got
            body = self.open_answer(rx)
        answered = millis()
        # The MAC is keyed on the session key alone, so it verifies whatever network key was sent;
        # the body says whether the key was taken (role 0 is not) and proves the gateway knows it.
        if body is None:
            self.fail_after_reply("the answer did not verify", "the authentication answer did not verify")
        assert body is not None
        verdict, role = auth_answer(body)
        proof = -1
        if verdict == AuthAnswer.Accepted and len(body) >= GATEWAY_PROOF_AT + 32:
            expected = gateway_proof(net.key, answer[1:65], self.key)
            proof = 1 if expected == body[GATEWAY_PROOF_AT : GATEWAY_PROOF_AT + 32] else 0
        with self.stats_lock:
            self.s.auth_bytes = len(body)
            self.s.auth_code = body[0] if body else -1
            self.s.auth_role = role
            self.s.auth_proof = proof
        ask_cloud = self.policy.on_auth(verdict)
        if verdict == AuthAnswer.Refused:
            self.kex_why = "refused the key"
            if ask_cloud and not self.refresh:
                self.refresh = True
                logline(
                    "mesh", f"the network refused key {net.key_id} twice: asking the cloud for the network"
                )
            try:
                self.fail(
                    f"the network denied key {net.key_id} access: the stored network may be out of date"
                )
            except _Fail:
                return End.Refused
        code = f"{body[0]:02x}" if body else "--"
        # The official Android app 3.21.1 ends a session whose gateway cannot prove it holds the
        # network key, and so does this: without the proof, any device that runs the key exchange
        # would be taken for the network. A real gateway's answer proved it from this host's adapter.
        if verdict != AuthAnswer.Accepted:
            self.kex_why = "unexpected authentication answer"
            self.fail(f"unexpected authentication answer {code}, {len(body)} bytes")
        if proof == -1:
            self.kex_why = "no gateway proof"
            self.fail(f"the gateway's answer carries no proof of the network key ({len(body)} bytes)")
        if proof == 0:
            self.kex_why = "gateway proof mismatched"
            self.fail("the gateway's proof of the network key did not match")
        self.refresh = False
        if len(body) != AUTH_ANSWER_LEN:
            logline("mesh", f"authentication answer of {len(body)} bytes, {AUTH_ANSWER_LEN} expected")
        self.out_counter = 2
        self.in_counter = struct.unpack_from("<I", rx)[0]
        self.logged_replay = False
        self.back_at = answered
        self.valid_at = at
        self.bad_in_row = 0
        self.reported = 0
        self.first_report_ms = -1
        self.logged_mac = self.logged_config = self.logged_client = self.logged_stream = False
        self.node_log_lines = 0
        with self.stats_lock:
            self.s.longest_gap_ms = 0
        if early:
            self.take_early(early)
        access = f", access {access_name(role) or 'unknown role'}, gateway proof matched"
        logline(
            "mesh",
            f"{self.role}handshake with unit {info.unit} in {age_ms(answered, start)}ms: version byte {first[1]:02x}, key exchange: "
            f"{form_name(form)}, authentication answer {code}, {len(body)} bytes{access}",
        )
        return End.Failed

    def open_answer(self, rx: bytes) -> bytes | None:
        if len(rx) < HEADER_LEN + MAC_LEN:
            return None
        return decrypt_and_verify(self.key, incoming_nonce(self.nonce, rx[:4]), rx)

    def take_early(self, early: list[tuple[int, bytes]]) -> None:
        """Packets that came before the authentication answer, read as the session's first: their
        counters are below the answer's, so the replay check starts below them (at -1 for a first
        counter of 0, never a wrap to the top that would refuse every packet after)."""
        answer_counter, answer_at = self.in_counter, self.valid_at
        self.in_counter = struct.unpack_from("<I", early[0][1])[0] - 1
        self.valid_at = early[0][0]
        for at, rx in early:
            self.handle(at, rx)
        self.in_counter = max(self.in_counter, answer_counter)
        self.valid_at = answer_at
        logline("mesh", f"{len(early)} packets came before the authentication answer")

    # ------------------------------------------------------------------ operations

    def send(self, a: Action) -> bool:
        op = operation(self.origin, a.op, a.target, bytes(a.payload[: a.len]))
        if not op:
            return False
        sealed = encrypt_then_mac(
            self.key, outgoing_nonce(self.nonce, self.out_counter), data_packet(self.out_counter, op)
        )
        if sealed is None or not self.write(sealed, True):
            return False
        self.out_counter += 1
        # Not casambi-bt's per-session count: the app reads origin >> 8 as the sender (rankjie fork).
        self.origin = next_origin(self.origin)
        with self.stats_lock:
            self.s.packets_out += 1
        return True

    @staticmethod
    def command_text(c: Command) -> tuple[str, str]:
        """("unit 3 channel 2", "group 3" or "All lights"; "on at 128", "on" or "off")."""
        if c.kind == Command.Kind.All:
            target = "All lights"
        elif c.kind == Command.Kind.Group:
            target = f"group {c.id}"
        elif c.channel >= 0:
            target = f"unit {c.id} channel {c.channel + 1}"
        else:
            target = f"unit {c.id}"
        if c.light.on and c.light.brightness >= 0:
            state = f"on at {c.light.brightness}"
        else:
            state = "on" if c.light.on else "off"
        return target, state

    def mark_unconfirmed(self, units: int) -> None:
        if not units:
            return
        with model_lock:
            for i, u in enumerate(self.net.units):
                if units >> i & 1:
                    u.unconfirmed = True

    def unit_list(self, units: int) -> str:
        ids = [str(u.device_id) for i, u in enumerate(self.net.units) if units >> i & 1]
        text = ("unit " if len(ids) == 1 else "units ") + ", ".join(ids[:12])
        return text + (", ..." if len(ids) > 12 else "")

    def group_done(self, s: Sent, ended: bool) -> None:
        """A group entry is over: each member that never showed the state gets the command Home
        Assistant would have sent it, unless a newer command or scene named it since."""
        self.mark_unconfirmed(s.expect)
        resend = fallback_members(s.expect, s.cmd.seq, self.touch, self.scene_seq)
        skipped = s.expect & ~resend
        reached = self.reached_of(s)
        with self.journal_lock:
            self.journal.group_done(s.cmd.ticket, millis(), reached, bin(s.replaced).count("1"), ended)
        children = 0
        for i in range(len(self.net.units)):
            if resend >> i & 1:
                children += self.take_for_unit(i, s.cmd)
        with self.journal_lock:
            self.journal.add_children(s.cmd.ticket, children)
        target, state = self.command_text(s.cmd)
        ms = (millis() - s.sent_at) & 0xFFFFFFFF
        if ended:
            head = f"{target} {state}: {reached} of {s.tracked} reached before the session ended"
        else:
            head = (
                f"{target} {state}: {reached} of {s.tracked} reached within {ms // 1000}.{ms % 1000 // 100} s"
            )
        sent = left = ""
        if resend:
            sent = (
                f"; {self.unit_list(resend)} held for the next one"
                if ended
                else (f"; sent to {self.unit_list(resend)} one by one")
            )
        if skipped:
            why = "a scene since" if self.scene_seq > s.cmd.seq else "newer command"
            left = f"; skipped {self.unit_list(skipped)} ({why})"
        logline("mesh", head + sent + left)

    def entry_gone(self, s: Sent, ended: bool) -> None:
        if is_group(s.cmd):
            self.group_done(s, ended)
            return
        self.mark_unconfirmed(s.expect)
        self.journal_finish(s.cmd.ticket, Outcome.SessionEnded if ended else Outcome.Overflow)

    def pushed_out(self, s: Sent) -> None:
        self.entry_gone(s, False)

    def execute_group(self, c: Command) -> bool:
        net = self.net
        everyone = c.kind == Command.Kind.All
        group = -1 if everyone else net.group_index(c.id)
        if not everyone and group < 0:
            logerror("mesh", f"no group {c.id} in this network")
            self.journal_finish(c.ticket, Outcome.Invalid)
            return True
        a = plan_group(TargetKind.All if everyone else TargetKind.Group, c.id, c.light)
        what = expect_of(a)
        members = net.members(group)
        expect = noop = onoff = 0
        with model_lock:
            for i, u in enumerate(net.units):
                t = net.type_of(u)
                if not (members >> i & 1) or t is None or light_kind(t) == LightKind.None_:
                    continue
                how = track(u, t, what, self.confirm.awaited(i))
                bit = 1 << i
                # casambi-bt-hass turns an on/off-only light off with SetState: "SetLevel doesn't seem to work".
                if what.kind == Expect.Kind.Off and light_kind(t) == LightKind.OnOff:
                    if how == Track.Expect:
                        onoff |= bit
                elif how == Track.Expect:
                    expect |= bit
                elif how == Track.Noop:
                    noop |= bit
        sent_at = millis()
        if not self.send(a):
            return False
        with self.journal_lock:
            self.journal.sent(c.ticket, sent_at, bin(expect | noop).count("1"), bin(expect).count("1"))
        self.confirm.on_sent(expect, noop, sent_at, what, c, self.pushed_out)
        own = fallback_members(onoff, c.seq, self.touch, self.scene_seq)
        children = 0
        for i in range(len(net.units)):
            if own >> i & 1:
                children += self.take_for_unit(i, c)
        with self.journal_lock:
            self.journal.add_children(c.ticket, children)
        target, state = self.command_text(c)
        own_text = f"; on/off-only {self.unit_list(own)} sent off one by one" if own else ""
        logline("mesh", f"{target} {state}{own_text}")
        return True

    def execute(self, c: Command) -> bool:
        """False only when the link failed under it; a command naming nothing known is spent."""
        if is_group(c):
            return self.execute_group(c)
        net = self.net
        index = -1
        how = Track.None_
        what = Expect()
        with model_lock:
            if c.kind == Command.Kind.Scene:
                if net.scene_index(c.id) < 0:
                    logerror("mesh", f"no scene {c.id} in this network")
                    self.journal_finish(c.ticket, Outcome.Invalid)
                    return True
                a = plan_scene(c.id)
            else:
                index = net.unit_index(c.id)
                t = net.type_of(net.units[index]) if index >= 0 else None
                a = plan_light(net.units[index], t, c.channel, c.light) if t is not None else Action()
                if not a.valid or t is None:
                    logerror("mesh", f"unit {c.id} channel {c.channel} is not a light this network has")
                    self.journal_finish(c.ticket, Outcome.Invalid)
                    return True
                # Before the local echo below changes what the unit holds.
                what = expect_of(a)
                how = track(net.units[index], t, what, self.confirm.awaited(index))
        # Before the write, which waits for its response: the unit's report can arrive meanwhile.
        sent_at = millis()
        if not self.send(a):
            return False
        with self.journal_lock:
            self.journal.sent(
                c.ticket, sent_at, 0 if how == Track.None_ else 1, 1 if how == Track.Expect else 0
            )
        if how != Track.None_:
            bit = 1 << index
            self.confirm.on_sent(
                bit if how == Track.Expect else 0,
                bit if how == Track.Noop else 0,
                sent_at,
                what,
                c,
                self.pushed_out,
            )
        if a.state and index >= 0:
            with model_lock:
                u = net.units[index]
                t2 = net.type_of(u)
                if t2 is not None:
                    apply_sent_state(u, t2, a)
                self.changed |= 1 << index
        if c.kind == Command.Kind.Scene:
            logline("mesh", f"scene {c.id}")
        else:
            target, state = self.command_text(c)
            logline("mesh", f"{target} {state}")
        return True

    def expire_confirmations(self) -> None:
        missed: list[str] = []

        def gone(s: Sent) -> None:
            if is_group(s.cmd):
                self.group_done(s, False)
                return
            self.mark_unconfirmed(s.expect)
            if s.expect:
                self.journal_finish(s.cmd.ticket, Outcome.Unconfirmed)
                target, state = self.command_text(s.cmd)
                missed.append(f"{target} ({state})")

        self.confirm.expire(millis(), gone)
        with self.stats_lock:
            self.s.confirm = self.confirm.counts()
        if missed:
            more = ", ..." if len(missed) > 8 else ""
            logline(
                "mesh",
                f"no matching state report within {CONFIRM_MS // 1000}s: {', '.join(missed[:8])}{more}",
            )

    # ------------------------------------------------------------------ incoming packets

    def log_frame(self, f: Frame) -> None:
        sender = "a client" if is_client_frame(f) else f"unit {f.origin >> 8}"
        kind = f.target & 0xFF
        name = ""
        payload = bytes(f.payload)
        # As the official app 3.21.1 tells them: a button event goes to the switch's own unit (target
        # type 6), byte 0 bit 7 pressed; an input event to target type 18.
        if kind == BUTTON_TARGET and BUTTON_EVENT_OP <= f.opcode < BUTTON_EVENT_OP + 8 and payload:
            name = f" (button {f.opcode - BUTTON_EVENT_OP} {'pressed' if payload[0] & 0x80 else 'released'})"
        elif kind == INPUT_TARGET and NOTIFY_INPUT_OP <= f.opcode < NOTIFY_INPUT_OP + 8:
            name = f" (input {f.opcode - NOTIFY_INPUT_OP})"
        handle = f" handle {f.handle}" if f.handle >= 0 else ""
        logline(
            "mesh",
            f"switch frame from {sender} to unit {f.target >> 8}/type {f.target & 0xFF}: op {f.opcode}{name} "
            f"origin {f.origin:04x} age 0x{f.age:04x} life {f.lifetime}{handle} payload {payload.hex()}",
        )

    def frame_budget(self) -> None:
        if not self.frame_lines or not elapsed(millis(), self.frame_window_at, FRAME_WINDOW_MS):
            return
        if self.frames_unlogged:
            logline("mesh", f"{self.frames_unlogged} switch frames not logged (rate limit)")
        self.frame_lines = 0
        self.frames_unlogged = 0

    def log_frames(self, body: bytes, at: int) -> None:
        self.frame_budget()
        counts = [0, 0, 0]  # frames, copies, clients

        def each(f: Frame) -> None:
            if is_client_frame(f):
                counts[2] += 1
                if not self.logged_client:
                    self.logged_client = True
                    self.log_frame(f)
                return
            counts[0] += 1
            if self.copies.copy(f, at):
                counts[1] += 1
                return
            _note_switch(f, at)
            if self.frame_lines < FRAME_LINES:
                if not self.frame_lines:
                    self.frame_window_at = millis()
                self.frame_lines += 1
                self.log_frame(f)
            else:
                self.frames_unlogged += 1

        whole = parse_invocations(body, each)
        with self.stats_lock:
            self.s.switch_frames += counts[0]
            self.s.switch_copies += counts[1]
            self.s.client_frames += counts[2]
        if not whole and not self.logged_stream:
            self.logged_stream = True
            logline("mesh", f"switch packet that did not parse, {len(body)} bytes: {body.hex()}")

    def note_config(self, body: bytes) -> None:
        """Only its length and first two bytes: the body is the network's configuration."""
        if self.logged_config:
            return
        self.logged_config = True
        with self.stats_lock:
            self.s.config_bytes = len(body)
            self.s.config_head = struct.unpack_from(">H", body)[0] if len(body) >= 2 else 0
        head = f", type bytes {body[0]:02x} {body[1]:02x}" if len(body) >= 2 else ""
        logline("mesh", f"network config packet: {len(body)} bytes{head}")

    def handle(self, at: int, data: bytes) -> None:
        body = None
        if len(data) >= HEADER_LEN + MAC_LEN:
            body = decrypt_and_verify(self.key, incoming_nonce(self.nonce, data[:4]), data)
        # Units count up from the authentication answer. casambi-bt does not check, so a packet
        # replayed into the session would be taken again; refused here, the first one logged.
        counter = struct.unpack_from("<I", data)[0] if body else 0
        replayed = bool(body) and counter <= self.in_counter
        with self.stats_lock:
            self.s.packets_in += 1
            if not body or replayed:
                self.s.bad_packets += 1
            elif body[0] == Packet.SwitchEvent:
                self.s.switch_packets += 1
        if not body:
            self.bad_in_row = min(self.bad_in_row + 1, 255)
            if not self.logged_mac:
                self.logged_mac = True
                logerror(
                    "mesh",
                    f"{self.role}a notification failed its MAC: {len(data)} bytes, starting {data[:8].hex()}",
                )
            return
        if replayed:
            if not self.logged_replay:
                self.logged_replay = True
                logerror(
                    "mesh",
                    f"{self.role}packet counter {counter} after {self.in_counter}: refused as a replay",
                )
            return
        self.in_counter = counter
        self.bad_in_row = 0
        with self.stats_lock:
            self.s.longest_gap_ms = max(self.s.longest_gap_ms, (at - self.valid_at) & 0xFFFFFFFF)
        self.valid_at = at
        kind, rest = body[0], bytes(body[1:])
        if kind == Packet.SwitchEvent:
            self.log_frames(rest, at)
        elif kind == Packet.NetworkConfig:
            self.note_config(rest)
        elif kind == Packet.Unpaired:
            logerror("mesh", f"unit {self.s.gateway_unit} says it was unpaired from the network")
        elif kind == Packet.SignatureRole and rest:
            logline("mesh", f"signature authentication answer: access {access_name(rest[0]) or 'unknown'}")
        elif kind == Packet.NodeLog and self.node_log_lines < NODE_LOG_LINES:
            self.node_log_lines += 1
            text = "".join(chr(b) if 0x20 <= b < 0x7F else "." for b in rest[:96])
            logline("mesh", f"unit {self.s.gateway_unit}'s own log: {text}{'...' if len(rest) > 96 else ''}")
        if kind != Packet.UnitState:
            return
        now = millis()
        if self.first_report_ms < 0:
            self.first_report_ms = (now - self.back_at) & 0xFFFFFFFF
        self.report_at = now
        late: list[tuple[int, int]] = []
        net = self.net

        def each(r: UnitReport) -> None:
            i = net.unit_index(r.id)
            if i < 0:
                return
            if not (self.reported >> i & 1):
                self.reported |= 1 << i
                self.burst_ms_ = (now - self.back_at) & 0xFFFFFFFF
            u = net.units[i]
            raw = bytes(r.state[:MAX_STATE]).ljust(MAX_STATE, b"\0")
            # Not con, sid or extra: nothing published carries them, and a scene recall moves sid.
            changed = not u.reported or u.online != r.online or u.on != r.on or bytes(u.raw) != raw
            u.raw[:] = raw
            u.online, u.on = r.online, r.on
            u.reported = u.heard = True
            u.flags, u.priority = r.flags, r.priority
            u.con, u.sid, u.extra = r.con, r.sid, r.extra
            u.reported_at = at
            u.unconfirmed = False
            if changed:
                self.changed |= 1 << i
            t = net.type_of(u)
            if t is None:
                return
            ms = self.confirm.on_report(i, at, lambda e: reached(u, t, e))
            if ms > SLOW_CONFIRM_MS:
                late.append((r.id, ms))

        with model_lock:
            whole = parse_unit_states(rest, each)
        for uid, ms in late:
            logline("mesh", f"unit {uid} reported its new state after {ms} ms")
        if not whole:
            logerror("mesh", f"{self.role}a unit state packet ended mid-entry ({len(body)} bytes)")

    def drain(self) -> None:
        link = self.link
        if link is None:
            return
        while link.notifications:
            at, h, v = link.notifications.popleft()
            if h == self.vh:
                self.handle(at, v)

    def log_side_counters(self) -> None:
        self.frame_budget()
        link = self.link
        if link is None:
            return
        with self.stats_lock:
            self.s.param_requests = link.param_requests
            self.s.last_request = ParamRequest(*link.last_request)
            requests, r = self.s.param_requests, self.s.last_request
        if requests != self.logged_requests:
            self.logged_requests = requests
            logline(
                "mesh",
                f"the gateway asked for a {r.interval_min * 1.25:.2f}-{r.interval_max * 1.25:.2f}ms interval, "
                f"latency {r.latency}, a {r.timeout * 10}ms timeout ({requests} so far)",
            )

    def all_reported(self) -> bool:
        everyone = self.net.members(-1)
        return (self.reported & everyone) == everyone

    def log_burst(self) -> None:
        units = online = 0
        missing: list[str] = []
        with model_lock:
            for i, u in enumerate(self.net.units):
                if self.reported >> i & 1:
                    units += 1
                    online += 1 if u.online else 0
                else:
                    missing.append(str(u.device_id))
        with self.stats_lock:
            self.s.burst_units = units
            self.s.burst_online = online
            self.s.burst_first_ms = self.first_report_ms
            self.s.burst_ms = self.burst_ms_
        last, self.last_burst = self.last_burst, units
        if self.first_report_ms < 0:
            logline(
                "mesh", f"no state report within {(millis() - self.back_at) & 0xFFFFFFFF}ms of authentication"
            )
            return
        gone = (
            f"; not reported: {', '.join(missing[:16])}{', ...' if len(missing) > 16 else ''}"
            if missing
            else ""
        )
        before = f"; previous session {last}" if last >= 0 else ""
        logline(
            "mesh",
            f"{self.role}state burst: first report {self.first_report_ms} ms after authentication, {units} of "
            f"{len(self.net.units)} units reported ({online} online) by {self.burst_ms_} ms{gone}{before}",
        )

    def check_link(self, during: str) -> End | None:
        link = self.link
        assert link is not None
        if link.lost:
            if during:
                self.failed_end = End.Dropped
                self.fail(f"the link dropped {during} (0x{link.reason:02x}): {reason_name(link.reason)}")
            return End.Dropped
        if self.pause_flag.is_set() or self.reconnect_flag.is_set():
            return End.Asked
        if self.bad_in_row >= DESYNC_AFTER:
            if during:
                self.failed_end = End.Desynchronised
                self.fail(f"session desynchronised {during}: {DESYNC_AFTER} bad MACs in a row")
            return End.Desynchronised
        return None

    def settle(self) -> End | None:
        """casambi-bt is ready at the authentication answer, and a held command built on a unit's
        state would then build on the state before the outage (connect_policy's settle bounds)."""
        self.set_phase(Phase.Settling)
        self.settling_flag = True
        while True:
            self.beat()
            self.absorb_commands()
            end = self.check_link("while reading the state burst")
            if end is not None:
                return end
            now = millis()
            if settle_done(
                (now - self.back_at) & 0xFFFFFFFF,
                self.all_reported(),
                self.first_report_ms >= 0,
                (now - self.report_at) & 0xFFFFFFFF,
            ):
                break
            self.drain()
            self.hci.pump(0.02)
            self.drain()
        self.log_burst()
        return None

    def start_survey(self, active: bool) -> None:
        self.ask_for_answers(active)
        try:
            self.hci.scan_start(active, SURVEY_INTERVAL, SURVEY_WINDOW)
        except HciNoAnswer:
            raise
        except HciError as e:
            self.survey_asks = False
            logerror("mesh", f"the survey scan would not start: {e}")
            return
        self.surveying = True
        self.survey_until = millis()
        with self.stats_lock:
            self.s.surveying = True
        logline(
            "mesh",
            f"listening for every advertiser for {SURVEY_MS // 1000}s, beside the session"
            + (", asking each for its scan response" if active else ""),
        )

    def end_survey(self) -> None:
        if self.hci.sock is not None:
            self.hci.scan_stop()
        self.survey_ended()

    def survey_ended(self) -> None:
        self.surveying = False
        with self.stats_lock:
            self.s.surveying = False
        self.log_answers()
        self.note_network_id()

    def serve(self) -> End:
        self.set_phase(Phase.Ready)
        link = self.link
        assert link is not None
        now = millis()
        self.ready_since = now
        rssi = self.hci.read_rssi(link)
        self.last_rssi = now
        with self.stats_lock:
            self.s.sessions += 1
            self.s.settled_rssi = rssi
            self.s.link_rssi = rssi
            if self.was_dropped:
                self.s.last_reconnect_ms = (now - self.dropped_at) & 0xFFFFFFFF
            s = dataclasses.replace(self.s)
        self.ready_flag = True
        self.settling_flag = False
        back = f", back {s.last_reconnect_ms}ms after the drop" if self.was_dropped else ""
        logline(
            "mesh",
            f"ready: interval {s.interval_us / 1000:g}ms, timeout {s.supervision_ms}ms, mtu {s.mtu}, "
            f"link {rssi} dBm{back}",
        )
        self.was_dropped = False
        sb = self.standby
        self.failover_flag.clear()  # asked of an earlier session
        while True:
            self.beat()
            self.log_side_counters()
            end = self.check_link("")
            if end is None and self.failover_flag.is_set():
                self.failover_flag.clear()
                if sb is not None and sb.up():
                    self.promote(End.Asked)
                    continue
            # A dropped link with a standby up: carry on through the standby, nothing missed.
            if end in (End.Dropped, End.Desynchronised) and sb is not None and sb.up():
                self.promote(end)
                continue
            if end is not None:
                return end
            link = self.link
            assert link is not None
            if not self.lasting and elapsed(millis(), self.ready_since, STABLE_MS):
                self.lasting = True
                self.failures_in_row = 0
                with self.stats_lock:
                    self.nodes.on_lasting()
                    self.s.network_failures = self.nodes.network_failures()
                if not self.policy.locked():
                    self.policy.on_lasting()
                    self.note_form()
                    logline(
                        "mesh",
                        f"key exchange locked to {form_bytes(self.policy.form())} after a lasting session",
                    )
            if self.survey_flag.is_set() and not self.surveying and (sb is None or sb.state != "dialling"):
                self.survey_flag.clear()
                if sb is not None and sb.state == "searching":
                    sb.yield_scan()
                self.start_survey(self.survey_active)
            if self.surveying and elapsed(millis(), self.survey_until, SURVEY_MS):
                self.end_survey()
            self.absorb_commands()
            # One command per pass, notifications drained between them: the gateway answers each
            # with unit states.
            self.hci.pump(0 if self.pending.count() else 0.02)
            self.drain()
            c = self.pending.pop(millis(), self.back_at) if not link.lost else None
            if c is not None:
                # An exception (the adapter failed under the write) leaves it unsent too: the
                # command may yet go on the next session.
                sent = False
                try:
                    sent = self.execute(c)
                finally:
                    if not sent:
                        with self.journal_lock:
                            self.journal.write_failed(c.ticket)
                        self.pending.requeue(c)
                if not sent:
                    end = End.Dropped if link.lost else End.WriteFailed
                    if sb is not None and sb.up():
                        self.promote(end)  # the command was requeued: it goes out on the new link
                        continue
                    return end
            self.expire_confirmations()
            if sb is not None:
                sb.tick()
            if elapsed(millis(), self.last_rssi, RSSI_EVERY_MS):
                self.last_rssi = millis()
                rssi = self.hci.read_rssi(link)
                with self.stats_lock:
                    self.s.link_rssi = rssi
                if self.read_conn_info():
                    st = self.stats_copy()
                    logline(
                        "mesh", f"now interval {st.interval_us / 1000:.2f}ms, timeout {st.supervision_ms}ms"
                    )

    def note_form(self) -> None:
        with self.stats_lock:
            self.s.kex_form = self.policy.form()
            self.s.kex_locked = self.policy.locked()

    def ended(self, end: End, cause: str = "", quiet: bool = False) -> None:
        """cause: what dropped the session, when it was not the link (the adapter failed). quiet: the
        standby took over, so the drop is a line in the log, not a fault."""
        lasted = (millis() - self.ready_since) & 0xFFFFFFFF
        secs = lasted // 1000
        link = self.link
        reason = link.reason if link is not None else 0
        if end in (End.Dropped, End.Desynchronised):
            self.dropped_at = millis()
            self.was_dropped = True
        with self.stats_lock:
            gap = self.s.longest_gap_ms
        text = ""
        if end == End.Dropped:
            text = f"{cause or f'{reason_name(reason)} (0x{reason:02x})'} after {secs}s"
        elif end == End.Desynchronised:
            text = f"session desynchronised: {DESYNC_AFTER} bad MACs in a row, after {secs}s"
        elif end == End.WriteFailed:
            text = f"a write failed on a live link; hung up after {secs}s"
        if text:
            text += f", longest silence {gap // 1000}.{gap % 1000 // 100} s"
        self.why = text
        with self.stats_lock:
            self.s.link_rssi = 0
            self.s.longest_session_ms = max(self.s.longest_session_ms, lasted)
            if end == End.Asked:
                return
            self.s.last_disconnect = text
            if end == End.Dropped:
                if reason == 0x08:
                    self.s.drops_timeout += 1
                elif reason == 0x13:
                    self.s.drops_closed += 1
                else:
                    self.s.drops_other += 1
            if end == End.Desynchronised:
                self.s.drops_desync += 1
            if end != End.WriteFailed:
                self.s.drops += 1
        (logline if quiet else logerror)("mesh", f"session ended: {text}")

    def hang_up(self) -> None:
        self.ready_flag = False
        self.settling_flag = False
        if self.standby is not None:
            self.standby.close("the main session ended")
        link, self.link = self.link, None
        try:
            if self.surveying:
                self.end_survey()
            if link is not None and self.hci.sock is not None:
                self.hci.disconnect(link)
        except HciError as e:
            self.adapter_failed(e, "hanging up")
        if self.surveying:
            self.survey_ended()
        with self.stats_lock:
            self.s.interval_us = self.s.supervision_ms = self.s.mtu = 0

    def after_nodes(self, a: Attempt) -> None:
        with self.stats_lock:
            unit = self.nodes.target().unit
            o = self.nodes.after_attempt(a, millis())
            self.s.network_failures = self.nodes.network_failures()
        if o.cooled:
            logline("mesh", f"unit {unit}'s own address cooled for {COOL_MS // 60000} min: {self.why}")

    def flipped(self, end: End, since_auth: int) -> None:
        why = self.kex_why
        if end in (End.Dropped, End.Desynchronised, End.WriteFailed):
            why = f"session ended after {since_auth // 1000}s"
        nxt = self.policy.form()
        self.note_form()
        other = KexForm.Library if nxt == KexForm.App else KexForm.App
        logline(
            "mesh",
            f"the key exchange in {form_bytes(other)} did not lead to a lasting session: {why}; "
            f"the next attempt sends {form_bytes(nxt)}",
        )

    def promote(self, end: End) -> None:
        """The main link is gone, or asked to go (failover): the session carries on through the
        standby's link, which has had every report the main one had. A drop is still counted as one,
        and commands awaiting their confirmation keep waiting, now on the new link."""
        sb = self.standby
        assert sb is not None and sb.e is not None
        old, lost_at = self.link, millis()
        with self.stats_lock:
            rssi = self.s.standby_rssi
        if end != End.Asked:
            self.ended(end, quiet=True)
        if old is not None and not old.lost and self.hci.sock is not None:
            self.hci.disconnect(old)
        c, via = sb.hand_over()
        for name in SESSION_FIELDS:
            setattr(self, name, getattr(c, name))
        with self.stats_lock, c.stats_lock:
            for name in SESSION_STATS:
                setattr(self.s, name, getattr(c.s, name))
            self.s.promotions += 1
            self.s.last_reconnect_ms = 0
            self.s.link_rssi = self.s.settled_rssi = rssi
            self.s.via_reason = "the standby took over"
            self.s.via_unit = via.unit  # its own stats never chose a target
            self.s.via_address = format_address(via.addr)
            self.nodes.dial(Choice(any=True, why=Why.Asked, via=via))
            unit = self.s.gateway_unit
        self.reply_written, self.never_linked, self.was_dropped = True, False, False
        self.lasting = elapsed(millis(), self.ready_since, STABLE_MS)
        self.read_conn_info()
        why = "as asked" if end == End.Asked else "after the main link's drop"
        logline(
            "mesh",
            f"the standby through unit {unit} took over {why}, in {age_ms(millis(), lost_at)} ms: no "
            "report was missed",
        )

    # ------------------------------------------------------------------ the adapter

    def open_adapter(self) -> bool:
        try:
            self.hci.open()
        except (HciError, OSError) as e:
            self.hci.close()
            self.adapter_error(self.hci)
            logerror("mesh", f"the Bluetooth adapter hci{self.hci.dev} would not open: {e}")
            return False
        self.hci.on_adv, self.hci.on_wait = self.on_adv, self.beat
        self.adapter_opened(self.hci)
        return True

    def take_spare(self) -> bool:
        """The main session's adapter would not open: the session goes on the second one, and the
        failed one becomes the second, tried again as a failed second adapter is."""
        sb = self.standby
        if sb is None or sb.spare is None:
            return False
        sb.spare.close()
        sb.spare, self.hci = self.hci, sb.spare
        if not self.open_adapter():
            return False
        sb.spare_down, sb.spare_failed_at = True, millis()
        logline("mesh", f"the session goes on on hci{self.hci.dev}, the second adapter")
        return True

    # ------------------------------------------------------------------ the probe

    def run_probe(self) -> None:
        with self.stats_lock:
            p = self.probe_res.asked
            pid = self.probe_res.id
            self.probe_res.running = True
        self.set_phase(Phase.Connecting)
        r = ProbeResult(id=pid, done=True, asked=p, address=p.addr)
        params = ConnParams(
            p.interval_min, p.interval_max, p.latency, p.timeout, p.scan_interval, p.scan_window
        )
        hold = p.hold_ms / 1000

        def ends(link: Link) -> Callable[[], bool]:
            return lambda: link.lost or self.pause_flag.is_set()

        try:
            for _ in range(max(1, min(p.repeat, 50))):
                if self.pause_flag.is_set():
                    break
                self.beat()
                self.absorb_commands()
                start = millis()
                link, status = self.hci.connect(p.addr, p.type, params, CONNECT_TIMEOUT_MS / 1000)
                # The last dial's time to a link (or to giving up), as the firmware reported it.
                r.ms = age_ms(millis(), start)
                r.tries += 1
                outcome = "L"
                if link is not None:
                    self.hci.wait(ends(link), min(1.0, hold))
                if link is not None and not link.lost:
                    r.connected = True
                    r.links += 1
                    r.interval, r.latency, r.timeout = link.interval, link.latency, link.timeout
                    self.hci.wait(ends(link), max(0.0, hold - 1.0))
                    r.held = not link.lost
                    if not r.held:
                        r.error, outcome = link.reason, "d"
                    self.hci.disconnect(link)
                else:
                    r.error = link.reason if link is not None else status
                    outcome = "x" if r.error == CONN_FAILED_TO_ESTABLISH else "t" if r.error == -1 else "?"
                r.outcomes += outcome
                time.sleep(0.2)
        finally:
            with self.stats_lock:
                self.probe_res = r
            self.probe_waiting.clear()
        logline(
            "mesh",
            f"probe {pid}: {p.addr} type {p.type}, interval {p.interval_min}-{p.interval_max}, timeout {p.timeout}: "
            f"{r.links} of {r.tries} dials linked [{r.outcomes}]; last error 0x{r.error & 0xFF:02x}",
        )

    # ------------------------------------------------------------------ the loop

    def run(self) -> None:
        logline(
            "mesh",
            f"started: interval {INTERVAL_MIN * 1.25:g}-{INTERVAL_MAX * 1.25:g}ms, supervision {SUPERVISION * 10}ms asked",
        )
        self.note_form()
        while True:
            self.beat()
            try:
                if self.pause_flag.is_set():
                    self.hang_up()
                    self.hci.close()
                    if self.standby is not None and self.standby.spare is not None:
                        self.standby.spare.close()
                    self.set_phase(Phase.Paused)
                    time.sleep(0.5)
                    continue
                if self.hci.sock is None and not self.open_adapter() and not self.take_spare():
                    self.set_phase(Phase.Backoff)
                    self.rest(30000)
                    continue
                if self.probe_waiting.is_set():
                    self.run_probe()
                    continue
                if not self.sessions_on:
                    self.reconnect_flag.clear()
                    self.set_phase(Phase.Idle)
                    self.idle(1000)
                    continue
                self.attempt()
            except Exception as e:
                # The adapter failed, or a fault here: either way the thread goes on, from a reset adapter.
                self.ready_flag = self.settling_flag = False
                self.link = None
                self.hci.close()
                if isinstance(e, HciError):
                    self.adapter_error(self.hci)
                    logerror("mesh", f"the adapter failed: {e}; reopening it")
                else:
                    logerror("mesh", f"radio fault: {describe(e)}; reopening the adapter")
                self.set_phase(Phase.Backoff)
                self.rest(2000)

    def attempt(self) -> None:
        self.reconnect_flag.clear()
        self.via_unit = NO_UNIT
        self.why = ""
        self.kex_why = ""
        self.failed_end = None
        with self.stats_lock:
            c = self.nodes.choose(self.adv, millis())
        listen = self.survey_flag.is_set()
        active = listen and self.survey_active
        if listen:
            self.survey_flag.clear()
        rescan = (
            listen
            or not c.any
            or (
                c.why != Why.Asked
                and (
                    self.timed_out or (self.failures_in_row > 0 and self.failures_in_row % RESCAN_AFTER == 0)
                )
            )
        )
        self.reply_written = False
        self.never_linked = False
        self.lasting = False
        end = End.Failed
        served = False
        broken: Exception | None = None
        try:
            if rescan:
                self.scan(listen or not self.scanned, active)
            if self.pause_flag.is_set():
                raise _Fail("paused")
            choice = self.choose_target()
            self.connect(choice.via)
            end = self.handshake()
            if end != End.Refused:
                settled = self.settle()
                if settled is not None:
                    end = settled
                else:
                    served = True
                    end = self.serve()
        except _Fail:
            if self.failed_end is not None:
                end = self.failed_end
        except Exception as e:
            # The adapter failed (or a fault here): the session is torn down like any other, with
            # the adapter closed first so nothing waits on it; run() reopens it.
            broken = e
            self.hci.close()
            if served:
                end = End.Dropped
        if served:
            self.ended(end, "the adapter failed" if broken is not None else "")
            self.confirm.end_session(lambda s: self.entry_gone(s, True))
        since_auth = (millis() - self.back_at) & 0xFFFFFFFF
        link = self.link
        link_lost = link is not None and link.lost
        self.timed_out = link_lost and link is not None and link.reason == 0x08
        self.hang_up()
        if broken is not None:
            # Not the unit's doing or the form's: nothing is cooled, flipped or counted against them.
            raise broken
        a = Attempt(
            reply_written=self.reply_written,
            end=end,
            lasting=self.lasting,
            link_lost=link_lost,
            form_locked=self.policy.locked(),
        )
        self.after_nodes(a)
        if self.policy.after_attempt(a):
            self.flipped(end, since_auth)
        backoff = backs_off(end, self.lasting)
        if backoff:
            self.failures_in_row = min(self.failures_in_row + 1, 255)
        if not backoff or self.pause_flag.is_set():
            return
        self.set_phase(Phase.Backoff)
        self.idle(BACKOFF_MS[min(self.failures_in_row - 1, len(BACKOFF_MS) - 1)])

    def stats_copy(self) -> Stats:
        with self.stats_lock:
            s = dataclasses.replace(self.s)
            s.confirm = dataclasses.replace(self.s.confirm) if self.s.confirm is not None else None
            s.last_request = dataclasses.replace(self.s.last_request)
        if self.ready_flag:
            # The stamps before the clock: the radio thread writes them.
            since, valid = self.ready_since, self.valid_at
            now = millis()
            s.session_ms = age_ms(now, since)
            s.valid_rx_age_ms = age_ms(now, valid)
        if s.standby_state == "up":
            s.standby_session_ms = age_ms(millis(), s.standby_ready_at)
        return s


def _pump_waiting(h: Hci) -> None:
    """What the adapter has already sent, handled without waiting for more."""
    for _ in range(PUMP_BURST):
        if not h.pump(0):
            return


class _Standby:
    """A second session through another unit, held beside the main one by the radio thread
    (docs/radio.md). The mesh tells every session every unit's state, so when the main link drops
    the main engine carries on through this one's link and nothing is missed. A unit takes one link
    from an adapter, so this is never the unit serving the main session: it goes to another unit's
    own address, heard advertising beside the session. With a second adapter it runs there, and a
    takeover swaps the two."""

    def __init__(self, main: _Engine) -> None:
        self.main = main
        # The second adapter (HCI_DEV2): whichever the main session is not on. The standby runs on
        # it while it works, and on the main adapter, as with none, while it does not.
        self.spare: Hci | None = None
        self.on_spare = False  # this search, dial or session is on the second adapter
        self.spare_down = False  # its failure is logged and it has not opened since
        self.spare_failed_at = 0
        self.main_error: HciError | None = None  # the main adapter's, met during a setup on the second
        self.e: _Engine | None = None
        self.via = Via()
        self.state = "off"
        self.retries = 0
        self.retry_from = 0
        self.retry_ms = 0
        self.search_from = 0
        self.rssi_at = 0
        self.avoid: dict[int, int] = {}  # unit: when it was set aside
        self.fails: dict[int, int] = {}  # unit: its failed dials in a row
        self.setup_from = -1  # millis the setup of a linked dial began; -1 none
        self.slot = AdvSlot()  # the unit being dialled
        self.dial_from = 0

    # -- for the main engine

    def up(self) -> bool:
        e = self.e
        return self.state == "up" and e is not None and e.link is not None and not e.link.lost

    def radio(self) -> Hci:
        """The adapter this standby searches, dials and runs on."""
        return self.spare if self.on_spare and self.spare is not None else self.main.hci

    def tick(self) -> None:
        """Once per pass of the main session's loop, on the radio thread. A failure of the second
        adapter ends the standby on it, never the main session; the main adapter's, met during a
        setup on the second, is raised here for the main session to handle as its own."""
        try:
            if self.on_spare:
                _pump_waiting(self.radio())
            self.step()
        except HciError as e:
            if not self.on_spare:
                raise
            c, self.e = self.e, None
            if c is not None:
                self.merge(c)
            self.lose_spare(e, "")
            self.retry(millis(), f"the second adapter failed: {e}")
        if self.main_error is not None:
            err, self.main_error = self.main_error, None
            raise err

    def step(self) -> None:
        m = self.main
        now = millis()
        if not m.standby_on:
            if self.state != "off":
                self.close("turned off")
            return
        if self.state == "off":
            self.retry_from, self.retry_ms = now, 0
            self.set("waiting")
        if self.state == "up":
            self.serve(now)
            return
        if self.state == "waiting":
            if (
                elapsed(now, m.ready_since, STANDBY_AFTER_MS)
                and elapsed(now, self.retry_from, self.retry_ms)
                and not m.pending.count()
                and not m.surveying
            ):
                self.search(now)
            return
        if self.state == "searching":
            slot = self.pick(now)
            if slot is not None:
                self.stop_search()
                self.dial(slot)
            elif elapsed(now, self.search_from, STANDBY_SEARCH_MS):
                self.stop_search()
                self.retry(now, "no other unit heard advertising beside the session")
            return
        if self.state == "dialling":
            r = self.radio()
            got = r.connect_poll()
            if got is not None:
                self.linked(*got)
            elif elapsed(now, self.dial_from, STANDBY_CONNECT_WINDOW_MS):
                r.connect_cancel()
                self.failed(now, f"no answer in {STANDBY_CONNECT_WINDOW_MS // 1000} s", avoid=True)

    def close(self, why: str) -> None:
        """Ends the standby's session, if any; `off` until the main loop looks again, whatever the
        adapter does meanwhile."""
        c, self.e = self.e, None
        state = self.state
        r = self.radio()
        try:
            if state == "searching":
                self.stop_search()
            if state == "dialling" and r.sock is not None:
                r.connect_cancel()
            if c is not None:
                self.merge(c)
                c.hang_up()
                logline("mesh", f"standby through unit {c.stats_copy().gateway_unit} ended: {why}")
        except HciError as e:
            if not self.on_spare:
                raise
            self.lose_spare(e, "ending the standby")
        finally:
            self.retries = 0
            self.set("off", why if c is not None else None)

    def open_spare(self, now: int) -> bool:
        """Whether the second adapter is there for the next standby, opening it if it is not yet."""
        s, m = self.spare, self.main
        if s is None:
            return False
        if s.sock is not None:
            return True
        if self.spare_down and not elapsed(now, self.spare_failed_at, SPARE_RETRY_MS):
            return False
        s.on_adv, s.on_wait = m.on_adv, m.beat
        try:
            s.open()
        except (HciError, OSError) as e:
            self.lose_spare(e, "opening")
            return False
        m.adapter_opened(s)
        if self.spare_down:
            self.spare_down = False
            logline("mesh", f"standby: the second adapter hci{s.dev} is back")
        return True

    def lose_spare(self, e: Exception, doing: str) -> None:
        """Closes the failed second adapter: standbys use the main adapter until it opens again."""
        s = self.spare
        assert s is not None
        s.close()
        self.on_spare = False
        self.main.adapter_error(s)
        self.spare_failed_at = millis()
        if not self.spare_down:
            self.spare_down = True
            logerror(
                "mesh",
                f"standby: the second adapter hci{s.dev} failed{' ' + doing if doing else ''}: {e}; the standby "
                "uses the main adapter until it opens again",
            )

    def adapter_failed(self, e: Exception, doing: str) -> None:
        """The standby engine's: a failure of the second adapter is the standby's alone."""
        if self.on_spare:
            self.lose_spare(e, doing)
        else:
            self.main.adapter_failed(e, doing)

    def yield_scan(self) -> None:
        """A survey takes the scan; the search starts over after it."""
        self.stop_search()
        self.retry_from, self.retry_ms = millis(), 0
        self.set("waiting", "a survey took the scan")

    def hand_over(self) -> tuple[_Engine, Via]:
        """The ready session, to the main engine; the standby starts over."""
        c, via = self.e, self.via
        assert c is not None
        self.merge(c)
        self.e = None
        with self.main.stats_lock, c.stats_lock:
            for name in (
                "packets_in",
                "bad_packets",
                "switch_packets",
                "switch_frames",
                "switch_copies",
                "client_frames",
            ):
                setattr(self.main.s, name, getattr(self.main.s, name) + getattr(c.s, name))
        self.retries = 0
        self.retry_from, self.retry_ms = millis(), 0
        with self.main.stats_lock:
            self.main.s.standby_unit = -1
            self.main.s.standby_rssi = 0
        if self.on_spare:
            assert self.spare is not None
            self.spare, self.main.hci = self.main.hci, self.spare
        self.set("waiting", "took over from the main link")
        return c, via

    # -- the steps

    def search(self, now: int) -> None:
        self.on_spare = self.open_spare(now)
        # Full duty, as the attempt's own scan: beside a session the units advertise seldom, and a
        # survey's 30 % heard none in 15 s where this hears one within 5 s (measured).
        try:
            self.radio().scan_start(False, SCAN_INTERVAL, SCAN_WINDOW)
        except HciError as e:
            if self.on_spare or isinstance(e, HciNoAnswer):
                raise
            self.retry(now, f"the scan would not start: {e}")
            return
        self.search_from = now
        self.set("searching")

    def stop_search(self) -> None:
        m, r = self.main, self.radio()
        # A survey asked for meanwhile owns the main adapter's scan now.
        if r.sock is not None and r.scanning and not (r is m.hci and m.surveying):
            r.scan_stop()

    def pick(self, now: int) -> AdvSlot | None:
        m = self.main
        best: AdvSlot | None = None
        with m.stats_lock:
            serving = m.s.gateway_unit
            for s in m.adv:
                if (
                    s.used
                    and not s.network
                    and s.unit >= 0
                    and s.unit != serving
                    and m.nodes.candidate(s, now, min_samples=1)
                    # Heard during this search: a unit heard before the main session linked may
                    # have stopped advertising connectable since.
                    and (s.seen - self.search_from) & 0xFFFFFFFF < 0x80000000
                    and not (s.unit in self.avoid and not elapsed(now, self.avoid[s.unit], STANDBY_AVOID_MS))
                    and (best is None or s.rssi > best.rssi)
                ):
                    best = s
            return dataclasses.replace(best) if best is not None else None

    def dial(self, slot: AdvSlot) -> None:
        """Asks the controller to link at the unit's next advertisement and returns: the main
        session carries on, and tick() polls."""
        m = self.main
        with m.stats_lock:
            m.s.standby_dials += 1
        self.slot = slot
        self.dial_from = millis()
        st = self.radio().connect_start(slot.text, slot.addr_type, CONN_PARAMS)
        if st:
            self.failed(self.dial_from, f"the adapter refused to dial (0x{st:02x})")
            return
        self.set("dialling", f"waiting for unit {slot.unit}'s next advertisement")

    def failed(self, now: int, why: str, avoid: bool = False) -> None:
        """avoid: at once (it did not answer at all); otherwise after its second failure in a row."""
        unit = self.slot.unit
        self.fails[unit] = self.fails.get(unit, 0) + 1
        if avoid or self.fails[unit] >= 2:
            self.avoid[unit] = now
            self.fails.pop(unit)
        with self.main.stats_lock:
            self.main.s.standby_failures += 1
        logline("mesh", f"standby: the dial to unit {unit} failed: {why}")
        self.retry(now, f"the dial to unit {unit} failed: {why}")

    def linked(self, link: Link | None, status: int) -> None:
        """The controller answered the dial. The setup blocks the radio thread a second or two; the
        main session's reports are read meanwhile (keep_main), and a command that arrives waits."""
        m, slot = self.main, self.slot
        if link is None:
            self.failed(millis(), f"{reason_name(status)} (0x{status & 0xFF:02x})")
            return
        with m.stats_lock:
            serving = m.s.gateway_unit
        c = _Engine(m.net, m.address, role="standby ")
        c.hci = r = self.radio()
        c.policy = m.policy  # the key-exchange form is the network's
        c.copies = m.copies  # a frame both sessions hear is one frame
        c.confirm = m.confirm  # a report it hears confirms the main session's commands
        c.pause_flag, c.reconnect_flag = m.pause_flag, m.reconnect_flag
        c.net_id = m.net_id
        c.beat = self.keep_main  # type: ignore[method-assign]
        c.adapter_failed = self.adapter_failed  # type: ignore[method-assign]
        via = Via(bytes(slot.addr[:6]), slot.addr_type, slot.unit)
        c.via_unit = slot.unit
        why, unit_fault = "", True
        self.setup_from = millis()
        r.on_wait = self.keep_main
        try:
            c.linked(link)
            if c.handshake() == End.Refused:
                why = c.why or "the network refused the key"
            elif c.settle() is not None:
                why, unit_fault = "asked to stop", False
            elif c.stats_copy().gateway_unit == serving:
                # One link per unit: a unit answering for the main session's is no standby.
                why = "it answered for the unit serving the main session"
        except _Fail:
            why = c.why or "failed"
        except _StandbyAbort as e:
            why, unit_fault = str(e), False
        finally:
            self.setup_from = -1
            r.on_wait = m.beat
            self.merge(c)
            if c.refresh:  # its second refusal of the key asks the cloud, as the main's would
                m.refresh = True
        now = millis()
        if why:
            c.hang_up()
            if unit_fault:
                self.failed(now, why)
            else:
                logline("mesh", f"standby: the setup through unit {slot.unit} gave way: {why}")
                self.retry(now, f"gave way: {why}")
            return
        self.fails.pop(slot.unit, None)
        c.ready_since = now
        c.ready_flag = True
        self.e, self.via = c, via
        self.retries = 0
        self.rssi_at = now
        rssi = r.read_rssi(c.link) if c.link is not None else 0
        unit = c.stats_copy().gateway_unit
        with m.stats_lock:
            m.s.standby_unit = unit
            m.s.standby_rssi = rssi
            m.s.standby_ready_at = now
        self.set("up", f"ready through unit {unit}")
        logline(
            "mesh",
            f"standby ready through unit {unit}'s own address ({rssi} dBm): a drop of the main link now "
            "loses nothing",
        )

    def serve(self, now: int) -> None:
        m, c = self.main, self.e
        assert c is not None and c.link is not None
        c.drain()
        self.merge(c)
        # The pause and reconnect flags are the main engine's: an asked end is the main's to act on.
        end = c.check_link("")
        if end in (End.Dropped, End.Desynchronised):
            unit = c.stats_copy().gateway_unit
            text = (
                f"{reason_name(c.link.reason)} (0x{c.link.reason:02x})"
                if end == End.Dropped
                else f"desynchronised: {DESYNC_AFTER} bad MACs in a row"
            )
            with m.stats_lock:
                m.s.standby_drops += 1
            logline("mesh", f"standby through unit {unit} dropped: {text}")
            self.e = None
            c.hang_up()
            self.retry(now, f"dropped: {text}")
            return
        if elapsed(now, self.rssi_at, RSSI_EVERY_MS):
            self.rssi_at = now
            rssi = c.hci.read_rssi(c.link)
            with m.stats_lock:
                m.s.standby_rssi = rssi

    def keep_main(self) -> None:
        """While the standby's setup blocks: the main session's heartbeat, commands taken and reports
        read. The main session comes first: its drop, a command waiting for it, or a setup taking
        too long ends the setup (raised out of whatever wait called this)."""
        m = self.main
        m.beat()
        m.absorb_commands()
        if self.setup_from >= 0 and self.on_spare:
            # The setup waits on the second adapter: the main session's is read here.
            try:
                _pump_waiting(m.hci)
            except HciError as e:
                self.main_error = e
                raise _StandbyAbort("the main adapter failed") from e
        if m.link is not None:
            m.drain()
        if self.setup_from < 0:
            return
        took = age_ms(millis(), self.setup_from)
        if m.link is None or m.link.lost:
            raise _StandbyAbort("the main link dropped")
        if took > STANDBY_SETUP_MS:
            raise _StandbyAbort(f"the setup took more than {STANDBY_SETUP_MS // 1000} s")
        if took > STANDBY_SETUP_YIELD_MS and m.pending.count():
            raise _StandbyAbort("a command waits for the main session")

    def merge(self, c: _Engine) -> None:
        """Reports the standby read changed the model too: Home Assistant hears of them."""
        with model_lock:
            self.main.changed |= c.changed
            c.changed = 0

    def retry(self, now: int, why: str) -> None:
        self.retry_ms = STANDBY_RETRY_MS[min(self.retries, len(STANDBY_RETRY_MS) - 1)]
        self.retries += 1
        self.retry_from = now
        self.set("waiting", f"{why}; again in {self.retry_ms // 1000} s")

    def set(self, state: str, last: str | None = None) -> None:
        self.state = state
        idle = state in ("off", "waiting")
        if idle:
            self.on_spare = False
        dev = -1 if idle else self.radio().dev
        m = self.main
        with m.stats_lock:
            m.s.standby_state = state
            m.s.standby_dev = dev
            if state != "up":
                m.s.standby_unit = -1
                m.s.standby_rssi = 0
            if last is not None:
                m.s.standby_last = last


_e: _Engine | None = None


def _engine() -> _Engine:
    if _e is None:
        raise RuntimeError("mesh not started")
    return _e


def begin(
    network: Network,
    address: str,
    hci_dev: int | str = 0,
    standby: bool = True,
    hci_dev2: int | str | None = None,
) -> None:
    global _e
    if _e is not None:
        return
    _e = _Engine(network, address)
    _e.hci = Hci(hci_dev)
    _e.standby_on = standby
    if hci_dev2 is not None and _e.standby is not None:
        _e.standby.spare = Hci(hci_dev2)
    _e.thread.start()


def started() -> bool:
    return _e is not None


def submit(c: Command) -> tuple[bool, int]:
    """(taken, ticket). A command not taken has a ticket too, already finished as refused."""
    c.ticket = _next_ticket()
    with _journal_lock:
        _journal.received(c, c.at_ms)
    e = _e
    if e is None:
        with _journal_lock:
            _journal.finish(c.ticket, Outcome.Refused, millis())
        logerror("mesh", f"command {c.ticket} refused: no network loaded yet")
        return False, c.ticket
    with e.handoff_lock:
        gone = e.handoff.popleft() if len(e.handoff) >= HANDOFF_COMMANDS else None
        e.handoff.append(c)
    if gone is not None:
        with _journal_lock:
            _journal.finish(gone.ticket, Outcome.Overflow, millis())
    return True, c.ticket


def command(ticket: int) -> JournalEntry | None:
    with _journal_lock:
        found = _journal.find(ticket)
        return dataclasses.replace(found) if found is not None else None


def commands() -> list[JournalEntry]:
    with _journal_lock:
        n = _journal.count()
        return [dataclasses.replace(_journal.at(i)) for i in range(max(0, n - JOURNAL_ENTRIES), n)]


def reconnect() -> bool:
    """False with no network loaded: there is no session to redial."""
    if _e is None:
        return False
    _e.reconnect_flag.set()
    return True


def survey(active: bool = False) -> bool:
    """False with no network loaded: nothing would listen."""
    if _e is None:
        return False
    _e.survey_active = active
    _e.survey_flag.set()
    return True


def connect_via(unit: int) -> bool:
    e = _e
    if e is None:
        return False
    with e.stats_lock:
        # Under the lock, as the firmware: choose_target clears the flag under it when it dials the ask.
        ok = e.nodes.ask(e.adv, unit)
        if ok:
            e.reconnect_flag.set()
    return ok


def pause() -> None:
    if _e is not None:
        _e.pause_flag.set()


def wait_paused(timeout: float) -> bool:
    e = _e
    if e is None:
        return True
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if e.stats_copy().phase == Phase.Paused:
            return True
        time.sleep(0.05)
    return False


def take_refresh_request() -> bool:
    e = _e
    if e is None or not e.refresh:
        return False
    e.refresh = False
    return True


def settings() -> Settings:
    return Settings(
        INTERVAL_MIN * 1.25,
        INTERVAL_MAX * 1.25,
        SUPERVISION * 10,
        MTU,
        SCAN_MS,
        SURVEY_MS,
        CONNECT_TIMEOUT_MS,
        STEP_TIMEOUT_MS,
        BACKOFF_MS[-1],
    )


def stats() -> Stats:
    e = _e
    return e.stats_copy() if e is not None else Stats()


def advertisers() -> list[Advertiser]:
    e = _e
    if e is None:
        return []
    out = []
    with e.stats_lock:
        now = millis()  # inside the lock: every stamp read here was written before it
        for a in e.adv:
            if not a.used:
                continue
            out.append(
                Advertiser(
                    a.text,
                    a.rssi,
                    a.unit,
                    a.len,
                    a.protocol,
                    a.network,
                    a.connectable,
                    e.nodes.candidate(a, now),
                    e.nodes.distrusted(a.unit),
                    e.nodes.cool_left_ms(a.unit, now),
                    age_ms(now, a.seen),
                    a.scan_responses,
                )
            )
    out.sort(key=lambda x: -x.rssi)
    return out


def answerers() -> list[Answerer]:
    e = _e
    if e is None:
        return []
    with e.stats_lock:
        return sorted((dataclasses.replace(a) for a in e.answer_slots.values()), key=lambda a: -a.rssi)


def radio() -> Radio:
    e = _e
    return Radio(e.sessions_on, e.standby_on) if e is not None else Radio()


def set_radio(r: Radio) -> str | None:
    e = _e
    if e is None:
        return "no network loaded yet"
    if e.sessions_on != r.sessions:
        e.sessions_on = r.sessions
        if not r.sessions:
            e.reconnect_flag.set()
        logline("mesh", "sessions " + ("on" if r.sessions else "off: the session ends and none is dialled"))
    if e.standby_on != r.standby:
        e.standby_on = r.standby
        logline("mesh", "standby " + ("on" if r.standby else "off: the standby session ends"))
    return None


def failover() -> str | None:
    """Ends the main link as a drop would, for the standby to take over; None when asked, else why
    not."""
    e = _e
    if e is None:
        return "no network loaded yet"
    if e.standby is None or not e.standby.up():
        return "no standby session is up"
    e.failover_flag.set()
    return None


def adapter() -> Adapter:
    """The adapter the main session is on."""
    e = _e
    return e.adapter_of(e.hci.dev) if e is not None else Adapter()


def second_adapter() -> Adapter | None:
    """The other one, when HCI_DEV2 names one."""
    e = _e
    sb = e.standby if e is not None else None
    if e is None or sb is None or sb.spare is None:
        return None
    return e.adapter_of(sb.spare.dev)


def advert_address(unit: int) -> tuple[str, int] | None:
    e = _e
    if e is None:
        return None
    with e.stats_lock:
        for a in e.adv:
            if a.used and ((unit == -1 and a.network) or (unit >= 0 and not a.network and a.unit == unit)):
                return a.text, a.addr_type
    return None


def probe(p: Probe) -> tuple[int, str]:
    """(probe id, "") when taken; (0, why) when not."""
    e = _e
    if e is None:
        return 0, "no network loaded yet"
    with e.stats_lock:
        if e.probe_waiting.is_set():
            return 0, "a probe is already waiting"
        e.probe_ids += 1
        e.probe_res = ProbeResult(id=e.probe_ids, asked=p, address=p.addr)
        e.probe_waiting.set()
        return e.probe_ids, ""


def probe_result() -> ProbeResult:
    e = _e
    if e is None:
        return ProbeResult()
    with e.stats_lock:
        return dataclasses.replace(e.probe_res)


def probe_defaults() -> Probe:
    return Probe("", 0, INTERVAL_MIN, INTERVAL_MAX, LATENCY, SUPERVISION, SCAN_INTERVAL, SCAN_WINDOW, 3000, 1)


def ready() -> bool:
    return _e is not None and _e.ready_flag


def settling() -> bool:
    return _e is not None and _e.settling_flag


def heartbeat_age_ms() -> int:
    e = _e
    if e is None:
        return 0
    beat = e.heartbeat  # before the clock: the radio thread can stamp a newer one in between
    return age_ms(millis(), beat)


def alive() -> bool:
    """The radio thread is running (always true before begin)."""
    return _e is None or _e.thread.is_alive()


def take_changed() -> int:
    e = _e
    if e is None:
        return 0
    with model_lock:
        c, e.changed = e.changed, 0
    return c
