"""casambi-bridge: a Casambi lighting network on Home Assistant, from the host's Bluetooth adapter.
The network document (keys, units, scenes) comes from the Casambi cloud once and lives in the state
directory; after that the service needs only the adapter.

The radio runs in its own thread (mesh.py), the page and API in the web server's, cloud checks in
their own. This thread watches them and restarts the service if the radio stops going round.
"""

from __future__ import annotations

import os
import platform
import signal
import sys
import threading
import time
from typing import Any

from . import cloud, config, fixture_health, ha_mqtt, health, mesh, network_doc, store, web
from .casambi_crypto import self_test
from .casambi_model import Network
from .casambi_protocol import MAX_TESTED_PROTOCOL
from .cloud_schedule import CloudSchedule
from .log import describe, logerror, logline, uptime_ms
from .store import Store

# A refused key asks the cloud at most this often (Casambi revokes keys on any password or role
# change, and the cloud then has the new ones).
AUTO_REFRESH_MS = 60 * 60 * 1000
# Long enough for the API's reply to leave before the radio goes.
RESTART_DELAY_S = 0.5
# hang_up() waits at most the longest supervision timeout plus a second.
HANG_UP_WAIT_S = 8.0


def millis() -> int:
    return uptime_ms() & 0xFFFFFFFF


class Service:
    def __init__(self, cfg: config.Config) -> None:
        self.cfg = cfg
        self.store = Store(cfg.state_dir)
        self.network = Network()
        self.network_loaded = False
        self.stale_doc = False
        self.restart_cause = ""
        self.p256_ok = False
        self.cloud_text = "not fetched yet"
        self.schedule = CloudSchedule()
        self.cloud_asked = threading.Event()
        self.refresh_taken_at: int | None = None
        self.stop = threading.Event()
        self.restart_asked: str | None = None
        self.started_at = time.time()
        self.health = health.Record(since=self.started_at)
        self.fixtures = fixture_health.Watch()

    # ---------------------------------------------------------------- the network

    def use_network(self, doc: dict[str, Any]) -> bool:
        net, bad = network_doc.load_network(doc)
        if bad or net is None:
            logerror("network", f"network unusable: {bad}")
            return False
        self.network = net
        logline(
            "network",
            f'"{net.name}" revision {net.revision}: {len(net.units)} units, {len(net.types)} fixture types, '
            f"{len(net.scenes)} scenes, {len(net.groups)} groups",
        )
        if net.groups_skipped:
            logerror("network", f"{net.groups_skipped} groups skipped: an id outside 1-255 or taken")
        if net.protocol > MAX_TESTED_PROTOCOL:
            logerror(
                "network",
                f"protocol {net.protocol} is newer than any tested ({MAX_TESTED_PROTOCOL}): a handshake or "
                "state that fails may be why",
            )
        return True

    def load_stored(self) -> bool:
        doc = self.store.load()
        if doc is None or not self.use_network(doc):
            return False
        self.stale_doc = not network_doc.doc_current(doc)
        return True

    # ---------------------------------------------------------------- hooks for the web layer

    def cloud_status(self) -> str:
        return self.cloud_text

    def cloud_age_s(self) -> int:
        return ((millis() - self.schedule.ok_at) & 0xFFFFFFFF) // 1000 if self.schedule.done else -1

    def refresh_network(self) -> None:
        self.cloud_asked.set()

    def down_s(self) -> int:
        return health.down_s(self.health, mesh.ready(), time.time())

    def watch_fixtures(self) -> None:
        if not self.network_loaded:
            return
        with mesh.model_lock:
            rs = fixture_health.readings(self.network)
        self.fixtures.observe(rs, uptime_ms())

    def faults(self, within_ms: int, kinds: tuple[str, ...]) -> list[fixture_health.Check] | None:
        return self.fixtures.report(uptime_ms(), within_ms, kinds)

    def note_health(self) -> None:
        if health.note(self.health, mesh.ready(), time.time()):
            self.store.save_health(self.health)

    def ask_restart(self) -> str:
        self.restart_asked = "asked for over the web API"
        return "restarting; the service comes back by itself"

    def facts(self) -> web.BootFacts:
        return web.BootFacts(
            p256_ok=self.p256_ok,
            network_loaded=self.network_loaded,
            address_ok=True,
            network_current=not self.stale_doc,
        )

    def mqtt_state(self) -> web.MqttState:
        return web.MqttState(
            connected=ha_mqtt.connected(),
            state=ha_mqtt.state(),
            publish_age_s=ha_mqtt.publish_age_s(),
            reconnects=ha_mqtt.reconnects(),
            down_s=ha_mqtt.down_s(),
        )

    # ---------------------------------------------------------------- cloud

    def cloud_loop(self) -> None:
        while not self.stop.is_set():
            asked = self.cloud_asked.is_set()
            if not self.schedule.due(millis(), asked, self.network_loaded):
                # Asked but not due yet: the event is set, so waiting on it would return at once.
                (self.stop if asked else self.cloud_asked).wait(1 if asked else 5)
                continue
            self.cloud_asked.clear()
            try:
                self.check_cloud()
            except Exception as e:  # the thread must outlive any one check, or no check runs again
                self.schedule.failed(millis(), self.network_loaded)
                self.cloud_text = f"failed: {type(e).__name__}: {e}"
                logerror("cloud", f"check failed: {describe(e)}")

    def check_cloud(self) -> None:
        held = self.network.revision if self.network_loaded and not self.stale_doc else 0
        logline("cloud", f"checking the network (holding revision {self.network.revision})")
        started = millis()
        # Revision 0 asks for the whole network: a stale document would otherwise stay UPTODATE.
        r, doc, why = cloud.fetch(
            self.cfg.casambi_address,
            self.cfg.casambi_password,
            held,
            self.network.id if self.network_loaded else "",
        )
        logline("cloud", f"took {(millis() - started) & 0xFFFFFFFF} ms")
        if r == cloud.Result.Failed:
            self.schedule.failed(millis(), self.network_loaded)
            self.cloud_text = f"failed: {why}"
            logerror("cloud", why)
            return
        if r == cloud.Result.Unchanged:
            self.schedule.succeeded(millis())
            self.cloud_text = f"up to date at revision {self.network.revision}"
            logline("cloud", self.cloud_text)
            return
        assert doc is not None
        doc["format"] = network_doc.DOC_FORMAT
        if not self.store.save(doc):
            self.schedule.failed(millis(), self.network_loaded)
            self.cloud_text = "failed: the new network could not be stored"
            logerror("cloud", self.cloud_text)
            return
        # A changed network is only ever picked up by a restart: the radio thread and MQTT hold
        # references into the model, and a fresh start re-announces everything. What left the
        # network is retracted first: after the restart only the new revision is at hand.
        fresh, _ = network_doc.load_network(doc)
        if fresh is not None:
            ha_mqtt.retract(fresh)
        if not self.network_loaded:
            self.restart("the first network was fetched")
        elif self.stale_doc and doc["network"].get("revision") == self.network.revision:
            self.restart("the stored network was refreshed for this version")
        else:
            self.restart("the network changed in the cloud")

    def refresh_on_refusal(self) -> None:
        if (
            self.refresh_taken_at is not None
            and (millis() - self.refresh_taken_at) & 0xFFFFFFFF < AUTO_REFRESH_MS
        ):
            return
        if not mesh.take_refresh_request():
            return
        self.refresh_taken_at = millis()
        self.cloud_asked.set()

    # ---------------------------------------------------------------- lifecycle

    def restart(self, why: str) -> None:
        """Ends the Bluetooth session cleanly, records why, and exits; the container's restart
        policy brings the service back."""
        logline("boot", f"restarting: {why}")
        self.store.put_restart_cause(why)
        self.shutdown()
        os._exit(0)

    def shutdown(self, stopped: bool = False) -> None:
        """stopped: asked to stop by a signal, not restarting. The time until the next start is then
        not counted as down (Store.load_health)."""
        if mesh.started():
            mesh.pause()
            mesh.wait_paused(HANG_UP_WAIT_S)
        self.note_health()
        if stopped:
            self.store.save_health(self.health, stopped_at=time.time())
        ha_mqtt.end()

    def run(self) -> int:
        cfg = self.cfg
        if not self.store.begin():
            return 1
        self.restart_cause = self.store.take_restart_cause()
        self.health = self.store.load_health(time.time())
        logline(
            "boot",
            f"casambi-bridge {cfg.build}, Python {platform.python_version()}, pid {os.getpid()}"
            + (f", restarted: {self.restart_cause}" if self.restart_cause else ""),
        )
        self.p256_ok = self_test()
        if self.p256_ok:
            logline("boot", "P-256 self-test passed")
        else:
            logerror("boot", "P-256 self-test FAILED: the handshake cannot work")
        self.network_loaded = self.load_stored()
        if not self.network_loaded:
            logline("boot", "no stored network: fetching it from the cloud")
        elif self.stale_doc:
            logline(
                "boot",
                f"the stored network predates this version's format {network_doc.DOC_FORMAT}: fetching the "
                "whole network once",
            )
            self.cloud_asked.set()
        if self.network_loaded:
            self.cloud_text = f"using the stored revision {self.network.revision}; cloud not checked yet"
            # The first check a minute in, not at once: a restart loop must not hammer the cloud.
            self.schedule.postpone(millis())
            self.schedule.ok_at = (millis() - CloudSchedule.EVERY_MS + 60000) & 0xFFFFFFFF
            self.schedule.done = False

        web.begin(
            cfg,
            self.network,
            web.Hooks(
                restart_cause=lambda: self.restart_cause,
                cloud_status=self.cloud_status,
                cloud_age_s=self.cloud_age_s,
                refresh_network=self.refresh_network,
                restart=self.ask_restart,
                facts=self.facts,
                started_at=self.started_at,
                mqtt=self.mqtt_state if cfg.mqtt_enabled else None,
                down_s=self.down_s,
                faults=self.faults,
            ),
        )
        ids = {k: v for k, v in self.store.load_json(store.HA_ENTITY_IDS).items() if isinstance(v, str)}
        if ids:
            logline("mqtt", f"{len(ids)} entities get the entity_ids of the integration they replace")
        ha_mqtt.begin(
            cfg,
            self.network,
            ids,
            self.store.load_json(store.HA_BUTTONS),
            lambda b: self.store.save_json(store.HA_BUTTONS, b),
        )
        if self.network_loaded:
            mesh.begin(self.network, cfg.casambi_address, cfg.hci_dev, cfg.standby, cfg.hci_dev2)
        threading.Thread(target=self.cloud_loop, name="cloud", daemon=True).start()

        def on_signal(signum: int, _frame: Any) -> None:
            logline("boot", f"stopping: {signal.Signals(signum).name}")
            self.stop.set()

        signal.signal(signal.SIGTERM, on_signal)
        signal.signal(signal.SIGINT, on_signal)

        while not self.stop.wait(0.5):
            self.note_health()
            self.watch_fixtures()
            self.refresh_on_refusal()
            if self.restart_asked is not None:
                time.sleep(RESTART_DELAY_S)
                self.restart(self.restart_asked)
            ha_mqtt.loop()
            if not mesh.alive():
                logerror("boot", "the radio thread ended; restarting")
                self.restart("the radio thread died")
            age = mesh.heartbeat_age_ms()
            if age > mesh.LOOP_STUCK_MS:
                logerror("boot", f"the radio thread has not run for {age // 1000}s; restarting")
                self.restart("the radio thread stalled")
        self.shutdown(stopped=True)
        logline("boot", "stopped")
        return 0


def _thread_died(args: threading.ExceptHookArgs) -> None:
    """Any thread that ends on an exception says so where /api/log and /errors show it."""
    name = args.thread.name if args.thread is not None else "?"
    if args.exc_value is not None:
        logerror("boot", f"thread {name} ended: {describe(args.exc_value)}")


def main() -> int:
    threading.excepthook = _thread_died
    try:
        cfg = config.from_env()
    except ValueError as e:
        print(f"casambi-bridge: {e}", file=sys.stderr)
        return 2
    return Service(cfg).run()


if __name__ == "__main__":
    sys.exit(main())
