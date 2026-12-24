"""Top-level orchestrator for Bluetooth audio device management.

Coordinates all sub-components: BlueZ adapter, pairing agent, device
management, PulseAudio, reconnection, keep-alive, and the web server.
"""

import asyncio
import collections
import json
import logging
import os
import time

from dbus_next.aio import MessageBus
from dbus_next import BusType, Message, MessageType
from dbus_next.errors import DBusError, InterfaceNotFoundError

from .audio.keepalive import KeepAliveService
from .audio.link_diag import LinkDiagnostics
from .audio.mpd import MPDManager
from .audio.pulse import PulseAudioManager, run_pactl
from .bluez.adapter import BluezAdapter, SpeakerAdapterError
from .bluez.agent import PairingAgent
from .bluez.constants import cod_major_label
from .bluez.device import BluezDevice, address_to_path
from .bluez.media_player import AVRCPMediaPlayer
from .config import AppConfig
from .persistence.store import PersistenceStore
from .reconnect import ReconnectService
from .web.events import EventBus

logger = logging.getLogger(__name__)


def _dbus_val(variant, default=None):
    """Unwrap a D-Bus Variant, or return *default* if *variant* is None."""
    if variant is None:
        return default
    return variant.value if hasattr(variant, "value") else variant


# How BlueZ ends a connect to a speaker that does not answer.  With a paired
# dual-mode speaker it tries LE after the page timeout, so what comes back is
# the LE error (seen with a Bose that was switched off).
_NO_ANSWER_ERRORS = (
    "br-connection-page-timeout",
    "br-connection-timeout",
    "le-connection-abort-by-local",
    "le-connection-timeout",
    "Page Timeout",
    "Host is down",
)


def classify_signal(rssi: int | None) -> str | None:
    """Classify RSSI (dBm) into a signal quality label."""
    if rssi is None:
        return None
    if rssi > -50:
        return "excellent"
    if rssi > -65:
        return "good"
    if rssi > -75:
        return "fair"
    if rssi > -85:
        return "weak"
    return "very_weak"


# Common Bluetooth USB vendor IDs → friendly vendor names.
# Used as a last-resort fallback when both sysfs and the Supervisor's
# udev database lack a human-readable product name.
_USB_BT_VENDORS: dict[str, str] = {
    "8087": "Intel",
    "0cf3": "Qualcomm / Atheros",
    "0a5c": "Broadcom",
    "0bda": "Realtek",
    "2357": "TP-Link",
    "0a12": "Cambridge Silicon Radio",
    "413c": "Dell",
    "0489": "Foxconn / Hon Hai",
    "13d3": "IMC Networks",
    "04ca": "Lite-On",
    "0930": "Toshiba",
}


class BluetoothAudioManager:
    """Central orchestrator for the Bluetooth Audio Manager app."""

    SINK_POLL_INTERVAL = 5  # seconds between sink state polls
    SINK_POLL_TIMEOUT = 15  # seconds one poll may take (it can include a pactl run)
    PULSE_RETURN_SETTLE = 5  # seconds a returned PulseAudio gets to load its Bluetooth modules
    SCAN_RESUME_STAGGER = 2  # seconds between stream restarts after a scan
    USER_DISCONNECT_WINDOW = 30  # seconds a user-initiated disconnect flag stays valid
    ADAPTER_RETURN_SETTLE = 5  # seconds to let a re-added adapter power up before restarting
    ADAPTER_WAIT_INTERVAL = 5  # seconds between looks for a usable adapter
    MOVE_SEARCH_TIME = 40  # seconds to find a speaker on the adapter it moves to
    MPD_SELF_HEAL_GRACE = 10  # seconds MPD must be missing before self-heal steps in
    MPD_SELF_HEAL_COOLDOWN = 30  # min seconds between MPD self-heal attempts per device
    RSSI_REFRESH_INTERVAL = 60  # seconds between silent discovery bursts
    RSSI_REFRESH_DURATION = 5   # seconds per silent discovery burst
    MAX_RECENT_EVENTS = 50  # ring buffer size for MPRIS/AVRCP events

    def __init__(self, config: AppConfig):
        self.config = config
        self._adapter_path: str | None = None  # resolved in start()
        self.bus: MessageBus | None = None
        self.adapter: BluezAdapter | None = None
        self.agent: PairingAgent | None = None
        self.pulse: PulseAudioManager | None = None
        self.store: PersistenceStore | None = None
        self.reconnect_service: ReconnectService | None = None
        self._keepalives: dict[str, KeepAliveService] = {}  # per-device keep-alive
        self._pending_suspends: dict[str, asyncio.Task] = {}  # addr → delayed suspend task
        self._auto_disconnect_tasks: dict[str, asyncio.Task] = {}  # addr → auto-disconnect timer
        self._suspended_sinks: set[str] = set()  # addresses with suspended sinks
        self._mpd_instances: dict[str, MPDManager] = {}  # addr → per-device MPD
        self._stream_restart_tasks: dict[str, asyncio.Task] = {}  # addr → re-open after a move back
        self._mpd_start_locks: dict[str, asyncio.Lock] = {}  # addr → serialises MPD starts
        self._mpd_self_heal_at: dict[str, float] = {}  # addr → monotonic time of last self-heal
        self._mpd_missing_since: dict[str, float] = {}  # addr → monotonic time MPD was first seen missing
        self._last_avrcp_device: tuple[str, float] | None = None  # (addr, timestamp)
        self.media_player: AVRCPMediaPlayer | None = None
        self.managed_devices: dict[str, BluezDevice] = {}
        self._web_server = None
        self.event_bus = EventBus()
        self.link_diag = LinkDiagnostics(config, self.event_bus, self._broadcast_toast)
        self._link_diag_task: asyncio.Task | None = None
        self._sink_poll_task: asyncio.Task | None = None
        self._rssi_poll_task: asyncio.Task | None = None
        self._connected_rssi: dict[str, int | None] = {}  # addr → last RSSI
        self._rssi_timestamp: dict[str, float] = {}  # addr → time.time() of last RSSI update
        self._last_rssi_refresh_start: float = 0.0  # time.time() when last refresh burst started
        self._last_sink_snapshot: str = ""
        # Sinks the 5 s poll last saw in state "running" — a second, independent
        # source for "is audio flowing" next to the PA event callbacks.
        self._poll_running_sinks: set[str] = set()
        self.last_played_at: float = float("-inf")  # monotonic; keep-alive does not count
        self.sink_names: set[str] = set()  # all Bluetooth sinks at the last poll
        self._pulse_down: bool = False  # PulseAudio lost, or not there yet at startup
        self._last_signaled_volume: dict[str, int] = {}  # addr → raw 0-127
        self._last_pa_volume: dict[str, int] = {}  # addr → last PA vol% seen by the MPD sync
        self._hw_volume_set_at: dict[str, float] = {}  # addr → monotonic time the app set it for MPD
        self._device_connect_time: dict[str, float] = {}  # addr → time.time()
        self._connecting: set[str] = set()  # addrs with connection in progress
        self._unreachable: set[str] = set()  # addrs that dropped the link or did not answer
        self._suppress_reconnect: set[str] = set()  # addresses with user-initiated disconnect
        self._suppress_reconnect_at: dict[str, float] = {}  # addr → monotonic time flag was set
        self._a2dp_attempts: dict[str, int] = {}  # addr → consecutive A2DP activation failures
        self._null_hfp_registered: bool = False  # tracks null HFP handler state
        self._recent_disconnects: dict[str, float] = {}  # addr → time.time() for burst detection
        # Ring buffers so WebSocket clients get recent events on reconnect
        self.recent_mpris: collections.deque = collections.deque(maxlen=self.MAX_RECENT_EVENTS)
        self.recent_avrcp: collections.deque = collections.deque(maxlen=self.MAX_RECENT_EVENTS)
        self._running_sinks: set[str] = set()  # sink names currently in 'running' state
        self._device_lifecycle_locks: dict[str, asyncio.Lock] = {}  # per-device lifecycle lock
        # Adapter re-index handling (see _on_adapter_lifecycle_signal)
        self._adapter_address: str | None = None  # MAC of the adapter we bound to at startup
        self._adapter_lost: bool = False
        # Adapter missing or replaced: shown on the main page until resolved
        self._adapter_problem: dict | None = None
        self._adapter_unpaired: bool = False  # no stored speaker is paired with this adapter
        self._adapter_restart_task: asyncio.Task | None = None
        self._adapter_wait_task: asyncio.Task | None = None  # no usable adapter at startup
        # Additional adapters that speakers are paired with (see _extra_assignments)
        self._extra_adapters: dict[str, BluezAdapter] = {}  # adapter MAC → wrapper
        self._extra_wait_tasks: dict[str, asyncio.Task] = {}  # adapter MAC → waiting for it
        # Set when the app must restart itself and the Supervisor API is unavailable;
        # __main__ then shuts down cleanly and exits so s6 restarts the service.
        self.restart_requested: asyncio.Event = asyncio.Event()
        # Scanning state
        self._scanning: bool = False
        self._scan_task: asyncio.Task | None = None
        self._scan_found: set[str] = set()  # unpaired addrs the last user scan found
        self._scan_resume: list[str] = []  # streams to restart when the scan ends
        self._scan_debounce_handle: asyncio.TimerHandle | None = None
        self._pending_toasts: list[dict] = []  # toasts queued before any WS client connects

    def _mpd_stream_owner(self, proplist) -> str | None:
        """Map a PulseAudio stream to the speaker whose MPD daemon created it."""
        pid = str(proplist.get("application.process.id", "")) if proplist else ""
        if not pid:
            return None
        for address, mpd in self._mpd_instances.items():
            if mpd.pid is not None and str(mpd.pid) == pid:
                return address
        return None

    def _reschedule_failed_explicit_connect(self, address: str) -> None:
        """Restore automatic recovery after an explicit connection failure."""
        if not self.reconnect_service or not self.config.auto_reconnect:
            return
        if address in self._suppress_reconnect and not self._suppression_is_stale(address):
            # connect_device() cleared the flag when it started, so it was set
            # by a disconnect the user asked for while we were connecting.
            logger.info("Not retrying %s: the user disconnected it meanwhile", address)
            return
        logger.info(
            "Explicit connection to %s failed; restoring auto-reconnect", address
        )
        self.reconnect_service.handle_disconnect(address)

    def _suppress_auto_reconnect(self, address: str) -> None:
        """Mark the *next* disconnect of *address* as user-initiated.

        The flag is consumed by that disconnect event — but if the event
        never comes (the device was already gone, or a concurrent connect
        returned early without clearing it) it used to linger until some
        unrelated drop hours later, which was then silently treated as
        "user-initiated" and never reconnected (#317).  It is therefore
        only honoured for USER_DISCONNECT_WINDOW seconds.
        """
        self._suppress_reconnect.add(address)
        self._suppress_reconnect_at[address] = time.monotonic()

    def _clear_auto_reconnect_suppression(self, address: str) -> None:
        self._suppress_reconnect.discard(address)
        self._suppress_reconnect_at.pop(address, None)

    def _suppression_is_stale(self, address: str) -> bool:
        # Flags without a timestamp (the HFP cycle sets and clears its own
        # around a bounded operation) are always current.
        set_at = self._suppress_reconnect_at.get(address)
        return set_at is not None and time.monotonic() - set_at > self.USER_DISCONNECT_WINDOW

    # -- Adapter re-index handling --------------------------------------
    #
    # The adapter path is resolved once at startup and baked into the
    # adapter proxy, the AVRCP player registration, every cached BluezDevice
    # and the reconnect logic.  When the USB adapter drops off the bus and
    # comes back (often under a new index, hci0 -> hci2) all of that is
    # stale: reconnects fail with "Method Connect doesn't exist" and nothing
    # recovers until the app is restarted by hand.
    #
    # Rebuilding every one of those objects in place would touch most of the
    # manager.  A restart is what users already do manually, rebuilds
    # everything from scratch, and costs nothing extra here — every
    # Bluetooth link on that adapter is already gone.  So: notice when *our*
    # adapter (matched by MAC, never "any adapter") reappears and restart.
    # If it never comes back nothing happens — in "auto" mode restarting
    # without it could grab a different adapter that belongs to someone else.

    def _on_adapter_lifecycle_signal(self, msg) -> None:
        """Watch ObjectManager signals for our adapter going away and returning."""
        if (
            msg.message_type != MessageType.SIGNAL
            or msg.path != "/"
            or msg.member not in ("InterfacesRemoved", "InterfacesAdded")
            or not msg.body
            or len(msg.body) < 2
        ):
            return
        obj_path, ifaces = msg.body[0], msg.body[1]

        if msg.member == "InterfacesRemoved":
            if obj_path == self._adapter_path and "org.bluez.Adapter1" in (ifaces or ()):
                self._adapter_lost = True
                logger.warning(
                    "Bluetooth adapter %s (%s) disappeared from BlueZ — "
                    "waiting for it to come back",
                    self._adapter_path, self._adapter_address or "unknown MAC",
                )
                self._set_adapter_problem("missing", self._adapter_address)
                if self.reconnect_service:
                    self.reconnect_service.cancel_all()
            elif "org.bluez.Adapter1" in (ifaces or ()):
                self._on_extra_adapter_removed(obj_path)
            return

        # InterfacesAdded
        if not isinstance(ifaces, dict) or "org.bluez.Adapter1" not in ifaces:
            return
        if not self._adapter_address:
            return
        # Also accept the adapter we wanted at startup but had to replace.
        wanted = {self._adapter_address, (self._adapter_problem or {}).get("expected")}
        props = ifaces.get("org.bluez.Adapter1") or {}
        raw = props.get("Address")
        address = raw.value if hasattr(raw, "value") else raw
        if not address:
            return
        if str(address).upper() not in wanted:
            if (
                self._adapter_lost
                and str(address).upper() not in self._extra_assignments().values()
            ):
                # Ours is gone and a different one is here: a swap. Its slot
                # (hciN) may be ours, but none of our pairings are on it.
                self._set_adapter_problem(
                    "changed", self._adapter_address, str(address).upper(),
                )
            return  # not ours — never adopt it without the user choosing
        if obj_path == self._adapter_path and not self._adapter_lost:
            return  # nothing changed as far as we know
        if self._adapter_restart_task and not self._adapter_restart_task.done():
            return
        logger.warning(
            "Bluetooth adapter %s is back as %s (was %s) — restarting the app "
            "so every Bluetooth object is rebuilt",
            str(address).upper(), obj_path, self._adapter_path,
        )
        self._adapter_restart_task = asyncio.create_task(
            self._restart_after_adapter_return()
        )

    # -- Additional adapters --
    #
    # A speaker can be paired with another adapter than the main one, to spread
    # several streams over more than one radio.  Which one is stored with the
    # speaker when it is paired there (its "adapter" setting).  Everything that
    # is not tied to a speaker, such as scanning, stays with the main adapter,
    # and without such a speaker nothing here does anything.

    def _extra_assignments(self) -> dict[str, str]:
        """Speakers paired with an additional adapter: address -> adapter MAC."""
        return {
            d["address"]: d["adapter"]
            for d in (self.store.devices if self.store else [])
            if d.get("adapter") and d["adapter"] != self._adapter_address
        }

    def _adapter_path_for(self, address: str) -> str | None:
        """Path of the adapter a speaker uses, None while that one is missing."""
        mac = self._extra_assignments().get(address)
        if mac is None:
            return self._adapter_path
        adapter = self._extra_adapters.get(mac)
        return adapter.adapter_path if adapter else None

    def _adapters_in_use(self) -> list[BluezAdapter]:
        """The main adapter and the additional ones that speakers use."""
        assigned = set(self._extra_assignments().values())
        extra = [a for mac, a in self._extra_adapters.items() if mac in assigned]
        return [self.adapter, *extra] if self.adapter else extra

    async def _use_adapter(self, mac: str) -> BluezAdapter:
        """The adapter with this MAC, set up for use if it was not yet."""
        if mac == self._adapter_address:
            return self.adapter
        if mac in self._extra_adapters:
            return self._extra_adapters[mac]
        found = next(
            (a for a in await BluezAdapter.list_all(self.bus) if a["address"].upper() == mac),
            None,
        )
        if found is None:
            raise SpeakerAdapterError(
                f"Bluetooth adapter {mac} is not available. Is it plugged in?"
            )
        adapter = BluezAdapter(self.bus, found["path"])
        await adapter.initialize()
        if self.media_player:
            try:
                await self.media_player.add_adapter(adapter.adapter_path)
            except Exception as e:
                logger.warning("AVRCP media player registration on %s failed: %s", found["path"], e)
        self._extra_adapters[mac] = adapter
        logger.info("Also using Bluetooth adapter %s (%s)", found["path"], mac)
        return adapter

    def _on_extra_adapter_removed(self, path: str) -> None:
        """An additional adapter went away: only its speakers are affected."""
        mac = next((m for m, a in self._extra_adapters.items() if a.adapter_path == path), None)
        if mac is None:
            return
        del self._extra_adapters[mac]
        if self.media_player:
            self.media_player.forget_adapter(path)
        speakers = [a for a, m in self._extra_assignments().items() if m == mac]
        logger.warning(
            "Bluetooth adapter %s (%s) disappeared from BlueZ, used by %s",
            path, mac, ", ".join(speakers) or "no speaker",
        )
        if not speakers:
            return
        for address in speakers:
            if address in self._device_connect_time:
                self._on_device_disconnected(address)
            if self.reconnect_service:
                self.reconnect_service.cancel_reconnect(address)
            device = self.managed_devices.pop(address, None)
            if device:
                device.cleanup()
        self._broadcast_toast(
            f"Bluetooth adapter {mac} was disconnected. Its speakers reconnect when it is back.",
            "warning",
        )
        self._start_waiting_for(mac)

    def _start_waiting_for(self, mac: str) -> None:
        self._extra_wait_tasks[mac] = asyncio.create_task(self._wait_for_extra_adapter(mac))

    async def _wait_for_extra_adapter(self, mac: str) -> None:
        """Use an additional adapter again once it is there and powered.

        Unlike the main adapter it needs no app restart, which would interrupt
        the speakers on the other adapters.
        """
        while True:
            await asyncio.sleep(self.ADAPTER_WAIT_INTERVAL)
            speakers = [a for a, m in self._extra_assignments().items() if m == mac]
            if not speakers:
                return
            try:
                await self._use_adapter(mac)
                break
            except Exception as e:
                logger.debug("Adapter %s cannot be used yet: %s", mac, e)
        for address in speakers:
            try:
                device = await self._get_or_create_device(address)
                if await device.is_connected():
                    self._on_device_connected(address)
                    continue
            except Exception as e:
                logger.warning("Could not initialize stored device %s: %s", address, e)
            if self.reconnect_service:
                self.reconnect_service.cancel_reconnect(address)
                self.reconnect_service.handle_disconnect(address)
        await self._broadcast_devices()

    async def _restart_after_adapter_return(self) -> None:
        """Give the returned adapter a moment, then restart the app."""
        await asyncio.sleep(self.ADAPTER_RETURN_SETTLE)
        self._broadcast_status("Bluetooth adapter re-appeared — restarting app...")
        if await self._request_self_restart():
            return
        logger.warning(
            "Supervisor restart unavailable — shutting down so the service "
            "supervisor restarts the app"
        )
        self.restart_requested.set()

    async def _request_self_restart(self) -> bool:
        """Ask the Supervisor to restart this app (same as the UI button)."""
        import aiohttp

        token = os.environ.get("SUPERVISOR_TOKEN")
        if not token:
            return False
        for url in ("http://supervisor/addons/self/restart",
                    "http://172.30.32.2/addons/self/restart"):
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.post(
                        url,
                        headers={"Authorization": f"Bearer {token}"},
                        timeout=aiohttp.ClientTimeout(total=30),
                    ) as resp:
                        if resp.status == 200:
                            logger.info("App restart requested via Supervisor")
                            return True
                        body = await resp.text()
                        logger.warning(
                            "App restart via %s returned %d: %s", url, resp.status, body,
                        )
            except asyncio.CancelledError:
                # The Supervisor is stopping us — that is the restart working.
                raise
            except Exception as e:
                logger.warning("App restart via %s failed: %s", url, e)
        return False

    @property
    def adapter_problem(self) -> dict | None:
        """Why the Bluetooth adapter needs the user's attention, or None."""
        return self._adapter_problem

    @property
    def adapter_unusable(self) -> bool:
        """True while connecting to stored speakers cannot work."""
        return (self._adapter_lost or self._adapter_unpaired) and not self._extra_assignments()

    def _set_adapter_problem(
        self, kind: str | None, expected: str | None = None, current: str | None = None,
    ) -> None:
        """Record the problem (``kind=None`` clears it) and tell the UI."""
        if kind is None:
            self._adapter_problem = None
        else:
            title, message = {
                "none": (
                    "No Bluetooth adapter found",
                    "Home Assistant cannot see a Bluetooth adapter. Plug one in. If Home "
                    "Assistant runs in a virtual machine, check that the adapter is passed "
                    "through to it. The app restarts by itself when an adapter is found.",
                ),
                "off": (
                    "Bluetooth adapter is off",
                    f"The adapter ({current or 'unknown'}) is there but not powered on, and "
                    "this app does not switch adapters on. Unplug it and plug it back in, or "
                    "restart the Home Assistant host. The app restarts by itself when the "
                    "adapter is on.",
                ),
                "missing": (
                    "Bluetooth adapter disconnected",
                    f"The adapter this app uses ({expected or 'unknown'}) is no longer "
                    "available. Plug it back in, or go to Settings > Bluetooth Adapters "
                    "and select another one.",
                ),
                "changed": (
                    "Bluetooth adapter changed",
                    f"The adapter this app was using ({expected or 'unknown'}) is gone and "
                    f"a different one ({current or 'unknown'}) was found. Go to Settings > "
                    "Bluetooth Adapters, select the adapter to use, then pair your "
                    "speakers again.",
                ),
                "fallback": (
                    "Selected Bluetooth adapter not found",
                    f"The adapter you selected ({expected or 'unknown'}) is not available, "
                    f"so the app is using another one ({current or 'unknown'}). Your "
                    "speakers are not affected. To keep using it, go to Settings > "
                    "Bluetooth Adapters and click \"Always use this\". Otherwise, plug "
                    "the selected one back in.",
                ),
            }[kind]
            self._adapter_problem = {
                "kind": kind, "expected": expected, "current": current,
                "title": title, "message": message,
            }
            logger.error("%s: %s", title, message)
        self.event_bus.emit("adapter_problem", {"problem": self._adapter_problem})

    def _require_usable_adapter(self, address: str | None = None, *, pairing: bool = False) -> None:
        """Fail with a clear reason instead of an obscure D-Bus error.

        Pairing is still possible on a replacement found at startup; it is not
        once the adapter we are bound to has gone.  A speaker (*address*) on an
        additional adapter does not depend on the main one.
        """
        if (
            self._adapter_lost or (self._adapter_unpaired and not pairing)
        ) and address not in self._extra_assignments():
            raise RuntimeError((self._adapter_problem or {}).get("message") or (
                "The Bluetooth adapter has changed or is missing. Go to Settings > "
                "Bluetooth Adapters and select the adapter to use."
            ))

    async def _stored_device_paired_here(self) -> bool:
        """Whether any stored speaker of the main adapter is paired with it."""
        from .bluez.constants import BLUEZ_SERVICE, DEVICE_INTERFACE, OBJECT_MANAGER_INTERFACE

        intro = await self.bus.introspect(BLUEZ_SERVICE, "/")
        proxy = self.bus.get_proxy_object(BLUEZ_SERVICE, "/", intro)
        objects = await proxy.get_interface(
            OBJECT_MANAGER_INTERFACE
        ).call_get_managed_objects()
        stored = {d["address"] for d in self.store.devices} - self._extra_assignments().keys()
        for path, ifaces in objects.items():
            props = ifaces.get(DEVICE_INTERFACE)
            if (
                props
                and path.startswith(self._adapter_path + "/")
                and _dbus_val(props.get("Address"), "") in stored
                and _dbus_val(props.get("Paired"), False)
            ):
                return True
        return False

    async def _check_adapter_at_startup(self) -> None:
        """Notice that the adapter was swapped while the app was not running.

        A chosen adapter (MAC) that is absent is always reported.  In "auto"
        mode there is no choice to compare with, so compare with the adapter
        used last time — and stay quiet if the stored speakers are paired with
        the new one, or there are none, because then nothing is broken.
        """
        cfg = self.config
        current = self._adapter_address
        if not current:
            return
        expected = (cfg.bt_adapter if cfg.bt_adapter_is_mac else cfg.last_adapter).upper()
        if expected and expected != current:
            paired_here = True
            if len(self.store.devices) > len(self._extra_assignments()):
                try:
                    paired_here = await self._stored_device_paired_here()
                except Exception as e:
                    logger.debug("Could not check pairings on %s: %s", self._adapter_path, e)
            if cfg.bt_adapter_is_mac or not paired_here:
                self._adapter_unpaired = not paired_here
                self._set_adapter_problem(
                    "fallback" if paired_here else "changed", expected, current,
                )
                return
        self._remember_adapter(current)

    def _remember_adapter(self, address: str) -> None:
        if self.config.last_adapter == address:
            return
        self.config.last_adapter = address
        try:
            self.config.save_settings()
        except OSError as e:
            logger.warning("Could not save the adapter in use: %s", e)

    def _adapter_accepted_by_pairing(self) -> None:
        """The user paired a speaker with a replacement adapter found at startup."""
        if not self._adapter_problem or self._adapter_lost:
            return
        self._adapter_unpaired = False
        # An explicitly chosen adapter is still missing, so keep saying so, but
        # no longer ask to select another one: that would clear the pairings.
        if self.config.bt_adapter_is_mac:
            self._set_adapter_problem(
                "fallback", self._adapter_problem.get("expected"), self._adapter_address,
            )
        else:
            self._remember_adapter(self._adapter_address)
            self._set_adapter_problem(None)

    async def _list_adapters_or_none(self) -> list[dict]:
        """All adapters, or an empty list if BlueZ is not running or not ready."""
        try:
            return await BluezAdapter.list_all(self.bus)
        except (DBusError, InterfaceNotFoundError) as e:
            # Asked again every few seconds: only the first failure is news
            level = logging.DEBUG if self._adapter_problem else logging.WARNING
            logger.log(level, "Could not ask BlueZ for adapters: %s", e)
            return []

    def _adapter_to_start_on(self, adapters: list[dict]) -> dict | None:
        """The adapter startup would use, or None if there is none.

        Mirrors _resolve_adapter_path(): the selected one if present, else a
        powered one, else any.
        """
        wanted = self.config.bt_adapter.upper()
        for a in adapters:
            if wanted in (a["address"].upper(), a["name"].upper()):
                return a
        return next((a for a in adapters if a["powered"]), adapters[0] if adapters else None)

    async def _adapter_ready_at_startup(self) -> bool:
        """Report a missing or powered-off adapter; True if there is none to report."""
        adapter = self._adapter_to_start_on(await self._list_adapters_or_none())
        if adapter and adapter["powered"]:
            return True
        kind = "off" if adapter else "none"
        if (self._adapter_problem or {}).get("kind") != kind:
            self._set_adapter_problem(kind, current=adapter and adapter["address"])
        return False

    async def _wait_for_adapter(self) -> None:
        """Restart the app once an adapter it can start on shows up."""
        while True:
            await asyncio.sleep(self.ADAPTER_WAIT_INTERVAL)
            try:
                if not await self._adapter_ready_at_startup():
                    continue
            except Exception as e:
                logger.warning("Looking for a Bluetooth adapter failed: %s", e)
                continue
            logger.info("A Bluetooth adapter is available")
            await self._restart_after_adapter_return()
            return

    async def _resolve_adapter_path(self) -> str:
        """Resolve the configured bt_adapter to a BlueZ D-Bus path.

        Handles three formats:
        - "auto"                → first powered adapter (or /org/bluez/hci0)
        - "78:20:51:F5:F1:07"  → look up by MAC address
        - "hci1" (legacy)      → look up by HCI name, migrate to MAC
        """
        cfg = self.config
        adapters = await BluezAdapter.list_all(self.bus)

        if cfg.bt_adapter == "auto":
            powered = [a for a in adapters if a["powered"]]
            if len(powered) > 1:
                # Multiple powered adapters — prefer the one with most paired audio devices
                choice = await self._pick_best_adapter(powered)
            else:
                choice = powered[0] if powered else (adapters[0] if adapters else None)
            if choice:
                logger.info("Auto-selected adapter %s (%s)", choice["name"], choice["address"])
                return choice["path"]
            return "/org/bluez/hci0"

        if cfg.bt_adapter_is_mac:
            # New format: look up by MAC address
            match = next((a for a in adapters if a["address"] == cfg.bt_adapter), None)
            if match:
                logger.info(
                    "Resolved adapter MAC %s → %s", cfg.bt_adapter, match["path"],
                )
                return match["path"]
            # Configured adapter not found — fall back to auto for this session
            logger.warning(
                "Configured adapter %s not found — falling back to auto "
                "(adapter may be disconnected; settings preserved)",
                cfg.bt_adapter,
            )
            powered = [a for a in adapters if a["powered"]]
            choice = powered[0] if powered else (adapters[0] if adapters else None)
            return choice["path"] if choice else "/org/bluez/hci0"

        # Legacy format: HCI name like "hci1"
        match = next((a for a in adapters if a["name"] == cfg.bt_adapter), None)
        if match:
            logger.info(
                "Migrating legacy adapter setting %s → %s",
                cfg.bt_adapter, match["address"],
            )
            cfg.bt_adapter = match["address"]
            cfg.save_settings()
            return match["path"]
        # Legacy HCI name not found — fall back
        logger.warning(
            "Legacy adapter %s not found — falling back to auto",
            cfg.bt_adapter,
        )
        powered = [a for a in adapters if a["powered"]]
        choice = powered[0] if powered else (adapters[0] if adapters else None)
        return choice["path"] if choice else "/org/bluez/hci0"

    async def _pick_best_adapter(self, adapters: list[dict]) -> dict:
        """Pick the powered adapter with the most paired audio devices.

        Tie-break: first in *adapters* list (i.e. lowest hci index).
        """
        from .bluez.constants import (
            BLUEZ_SERVICE, OBJECT_MANAGER_INTERFACE, DEVICE_INTERFACE, AUDIO_UUIDS,
        )
        scores: dict[str, int] = {a["path"]: 0 for a in adapters}
        try:
            intro = await self.bus.introspect(BLUEZ_SERVICE, "/")
            proxy = self.bus.get_proxy_object(BLUEZ_SERVICE, "/", intro)
            obj_mgr = proxy.get_interface(OBJECT_MANAGER_INTERFACE)
            objects = await obj_mgr.call_get_managed_objects()
            for path, ifaces in objects.items():
                if DEVICE_INTERFACE not in ifaces:
                    continue
                adapter_path = "/".join(path.split("/")[:4])
                if adapter_path not in scores:
                    continue
                props = ifaces[DEVICE_INTERFACE]
                paired = _dbus_val(props.get("Paired"), False)
                uuids = set(_dbus_val(props.get("UUIDs"), []))
                if paired and uuids.intersection(AUDIO_UUIDS):
                    scores[adapter_path] += 1
        except Exception as e:
            logger.debug("Could not score adapters: %s", e)

        best_path = max(scores, key=scores.get)
        if scores[best_path] > 0:
            choice = next(a for a in adapters if a["path"] == best_path)
            logger.info(
                "Auto-select: preferring %s (%s) — %d paired audio device(s)",
                choice["name"], choice["address"], scores[best_path],
            )
            return choice
        return adapters[0]  # fallback: first powered

    async def start(self) -> None:
        """Full startup sequence."""
        # 1. Connect to system D-Bus
        self.bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
        logger.info("Connected to system D-Bus")

        # Capture all D-Bus activity from BlueZ so we can diagnose
        # which signals/methods arrive for button presses, volume, etc.
        def _dbus_msg_handler(msg: Message) -> bool:
            try:
                self._on_adapter_lifecycle_signal(msg)
            except Exception as e:
                logger.debug("Adapter lifecycle check failed: %s", e)
            if msg.message_type == MessageType.METHOD_CALL:
                logger.debug(
                    "D-Bus method_call: %s.%s path=%s sender=%s",
                    msg.interface, msg.member, msg.path, msg.sender,
                )
            elif (
                msg.message_type == MessageType.SIGNAL
                and msg.member == "InterfacesAdded"
                and msg.path == "/"
                and self._scanning
                and msg.body
                and len(msg.body) >= 2
            ):
                # ObjectManager.InterfacesAdded — new device discovered
                obj_path = msg.body[0]
                ifaces = msg.body[1]
                if (
                    isinstance(obj_path, str)
                    and obj_path.startswith("/org/bluez/")
                    and isinstance(ifaces, dict)
                    and "org.bluez.Device1" in ifaces
                ):
                    dev_props = ifaces.get("org.bluez.Device1", {})

                    def _v(key, _p=dev_props):
                        raw = _p.get(key)
                        return raw.value if hasattr(raw, "value") else raw

                    dev_name = _v("Name")
                    dev_uuids = _v("UUIDs")
                    dev_cod = _v("Class") or 0
                    dev_addr_type = _v("AddressType")  # "public" or "random"
                    dev_appearance = _v("Appearance")   # BLE GAP appearance

                    cod_str = (
                        f"0x{dev_cod:06X}({cod_major_label(dev_cod)})"
                        if dev_cod else "(none)"
                    )
                    extras = []
                    if dev_addr_type:
                        extras.append(f"addr_type={dev_addr_type}")
                    if dev_appearance:
                        extras.append(f"appearance=0x{dev_appearance:04X}")
                    extra_str = f" {' '.join(extras)}" if extras else ""

                    logger.info(
                        "New device discovered during scan: %s name=%s "
                        "UUIDs=%s CoD=%s%s",
                        obj_path,
                        dev_name or "unknown",
                        sorted(dev_uuids) if dev_uuids else "(none)",
                        cod_str,
                        extra_str,
                    )
                    # Cache RSSI from InterfacesAdded so newly discovered
                    # devices (especially BR/EDR-only) have signal strength
                    # before any PropertiesChanged fires.
                    dev_rssi = _v("RSSI")
                    if dev_rssi is not None:
                        self._handle_rssi_update(obj_path, dev_rssi)
                    self._schedule_scan_broadcast()
            elif (
                msg.message_type == MessageType.SIGNAL
                and msg.path
                and msg.path.startswith("/org/bluez/")
            ):
                if msg.member == "PropertiesChanged" and msg.body:
                    # body = [interface_name, changed_props, invalidated]
                    iface_name = msg.body[0] if msg.body else None
                    changed = msg.body[1] if len(msg.body) > 1 else {}
                    prop_names = list(changed.keys()) if isinstance(changed, dict) else []

                    # Cache RSSI from any Device1 signal before noise filtering
                    if iface_name == "org.bluez.Device1" and "RSSI" in changed:
                        self._handle_rssi_update(msg.path, changed["RSSI"])

                    # Silently discard noisy ManufacturerData / TxPower / ServiceData
                    # churn — these fire many times per second per device and
                    # provide no actionable information for this app.
                    _NOISY_PROPS = {"RSSI", "ManufacturerData", "TxPower", "ServiceData"}
                    if iface_name == "org.bluez.Device1" and set(prop_names) <= _NOISY_PROPS:
                        pass
                    else:
                        # Log values for key interfaces; just names for the rest.
                        # Adapter1 changes (UUIDs, Class) are demoted to debug —
                        # they fire in bursts during profile re-registration and
                        # aren't actionable.
                        _VALUE_IFACES = {
                            "org.bluez.MediaTransport1",
                            "org.bluez.Device1",
                            "org.bluez.Adapter1",
                        }
                        is_adapter = iface_name == "org.bluez.Adapter1"
                        log_fn = logger.debug if is_adapter else logger.info
                        if iface_name in _VALUE_IFACES and isinstance(changed, dict):
                            props_str = " ".join(
                                f"{k}={v.value}" for k, v in changed.items()
                            )
                            log_fn(
                                "BlueZ PropertiesChanged: iface=%s %s path=%s",
                                iface_name, props_str, msg.path,
                            )
                        else:
                            log_fn(
                                "BlueZ PropertiesChanged: iface=%s props=%s path=%s",
                                iface_name, prop_names, msg.path,
                            )

                    # During scanning, broadcast when UUIDs or Name change
                    # (UUIDs often arrive after InterfacesAdded)
                    if (
                        self._scanning
                        and iface_name == "org.bluez.Device1"
                        and {"UUIDs", "Name"}.intersection(prop_names)
                    ):
                        self._schedule_scan_broadcast()

                    if iface_name == "org.bluez.MediaTransport1":
                        # Extract device address from transport D-Bus path
                        parts = msg.path.split("/")
                        transport_addr = next(
                            (p[4:].replace("_", ":") for p in parts if p.startswith("dev_")), ""
                        )
                        if "Volume" in changed:
                            vol_raw = changed["Volume"].value  # 0-127 uint16
                            vol_pct = round(vol_raw / 127 * 100)
                            logger.info("AVRCP transport volume: %d%% (raw %d)", vol_pct, vol_raw)
                            self._last_signaled_volume[transport_addr] = vol_raw
                            entry = {"address": transport_addr, "property": "Volume", "value": f"{vol_pct}%", "ts": time.time()}
                            self.recent_avrcp.append(entry)
                            self.event_bus.emit("avrcp_event", entry)
                            # Sync volume to the device's MPD instance
                            mpd = self._mpd_instances.get(transport_addr)
                            if (
                                mpd and mpd.is_running
                                and not self._hw_volume_just_set(transport_addr)
                            ):
                                self._fire_and_forget(mpd.set_volume(vol_pct))
                        if "State" in changed:
                            state = changed["State"].value
                            if self.media_player and state == "active":
                                if self._is_avrcp_enabled(transport_addr):
                                    self.media_player.set_playback_status("Playing")
                                else:
                                    logger.info(
                                        "AVRCP disabled for %s — skipping PlaybackStatus=Playing",
                                        transport_addr,
                                    )
                else:
                    # Log ALL other BlueZ signals (InterfacesAdded, etc.)
                    logger.info(
                        "BlueZ signal: %s.%s path=%s",
                        msg.interface, msg.member, msg.path,
                    )
                    if msg.interface == "org.bluez.Device1" and msg.member == "Disconnected":
                        self._on_disconnect_reason(msg.path, msg.body)
            return False  # don't consume
        self.bus.add_message_handler(_dbus_msg_handler)

        # Subscribe to ALL BlueZ signals (broad match for diagnosis)
        for match_rule in [
            "type='signal',sender='org.bluez'",
        ]:
            await self.bus.call(
                Message(
                    destination="org.freedesktop.DBus",
                    path="/org/freedesktop/DBus",
                    interface="org.freedesktop.DBus",
                    member="AddMatch",
                    signature="s",
                    body=[match_rule],
                )
            )

        # Without an adapter there is nothing to run on.  Exiting would only
        # make the app restart in a loop and take the web UI, and with it the
        # explanation, down (#323).  The store is loaded so that no API call
        # can overwrite it with an empty one.
        if not await self._adapter_ready_at_startup():
            self._adapter_lost = True  # scan, pair and connect explain themselves
            self.store = PersistenceStore()
            await self.store.load()
            self._adapter_wait_task = asyncio.create_task(self._wait_for_adapter())
            return

        # 2. Resolve configured adapter (MAC or legacy HCI) → D-Bus path
        self._adapter_path = await self._resolve_adapter_path()
        logger.info("Using Bluetooth adapter: %s", self._adapter_path)
        # Remember the adapter's MAC: its D-Bus path (hciN) is not stable
        # across a USB re-enumeration, its MAC is.
        try:
            for a in await BluezAdapter.list_all(self.bus):
                if a.get("path") == self._adapter_path and a.get("address"):
                    self._adapter_address = str(a["address"]).upper()
                    break
        except Exception as e:
            logger.debug("Could not read adapter address: %s", e)
        self.adapter = BluezAdapter(self.bus, self._adapter_path)
        await self.adapter.initialize()

        # 3. Register pairing agent
        self.agent = PairingAgent(self.bus)
        await self.agent.register()

        # 3b. Register AVRCP media player (receives speaker button commands)
        self.media_player = AVRCPMediaPlayer(self.bus, self._on_avrcp_command, self._adapter_path)
        try:
            await self.media_player.register()
        except Exception as e:
            logger.warning("AVRCP media player registration failed: %s", e)
            self.media_player = None

        # 4. Load persistent device store
        self.store = PersistenceStore()
        await self.store.load()

        # 4b. Set up the additional adapters that speakers are paired with
        for mac in sorted(set(self._extra_assignments().values())):
            try:
                await self._use_adapter(mac)
            except Exception as e:
                logger.warning("Speakers on adapter %s have to wait for it: %s", mac, e)
                self._start_waiting_for(mac)

        # 3c. Register null HFP handler to prevent HFP from being established
        #     Speakers like Bose send volume buttons as HFP AT+VGS commands
        #     instead of AVRCP.  Blocking HFP forces AVRCP volume.
        #     Skipped when HFP switching is enabled and a device uses HFP
        #     audio profile (it would block legitimate HFP connections).
        from .bluez.constants import HFP_SWITCHING_ENABLED
        if HFP_SWITCHING_ENABLED and self._has_hfp_profile_devices():
            logger.info("HFP audio profile device(s) found — skipping null HFP handler")
        else:
            await self._register_null_hfp_handler()

        # 5. Initialize PulseAudio manager
        try:
            await self._connect_pulse()
        except Exception as e:
            logger.warning("PulseAudio connection failed (will retry): %r", e)
            self._pulse_down = True  # the sink poll retries

        # 6. Register BluezDevice objects for all stored devices so UI
        #    actions (disconnect, forget) work immediately, even if the
        #    device is already connected from a previous app session.
        for device_info in self.store.devices:
            addr = device_info["address"]
            try:
                device = await self._get_or_create_device(addr)
                if await device.is_connected():
                    logger.info("Device %s already connected at startup", addr)
                    self._last_signaled_volume.pop(addr, None)
                    self._last_pa_volume.pop(addr, None)
                    self._device_connect_time[addr] = time.time()
                    if HFP_SWITCHING_ENABLED:
                        audio_profile = self._get_audio_profile(addr)
                        if audio_profile == "hfp":
                            # Activate HFP PA card profile (PA defaults to a2dp
                            # after reboot even if device was using HFP before)
                            if self.pulse:
                                await self.pulse.activate_bt_card_profile(addr, profile="hfp")
                    if self._should_disconnect_hfp(addr):
                        await self._disconnect_hfp(addr)
            except Exception as e:
                logger.warning("Could not initialize stored device %s: %s", addr, e)

        # 6a. Clean up stale BlueZ device cache — remove unpaired, disconnected
        #     device objects that aren't in our persistent store.  These are
        #     leftover from previous discovery sessions and would otherwise show
        #     as "DISCOVERED" in the UI even when the device is powered off.
        try:
            from .bluez.constants import BLUEZ_SERVICE, OBJECT_MANAGER_INTERFACE, DEVICE_INTERFACE, AUDIO_UUIDS
            intro = await self.bus.introspect(BLUEZ_SERVICE, "/")
            proxy = self.bus.get_proxy_object(BLUEZ_SERVICE, "/", intro)
            obj_mgr = proxy.get_interface(OBJECT_MANAGER_INTERFACE)
            objects = await obj_mgr.call_get_managed_objects()
            stored_addrs = {d["address"] for d in self.store.devices}

            for path, ifaces in objects.items():
                if DEVICE_INTERFACE not in ifaces:
                    continue
                dev_props = ifaces[DEVICE_INTERFACE]
                addr_v = dev_props.get("Address")
                paired_v = dev_props.get("Paired")
                connected_v = dev_props.get("Connected")
                uuids_v = dev_props.get("UUIDs")
                if not addr_v:
                    continue
                addr = addr_v.value if hasattr(addr_v, "value") else addr_v
                paired = (paired_v.value if hasattr(paired_v, "value") else paired_v) if paired_v else False
                connected = (connected_v.value if hasattr(connected_v, "value") else connected_v) if connected_v else False
                uuids = set(uuids_v.value) if uuids_v else set()

                # Only clean up audio devices not in our store, not paired, not connected
                if addr in stored_addrs or paired or connected:
                    continue
                if not uuids.intersection(AUDIO_UUIDS):
                    continue

                adapter_path = path[: path.rfind("/")]
                try:
                    a_intr = await self.bus.introspect(BLUEZ_SERVICE, adapter_path)
                    a_proxy = self.bus.get_proxy_object(BLUEZ_SERVICE, adapter_path, a_intr)
                    from .bluez.constants import ADAPTER_INTERFACE
                    a_iface = a_proxy.get_interface(ADAPTER_INTERFACE)
                    await a_iface.call_remove_device(path)
                    logger.info("Removed stale cached device %s from %s", addr, adapter_path)
                except Exception as e:
                    logger.debug("Could not remove stale device %s: %s", addr, e)
        except Exception as e:
            logger.debug("Stale device cleanup failed: %s", e)

        # 6b. Detect paired/connected BlueZ audio devices not in our store
        #     (e.g. store wiped during reinstall, or device paired outside
        #     the app).  Auto-import into the persistence store with default
        #     settings and create BluezDevice wrappers so UI buttons work.
        #     Scans ALL adapters so devices on non-selected adapters are
        #     still imported (managed_device wrappers only for adapters in use).
        reimported_count = 0
        reimport_adapters: set[str] = set()
        try:
            from .bluez.constants import BLUEZ_SERVICE, OBJECT_MANAGER_INTERFACE, DEVICE_INTERFACE, AUDIO_UUIDS
            intro = await self.bus.introspect(BLUEZ_SERVICE, "/")
            proxy = self.bus.get_proxy_object(BLUEZ_SERVICE, "/", intro)
            obj_mgr = proxy.get_interface(OBJECT_MANAGER_INTERFACE)
            objects = await obj_mgr.call_get_managed_objects()

            for path, ifaces in objects.items():
                if DEVICE_INTERFACE not in ifaces:
                    continue
                adapter_path = "/".join(path.split("/")[:4])
                dev_props = ifaces[DEVICE_INTERFACE]
                addr = _dbus_val(dev_props.get("Address"))
                if not addr:
                    continue
                paired = _dbus_val(dev_props.get("Paired"), False)
                connected = _dbus_val(dev_props.get("Connected"), False)
                uuids = set(_dbus_val(dev_props.get("UUIDs"), []))
                name = _dbus_val(dev_props.get("Name"), addr)

                # Auto-import paired audio devices missing from the store
                if paired and uuids.intersection(AUDIO_UUIDS) and self.store.get_device(addr) is None:
                    await self.store.add_device(addr, name)
                    reimported_count += 1
                    reimport_adapters.add(adapter_path)
                    logger.info("Auto-imported paired device %s (%s) from %s", addr, name, adapter_path)

                # Create managed_device wrappers only on the adapter a speaker uses
                if connected and addr not in self.managed_devices and self._on_adapter_in_use(path):
                    logger.info(
                        "Found connected device %s not in managed_devices — initializing",
                        addr,
                    )
                    try:
                        device = await self._get_or_create_device(addr)
                        self._device_connect_time[addr] = time.time()
                        if self._should_disconnect_hfp(addr):
                            await self._disconnect_hfp(addr)
                    except Exception as e:
                        logger.warning("Could not initialize unmanaged device %s: %s", addr, e)
        except Exception as e:
            logger.debug("Failed to enumerate BlueZ devices: %s", e)

        if reimported_count > 0:
            self._pending_toasts.append({
                "message": f"Restored {reimported_count} device(s) from Bluetooth adapter \u2014 settings reset to defaults.",
                "level": "warning",
            })
            logger.info("Queued reimport toast for %d device(s)", reimported_count)

        if len(reimport_adapters) > 1:
            self._pending_toasts.append({
                "type": "warning_banner",
                "message": (
                    "Paired audio devices were found on multiple Bluetooth adapters. "
                    "To use a speaker that is not on the main adapter, choose its "
                    "adapter in the speaker's settings, or use Forget to remove it."
                ),
            })
            logger.warning(
                "Devices reimported from multiple adapters: %s",
                ", ".join(sorted(reimport_adapters)),
            )

        # After the import above, so a speaker already paired with a replacement
        # adapter counts; before the reconnect service, which must stay paused
        # if none is.
        await self._check_adapter_at_startup()

        # 6c. If any device already has an active A2DP transport, signal
        #     PlaybackStatus=Playing so the speaker enables AVRCP volume buttons
        #     immediately (we won't see a State transition signal for transports
        #     that were already active before we started).
        if self.media_player:
            try:
                from .bluez.constants import BLUEZ_SERVICE, OBJECT_MANAGER_INTERFACE
                intro = await self.bus.introspect(BLUEZ_SERVICE, "/")
                proxy = self.bus.get_proxy_object(BLUEZ_SERVICE, "/", intro)
                obj_mgr = proxy.get_interface(OBJECT_MANAGER_INTERFACE)
                objects = await obj_mgr.call_get_managed_objects()
                for path, ifaces in objects.items():
                    if "org.bluez.MediaTransport1" not in ifaces:
                        continue
                    tp = ifaces["org.bluez.MediaTransport1"]
                    state_v = tp.get("State")
                    state = state_v.value if hasattr(state_v, "value") else state_v
                    if state == "active":
                        # Extract device address from transport path
                        parts = path.split("/")
                        addr = next(
                            (p[4:].replace("_", ":") for p in parts if p.startswith("dev_")), ""
                        )
                        if self._is_avrcp_enabled(addr):
                            logger.info(
                                "Active A2DP transport at startup (%s) — setting PlaybackStatus=Playing", path,
                            )
                            self.media_player.set_playback_status("Playing")
                            break
                        else:
                            logger.info(
                                "Active A2DP transport at startup (%s) but AVRCP disabled — skipping", path,
                            )
            except Exception as e:
                logger.debug("Could not check transport state at startup: %s", e)

        # 7. Start reconnection service
        self.reconnect_service = ReconnectService(self)
        await self.reconnect_service.start()

        # 8. Reconnect stored devices that aren't already connected
        await self.reconnect_service.reconnect_all()

        # 9. Migrate global keep-alive → per-device (one-time for upgrading users)
        await self._migrate_global_keepalive()

        # 9b. Start idle mode handlers and MPD for any connected devices
        for device_info in self.store.devices:
            addr = device_info["address"]
            if addr in self._device_connect_time:
                await self._apply_idle_mode(addr)
                await self._start_mpd_if_enabled(addr)

        # 10. Start periodic sink state polling
        self._sink_poll_task = asyncio.create_task(self._sink_poll_loop())
        self._rssi_poll_task = asyncio.create_task(self._rssi_refresh_loop())
        self._link_diag_task = asyncio.create_task(self.link_diag.run())

        logger.info("Bluetooth Audio Manager started successfully")

    async def shutdown(self) -> None:
        """Graceful teardown in reverse order."""
        logger.info("Shutting down Bluetooth Audio Manager...")

        # Stop sink and RSSI polling, and waiting for an adapter
        for task in (self._sink_poll_task, self._rssi_poll_task, self._adapter_wait_task,
                     self._link_diag_task, *self._extra_wait_tasks.values()):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        await self.link_diag.stop()

        # Cancel any running scan
        if self._scan_task and not self._scan_task.done():
            self._scan_task.cancel()
            try:
                await self._scan_task
            except asyncio.CancelledError:
                pass

        # Stop all MPD instances
        for addr in list(self._mpd_instances):
            await self._stop_mpd(addr)

        # Stop all idle handlers (keep-alive, pending suspends, auto-disconnect)
        for addr in list(self._keepalives):
            await self._stop_keepalive(addr)
        for addr in list(self._pending_suspends):
            self._cancel_pending_suspend(addr)
        for addr in list(self._auto_disconnect_tasks):
            self._cancel_auto_disconnect_timer(addr)
        # Speakers suspended by Power Save would stay silent without us
        for addr in list(self._suspended_sinks):
            await self._stop_idle_handler(addr)

        # Stop reconnection service
        if self.reconnect_service:
            await self.reconnect_service.stop()

        # Unregister AVRCP media player
        if self.media_player:
            await self.media_player.unregister()

        # Unregister pairing agent
        if self.agent:
            await self.agent.unregister()

        # Stop any active discovery
        if self.adapter:
            for adapter in (self.adapter, *self._extra_adapters.values()):
                await adapter.stop_discovery()

        # Disconnect PulseAudio
        if self.pulse:
            await self.pulse.disconnect()

        # Disconnect D-Bus (do NOT disconnect BT devices — user may want
        # audio to persist if the app restarts)
        if self.bus:
            self.bus.disconnect()

        logger.info("Bluetooth Audio Manager shut down")

    # -- Helpers --

    @staticmethod
    def _log_task_exception(task: asyncio.Task) -> None:
        """Log unhandled exceptions from fire-and-forget tasks."""
        if not task.cancelled() and task.exception():
            logger.error("Background task %s failed: %s", task.get_name(), task.exception())

    def _fire_and_forget(self, coro) -> asyncio.Task:
        """Create a task for a coroutine and log any unhandled exceptions."""
        task = asyncio.create_task(coro)
        task.add_done_callback(self._log_task_exception)
        return task

    # -- Device lifecycle operations --

    def _device_lock(self, address: str) -> asyncio.Lock:
        """Get or create a per-device lifecycle lock."""
        lock = self._device_lifecycle_locks.get(address)
        if lock is None:
            lock = asyncio.Lock()
            self._device_lifecycle_locks[address] = lock
        return lock

    async def _find_device_adapter(self, address: str) -> str | None:
        """Query BlueZ ObjectManager to find which adapter a device is on.

        Returns the adapter D-Bus path (e.g. '/org/bluez/hci0') or None.
        Prefers the adapter the speaker uses if the device exists on multiple adapters.
        """
        from .bluez.constants import BLUEZ_SERVICE, OBJECT_MANAGER_INTERFACE

        dev_suffix = f"/dev_{address.replace(':', '_')}"
        try:
            intro = await self.bus.introspect(BLUEZ_SERVICE, "/")
            proxy = self.bus.get_proxy_object(BLUEZ_SERVICE, "/", intro)
            obj_mgr = proxy.get_interface(OBJECT_MANAGER_INTERFACE)
            objects = await obj_mgr.call_get_managed_objects()

            found_adapters = []
            for path in objects:
                if path.endswith(dev_suffix):
                    adapter_path = path[: path.rfind("/")]
                    found_adapters.append(adapter_path)

            if not found_adapters:
                return None
            # Prefer the adapter the speaker uses if device exists there
            own_adapter = self._adapter_path_for(address)
            if own_adapter in found_adapters:
                return own_adapter
            return found_adapters[0]
        except Exception as e:
            logger.debug("_find_device_adapter for %s: %s", address, e)
            return None

    async def _get_or_create_device(
        self, address: str, adapter: BluezAdapter | None = None,
    ) -> BluezDevice:
        """Get an existing managed device or create and register a new one.

        Ensures only one BluezDevice (and one D-Bus subscription) exists per address.
        Discovers the actual adapter the device is on via ObjectManager rather
        than assuming the configured adapter.  A new wrapper is created on
        *adapter* if given, or on the additional adapter the speaker uses.
        """
        device = self.managed_devices.get(address)
        if device and (adapter is None or device.path.startswith(adapter.adapter_path + "/")):
            return device
        if device:
            self.managed_devices.pop(address).cleanup()

        if adapter is not None or address in self._extra_assignments():
            adapter_path = adapter.adapter_path if adapter else self._adapter_path_for(address)
            if adapter_path is None:
                raise SpeakerAdapterError(
                    "The Bluetooth adapter this speaker is paired with is not available. "
                    "Plug it back in, or move the speaker to another adapter in its settings."
                )
        else:
            # Discover actual adapter (device may be paired on a different adapter)
            actual_adapter = await self._find_device_adapter(address)
            adapter_path = actual_adapter or self._adapter_path
            if actual_adapter and actual_adapter != self._adapter_path:
                logger.info(
                    "Device %s is on %s (configured: %s)",
                    address, actual_adapter, self._adapter_path,
                )

        device = BluezDevice(self.bus, address, adapter_path)
        await device.initialize()
        device.on_disconnected(self._on_device_disconnected)
        device.on_connected(self._on_device_connected)
        device.on_avrcp_event(self._on_avrcp_event)
        self.managed_devices[address] = device
        return device

    SCAN_DEBOUNCE_SECONDS = 1.0  # coalesce rapid D-Bus signals during scan

    async def scan_devices(self, duration: int | None = None) -> None:
        """Start a background discovery scan for A2DP audio devices.

        Returns immediately. Devices appear incrementally via WebSocket
        'devices_changed' events. A 'scan_finished' event is emitted when done.
        """
        self._require_usable_adapter(pairing=True)
        duration = duration or self.config.scan_duration_seconds

        # If already scanning, cancel the old scan and start fresh
        await self._stop_scan()

        playing = await self._playing_mpd_addresses()
        if playing:
            logger.warning(
                "Scanning while %d stream(s) play — discovery competes with A2DP "
                "for airtime; they will be restarted when the scan ends",
                len(playing),
            )

        self._scanning = True
        self._scan_found.clear()
        self._scan_resume = playing
        self._last_rssi_refresh_start = time.time()
        self.event_bus.emit("scan_started", {"duration": duration})
        self._scan_task = asyncio.create_task(self._run_scan(duration, resume=playing))

    async def _stop_scan(self) -> list[str] | None:
        """Cancel the user scan, if one is running.

        Returns the streams the caller must restart afterwards, or None when
        no scan was running.
        """
        task = self._scan_task
        if not self._scanning or not task or task.done():
            return None
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await self.adapter.stop_discovery()
        # _run_scan() clears these too, but not if cancelled before it began.
        self._scanning = False
        self._cancel_scan_debounce()
        return self._scan_resume

    STREAM_MOVE_RESTART_DELAY = 2.0  # seconds after a move back before re-opening MPD's output

    def _on_mpd_stream_moved_back(self, address: str) -> None:
        """Re-open a speaker's MPD output after its stream strayed.

        A moved stream has been seen to carry only silence afterwards while
        MPD, and so Home Assistant, kept reporting "playing" (#318).
        """
        task = self._stream_restart_tasks.get(address)
        if task and not task.done():
            return
        self._stream_restart_tasks[address] = asyncio.create_task(
            self._restart_mpd_after_move(address)
        )

    async def _restart_mpd_after_move(self, address: str) -> None:
        await asyncio.sleep(self.STREAM_MOVE_RESTART_DELAY)
        mpd = self._mpd_instances.get(address)
        if mpd is None or not mpd.is_running:
            return
        if await mpd.restart_playback():
            logger.info("Re-opened the MPD stream for %s after it was moved back", address)

    async def _playing_mpd_addresses(self) -> list[str]:
        """Speakers whose MPD daemon is currently playing."""
        playing = []
        for address, mpd in list(self._mpd_instances.items()):
            if not mpd.is_running:
                continue
            try:
                status = await mpd.get_status()
            except Exception:
                continue
            if status.get("state") == "play":
                playing.append(address)
        return playing

    async def _resume_after_scan(self, addresses: list[str]) -> None:
        """Restart streams a scan may have stalled, one at a time.

        A discovery scan can freeze A2DP playback without recovery: HA keeps
        showing "playing" while nothing advances, and only a fresh play
        brought it back (#319).  Staggered so the speakers do not all
        renegotiate at once.
        """
        for i, address in enumerate(addresses):
            if i:
                await asyncio.sleep(self.SCAN_RESUME_STAGGER)
            mpd = self._mpd_instances.get(address)
            if mpd is None or not mpd.is_running:
                continue
            if await mpd.restart_playback():
                logger.info("Restarted playback on %s after scan", address)

    async def _run_scan(self, duration: int, resume: list[str] | None = None) -> None:
        """Background scan task: runs discovery for *duration* seconds."""
        cancelled = False
        try:
            await self.adapter.start_discovery()
            await asyncio.sleep(duration)
            # Look once more while discovery is on: BlueZ drops RSSI when it
            # stops, and with it the proof that a speaker is really in range.
            await self._broadcast_devices(cod_fallback=True)
        except asyncio.CancelledError:
            # Superseded by a new scan (which re-collects the playing streams)
            # or by pairing (which resumes them itself), or shutting down.
            cancelled = True
            logger.info("Scan cancelled")
            return
        except Exception as e:
            logger.error("Scan failed: %s", e)
            self.event_bus.emit("scan_finished", {"error": str(e)})
            return
        finally:
            self._scanning = False
            self._cancel_scan_debounce()
            try:
                await self.adapter.stop_discovery()
            except Exception:
                pass
            if resume and not cancelled:
                self._fire_and_forget(self._resume_after_scan(resume))

        # Final broadcast after scan completes (with CoD fallback)
        await self._broadcast_devices(cod_fallback=True)
        self.event_bus.emit(
            "scan_finished",
            {"not_pairing": sorted(self.adapter.speakers_not_pairing.values())},
        )

    def _schedule_scan_broadcast(self) -> None:
        """Schedule a debounced device broadcast during scanning.

        If a broadcast is already scheduled, this is a no-op.
        Ensures we don't flood ObjectManager queries on every D-Bus signal.
        """
        if not self._scanning:
            return
        if self._scan_debounce_handle and not self._scan_debounce_handle.cancelled():
            return  # already scheduled
        loop = asyncio.get_running_loop()
        self._scan_debounce_handle = loop.call_later(
            self.SCAN_DEBOUNCE_SECONDS,
            lambda: self._fire_and_forget(self._debounced_scan_broadcast()),
        )

    async def _debounced_scan_broadcast(self) -> None:
        """Execute the debounced broadcast."""
        self._scan_debounce_handle = None
        if self._scanning:
            await self._broadcast_devices(cod_fallback=True)

    def _cancel_scan_debounce(self) -> None:
        """Cancel any pending debounced broadcast."""
        if self._scan_debounce_handle and not self._scan_debounce_handle.cancelled():
            self._scan_debounce_handle.cancel()
        self._scan_debounce_handle = None

    @property
    def is_scanning(self) -> bool:
        """Whether a background scan is currently in progress."""
        return self._scanning

    PAIR_RETRY_DELAY = 2.0  # seconds before trying again after a page timeout

    async def _pair_with_retry(self, device: BluezDevice, address: str) -> None:
        """Pair, trying once more if the speaker did not answer the page.

        A speaker often misses the first page while it is still handling the
        inquiry that found it, or has just entered pairing mode.
        """
        try:
            await device.pair()
        except DBusError as e:
            if "page timeout" not in str(e).lower().replace("-", " "):
                raise
            logger.info("%s did not answer (%s), trying once more", address, e)
            self._broadcast_status(f"{address} did not answer, trying again...")
            await asyncio.sleep(self.PAIR_RETRY_DELAY)
            await device.pair()

    async def _drop_wrapper_on_other_adapter(self, address: str) -> None:
        """Forget a wrapper bound to another adapter's copy of this speaker.

        Otherwise pairing would find that copy "already paired" and never pair
        with the adapter in use.
        """
        device = self.managed_devices.get(address)
        own_adapter = self._adapter_path_for(address)
        if (
            device
            and own_adapter
            and not device.path.startswith(own_adapter + "/")
            and await self._find_device_adapter(address) == own_adapter
        ):
            self.managed_devices.pop(address, None)
            device.cleanup()

    async def _leave_adapter(self, address: str, target: BluezAdapter) -> BluezDevice | None:
        """Cut a speaker off from the adapter it is moving away from.

        A speaker in pairing mode may still call the host it knows, and is then
        not found on the new adapter.  Blocking it there prevents that and
        drops the current link.  Returns the blocked wrapper, None if there is
        nothing to leave.
        """
        old = self.managed_devices.get(address)
        if old is None or old.path.startswith(target.adapter_path + "/"):
            return None
        await old.set_blocked(True)
        for _ in range(50):  # until the disconnect was handled (stops MPD)
            if address not in self._device_connect_time:
                break
            await asyncio.sleep(0.1)
        self.managed_devices.pop(address, None)
        return old

    async def _abort_move(self, address: str, old: BluezDevice | None) -> None:
        """Put a speaker back on the adapter it was going to leave."""
        self._connecting.discard(address)
        if old:
            device = self.managed_devices.pop(address, None)
            if device:
                device.cleanup()
            self.managed_devices[address] = old
            try:
                await old.set_blocked(False)
            except Exception as e:
                logger.warning("Could not unblock %s: %s", old.path, e)
        self._reschedule_failed_explicit_connect(address)

    async def _find_on_adapter(self, address: str, target: BluezAdapter) -> None:
        """Search for a speaker on *target* unless BlueZ already knows it there."""
        path = address_to_path(address, target.adapter_path)

        async def known() -> bool:
            found = await target.get_audio_devices(cod_fallback=True)
            return any(d["path"] == path for d in found)

        if await known():
            return
        hci = target.adapter_path.rsplit("/", 1)[-1]
        self._broadcast_status(f"Looking for {address} on {hci}, put it in pairing mode...")
        # Like a scan, the search can stall streams on the same radio (#319)
        playing = [
            a for a in await self._playing_mpd_addresses()
            if a != address and self._adapter_path_for(a) == target.adapter_path
        ]
        await target.start_discovery()
        try:
            for _ in range(self.MOVE_SEARCH_TIME):
                await asyncio.sleep(1)
                if await known():
                    return
        finally:
            await target.stop_discovery()
            if playing:
                self._fire_and_forget(self._resume_after_scan(playing))
        raise SpeakerAdapterError(
            f"{address} was not found on {hci}. Put the speaker in pairing mode and try again."
        )

    async def _assign_adapter(self, address: str, mac: str) -> None:
        """Store which adapter a speaker is paired with now."""
        is_main = mac == self._adapter_address
        await self.store.update_device_settings(address, {"adapter": "" if is_main else mac})
        if not is_main and self.config.bt_adapter == "auto" and self._adapter_address:
            # The automatic choice goes by the number of paired speakers, so
            # it could swap the two adapters at the next start.
            logger.info("Keeping %s as the main adapter from now on", self._adapter_address)
            self.config.bt_adapter = self._adapter_address
            self.config.save_settings()

    async def pair_device(self, address: str, adapter: str | None = None) -> dict:
        """Pair, trust, persist, and connect a Bluetooth audio device.

        With *adapter* (a MAC) the speaker is paired with that adapter and uses
        it from then on.  Its pairing with the adapter it used before is
        removed, or left as it was if the move fails.
        """
        self._require_usable_adapter(
            None if adapter == self._adapter_address else address, pairing=True,
        )
        self._broadcast_status(f"Pairing with {address}...")
        self._a2dp_attempts.pop(address, None)  # fresh pair — reset retry counter
        moving = adapter is not None
        if moving:
            # A connect to the old adapter must not run into the move
            if self.reconnect_service:
                self.reconnect_service.cancel_reconnect(address)
            for _ in range(60):
                await asyncio.sleep(0.5)
                if address not in self._connecting:
                    break
        # Mark as connecting early so the Connected signal fired during pair()
        # doesn't race with connect_device() and double-fire HFP disconnect.
        self._connecting.add(address)
        resume = None
        left = None  # wrapper on the adapter the speaker is moving away from
        try:
            # Discovery keeps the radio busy, so the speaker may miss our page.
            resume = await self._stop_scan()
            if resume is not None:
                self.event_bus.emit("scan_finished", {})
            for in_use in self._adapters_in_use():
                await in_use.stop_rssi_refresh()

            if moving:
                target = await self._use_adapter(adapter)
                left = await self._leave_adapter(address, target)
                await self._find_on_adapter(address, target)
                device = await self._get_or_create_device(address, target)
            else:
                await self._drop_wrapper_on_other_adapter(address)
                device = await self._get_or_create_device(address)

            # Pair
            await self._pair_with_retry(device, address)

            # Trust (enables BlueZ-level auto-reconnect)
            await device.set_trusted(True)

            # Get name for display
            name = await device.get_name()

            # Persist
            await self.store.add_device(address, name)
            if moving:
                await self._assign_adapter(address, adapter)
                moving = False
                if left:
                    left.cleanup()
                    await BluezAdapter.remove_device_any_adapter(
                        self.bus, address, left.path.rsplit("/", 1)[0],
                    )

            logger.info("Device %s (%s) paired and stored", address, name)
            if address not in self._extra_assignments():
                self._adapter_accepted_by_pairing()
            await self._broadcast_all()

            # Follow through with full connect + A2DP sink wait
            # _connecting is already set; pass _from_pair so connect_device
            # skips the duplicate-connection guard.
            connected = await self.connect_device(address, _from_pair=True)

            result = {"address": address, "name": name, "connected": connected}

            # Post-pair check: did SDP resolve any audio sink profiles?
            from .bluez.constants import SINK_UUIDS
            dev_uuids = set(await device.get_uuids())
            if not dev_uuids.intersection(SINK_UUIDS):
                result["warning"] = "no_audio_profiles"
                logger.warning(
                    "Device %s (%s) paired but no audio profiles resolved "
                    "(UUIDs: %s). Device may not support audio playback.",
                    address, name, sorted(dev_uuids) if dev_uuids else "(none)",
                )

            return result
        except Exception:
            self._connecting.discard(address)
            self.event_bus.emit("status", {"message": ""})
            raise
        finally:
            if moving:  # and it did not work out
                await self._abort_move(address, left)
            if resume:
                self._fire_and_forget(self._resume_after_scan(resume))

    async def connect_device(
        self,
        address: str,
        *,
        _from_pair: bool = False,
        _from_reconnect: bool = False,
    ) -> bool:
        """Connect to a paired device and verify A2DP sink appears."""
        self._require_usable_adapter(address, pairing=_from_pair)
        # If another connection attempt is already in progress, wait for it
        if not _from_pair and address in self._connecting:
            logger.info("Connection already in progress for %s, waiting...", address)
            self._broadcast_status(f"Waiting for connection to {address}...")
            for _ in range(60):
                await asyncio.sleep(0.5)
                if address not in self._connecting:
                    break
            device = self.managed_devices.get(address)
            if device and await device.is_connected():
                if self.pulse:
                    sink = await self.pulse.get_sink_for_address(address)
                    if sink:
                        await self._broadcast_all()
                        return True
            await self._broadcast_all()
            return False

        # Cancel any pending auto-reconnect to avoid racing.
        # Skip when called from the reconnect service itself — otherwise
        # cancel_reconnect() kills the very task that called us, and the
        # CancelledError silently aborts the entire backoff loop.
        if self.reconnect_service and not _from_reconnect:
            self.reconnect_service.cancel_reconnect(address)
        # Clear any disconnect suppression (user wants to connect now)
        self._clear_auto_reconnect_suppression(address)
        self._broadcast_status(f"Connecting to {address}...")

        self._connecting.add(address)
        succeeded = False
        try:
            device = await self._get_or_create_device(address)

            # Always call connect() even if already connected — BlueZ's
            # pair auto-connect only creates a link-level connection; the
            # explicit Connect() D-Bus call is needed to set up A2DP profiles.
            already_connected = False
            try:
                already_connected = await device.is_connected()
            except Exception:
                pass

            if already_connected:
                logger.info("Device %s already connected, calling connect() to ensure A2DP profiles", address)
            try:
                await device.connect()
            except DBusError as e:
                if any(text in str(e) for text in _NO_ANSWER_ERRORS):
                    self._set_unreachable(address, True)
                raise

            self._broadcast_status(f"Waiting for services on {address}...")
            await device.wait_for_services(timeout=10)

            # Try to subscribe to AVRCP media player signals
            try:
                await device.watch_media_player()
            except Exception as e:
                logger.debug("AVRCP watch failed for %s: %s", address, e)

            # Activate the selected audio profile and verify sink appeared
            audio_profile = self._get_audio_profile(address)
            if self.pulse:
                profile_label = "HFP" if audio_profile == "hfp" else "A2DP"
                self._broadcast_status(f"Waiting for {profile_label} sink for {address}...")
                # Set the PA card to the desired profile
                activated = await self.pulse.activate_bt_card_profile(address, profile=audio_profile)

                # HFP fallback: if PA card doesn't have headset-head-unit,
                # explicitly ask BlueZ to connect the HFP profile and retry.
                if not activated and audio_profile == "hfp":
                    from .bluez.constants import HFP_UUID
                    logger.info("HFP PA profile not available — trying ConnectProfile(HFP)...")
                    self._broadcast_status(f"Connecting HFP profile for {address}...")
                    try:
                        await device.connect_profile(HFP_UUID)
                        await asyncio.sleep(3)
                        activated = await self.pulse.activate_bt_card_profile(address, profile="hfp")
                    except Exception as e:
                        logger.warning("ConnectProfile(HFP) failed for %s: %s", address, e)

                    if not activated:
                        # Last resort: reload PA bluetooth module and retry
                        logger.info("HFP still not available — reloading PA bluetooth module...")
                        self._broadcast_status(f"Reloading audio subsystem for {address}...")
                        await self._reload_pa_bluetooth_module()
                        # Reconnect the device (module reload drops BT cards)
                        try:
                            await device.connect()
                            await device.wait_for_services(timeout=10)
                            await asyncio.sleep(2)
                            activated = await self.pulse.activate_bt_card_profile(address, profile="hfp")
                        except Exception as e:
                            logger.warning("Reconnect after PA reload failed for %s: %s", address, e)

                # A2DP fallback: PA card missing — device likely connected
                # via BLE only (dual-mode speakers sometimes prefer LE).
                # Force BR/EDR by explicitly connecting the A2DP Sink profile.
                if not activated and audio_profile != "hfp":
                    from .bluez.constants import A2DP_SINK_UUID

                    logger.info(
                        "A2DP PA card not found for %s — likely BLE-only "
                        "connection, trying ConnectProfile(A2DP_SINK)...",
                        address,
                    )
                    self._broadcast_status(
                        f"Requesting A2DP profile for {address}..."
                    )
                    try:
                        await device.connect_profile(A2DP_SINK_UUID)
                        await asyncio.sleep(3)
                        activated = await self.pulse.activate_bt_card_profile(
                            address, profile=audio_profile
                        )
                    except Exception as e:
                        logger.warning(
                            "ConnectProfile(A2DP) failed for %s: %s",
                            address, e,
                        )

                    if not activated:
                        logger.info(
                            "A2DP still missing for %s — trying disconnect "
                            "+ ConnectProfile(A2DP_SINK) cycle...",
                            address,
                        )
                        self._broadcast_status(
                            f"Reconnecting {address} with A2DP..."
                        )
                        try:
                            await device.disconnect()
                            await asyncio.sleep(2)
                            try:
                                await device.connect_profile(A2DP_SINK_UUID)
                            except Exception:
                                # Some BlueZ versions need a link before
                                # ConnectProfile — fall back to generic Connect
                                await device.connect()
                            await device.wait_for_services(timeout=10)
                            await asyncio.sleep(2)
                            activated = await self.pulse.activate_bt_card_profile(
                                address, profile=audio_profile
                            )
                        except Exception as e:
                            logger.warning(
                                "A2DP disconnect/reconnect cycle failed "
                                "for %s: %s",
                                address, e,
                            )

                sink_name = None
                if activated:
                    self._broadcast_status(f"Waiting for {profile_label} sink for {address}...")
                    sink_name = await self.pulse.wait_for_bt_sink(
                        address, timeout=15, connected_check=device.is_connected
                    )
                if sink_name:
                    # Serialize post-connection setup against concurrent
                    # disconnect handlers to prevent racing idle/MPD state.
                    async with self._device_lock(address):
                        # Disconnect HFP only for A2DP devices — doing it earlier
                        # can cause the speaker to drop the entire connection when
                        # HFP is the only active profile.
                        if self._should_disconnect_hfp(address):
                            await self._disconnect_hfp(address)
                        await self._apply_idle_mode(address)
                        await self._start_mpd_if_enabled(address)
                    await self._broadcast_all()
                    succeeded = True
                    return True
                logger.warning("%s sink for %s did not appear in PulseAudio", profile_label, address)
                await self._broadcast_all()
                return False

            # PulseAudio not available — connection may still work at BlueZ level
            await self._broadcast_all()
            succeeded = await device.is_connected()
            return succeeded
        finally:
            self._connecting.discard(address)
            self.event_bus.emit("status", {"message": ""})
            # The explicit path cancelled any pending auto-reconnect above.
            # If it failed, hand the device back to the reconnect service —
            # otherwise a failed manual/forced connect silently disables
            # automatic recovery for this device until its next disconnect.
            # (Based on Cayouche1989/ha-bluetooth-audio-manager@2c38ea0.)
            if not _from_reconnect and not succeeded:
                self._reschedule_failed_explicit_connect(address)

    async def disconnect_device(self, address: str) -> None:
        """Disconnect a device without removing it from the store."""
        self._broadcast_status(f"Disconnecting {address}...")
        # Cancel any pending reconnection
        if self.reconnect_service:
            self.reconnect_service.cancel_reconnect(address)

        # Suppress auto-reconnect for this user-initiated disconnect
        self._suppress_auto_reconnect(address)

        try:
            device = await self._get_or_create_device(address)
            await device.disconnect()
        except Exception as e:
            logger.warning("Disconnect failed for %s: %s", address, e)
        self.event_bus.emit("status", {"message": ""})
        await self._broadcast_all()

    async def force_reconnect_device(self, address: str) -> bool:
        """Force disconnect + reconnect cycle (recovery for zombie connections)."""
        self._broadcast_status(f"Force reconnecting {address}...")
        try:
            await self.disconnect_device(address)
        except Exception as e:
            logger.warning(
                "Force reconnect: disconnect failed for %s: %s (continuing)",
                address, e,
            )

        self._broadcast_status(f"Waiting for {address} to reset...")
        await asyncio.sleep(10)

        self._broadcast_status(f"Reconnecting to {address}...")
        return await self.connect_device(address)

    async def forget_device(self, address: str, adapter: str | None = None) -> None:
        """Unpair, remove from BlueZ, and delete from persistent store.

        With *adapter* (an hciN name) only that adapter's pairing is removed.
        If that is a leftover and the adapter in use has the speaker too, the
        speaker keeps working and its settings are kept.
        """
        self._broadcast_status(f"Forgetting {address}...")
        only_adapter = f"/org/bluez/{adapter}" if adapter else None
        own_adapter = self._adapter_path_for(address)
        if (
            only_adapter
            and own_adapter
            and only_adapter != own_adapter
            and await self._find_device_adapter(address) == own_adapter
        ):
            await self._drop_wrapper_on_other_adapter(address)
            await BluezAdapter.remove_device_any_adapter(self.bus, address, only_adapter)
            logger.info("Removed the pairing of %s on %s", address, adapter)
            self.event_bus.emit("status", {"message": ""})
            await self._broadcast_all()
            return

        # Clean up all per-address tracking state
        self._unreachable.discard(address)
        self._a2dp_attempts.pop(address, None)
        self._device_connect_time.pop(address, None)
        self._last_signaled_volume.pop(address, None)
        self._last_pa_volume.pop(address, None)
        self._device_lifecycle_locks.pop(address, None)
        self._connecting.discard(address)
        self._clear_auto_reconnect_suppression(address)
        # Cancel reconnection
        if self.reconnect_service:
            self.reconnect_service.cancel_reconnect(address)

        # Disconnect and clean up D-Bus subscriptions
        device = self.managed_devices.pop(address, None)
        if not device:
            # Device not in managed_devices — try to create a temporary wrapper
            try:
                device = await self._get_or_create_device(address)
                self.managed_devices.pop(address, None)  # don't keep it
            except Exception:
                pass
        if device:
            try:
                await device.disconnect()
            except DBusError:
                pass
            device.cleanup()

        # Remove from BlueZ (search all adapters — device may be on a
        # different adapter than the one this app is configured to use)
        await BluezAdapter.remove_device_any_adapter(self.bus, address, only_adapter)

        # Stop idle handlers (keepalive, suspend timer, auto-disconnect)
        await self._stop_idle_handler(address)

        # Stop MPD and release port before removing from store
        await self._stop_mpd(address)
        await self.store.release_mpd_port(address)

        # Remove from persistent store
        await self.store.remove_device(address)
        logger.info("Device %s forgotten", address)
        self.event_bus.emit("status", {"message": ""})
        await self._broadcast_all()

    async def clear_all_devices(self) -> None:
        """Disconnect, unpair, and remove ALL devices from BlueZ and the
        persistent store.

        Used before switching adapters so the new adapter starts fresh.
        Broadcasts status updates during the cleanup for frontend progress.
        """
        # 1. Stop reconnect service to prevent interference
        if self.reconnect_service:
            await self.reconnect_service.stop()

        # 2. Stop all idle handlers
        for addr in list(self._keepalives):
            await self._stop_keepalive(addr)
        for addr in list(self._pending_suspends):
            self._cancel_pending_suspend(addr)
        for addr in list(self._auto_disconnect_tasks):
            self._cancel_auto_disconnect_timer(addr)

        # 3. Collect all known addresses (managed + stored)
        addresses = set(self.managed_devices.keys())
        addresses.update(d["address"] for d in self.store.devices)

        if not addresses:
            self._broadcast_status("No devices to clean up")
            await asyncio.sleep(0.5)
            return

        total = len(addresses)

        # 4. Disconnect all connected devices
        for i, addr in enumerate(addresses, 1):
            self._broadcast_status(f"Disconnecting device {i}/{total}...")
            self._suppress_auto_reconnect(addr)
            device = self.managed_devices.get(addr)
            if device:
                try:
                    await device.disconnect()
                except Exception as exc:
                    logger.warning("clear_all: disconnect %s failed: %s", addr, exc)

        # 5. Brief pause for BlueZ to process disconnections
        await asyncio.sleep(1)

        # 6. Remove each device from BlueZ and clean up D-Bus subscriptions
        for i, addr in enumerate(addresses, 1):
            self._broadcast_status(f"Removing device {i}/{total}...")
            device = self.managed_devices.pop(addr, None)
            if device:
                device.cleanup()
            try:
                await BluezAdapter.remove_device_any_adapter(self.bus, addr)
            except Exception as exc:
                logger.warning("clear_all: BlueZ remove %s failed: %s", addr, exc)

        # 7. Clear persistent store (single write instead of N individual removes)
        await self.store.clear_all()

        # 8. Clear internal tracking state
        self._device_connect_time.clear()
        self._last_signaled_volume.clear()
        self._last_pa_volume.clear()
        self._suppress_reconnect.clear()
        self._a2dp_attempts.clear()
        self._connecting.clear()
        self._unreachable.clear()

        self._broadcast_status(f"Cleared {total} device(s)")
        logger.info("clear_all_devices: removed %d device(s)", total)
        await self._broadcast_all()

    async def get_all_devices(self, *, cod_fallback: bool = False) -> list[dict]:
        """Get combined list of discovered and paired devices."""
        if not self.adapter:
            return []  # still initializing
        # Get currently visible devices from BlueZ
        discovered = await self.adapter.get_audio_devices(
            cod_fallback=cod_fallback or bool(self._scan_found),
        )

        # Another adapter (HA's, say) can hold its own copy of a speaker.  An
        # unpaired one is noise: pairing always uses the adapter in use.
        assigned = self._extra_assignments()

        def in_use(d: dict) -> bool:
            path = self._adapter_path_for(d["address"])
            return path is not None and d["adapter"] == path.rsplit("/", 1)[-1]

        discovered = [
            d for d in discovered
            if in_use(d) or d["paired"] or d["connected"]
        ]
        discovered = self._only_scan_results(discovered)
        here = {d["address"] for d in discovered if in_use(d)}

        # Merge with persistent store info
        stored_addresses = {d["address"] for d in self.store.devices}
        for device in discovered:
            addr = device["address"]
            device["other_adapter"] = not in_use(device)
            # A second copy of a speaker that the adapter in use also has:
            # settings and actions belong to that one.
            device["leftover"] = device["other_adapter"] and addr in here
            device["stored"] = addr in stored_addresses and not device["leftover"]
            if device["stored"]:
                stored_entry = self.store.get_device(addr)
                if stored_entry and stored_entry.get("name"):
                    device["name"] = stored_entry["name"]
                s = self.store.get_device_settings(addr)
                device["idle_mode"] = s.get("idle_mode", "default")
                device["keep_alive_method"] = s["keep_alive_method"]
                device["keep_alive_active"] = addr in self._keepalives
                device["power_save_delay"] = s.get("power_save_delay", 0)
                device["auto_disconnect_minutes"] = s.get("auto_disconnect_minutes", 30)
                device["mpd_enabled"] = s.get("mpd_enabled", False)
                device["mpd_port"] = s.get("mpd_port")
                device["mpd_hw_volume"] = s.get("mpd_hw_volume", 100)
                device["avrcp_enabled"] = s.get("avrcp_enabled", True)
                device["assigned_adapter"] = assigned.get(addr, "")

        # Add stored devices not currently visible
        discovered_addresses = {d["address"] for d in discovered}
        for stored in self.store.devices:
            addr = stored["address"]
            if addr not in discovered_addresses:
                s = self.store.get_device_settings(addr)
                discovered.append(
                    {
                        "address": addr,
                        "name": stored["name"],
                        "paired": True,
                        "connected": False,
                        "rssi": None,
                        "stored": True,
                        "uuids": [],
                        "bearers": [],
                        "has_transport": False,
                        "adapter": "",
                        "other_adapter": False,
                        "leftover": False,
                        "idle_mode": s.get("idle_mode", "default"),
                        "keep_alive_method": s["keep_alive_method"],
                        "keep_alive_active": addr in self._keepalives,
                        "power_save_delay": s.get("power_save_delay", 0),
                        "auto_disconnect_minutes": s.get("auto_disconnect_minutes", 30),
                        "mpd_enabled": s.get("mpd_enabled", False),
                        "mpd_port": s.get("mpd_port"),
                        "mpd_hw_volume": s.get("mpd_hw_volume", 100),
                        "avrcp_enabled": s.get("avrcp_enabled", True),
                        "assigned_adapter": assigned.get(addr, ""),
                    }
                )

        # Enrich with cached RSSI (D-Bus discovery + silent refresh bursts) + signal quality
        for device in discovered:
            addr = device["address"]
            # Use cached RSSI when: device is connected (live data), BlueZ
            # still reports RSSI (active discovery), or device is discovered-
            # only (not stored) — preserves signal warnings after scan ends.
            # Excludes stored-but-offline devices to avoid stale RSSI that
            # _rssi_cleanup() keeps indefinitely for managed_devices.
            if addr in self._connected_rssi and not device.get("leftover") and (
                device["connected"]
                or device.get("rssi") is not None
                or not device.get("stored")
            ):
                device["rssi"] = self._connected_rssi[addr]
            rssi = device.get("rssi")
            quality = classify_signal(rssi)
            device["signal_quality"] = quality
            device["signal_warning"] = (
                "Weak signal \u2014 audio may stutter or drop"
                if quality in ("weak", "very_weak") else None
            )
            # Mark RSSI as stale if the device didn't respond during
            # the most recent refresh burst (BR/EDR-only devices can't
            # be measured while connected — show grey instead of green).
            if rssi is not None and self._last_rssi_refresh_start > 0:
                ts = self._rssi_timestamp.get(addr, 0)
                device["rssi_stale"] = ts < self._last_rssi_refresh_start
            else:
                device["rssi_stale"] = False

            device["unreachable"] = (
                addr in self._unreachable
                and not device["connected"]
                and not device["other_adapter"]
            )

        self._apply_friendly_names(discovered)
        return discovered

    def _only_scan_results(self, devices: list[dict]) -> list[dict]:
        """Leave out unpaired devices that no user scan has found.

        The background signal scan makes BlueZ list whatever is nearby, and
        BlueZ forgets it again soon after, so those would come and go.
        """
        def nearby(d: dict) -> bool:
            return not (
                d["paired"] or d["connected"] or self.store.get_device(d["address"])
            )

        present = {d["address"] for d in devices if nearby(d)}
        if self._scanning:
            self._scan_found |= present
        else:
            # Once BlueZ has dropped one, only another scan brings it back
            self._scan_found &= present
        return [d for d in devices if not nearby(d) or d["address"] in self._scan_found]

    def _apply_friendly_names(self, devices: list[dict]) -> None:
        """Show the user's name for a speaker in place of its Bluetooth name.

        ``name`` is what every UI view displays; ``bt_name`` keeps the name
        the speaker reports (or the one stored at pairing) and
        ``friendly_name`` the user's own one ("" when none is set).
        """
        for device in devices:
            bt_name = device.get("name", "")
            friendly = self.store.get_friendly_name(device["address"])
            device["bt_name"] = bt_name
            device["friendly_name"] = friendly
            if friendly:
                device["name"] = friendly

    async def set_friendly_name(self, address: str, name: str) -> str:
        """Set or clear a speaker's friendly name and refresh the UI.

        The MPD output name follows at the speaker's next MPD start.
        """
        result = await self.store.set_friendly_name(address, name)
        await self._broadcast_devices()
        return result

    async def get_audio_sinks(self) -> list[dict]:
        """List Bluetooth PulseAudio sinks."""
        if not self.pulse or not self.pulse.connected:
            return []
        return await self.pulse.list_bt_sinks()

    def is_adapter_in_use(self, address: str) -> bool:
        """Whether *address* is the adapter we are running on without trouble."""
        return (
            self._adapter_works
            and self._adapter_address is not None
            and self._adapter_address == address.upper()
        )

    @property
    def _adapter_works(self) -> bool:
        """True if our adapter is fine, even if it is not the one selected."""
        return self._adapter_problem is None or self._adapter_problem["kind"] == "fallback"

    def adapter_locked_in(self) -> None:
        """The user chose the adapter in use, so nothing is wrong any more."""
        if self._adapter_problem:
            self._set_adapter_problem(None)

    async def list_adapters(self) -> list[dict]:
        """List all Bluetooth adapters on the system.

        Each adapter dict includes a flag indicating whether it's the
        one this app is configured to use, and whether it appears to
        be running HA's BLE scanning (Discovering=true).

        Enriches adapter entries with USB device names from the HA
        Supervisor hardware API when sysfs info isn't available (common
        inside Docker containers).
        """
        if not self.bus:
            return []
        adapters = await BluezAdapter.list_all(self.bus)

        # Enrich with USB device names from Supervisor if sysfs failed
        needs_enrichment = any(
            not a["hw_model"] or a["hw_model"] == a["modalias"]
            for a in adapters
        )
        if needs_enrichment:
            usb_names = await self._get_supervisor_usb_names()
            if usb_names:
                for a in adapters:
                    if a["hw_model"] and a["hw_model"] != a["modalias"]:
                        continue  # already has a good name from sysfs
                    # Try direct match by hci name (from sysfs path in Supervisor data)
                    hci_key = f"hci:{a['name']}"
                    if hci_key in usb_names:
                        a["hw_model"] = usb_names[hci_key]
                        continue
                    # Try match by real USB ID from sysfs (preferred),
                    # fall back to modalias-derived ID (less reliable in Docker)
                    usb_id = a.get("usb_id") or self._modalias_to_usb_id(a["modalias"])
                    if usb_id and usb_id in usb_names:
                        a["hw_model"] = usb_names[usb_id]

        # Final fallback: use built-in USB vendor names for adapters
        # that still have no friendly name (udev database was incomplete)
        for a in adapters:
            if not a["hw_model"] or a["hw_model"] == a["modalias"]:
                usb_id = a.get("usb_id", "")
                if usb_id:
                    vendor_name = _USB_BT_VENDORS.get(usb_id.split(":")[0], "")
                    if vendor_name:
                        a["hw_model"] = f"{vendor_name} ({usb_id})"

        ha_bt_macs = await self._get_ha_bluetooth_macs()
        assigned = self._extra_assignments()

        for a in adapters:
            # Match the MAC too: after a swap a different adapter can hold our
            # path, and calling it "in use" would hide its Select button.
            a["selected"] = (
                a["path"] == self._adapter_path
                and self._adapter_works
                and self._adapter_address in (None, a["address"].upper())
            )
            # Chosen by MAC, so it stays the choice whatever else is plugged in
            a["locked"] = self.config.bt_adapter.upper() == a["address"].upper()
            a["ble_scanning"] = a["discovering"]
            a["ha_managed"] = a["address"].upper() in ha_bt_macs
            # Speakers paired with it as an additional adapter, or the others
            # if it is the main one
            a["assigned_devices"] = [
                d["address"] for d in (self.store.devices if self.store else [])
                if (
                    d["address"] not in assigned if a["selected"]
                    else assigned.get(d["address"]) == a["address"].upper()
                )
            ]
            a["in_use"] = a["selected"] or bool(a["assigned_devices"])
        return adapters

    @staticmethod
    async def _get_supervisor_usb_names() -> dict[str, str]:
        """Query the HA Supervisor hardware API for USB device names.

        Returns mappings keyed by:
        - USB id (vendor:product, lowercase) → device description
        - hci adapter name (hci:hciX) → device description

        The hci mapping is built by cross-referencing bluetooth devices
        (which have hci names but no USB product info) with their parent
        USB devices (which have product info but no hci names) via sysfs
        path prefix matching.
        """
        import aiohttp
        import re
        token = os.environ.get("SUPERVISOR_TOKEN")
        if not token:
            logger.warning("SUPERVISOR_TOKEN not set — cannot query hardware API")
            return {}
        # Try hostname first, then fall back to standard Supervisor IP
        # (AppArmor may block /etc/resolv.conf, breaking DNS resolution)
        urls = ["http://supervisor/hardware/info", "http://172.30.32.2/hardware/info"]
        result = None
        for url in urls:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(
                        url,
                        headers={"Authorization": f"Bearer {token}"},
                        timeout=aiohttp.ClientTimeout(total=5),
                    ) as resp:
                        if resp.status != 200:
                            logger.warning("Supervisor hardware API returned %s from %s", resp.status, url)
                            continue
                        result = await resp.json()
                        break
            except Exception as e:
                logger.debug("Supervisor API at %s failed: %s", url, e)
                continue
        if result is None:
            logger.warning("Failed to query Supervisor hardware API (tried hostname and IP)")
            return {}
        try:

            devices = result.get("data", {}).get("devices", [])
            names: dict[str, str] = {}
            # sysfs path → (usb_id, full_name) for parent-path matching
            usb_by_path: dict[str, tuple[str, str]] = {}

            # Pass 1: collect USB devices with vendor/product info
            for dev in devices:
                attrs = dev.get("attributes", {})
                sysfs = dev.get("sysfs", "")
                dev_name = dev.get("name", "")

                vid = attrs.get("ID_VENDOR_ID", "")
                pid = attrs.get("ID_MODEL_ID", "")
                if not (vid and pid):
                    continue

                # Prefer udev database names; raw ID_MODEL/ID_VENDOR are
                # often just hex IDs (e.g. "8087") which aren't useful.
                name = attrs.get("ID_MODEL_FROM_DATABASE") or ""
                vendor = attrs.get("ID_VENDOR_FROM_DATABASE") or ""
                if not name and not vendor:
                    # No udev database entry — skip this device, the raw
                    # IDs aren't useful as display names
                    continue
                full_name = f"{vendor} {name}".strip() if vendor and name else (name or vendor)
                if not full_name:
                    continue

                usb_id = f"{vid.lower()}:{pid.lower()}"
                names[usb_id] = full_name
                if sysfs:
                    usb_by_path[sysfs] = (usb_id, full_name)

            # Pass 2: find bluetooth/hci devices and map to parent USB names
            for dev in devices:
                sysfs = dev.get("sysfs", dev.get("by_id", ""))
                subsystem = dev.get("subsystem", "")
                dev_name = dev.get("name", "")

                if subsystem != "bluetooth" and "bluetooth" not in sysfs.lower():
                    continue

                # Extract hci name from sysfs path or device name
                m = re.search(r"(hci\d+)", sysfs) or re.search(r"(hci\d+)", dev_name)
                if not m:
                    continue
                hci_name = m.group(1)
                hci_key = f"hci:{hci_name}"

                # Check if this device itself has vendor/product info
                attrs = dev.get("attributes", {})
                vid = attrs.get("ID_VENDOR_ID", "")
                pid = attrs.get("ID_MODEL_ID", "")
                if vid and pid:
                    usb_id = f"{vid.lower()}:{pid.lower()}"
                    if usb_id in names:
                        names[hci_key] = names[usb_id]
                        continue

                # Find parent USB device by sysfs path prefix
                if sysfs:
                    for usb_sysfs, (_uid, usb_name) in usb_by_path.items():
                        if sysfs.startswith(usb_sysfs + "/"):
                            names[hci_key] = usb_name
                            break

            logger.info("Supervisor HW names: %s", names)
            return names
        except Exception as e:
            logger.warning("Failed to query Supervisor hardware API: %s", e)
            return {}

    @staticmethod
    async def _get_ha_bluetooth_macs() -> set[str]:
        """Query HA Core for adapters configured in the Bluetooth integration.

        Returns a set of uppercase MAC addresses that HA is managing.
        Falls back to an empty set on any failure (non-blocking).
        """
        import aiohttp

        token = os.environ.get("SUPERVISOR_TOKEN")
        if not token:
            return set()
        urls = [
            "http://supervisor/core/api/config/config_entries/entry",
            "http://172.30.32.2/core/api/config/config_entries/entry",
        ]
        for url in urls:
            try:
                async with aiohttp.ClientSession() as session:
                    async with session.get(
                        url,
                        headers={"Authorization": f"Bearer {token}"},
                        timeout=aiohttp.ClientTimeout(total=5),
                    ) as resp:
                        if resp.status != 200:
                            logger.debug(
                                "HA Core config entries API returned %s from %s",
                                resp.status, url,
                            )
                            continue
                        entries = await resp.json()
                        break
            except Exception as e:
                logger.debug("HA Core API at %s failed: %s", url, e)
                continue
        else:
            logger.debug("Could not reach HA Core API for Bluetooth integration info")
            return set()

        macs = BluetoothAudioManager._ha_bluetooth_macs_from_entries(entries)
        if macs:
            logger.info("HA Bluetooth integration manages adapters: %s", macs)
        return macs

    @staticmethod
    def _ha_bluetooth_macs_from_entries(entries: list[dict]) -> set[str]:
        """MACs of adapters HA's Bluetooth integration uses, from its config entries.

        An entry the user set to *Ignore* (``source == "ignore"``) is never
        set up by HA — it is exactly how the docs tell users to hand an
        adapter to this app — so it must not count as HA-managed.  A merely
        *disabled* entry still does: HA can re-enable it at any time.
        """
        import re

        mac_re = re.compile(r"([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})")
        macs: set[str] = set()
        for entry in entries:
            if entry.get("domain") != "bluetooth" or entry.get("source") == "ignore":
                continue
            # Prefer unique_id (may be a MAC); fall back to parsing title
            # e.g. "cyber-blue(HK)Ltd CSR8510 A10 (00:1A:7D:DA:71:11)"
            uid = entry.get("unique_id") or ""
            m = mac_re.search(uid) or mac_re.search(entry.get("title", ""))
            if m:
                macs.add(m.group(1).upper())
        return macs

    @staticmethod
    def _modalias_to_usb_id(modalias: str) -> str | None:
        """Convert a USB modalias to a vendor:product ID string.

        'usb:v1234p5678d0001' → '1234:5678'
        """
        import re
        if not modalias or not modalias.startswith("usb:"):
            return None
        m = re.match(r"usb:v([0-9A-Fa-f]{4})p([0-9A-Fa-f]{4})", modalias)
        if not m:
            return None
        return f"{m.group(1).lower()}:{m.group(2).lower()}"

    # -- Sink state polling --

    async def _sink_poll_loop(self) -> None:
        """Periodically check PulseAudio sink state and broadcast changes.

        Detects idle→running transitions (playback started/stopped) that
        don't trigger D-Bus signals.
        """
        prev_sink_count = -1  # force first log
        while True:
            try:
                await asyncio.sleep(self.SINK_POLL_INTERVAL)
                if not await self._pulse_ready():
                    continue
                sinks = await self._poll_bt_sinks()
                self._poll_running_sinks = {
                    s["name"] for s in sinks if s.get("state") == "running"
                }
                self.sink_names = {s["name"] for s in sinks}
                self.link_diag.note_sinks({
                    s["name"]: self._speaker_label(s["name"])
                    for s in sinks if s.get("state") != "suspended"
                })
                # Log sink count transitions
                if len(sinks) != prev_sink_count:
                    names = [s["name"] for s in sinks] if sinks else []
                    logger.info(
                        "BT sinks: %d (was %d) %s",
                        len(sinks), max(prev_sink_count, 0), names,
                    )
                    prev_sink_count = len(sinks)
                snapshot = json.dumps(sinks, sort_keys=True)
                if snapshot != self._last_sink_snapshot:
                    self._last_sink_snapshot = snapshot
                    self.event_bus.emit("sinks_changed", {"sinks": sinks})
                try:
                    await self._self_heal_mpd(sinks)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.debug("MPD self-heal error: %s", e)
            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.debug("Sink poll error: %s", e)

    async def _connect_pulse(self) -> None:
        """Create the PulseAudio client; self.pulse is only set if it connects."""
        pulse = PulseAudioManager()
        await pulse.connect()
        pulse.on_volume_change(self._on_pa_volume_change)
        pulse.on_sink_state_change(self._on_pa_sink_running)
        pulse.on_sink_idle(self._on_pa_sink_idle)
        pulse.set_stream_owner_resolver(self._mpd_stream_owner)
        pulse.on_stream_moved_back(self._on_mpd_stream_moved_back)
        await pulse.start_event_monitor()
        self.pulse = pulse
        # Left suspended by Power Save if we were killed: nobody else ends that
        for sink in await self._poll_bt_sinks():
            if sink["state"] == "suspended":
                await pulse.resume_sink(sink["name"])

    async def _pulse_ready(self) -> bool:
        """Whether PulseAudio is usable; tries to (re)connect if not.

        PulseAudio runs in a container of its own (HAOS's audio plugin),
        which can restart, or still be starting when this app starts.
        """
        if self.pulse and self.pulse.connected:
            return True
        if not self._pulse_down:
            self._pulse_down = True
            logger.warning("Lost the connection to PulseAudio, reconnecting")
            # Its sinks are gone, so nothing will report that they stopped
            self._running_sinks.clear()
            self._poll_running_sinks = set()
            self.sink_names = set()
            self.link_diag.note_sinks({})
            self._last_sink_snapshot = "[]"
            self.event_bus.emit("sinks_changed", {"sinks": []})
        try:
            if self.pulse:
                await self.pulse.reconnect(retries=1)
            else:
                await self._connect_pulse()
        except Exception as e:
            logger.debug("PulseAudio still not reachable: %r", e)
            return False
        self._pulse_down = False
        logger.info("PulseAudio is available, setting up connected speakers")
        self._fire_and_forget(self._restore_audio())
        return True

    async def _poll_bt_sinks(self) -> list[dict]:
        """_read_bt_sinks(), giving up on a PulseAudio that does not answer."""
        task = asyncio.ensure_future(self._read_bt_sinks())
        try:
            done, _ = await asyncio.wait({task}, timeout=self.SINK_POLL_TIMEOUT)
            if not done:
                logger.warning("PulseAudio does not answer")
                self.pulse.drop_connection()  # ends the call; see there
            return await task
        finally:
            task.cancel()  # only does something when we are cancelled ourselves

    async def _read_bt_sinks(self) -> list[dict]:
        """list_bt_sinks(), also noting whether real audio is playing."""
        sinks = await self.pulse.list_bt_sinks()
        for s in sinks:
            if s.get("state") == "running" and (
                self._addr_from_sink_name(s["name"]) not in self._keepalives
                or not await self.pulse.only_keepalive_plays(s["name"])
            ):
                self.last_played_at = time.monotonic()
        return sinks

    async def _restore_audio(self) -> None:
        """Set up speakers that are connected although PulseAudio was away.

        They send no new "connected" signal, so nothing else would do it.
        """
        await asyncio.sleep(self.PULSE_RETURN_SETTLE)
        for address, device in list(self.managed_devices.items()):
            try:
                if not self.store.get_device(address) or not await device.is_connected():
                    continue
            except Exception as e:
                logger.debug("Audio restore: is_connected(%s) failed: %s", address, e)
                continue
            await self._on_device_connected_async(address)

    async def _self_heal_mpd(self, sinks: list[dict]) -> None:
        """Start MPD for connected devices whose sink exists but MPD does not run.

        MPD is only started at fixed moments (startup, connect, reconnect,
        profile switch).  If the PulseAudio sink is not there yet at that
        moment the start is merely "deferred" — and nothing ever retries it.
        Likewise a daemon that exits on its own (its sink vanished during a
        drop) is only replaced on the *next* connect.  Either way the device
        stays connected with no MPD, so the HA media_player sits unavailable
        until someone toggles mpd_enabled by hand.

        This piggybacks on the sink poll (no extra PulseAudio queries): for
        every Bluetooth sink present, if the device is connected, has MPD
        enabled and no live daemon for at least MPD_SELF_HEAL_GRACE seconds
        (so the normal connect path gets to start it first), start it.
        Rate-limited per device so a daemon that keeps failing is not
        restarted on every poll.
        """
        now = time.monotonic()
        seen: set[str] = set()
        for sink in sinks:
            sink_name = sink.get("name", "") if isinstance(sink, dict) else ""
            address = self._addr_from_sink_name(sink_name).upper()
            if not address or address in self._connecting:
                continue
            if not self.store.get_device_settings(address).get("mpd_enabled", False):
                continue
            existing = self._mpd_instances.get(address)
            if existing is not None and existing.is_running:
                continue
            device = self.managed_devices.get(address)
            if device is None:
                continue
            seen.add(address)
            first_seen = self._mpd_missing_since.setdefault(address, now)
            if now - first_seen < self.MPD_SELF_HEAL_GRACE:
                continue
            if now - self._mpd_self_heal_at.get(address, float("-inf")) < self.MPD_SELF_HEAL_COOLDOWN:
                continue
            self._mpd_self_heal_at[address] = now

            # Serialise against connect/disconnect handlers, then re-check:
            # a disconnect may have torn the device down while we waited.
            async with self._device_lock(address):
                if address in self._connecting:
                    continue
                existing = self._mpd_instances.get(address)
                if existing is not None and existing.is_running:
                    continue
                try:
                    if not await device.is_connected():
                        continue
                except Exception as e:
                    logger.debug("MPD self-heal: is_connected(%s) failed: %s", address, e)
                    continue
                logger.warning(
                    "MPD for %s is not running although the device is connected "
                    "and its sink %s exists — starting it (self-heal)",
                    address, sink_name,
                )
                await self._start_mpd_if_enabled(address)
        # Forget devices that are healthy again (or gone) so a later problem
        # gets a fresh grace period.
        for address in list(self._mpd_missing_since):
            if address not in seen:
                del self._mpd_missing_since[address]

    # -- Speakers that are off or out of range --

    def _on_adapter_in_use(self, dbus_path: str) -> bool:
        """Whether a BlueZ device object is on the adapter its speaker uses."""
        adapter_path, _, device = dbus_path.rpartition("/")
        address = device.removeprefix("dev_").replace("_", ":").upper()
        return adapter_path == self._adapter_path_for(address)

    def _on_disconnect_reason(self, dbus_path: str, body: list) -> None:
        """BlueZ says why a link ended (Device1.Disconnected).

        Local is our own doing, so the speaker is still on.  Timeout means it
        went out of range or lost power, Remote that it hung up, which is what
        switching it off looks like.
        """
        device = dbus_path.rsplit("/", 1)[-1]
        if not device.startswith("dev_") or not self._on_adapter_in_use(dbus_path):
            return
        if body and body[0] in ("org.bluez.Reason.Timeout", "org.bluez.Reason.Remote"):
            self._set_unreachable(device[4:].replace("_", ":").upper(), True)

    def _set_unreachable(self, address: str, unreachable: bool) -> None:
        """Note whether a speaker is off or out of range; update the UI on change."""
        if unreachable == (address in self._unreachable):
            return
        if unreachable:
            self._unreachable.add(address)
        else:
            self._unreachable.discard(address)
        self._fire_and_forget(self._broadcast_devices(cod_fallback=self._scanning))

    # -- RSSI tracking (D-Bus discovery events + silent refresh bursts) --

    def _handle_rssi_update(self, dbus_path: str, rssi_variant) -> None:
        """Extract RSSI from a D-Bus PropertiesChanged signal and cache it.

        BlueZ sends RSSI updates on org.bluez.Device1 during discovery
        scanning.  We capture these instead of discarding them so the
        frontend can show signal strength.

        During user-initiated scans (_scanning=True), RSSI is cached for
        any device.  During silent refresh bursts, only devices we're
        tracking (connected or managed) are cached to avoid UI churn
        from random nearby devices in RF-dense environments.
        """
        try:
            rssi = rssi_variant.value if hasattr(rssi_variant, "value") else int(rssi_variant)
        except (TypeError, ValueError):
            return
        # Path format: /org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF
        parts = dbus_path.rsplit("/", 1)
        if len(parts) < 2 or not parts[1].startswith("dev_"):
            return
        address = parts[1][4:].replace("_", ":").upper()
        if self._on_adapter_in_use(dbus_path):
            self._set_unreachable(address, False)  # heard, so it is on
        # During silent refresh bursts, only track devices we care about
        if not self._scanning:
            if address not in self._device_connect_time and address not in self.managed_devices:
                return
        prev = self._connected_rssi.get(address)
        self._connected_rssi[address] = rssi
        self._rssi_timestamp[address] = time.time()
        # Broadcast only on significant change (>=3 dBm) or None→value transition
        if prev is None or abs(rssi - prev) >= 3:
            asyncio.ensure_future(self._broadcast_devices(cod_fallback=self._scanning))

    async def _rssi_refresh_loop(self) -> None:
        """Periodically run silent discovery bursts to refresh RSSI.

        BlueZ only emits RSSI via PropertiesChanged during active
        discovery.  This loop runs short discovery bursts without
        setting _scanning=True, so RSSI signals are captured and
        cached by _handle_rssi_update() but no UI scan activity is
        triggered (no "device discovered" logs, no scan_started events).

        Skips the burst if a user-initiated scan is already running.
        """
        while True:
            try:
                await asyncio.sleep(self.RSSI_REFRESH_INTERVAL)

                # Skip if user scan is active — discovery is already running
                if self._scanning:
                    continue

                # Skip while pairing or connecting: discovery gets in the way
                if self._connecting:
                    continue

                # Skip while audio is flowing: the burst runs an interleaved
                # BR/EDR inquiry + LE scan (Transport=auto) on the radio that
                # carries the A2DP links and causes a short dropout every
                # minute (#319).  Connected BR/EDR-only speakers do not answer
                # inquiries anyway, so the burst yields nothing for them.
                # Two sources, so a missed PA event cannot re-enable it.
                # The user can allow it with "Scan while audio plays".
                if self._audio_running() and not self.config.scan_while_playing:
                    logger.debug("RSSI refresh skipped: audio is running")
                    continue

                # Skip if no connected devices need RSSI
                if not self._device_connect_time:
                    # Cleanup stale entries while we're here
                    self._rssi_cleanup()
                    continue

                self._last_rssi_refresh_start = time.time()
                adapters = self._adapters_in_use()
                try:
                    for adapter in adapters:
                        await adapter.start_rssi_refresh()
                    await asyncio.sleep(self.RSSI_REFRESH_DURATION)
                finally:
                    for adapter in adapters:
                        await adapter.stop_rssi_refresh()
                    # Trim (don't clear) logged-device cache to prevent
                    # unbounded growth from rotating BLE addresses while
                    # preserving entries so get_audio_devices() doesn't
                    # re-log every device after each RSSI burst
                    self.adapter.trim_logged_cache()

                # Cleanup stale entries
                self._rssi_cleanup()

            except asyncio.CancelledError:
                return
            except Exception as e:
                logger.debug("RSSI refresh error: %s", e)

    def _audio_running(self) -> bool:
        """True while any Bluetooth sink is playing (PA events or the 5 s poll)."""
        return bool(self._running_sinks or self._poll_running_sinks)

    def _rssi_cleanup(self) -> None:
        """Remove stale RSSI entries for devices no longer visible."""
        changed = False
        for addr in list(self._connected_rssi):
            if addr in self.managed_devices:
                continue
            if addr in self._device_connect_time:
                continue
            del self._connected_rssi[addr]
            self._rssi_timestamp.pop(addr, None)
            changed = True
        if changed:
            asyncio.ensure_future(self._broadcast_devices())

    # -- SSE broadcast helpers --

    async def _broadcast_devices(self, *, cod_fallback: bool = False) -> None:
        """Push full device list to all SSE clients."""
        try:
            devices = await self.get_all_devices(cod_fallback=cod_fallback)
            self.event_bus.emit("devices_changed", {"devices": devices})
        except Exception as e:
            logger.debug("Broadcast devices failed: %s", e)

    async def _broadcast_sinks(self) -> None:
        """Push full sink list to all SSE clients."""
        try:
            sinks = await self.get_audio_sinks()
            self._last_sink_snapshot = json.dumps(sinks, sort_keys=True)
            self.event_bus.emit("sinks_changed", {"sinks": sinks})
        except Exception as e:
            logger.debug("Broadcast sinks failed: %s", e)

    async def _broadcast_all(self) -> None:
        """Push both device and sink state to WebSocket clients."""
        await self._broadcast_devices()
        await self._broadcast_sinks()

    def _broadcast_status(self, message: str) -> None:
        """Push a status message to WebSocket clients."""
        self.event_bus.emit("status", {"message": message})

    def _on_device_disconnected(self, address: str) -> None:
        """Handle device disconnection event."""
        self._device_connect_time.pop(address, None)
        self._last_signaled_volume.pop(address, None)
        self._last_pa_volume.pop(address, None)
        self._connected_rssi.pop(address, None)
        self._rssi_timestamp.pop(address, None)
        # Clean up running sink tracking for this device
        addr_underscored = address.replace(":", "_")
        self._running_sinks = {s for s in self._running_sinks if addr_underscored not in s}
        self._fire_and_forget(self._on_device_disconnected_async(address))

        # Detect adapter-level disruptions: multiple devices dropping at once
        now = time.time()
        self._recent_disconnects[address] = now
        # Prune stale entries (> 5s old)
        self._recent_disconnects = {
            a: t for a, t in self._recent_disconnects.items() if now - t < 5
        }
        burst_addrs = [a for a, t in self._recent_disconnects.items() if now - t < 3]
        if len(burst_addrs) >= 2:
            adapter_name = ", ".join(sorted({
                (self._adapter_path_for(a) or "").rsplit("/", 1)[-1] or "unknown"
                for a in burst_addrs
            }))
            logger.warning(
                "%d devices disconnected simultaneously (%s) — probable "
                "Bluetooth adapter disruption on %s",
                len(burst_addrs),
                ", ".join(sorted(burst_addrs)),
                adapter_name,
            )

        if address in self._connecting:
            # Active pair/connect flow in progress — don't start competing reconnect
            logger.info("Skipping auto-reconnect for %s (connection in progress)", address)
        elif address in self._suppress_reconnect and not self._suppression_is_stale(address):
            # User-initiated disconnect — don't auto-reconnect
            self._clear_auto_reconnect_suppression(address)
            logger.info("Skipping auto-reconnect for %s (user-initiated disconnect)", address)
        elif self.reconnect_service:
            if address in self._suppress_reconnect:
                logger.info(
                    "Ignoring stale user-initiated flag for %s (older than %ds) — "
                    "scheduling auto-reconnect",
                    address, self.USER_DISCONNECT_WINDOW,
                )
                self._clear_auto_reconnect_suppression(address)
            self.reconnect_service.handle_disconnect(address)
        self._fire_and_forget(self._broadcast_all())

    async def _on_device_disconnected_async(self, address: str) -> None:
        """Async handler for device disconnect — stops MPD and idle handlers.

        Serialized via per-device lock to prevent racing with a concurrent
        connect handler (e.g. rapid disconnect/reconnect from signal drop).
        """
        async with self._device_lock(address):
            await self._stop_idle_handler(address)
            await self._stop_mpd(address)

    def _on_device_connected(self, address: str) -> None:
        """Handle device connection event (D-Bus signal)."""
        self._unreachable.discard(address)
        self._device_connect_time[address] = time.time()
        self._last_signaled_volume.pop(address, None)
        self._last_pa_volume.pop(address, None)
        self._fire_and_forget(self._on_device_connected_async(address))

    async def _on_device_connected_async(self, address: str) -> None:
        """Async handler for device connection — broadcasts state and starts AVRCP.

        Serialized via per-device lock to prevent racing with a concurrent
        disconnect handler (e.g. rapid disconnect/reconnect from signal drop).
        """
        try:
            await self._broadcast_all()

            # If a connect or HFP reconnect cycle is in progress, don't interfere
            if address in self._connecting:
                logger.debug("Skipping auto setup for %s (connect/cycle in progress)", address)
                return

            # AVRCP watch and HFP disconnect are slow (retries, D-Bus
            # round-trips) but don't touch idle/MPD state, so run them
            # outside the lock to avoid blocking disconnect handlers.
            try:
                device = await self._get_or_create_device(address)
                try:
                    await device.watch_media_player()
                except Exception as e:
                    logger.debug("AVRCP watch on reconnect failed for %s: %s", address, e)
            except Exception as e:
                logger.debug("Cannot access reconnected device %s: %s", address, e)

            if self._should_disconnect_hfp(address):
                await self._disconnect_hfp(address)

            # Serialize idle/MPD/transport setup against concurrent
            # disconnect handlers to prevent racing state changes.
            a2dp_ready = False
            async with self._device_lock(address):
                from .bluez.constants import HFP_SWITCHING_ENABLED
                if HFP_SWITCHING_ENABLED:
                    audio_profile = self._get_audio_profile(address)
                    if audio_profile == "hfp":
                        # For HFP devices: activate headset-head-unit PA profile and
                        # apply idle mode / MPD (the auto-reconnect signal handler
                        # doesn't go through connect_device's setup path).
                        if self.pulse:
                            await self.pulse.activate_bt_card_profile(address, profile="hfp")
                            sink_name = await self.pulse.get_sink_for_address(address)
                            if sink_name:
                                await self._apply_idle_mode(address)
                                await self._start_mpd_if_enabled(address)
                    else:
                        # Check/activate A2DP transport (may need ConnectProfile)
                        a2dp_ready = await self._ensure_a2dp_transport(address)
                else:
                    # HFP switching disabled — just ensure A2DP transport
                    a2dp_ready = await self._ensure_a2dp_transport(address)

            if a2dp_ready:
                await self._finish_a2dp_reconnect(address)
        except Exception as e:
            logger.warning("Post-connect setup failed for %s: %s", address, e)

    async def _finish_a2dp_reconnect(self, address: str) -> None:
        """Idle mode + MPD for an A2DP device that connected outside connect_device.

        connect_device() (UI, API, the reconnect scheduler) sets these up
        once the sink appears; the HFP branch above does too.  An A2DP
        connection that arrives only as a BlueZ signal — the speaker
        reconnecting by itself after a power cycle, typically once the
        scheduler has given up — never did, so the device sat connected with
        a transport but no MPD daemon (#316).  Wait for the sink outside the
        lock, then set up under it.
        """
        if not self.pulse:
            return
        sink_name = await self.pulse.wait_for_bt_sink(address, timeout=15)
        if not sink_name:
            return  # the sink-poll self-heal picks it up if it appears later
        async with self._device_lock(address):
            if address in self._connecting:
                return  # an explicit connect owns the setup
            device = self.managed_devices.get(address)
            try:
                if device is not None and not await device.is_connected():
                    return
            except Exception:
                return
            await self._apply_idle_mode(address)
            await self._start_mpd_if_enabled(address)

    async def _log_transport_properties(self, address: str) -> bool:
        """Enumerate BlueZ objects to find and log MediaTransport1 for a device.

        Waits briefly for the transport to appear (BlueZ may still be
        setting it up when the Connected signal fires).

        Returns True if a MediaTransport1 was found.
        """
        from .bluez.constants import BLUEZ_SERVICE, OBJECT_MANAGER_INTERFACE

        dev_fragment = address.replace(":", "_").upper()
        for attempt in range(3):
            if attempt > 0:
                await asyncio.sleep(2)
            try:
                intro = await self.bus.introspect(BLUEZ_SERVICE, "/")
                proxy = self.bus.get_proxy_object(BLUEZ_SERVICE, "/", intro)
                obj_mgr = proxy.get_interface(OBJECT_MANAGER_INTERFACE)
                objects = await obj_mgr.call_get_managed_objects()

                for path, ifaces in objects.items():
                    if dev_fragment not in path:
                        continue
                    if "org.bluez.MediaTransport1" not in ifaces:
                        continue
                    tp = ifaces["org.bluez.MediaTransport1"]
                    props = {}
                    for key, variant in tp.items():
                        props[key] = variant.value if hasattr(variant, "value") else str(variant)
                    vol_supported = "Volume" in tp
                    logger.info(
                        "MediaTransport1 for %s: path=%s volume_supported=%s props=%s",
                        address, path, vol_supported, props,
                    )
                    return True
            except Exception as e:
                logger.debug("Transport property check attempt %d failed: %s", attempt + 1, e)

        logger.info("No MediaTransport1 found for %s after 3 attempts", address)
        return False

    async def _refresh_avrcp_session(self, address: str) -> None:
        """Cycle AVRCP profiles to rebind the control channel to this process.

        After an app restart the old D-Bus unique name is gone, but the
        AVRCP session still references it.  Disconnecting and reconnecting
        the AVRCP profiles forces BlueZ to re-discover our newly registered
        MPRIS player without tearing down the A2DP audio stream.
        """
        from .bluez.constants import AVRCP_TARGET_UUID, AVRCP_CONTROLLER_UUID

        try:
            device = await self._get_or_create_device(address)
        except Exception as e:
            logger.warning("AVRCP refresh: cannot access device %s: %s", address, e)
            return

        logger.info("AVRCP refresh: cycling AVRCP profiles for %s...", address)

        # Disconnect AVRCP profiles (may not all be active)
        for uuid in (AVRCP_TARGET_UUID, AVRCP_CONTROLLER_UUID):
            try:
                await device.disconnect_profile(uuid)
            except Exception:
                pass
        await asyncio.sleep(1)

        # Reconnect AVRCP profiles
        for uuid in (AVRCP_TARGET_UUID, AVRCP_CONTROLLER_UUID):
            try:
                await device.connect_profile(uuid)
            except Exception:
                pass
        await asyncio.sleep(2)

        # Re-subscribe to the new AVRCP player node
        device.reset_avrcp_watch()
        try:
            await device.watch_media_player()
        except Exception as e:
            logger.debug("AVRCP watch after refresh for %s: %s", address, e)

        await self._log_media_control_player(address)

    # ---- Debug methods for interactive AVRCP testing ----

    async def debug_avrcp_cycle(self, address: str) -> dict:
        """Debug: cycle AVRCP profiles only (disconnect + reconnect)."""
        logger.info("[DEBUG] AVRCP Cycle for %s — start", address)
        await self._log_transport_properties(address)
        await self._log_media_control_player(address)
        await self._refresh_avrcp_session(address)
        await self._log_transport_properties(address)
        await self._log_media_control_player(address)
        logger.info("[DEBUG] AVRCP Cycle for %s — done", address)
        return {"action": "avrcp_cycle", "address": address}

    async def debug_mpris_reregister(self, address: str) -> dict:
        """Debug: unregister + re-register the MPRIS player."""
        logger.info("[DEBUG] MPRIS Re-register for %s — start", address)
        await self._log_transport_properties(address)
        await self._log_media_control_player(address)
        if self.media_player:
            await self.media_player.unregister()
            await asyncio.sleep(1)
            await self.media_player.register()
            await asyncio.sleep(2)
        else:
            logger.warning("[DEBUG] No media_player to re-register")
        await self._log_transport_properties(address)
        await self._log_media_control_player(address)
        logger.info("[DEBUG] MPRIS Re-register for %s — done", address)
        return {"action": "mpris_reregister", "address": address}

    async def debug_mpris_avrcp_cycle(self, address: str) -> dict:
        """Debug: unregister MPRIS, cycle AVRCP profiles, re-register MPRIS."""
        from .bluez.constants import AVRCP_TARGET_UUID, AVRCP_CONTROLLER_UUID

        logger.info("[DEBUG] MPRIS + AVRCP Cycle for %s — start", address)
        await self._log_transport_properties(address)
        await self._log_media_control_player(address)

        try:
            device = await self._get_or_create_device(address)
        except Exception as e:
            return {"action": "mpris_avrcp_cycle", "address": address, "error": str(e)}

        # 1. Unregister MPRIS player
        if self.media_player:
            logger.info("[DEBUG] Unregistering MPRIS player...")
            await self.media_player.unregister()
        await asyncio.sleep(0.5)

        # 2. Disconnect AVRCP profiles
        for uuid in (AVRCP_TARGET_UUID, AVRCP_CONTROLLER_UUID):
            try:
                await device.disconnect_profile(uuid)
            except Exception:
                pass
        await asyncio.sleep(1)

        # 3. Re-register MPRIS player
        if self.media_player:
            logger.info("[DEBUG] Re-registering MPRIS player...")
            await self.media_player.register()
        await asyncio.sleep(0.5)

        # 4. Reconnect AVRCP profiles
        for uuid in (AVRCP_TARGET_UUID, AVRCP_CONTROLLER_UUID):
            try:
                await device.connect_profile(uuid)
            except Exception:
                pass
        await asyncio.sleep(2)

        # 5. Re-subscribe to AVRCP player node
        device.reset_avrcp_watch()
        try:
            await device.watch_media_player()
        except Exception as e:
            logger.debug("[DEBUG] AVRCP watch after cycle %s: %s", address, e)

        await self._log_transport_properties(address)
        await self._log_media_control_player(address)
        logger.info("[DEBUG] MPRIS + AVRCP Cycle for %s — done", address)
        return {"action": "mpris_avrcp_cycle", "address": address}

    async def debug_disconnect_hfp(self, address: str) -> dict:
        """Debug: disconnect HFP profile to force AVRCP volume."""
        logger.info("[DEBUG] Disconnect HFP for %s — start", address)
        result = await self._disconnect_hfp(address)
        logger.info("[DEBUG] Disconnect HFP for %s — done (success=%s)", address, result)
        return {"action": "disconnect_hfp", "address": address, "success": result}

    async def debug_hfp_reconnect_cycle(self, address: str) -> dict:
        """Debug: disconnect HFP, then full device disconnect + reconnect."""
        logger.info("[DEBUG] HFP Reconnect Cycle for %s — start", address)
        await self._log_transport_properties(address)
        await self._log_media_control_player(address)
        await self._hfp_reconnect_cycle(address)
        await self._log_transport_properties(address)
        await self._log_media_control_player(address)
        logger.info("[DEBUG] HFP Reconnect Cycle for %s — done", address)
        return {"action": "hfp_reconnect_cycle", "address": address}

    async def _hfp_reconnect_cycle(self, address: str) -> None:
        """Disconnect and reconnect without HFP for AVRCP volume control.

        Speakers like Bose cache HFP as the volume path for the current
        Bluetooth session.  Simply disconnecting HFP mid-session doesn't
        make the speaker switch to AVRCP — a full reconnect cycle forces
        a fresh session where the speaker discovers HFP is gone and falls
        back to AVRCP absolute volume.
        """
        from .bluez.constants import HFP_UUID

        logger.info("HFP reconnect cycle for %s — start", address)

        try:
            device = await self._get_or_create_device(address)
        except Exception as e:
            logger.warning("HFP cycle: cannot access device %s: %s", address, e)
            return

        # Guard against _on_device_connected_async and reconnect service racing
        self._connecting.add(address)
        self._suppress_reconnect.add(address)
        try:
            # 1. Disconnect HFP
            try:
                await device.disconnect_profile(HFP_UUID)
                logger.info("HFP cycle: HFP disconnected for %s", address)
            except DBusError as e:
                logger.debug("HFP cycle: HFP disconnect for %s: %s", address, e)

            await asyncio.sleep(0.5)

            # 2. Full device disconnect
            logger.info("HFP cycle: disconnecting device %s", address)
            await device.disconnect()
            await asyncio.sleep(3)

            # 3. Reconnect
            logger.info("HFP cycle: reconnecting device %s", address)
            try:
                await device.connect()
            except DBusError as e:
                logger.warning("HFP cycle: reconnect failed for %s: %s", address, e)
                return

            # 4. Wait for services
            await device.wait_for_services(timeout=10)
            await asyncio.sleep(2)

            # 5. Disconnect HFP again (device.connect() reconnects all profiles)
            try:
                await device.disconnect_profile(HFP_UUID)
                logger.info("HFP cycle: HFP disconnected after reconnect for %s", address)
            except DBusError as e:
                err = str(e)
                if "Does Not Exist" in err or "NotConnected" in err:
                    logger.info("HFP cycle: HFP not present after reconnect for %s — good!", address)
                else:
                    logger.warning("HFP cycle: HFP disconnect after reconnect for %s: %s", address, e)

            await asyncio.sleep(1)

            # 6. Set up AVRCP watch
            device.reset_avrcp_watch()
            try:
                await device.watch_media_player()
            except Exception as e:
                logger.debug("HFP cycle: AVRCP watch for %s: %s", address, e)

            # 7. Ensure A2DP transport
            await self._ensure_a2dp_transport(address)

            # 8. Set up PA sink
            if self.pulse:
                sink_name = await self.pulse.get_sink_for_address(address)
                if sink_name:
                    logger.info("HFP cycle: PA sink for %s: %s", address, sink_name)
                    await self._apply_idle_mode(address)
                    await self._start_mpd_if_enabled(address)

        except DBusError as e:
            logger.warning("HFP cycle: failed for %s: %s", address, e)
        except Exception as e:
            logger.warning("HFP cycle: unexpected error for %s: %s", address, e)
        finally:
            self._connecting.discard(address)
            self._suppress_reconnect.discard(address)

        logger.info("HFP reconnect cycle for %s — done", address)

    async def _register_null_hfp_handler(self) -> None:
        """Register a null HFP profile handler to block HFP connections.

        By registering as the HFP handler via ProfileManager1, BlueZ routes
        HFP connection attempts to us instead of its built-in handler.  We
        reject them by closing the fd, so HFP is never established and the
        speaker must use AVRCP for volume control.
        """
        from .bluez.constants import HFP_UUID, BLUEZ_SERVICE
        from dbus_next.service import ServiceInterface, method
        from dbus_next import Variant

        profile_path = "/org/ha/bluetooth_audio/null_hfp"

        class NullHFPProfile(ServiceInterface):
            """Null HFP profile — rejects all connections."""

            def __init__(self):
                super().__init__("org.bluez.Profile1")

            @method()
            def Release(self):
                logger.info("[NullHFP] Profile released by BlueZ")

            @method()
            def NewConnection(self, device: 'o', fd: 'h', fd_properties: 'a{sv}'):
                logger.info("[NullHFP] Rejecting HFP connection from %s", device)
                import os
                try:
                    os.close(fd)
                except OSError:
                    pass

            @method()
            def RequestDisconnection(self, device: 'o'):
                logger.info("[NullHFP] Disconnect requested for %s", device)

        try:
            if profile_path not in self.bus._path_exports:
                self.bus.export(profile_path, NullHFPProfile())

            intro = await self.bus.introspect(BLUEZ_SERVICE, "/org/bluez")
            proxy = self.bus.get_proxy_object(BLUEZ_SERVICE, "/org/bluez", intro)
            profile_mgr = proxy.get_interface("org.bluez.ProfileManager1")

            await profile_mgr.call_register_profile(
                profile_path,
                HFP_UUID,
                {
                    "Name": Variant("s", "Null HFP"),
                    "Role": Variant("s", "client"),
                },
            )
            self._null_hfp_registered = True
            logger.info("Null HFP profile handler registered — HFP connections will be rejected")
        except DBusError as e:
            if "AlreadyExists" in str(e):
                self._null_hfp_registered = True
                logger.info("Null HFP profile already registered")
            else:
                logger.warning("Failed to register null HFP handler: %s (HFP may still work)", e)
        except Exception as e:
            logger.warning("Unexpected error registering null HFP handler: %s", e)

    async def _unregister_null_hfp_handler(self) -> None:
        """Unregister the null HFP handler so real HFP connections can proceed.

        Also reloads PulseAudio's Bluetooth module so it re-registers its
        own HFP/HSP profile handler (our null handler displaced it).
        """
        if not self._null_hfp_registered:
            return
        from .bluez.constants import BLUEZ_SERVICE
        profile_path = "/org/ha/bluetooth_audio/null_hfp"
        try:
            intro = await self.bus.introspect(BLUEZ_SERVICE, "/org/bluez")
            proxy = self.bus.get_proxy_object(BLUEZ_SERVICE, "/org/bluez", intro)
            profile_mgr = proxy.get_interface("org.bluez.ProfileManager1")
            await profile_mgr.call_unregister_profile(profile_path)
            self._null_hfp_registered = False
            logger.info("Null HFP handler unregistered — HFP connections now allowed")
        except Exception as e:
            logger.debug("Could not unregister null HFP handler: %s", e)

        # Reload PA's Bluetooth module so it re-registers its HFP handler
        await self._reload_pa_bluetooth_module()

    async def _reload_pa_bluetooth_module(self) -> None:
        """Reload PulseAudio's module-bluez5-discover to restore HFP/HSP handling.

        Our null HFP handler displaced PulseAudio's native HFP profile
        registration.  Unregistering ours doesn't restore PA's — the only
        way is to unload/reload the module so PA re-registers with BlueZ.

        Strategy:
        1. Try ``pactl unload-module`` + ``pactl load-module`` (fast, minimal disruption).
        2. If the load fails (common: "lock: Permission denied" from the
           external PA server), restart the entire HA audio service via the
           Supervisor API and reconnect our PA client.
        """
        # --- Attempt 1: pactl unload + load ---
        try:
            _, stdout, _ = await run_pactl("list", "modules", "short")
            module_index = None
            for line in stdout.decode().splitlines():
                if "module-bluez5-discover" in line:
                    module_index = line.split()[0]
                    break

            if module_index:
                await run_pactl("unload-module", module_index)
                logger.info("Unloaded module-bluez5-discover (index %s)", module_index)
                await asyncio.sleep(2)

                returncode, _, stderr = await run_pactl(
                    "load-module", "module-bluez5-discover"
                )
                if returncode == 0:
                    logger.info("Reloaded module-bluez5-discover — PA HFP/HSP handler restored")
                    await asyncio.sleep(2)
                    return
                logger.warning(
                    "pactl load-module failed: %s — falling back to audio service restart",
                    stderr.decode(errors="replace").strip(),
                )
        except (FileNotFoundError, OSError) as exc:
            logger.warning("pactl not available: %s — falling back to audio service restart", exc)
        except Exception as e:
            logger.warning("pactl module reload failed: %s — falling back to audio service restart", e)

        # --- Attempt 2: restart the HA audio service via Supervisor API ---
        await self._restart_audio_service()

    async def _restart_audio_service(self) -> None:
        """Restart the HA audio service via the Supervisor API.

        This is the nuclear option when ``pactl load-module`` fails.
        It restarts PulseAudio entirely, which re-registers all Bluetooth
        handlers fresh.  Our PA client reconnects automatically afterward.
        """
        import aiohttp

        token = os.environ.get("SUPERVISOR_TOKEN")
        if not token:
            logger.warning("SUPERVISOR_TOKEN not set — cannot restart audio service")
            return

        self._broadcast_status("Restarting audio service...")

        for url in ("http://supervisor/audio/restart",
                     "http://172.30.32.2/audio/restart"):
            try:
                async with aiohttp.ClientSession() as session:
                    headers = {"Authorization": f"Bearer {token}"}
                    async with session.post(
                        url, headers=headers,
                        timeout=aiohttp.ClientTimeout(total=30),
                    ) as resp:
                        if resp.status == 200:
                            logger.info("Audio service restart requested via Supervisor")
                            # Wait for PA to come back, then reconnect our client
                            await asyncio.sleep(5)
                            if not self.pulse:
                                return  # the sink poll connects it
                            try:
                                await self.pulse.reconnect(retries=10, delay=2.0)
                                logger.info("PA client reconnected after audio restart")
                            except ConnectionError:
                                logger.error("PA did not come back after audio restart")
                            return
                        body = await resp.text()
                        logger.warning("Audio restart via %s returned %d: %s", url, resp.status, body)
            except Exception as e:
                logger.warning("Audio restart via %s failed: %s", url, e)
                continue

        logger.error("Failed to restart audio service via Supervisor API")

    async def _dump_audio_logs(self, lines: int = 40) -> None:
        """Fetch recent PulseAudio logs from Supervisor for diagnostics."""
        import aiohttp

        token = os.environ.get("SUPERVISOR_TOKEN")
        if not token:
            return

        for url in (f"http://supervisor/audio/logs",
                     f"http://172.30.32.2/audio/logs"):
            try:
                async with aiohttp.ClientSession() as session:
                    headers = {
                        "Authorization": f"Bearer {token}",
                        "Accept": "text/plain",
                    }
                    async with session.get(
                        url, headers=headers,
                        timeout=aiohttp.ClientTimeout(total=10),
                    ) as resp:
                        if resp.status == 200:
                            text = await resp.text()
                            # Get last N lines
                            recent = text.strip().splitlines()[-lines:]
                            logger.warning(
                                "--- PA daemon logs (last %d lines) ---\n%s\n--- end PA logs ---",
                                len(recent), "\n".join(recent),
                            )
                            return
            except Exception:
                continue

    def _broadcast_toast(self, message: str, level: str = "info") -> None:
        """Push a toast notification to WebSocket clients."""
        self.event_bus.emit("toast", {"message": message, "level": level})

    async def _poll_card_profile(
        self, address: str, profile: str, attempts: int = 5, interval: float = 2,
    ) -> bool:
        """Poll PA card until the requested profile appears and is activated."""
        for i in range(attempts):
            if i > 0:
                await asyncio.sleep(interval)
            if await self.pulse.activate_bt_card_profile(address, profile=profile):
                logger.info(
                    "Card profile %s activated for %s (poll attempt %d)",
                    profile, address, i + 1,
                )
                return True
            logger.debug(
                "Card profile %s not yet available for %s (attempt %d/%d)",
                profile, address, i + 1, attempts,
            )
        return False

    async def _apply_audio_profile(self, address: str, profile: str) -> None:
        """Activate the requested PA card profile with full fallback chain.

        Runs as a background task after settings are saved.  Sends toast
        notifications via WebSocket so the user sees progress and errors.

        For HFP: BlueZ does NOT call PA's ``NewConnection()`` for devices
        that are already connected when a profile handler is registered.
        We must explicitly ``DisconnectProfile`` + ``ConnectProfile`` to
        force a fresh RFCOMM channel, triggering PA's callback.
        """
        profile_label = "HFP" if profile == "hfp" else "A2DP"
        try:
            # --- Quick check: profile may already be available ---
            activated = await self.pulse.activate_bt_card_profile(address, profile=profile)

            if not activated and profile == "hfp":
                from .bluez.constants import HFP_UUID

                # --- Fallback 1: Disconnect + ConnectProfile to force fresh RFCOMM ---
                # BlueZ may consider the profile "connected" without an actual
                # RFCOMM channel (returns instant success).  DisconnectProfile
                # first to force a real fresh connection that triggers PA's
                # NewConnection() callback.
                self._broadcast_status("Activating HFP profile...")
                logger.info("HFP Fallback 1: DisconnectProfile + ConnectProfile for %s", address)
                try:
                    device = await self._get_or_create_device(address)
                    # Force disconnect the HFP profile first
                    try:
                        await device.disconnect_profile(HFP_UUID)
                        logger.info("HFP Fallback 1: DisconnectProfile succeeded for %s", address)
                        await asyncio.sleep(1)
                    except Exception as e:
                        logger.debug("HFP Fallback 1: DisconnectProfile: %s (continuing)", e)
                    await device.connect_profile(HFP_UUID)
                    logger.info("HFP Fallback 1: ConnectProfile succeeded for %s", address)
                except Exception as e:
                    logger.warning("HFP Fallback 1: ConnectProfile failed for %s: %s", address, e)

                # Poll — PA needs time to process NewConnection and create the profile
                activated = await self._poll_card_profile(address, "hfp", attempts=5, interval=2)

            if not activated and profile == "hfp":
                from .bluez.constants import HFP_UUID

                # --- Fallback 2: full disconnect/reconnect + PA restart ---
                # Nuclear option: restart PA to re-register all handlers,
                # then reconnect device so BlueZ establishes HFP fresh.
                logger.info("HFP Fallback 2: PA restart + reconnect for %s", address)
                self._broadcast_status("Restarting audio for HFP...")
                await self._reload_pa_bluetooth_module()
                try:
                    device = await self._get_or_create_device(address)
                    await device.disconnect()
                    await asyncio.sleep(3)
                    await device.connect()
                    await device.wait_for_services(timeout=10)
                    # Explicit ConnectProfile after fresh connect
                    try:
                        await device.connect_profile(HFP_UUID)
                        logger.info("HFP Fallback 2: ConnectProfile succeeded for %s", address)
                    except Exception as e:
                        logger.debug("HFP Fallback 2: ConnectProfile after connect: %s", e)
                    activated = await self._poll_card_profile(address, "hfp", attempts=5, interval=2)
                except Exception as e:
                    logger.warning("HFP Fallback 2: reconnect cycle failed for %s: %s", address, e)

            self._broadcast_status("")  # clear status banner

            if activated:
                sink_name = await self.pulse.wait_for_bt_sink(address, timeout=10)
                if sink_name:
                    await self._apply_idle_mode(address)
                    await self._start_mpd_if_enabled(address)
                self._broadcast_toast(
                    f"Audio profile switched to {profile_label}", "success",
                )
                logger.info("Audio profile for %s → %s", address, profile_label)
            elif profile == "a2dp":
                # Switching back to A2DP — disconnect HFP if needed
                if self._should_disconnect_hfp(address):
                    await self._disconnect_hfp(address)
                sink_name = await self.pulse.wait_for_bt_sink(address, timeout=10)
                if sink_name:
                    await self._apply_idle_mode(address)
                self._broadcast_toast(
                    f"Audio profile switched to {profile_label}", "success",
                )
                logger.info("Audio profile for %s → %s", address, profile_label)
            else:
                self._broadcast_toast(
                    f"Failed to activate {profile_label} — device may not support "
                    f"HFP, or PulseAudio could not establish the HFP channel. "
                    f"Try disconnecting and reconnecting the device.",
                    "error",
                )
                logger.warning(
                    "Audio profile switch to %s failed for %s — "
                    "PA card has no HFP profile after all fallbacks",
                    profile_label, address,
                )
                # Fetch PA daemon logs for internal diagnostics
                await self._dump_audio_logs()
        except Exception as e:
            self._broadcast_status("")
            self._broadcast_toast(
                f"Audio profile switch failed: {e}", "error",
            )
            logger.error("Audio profile switch for %s failed: %s", address, e)
        finally:
            await self._broadcast_devices()

    async def _disconnect_hfp(self, address: str) -> bool:
        """Disconnect HFP profile so the speaker uses AVRCP for volume control.

        Many speakers (e.g. Bose) send volume buttons as HFP AT+VGS commands
        instead of AVRCP absolute volume.  BlueZ doesn't map HFP volume to
        the A2DP MediaTransport, so the volume buttons appear dead.

        Disconnecting HFP forces the speaker to fall back to AVRCP volume,
        which BlueZ correctly propagates to MediaTransport1.Volume.
        """
        from .bluez.constants import HFP_UUID

        try:
            device = await self._get_or_create_device(address)
        except Exception as e:
            logger.warning("HFP disconnect: cannot access device %s: %s", address, e)
            return False

        try:
            await device.disconnect_profile(HFP_UUID)
            logger.info("HFP disconnected for %s — speaker should use AVRCP volume", address)
            return True
        except DBusError as e:
            err = str(e)
            if "Does Not Exist" in err or "NotConnected" in err:
                logger.debug("HFP not connected on %s (OK — already AVRCP-only)", address)
                return True
            logger.warning("HFP disconnect failed for %s: %s", address, e)
            return False

    async def _log_media_control_player(self, address: str) -> None:
        """Log whether BlueZ linked our MPRIS player to the device's AVRCP session."""
        from .bluez.constants import BLUEZ_SERVICE, OBJECT_MANAGER_INTERFACE

        dev_fragment = address.replace(":", "_").upper()
        try:
            intro = await self.bus.introspect(BLUEZ_SERVICE, "/")
            proxy = self.bus.get_proxy_object(BLUEZ_SERVICE, "/", intro)
            obj_mgr = proxy.get_interface(OBJECT_MANAGER_INTERFACE)
            objects = await obj_mgr.call_get_managed_objects()

            for path, ifaces in objects.items():
                if dev_fragment not in path:
                    continue
                if "org.bluez.MediaControl1" not in ifaces:
                    continue
                mc = ifaces["org.bluez.MediaControl1"]
                connected = mc.get("Connected")
                player = mc.get("Player")
                connected_val = connected.value if hasattr(connected, "value") else connected
                player_val = player.value if hasattr(player, "value") else player
                logger.info(
                    "MediaControl1 for %s: Connected=%s Player=%s",
                    address, connected_val, player_val,
                )
                return
            logger.info("No MediaControl1 found for %s", address)
        except Exception as e:
            logger.debug("MediaControl1 check failed for %s: %s", address, e)

    MAX_A2DP_ATTEMPTS = 3  # give up after this many consecutive failures

    async def _ensure_a2dp_transport(self, address: str) -> bool:
        """Check for A2DP transport and try ConnectProfile if missing.

        When a device auto-reconnects (e.g. Bose speaker initiating after
        disconnect), it may connect only the BLE bearer without activating
        the A2DP audio profile.  Calling ConnectProfile with the A2DP Sink
        UUID explicitly tells BlueZ to set up the audio transport.

        Returns True if a transport exists or was successfully activated.
        """
        from .bluez.constants import A2DP_SINK_UUID

        # First check: transport may already exist
        if await self._log_transport_properties(address):
            self._a2dp_attempts.pop(address, None)
            return True

        # Bail out if we've already retried too many times
        attempts = self._a2dp_attempts.get(address, 0)
        if attempts >= self.MAX_A2DP_ATTEMPTS:
            logger.warning(
                "A2DP transport activation for %s failed after %d attempts — giving up",
                address, attempts,
            )
            return False

        self._a2dp_attempts[address] = attempts + 1

        # Log device UUIDs to confirm A2DP is advertised
        try:
            device = await self._get_or_create_device(address)
        except Exception as e:
            logger.warning("Cannot access device %s for A2DP check: %s", address, e)
            return False

        uuids = await device.get_uuids()
        logger.debug("Device %s UUIDs: %s", address, uuids)

        has_a2dp = any("110b" in u.lower() for u in uuids)
        if not has_a2dp:
            logger.warning(
                "Device %s does not advertise A2DP Sink UUID — cannot activate audio",
                address,
            )
            return False

        # Try ConnectProfile to explicitly activate A2DP
        logger.info("No A2DP transport for %s, trying ConnectProfile(A2DP_SINK)...", address)
        try:
            await device.connect_profile(A2DP_SINK_UUID)
            await asyncio.sleep(3)
            if await self._log_transport_properties(address):
                self._a2dp_attempts.pop(address, None)
                return True
        except Exception as e:
            logger.warning("ConnectProfile(A2DP) failed for %s: %s", address, e)

        # ConnectProfile failed or didn't produce a transport — the device
        # is likely stuck in BLE-only mode (no BR/EDR bearer).  A full
        # disconnect + reconnect cycle resets the radio link and lets BlueZ
        # establish both bearers properly.
        logger.info(
            "A2DP still missing for %s, trying full disconnect/reconnect cycle...",
            address,
        )
        # Mark as connecting so the Connected signal handler won't re-enter
        self._connecting.add(address)
        try:
            await device.disconnect()
            await asyncio.sleep(2)
            try:
                await device.connect_profile(A2DP_SINK_UUID)
            except Exception:
                await device.connect()  # fallback to generic
            await device.wait_for_services(timeout=10)
            await asyncio.sleep(3)
            found = await self._log_transport_properties(address)
            if found:
                self._a2dp_attempts.pop(address, None)
            return found
        except Exception as e:
            logger.warning("Disconnect/reconnect cycle failed for %s: %s", address, e)
            return False
        finally:
            self._connecting.discard(address)

    def _on_pa_volume_change(self, sink_name: str, volume: int, mute: bool) -> None:
        """Handle PulseAudio Bluetooth sink volume change (AVRCP Absolute Volume)."""
        # Extract address from sink name like bluez_sink.XX_XX_XX_XX_XX_XX.a2dp_sink
        parts = sink_name.split(".")
        addr = parts[1].replace("_", ":") if len(parts) >= 2 else ""
        value = f"{volume}% (muted)" if mute else f"{volume}%"
        entry = {"address": addr, "property": "Volume", "value": value, "ts": time.time()}
        self.recent_avrcp.append(entry)
        self.event_bus.emit("avrcp_event", entry)
        # Sync PA volume change to MPD so HA's media_player entity reflects
        # the speaker's actual volume (speaker buttons → AVRCP → PA → MPD).
        # Skip if volume hasn't changed (PA fires on every sink state change).
        if addr:
            mpd = self._mpd_instances.get(addr)
            if mpd and mpd.is_running and self._last_pa_volume.get(addr) != volume:
                self._last_pa_volume[addr] = volume
                if not self._hw_volume_just_set(addr):
                    self._fire_and_forget(mpd.set_volume(volume))

    HW_VOLUME_SETTLE = 1.0  # seconds a speaker may take to report the volume it was set to

    def _hw_volume_just_set(self, address: str) -> bool:
        """Whether a volume report is the echo of the app's own change.

        Copying that to MPD would turn the sound down twice.
        """
        set_at = self._hw_volume_set_at.get(address, float("-inf"))
        return time.monotonic() - set_at < self.HW_VOLUME_SETTLE

    @staticmethod
    def _addr_from_sink_name(sink_name: str) -> str:
        """Extract BT address from sink name like 'bluez_sink.XX_XX_XX_XX_XX_XX.a2dp_sink'."""
        parts = sink_name.split(".")
        return parts[1].replace("_", ":") if len(parts) >= 2 else ""

    def _speaker_label(self, sink_name: str) -> str:
        """A speaker's name as shown in the UI, for log lines."""
        address = self._addr_from_sink_name(sink_name)
        return (
            self.store.get_friendly_name(address)
            or (self.store.get_device(address) or {}).get("name")
            or address
        )

    def _is_avrcp_enabled(self, address: str) -> bool:
        """Check if AVRCP media buttons are enabled for a device."""
        if not address:
            return True  # unknown device — default to enabled
        settings = self.store.get_device_settings(address)
        return settings.get("avrcp_enabled", True)

    def _get_audio_profile(self, address: str) -> str:
        """Get the audio profile setting for a device ('a2dp' or 'hfp')."""
        if not address:
            return "a2dp"
        settings = self.store.get_device_settings(address)
        return settings.get("audio_profile", "a2dp")

    def _should_disconnect_hfp(self, address: str) -> bool:
        """Check if HFP should be disconnected for this device (A2DP mode only)."""
        from .bluez.constants import HFP_SWITCHING_ENABLED
        if not HFP_SWITCHING_ENABLED:
            return True
        return self._get_audio_profile(address) != "hfp"

    def _has_hfp_profile_devices(self) -> bool:
        """Check if any stored device uses the HFP audio profile."""
        if not self.store:
            return False
        for d in self.store.devices:
            settings = self.store.get_device_settings(d["address"])
            if settings.get("audio_profile") == "hfp":
                return True
        return False

    def _on_pa_sink_running(self, sink_name: str) -> None:
        """Handle BT sink transition to 'running' — audio is actively flowing.

        Sets PlaybackStatus='Playing' so the speaker enables AVRCP volume
        buttons (if AVRCP is enabled for this device).
        Cancels any pending power-save suspend or auto-disconnect timer.
        """
        addr = self._addr_from_sink_name(sink_name)
        self._running_sinks.add(sink_name)
        # Cancel pending power-save suspend
        self._cancel_pending_suspend(addr)
        # Cancel auto-disconnect timer
        self._cancel_auto_disconnect_timer(addr)
        # PulseAudioManager resumed the sink if Power Save had suspended it
        self._suspended_sinks.discard(addr)
        if self.media_player:
            if self._is_avrcp_enabled(addr):
                self.media_player.set_playback_status("Playing")
                logger.info("Sink running for %s — set PlaybackStatus=Playing", addr)
            else:
                logger.info("AVRCP disabled for %s — skipping PlaybackStatus=Playing on sink running", addr)

    def _on_pa_sink_idle(self, sink_name: str) -> None:
        """Handle BT sink transition from 'running' to idle — audio stopped.

        Only sets PlaybackStatus='Stopped' when NO other BT sink is still
        running (prevents one device going idle from disabling AVRCP volume
        buttons on another device that's still playing).
        Then applies idle mode behaviour (power-save suspend, auto-disconnect).
        """
        addr = self._addr_from_sink_name(sink_name)
        self._running_sinks.discard(sink_name)
        if self.media_player:
            if not self._running_sinks:
                self.media_player.set_playback_status("Stopped")
                logger.info("Sink idle for %s (no active sinks) — set PlaybackStatus=Stopped", addr)
            else:
                logger.info(
                    "Sink idle for %s but %d other sink(s) still running — keeping Playing",
                    addr, len(self._running_sinks),
                )
        # Apply idle mode behaviour
        if addr and self.store:
            settings = self.store.get_device_settings(addr)
            mode = settings.get("idle_mode", "default")
            if mode == "power_save":
                delay = settings.get("power_save_delay", 0)
                self._schedule_sink_suspend(addr, sink_name, delay)
            elif mode == "auto_disconnect":
                self._start_auto_disconnect_timer(addr, settings)

    AVRCP_DEVICE_WINDOW = 2.0  # seconds to consider _last_avrcp_device valid

    def _on_avrcp_command(self, command: str, detail: str) -> None:
        """Handle MPRIS command from speaker buttons (via registered MPRIS player)."""
        entry = {"command": command, "detail": detail, "ts": time.time()}

        # Resolve which device sent this command
        target_addr = None
        if self._last_avrcp_device:
            addr, ts = self._last_avrcp_device
            if time.time() - ts < self.AVRCP_DEVICE_WINDOW:
                target_addr = addr

        if target_addr:
            entry["address"] = target_addr

        self.recent_mpris.append(entry)
        self.event_bus.emit("mpris_command", entry)

        # Guard: if we know the source device and AVRCP is disabled, skip routing
        if target_addr and not self._is_avrcp_enabled(target_addr):
            logger.info("AVRCP disabled for %s — ignoring %s command", target_addr, command)
            return

        # Route to the specific device's MPD instance
        if not self._mpd_instances:
            return
        if target_addr:
            mpd = self._mpd_instances.get(target_addr)
            if mpd and mpd.is_running:
                self._fire_and_forget(mpd.handle_command(command, detail))
        else:
            # Single-instance fallback: if only one MPD is running, route to it
            running = [(a, m) for a, m in self._mpd_instances.items() if m.is_running]
            if len(running) == 1:
                addr, mpd = running[0]
                if not self._is_avrcp_enabled(addr):
                    logger.info("AVRCP disabled for %s — ignoring %s (single-instance fallback)", addr, command)
                    return
                logger.info("Single MPD instance — routing %s to %s", command, addr)
                entry["address"] = addr
                self._fire_and_forget(mpd.handle_command(command, detail))
            else:
                logger.debug("Cannot determine source device for MPRIS command %s, ignoring", command)

    def _on_avrcp_event(self, address: str, prop_name: str, value: object) -> None:
        """Handle AVRCP MediaPlayer1 property change — push to WebSocket."""
        # Track last active device for AVRCP command routing
        if prop_name == "Status":
            self._last_avrcp_device = (address, time.time())

        # Convert value to JSON-safe representation
        if isinstance(value, dict):
            safe_val = {k: str(v) for k, v in value.items()}
        else:
            safe_val = str(value) if not isinstance(value, (str, int, float, bool)) else value
        entry = {"address": address, "property": prop_name, "value": safe_val, "ts": time.time()}
        self.recent_avrcp.append(entry)
        self.event_bus.emit("avrcp_event", entry)

    # -- Per-device keep-alive management --

    async def _migrate_global_keepalive(self) -> None:
        """One-time migration: if old global keep_alive_enabled was true,
        enable keep-alive on all stored devices."""
        from pathlib import Path

        marker = Path("/config/.keepalive_migrated")
        if marker.exists() or Path("/data/.keepalive_migrated").exists():
            return
        try:
            opts_path = Path("/data/options.json")
            if opts_path.exists():
                data = json.loads(opts_path.read_text())
                if data.get("keep_alive_enabled", False):
                    method = data.get("keep_alive_method", "infrasound")
                    logger.info(
                        "Migrating global keep-alive (method=%s) to per-device settings",
                        method,
                    )
                    for device_info in self.store.devices:
                        await self.store.update_device_settings(
                            device_info["address"],
                            {"idle_mode": "keep_alive", "keep_alive_method": method},
                        )
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("migrated")
        except Exception as e:
            logger.warning("Keep-alive migration failed (non-fatal): %s", e)

    async def _start_keepalive_if_enabled(self, address: str) -> None:
        """Start keep-alive for a device if idle_mode is 'keep_alive' and connected."""
        settings = self.store.get_device_settings(address)
        if settings.get("idle_mode", "default") != "keep_alive":
            return
        if address in self._keepalives:
            return  # already running

        if not self.pulse:
            return
        sink_name = await self.pulse.get_sink_for_address(address)
        if not sink_name:
            logger.debug("Cannot start keep-alive for %s: no PA sink yet", address)
            return

        ka = KeepAliveService(method=settings["keep_alive_method"])
        ka.set_target_sink(sink_name)
        await ka.start()
        self._keepalives[address] = ka
        logger.info("Keep-alive started for %s (method=%s)", address, settings["keep_alive_method"])
        self.event_bus.emit("keepalive_changed", {
            "address": address, "enabled": True, "method": settings["keep_alive_method"],
        })

    async def _stop_keepalive(self, address: str) -> None:
        """Stop keep-alive for a device if running."""
        ka = self._keepalives.pop(address, None)
        if ka:
            await ka.stop()
            logger.info("Keep-alive stopped for %s", address)
            self.event_bus.emit("keepalive_changed", {"address": address, "enabled": False})

    # -- Idle mode management --

    async def _apply_idle_mode(self, address: str) -> None:
        """Start the appropriate idle handler for the device's idle_mode setting."""
        settings = self.store.get_device_settings(address)
        mode = settings.get("idle_mode", "default")

        # Stop any existing idle handler first
        await self._stop_idle_handler(address)

        if mode == "keep_alive":
            await self._start_keepalive_if_enabled(address)
        # power_save and auto_disconnect are triggered reactively by
        # _on_pa_sink_idle, not started proactively here

    async def _stop_idle_handler(self, address: str) -> None:
        """Stop any active idle handler for a device."""
        await self._stop_keepalive(address)
        self._cancel_pending_suspend(address)
        self._cancel_auto_disconnect_timer(address)
        # Resume sink if we suspended it
        if address in self._suspended_sinks and self.pulse:
            sink_name = await self.pulse.get_sink_for_address(address)
            if sink_name:
                await self.pulse.resume_sink(sink_name)
            self._suspended_sinks.discard(address)

    def _schedule_sink_suspend(self, address: str, sink_name: str, delay: int) -> None:
        """Schedule a delayed PA sink suspension for power-save mode."""
        self._cancel_pending_suspend(address)
        if delay <= 0:
            task = self._fire_and_forget(self._do_sink_suspend(address, sink_name))
        else:
            task = self._fire_and_forget(self._delayed_sink_suspend(address, sink_name, delay))
        self._pending_suspends[address] = task

    async def _delayed_sink_suspend(self, address: str, sink_name: str, delay: int) -> None:
        """Wait then suspend the sink."""
        try:
            logger.info("Power-save: suspending sink for %s in %ds", address, delay)
            await asyncio.sleep(delay)
            await self._do_sink_suspend(address, sink_name)
        except asyncio.CancelledError:
            logger.debug("Power-save suspend cancelled for %s", address)

    async def _do_sink_suspend(self, address: str, sink_name: str) -> None:
        """Actually suspend the PA sink."""
        self._pending_suspends.pop(address, None)
        if self.pulse:
            ok = await self.pulse.suspend_sink(sink_name)
            if ok:
                self._suspended_sinks.add(address)
                logger.info("Power-save: sink suspended for %s", address)

    def _cancel_pending_suspend(self, address: str) -> None:
        """Cancel a pending power-save suspend task."""
        task = self._pending_suspends.pop(address, None)
        if task and not task.done():
            task.cancel()

    def _start_auto_disconnect_timer(self, address: str, settings: dict) -> None:
        """Start an auto-disconnect timer that fires when idle for N minutes."""
        self._cancel_auto_disconnect_timer(address)
        minutes = settings.get("auto_disconnect_minutes", 30)
        logger.info("Auto-disconnect: will disconnect %s in %d minutes if idle", address, minutes)
        task = self._fire_and_forget(self._auto_disconnect_after(address, minutes * 60))
        self._auto_disconnect_tasks[address] = task

    async def _auto_disconnect_after(self, address: str, seconds: int) -> None:
        """Wait then disconnect the device."""
        try:
            await asyncio.sleep(seconds)
            self._auto_disconnect_tasks.pop(address, None)
            logger.info("Auto-disconnect: disconnecting %s after idle timeout", address)
            await self.disconnect_device(address)
        except asyncio.CancelledError:
            logger.debug("Auto-disconnect timer cancelled for %s", address)

    def _cancel_auto_disconnect_timer(self, address: str) -> None:
        """Cancel a pending auto-disconnect timer."""
        task = self._auto_disconnect_tasks.pop(address, None)
        if task and not task.done():
            task.cancel()

    # -- Per-device MPD management --

    def _get_mpd_password(self) -> str | None:
        """Read the global MPD password from add-on options."""
        try:
            from pathlib import Path
            opts_path = Path("/data/options.json")
            if opts_path.exists():
                data = json.loads(opts_path.read_text())
                pw = data.get("mpd_password", "")
                return pw if pw else None
        except Exception as e:
            logger.debug("Could not read mpd_password from options: %s", e)
        return None

    def _mpd_output_name(self, address: str) -> str:
        """Name of the speaker's MPD audio output.

        The user's friendly name if set; otherwise the device name plus the
        last 5 characters of the MAC, to tell apart speakers that share a name.
        """
        friendly = self.store.get_friendly_name(address)
        if friendly:
            return friendly
        device_info = self.store.get_device(address)
        device_name = device_info["name"] if device_info else address
        mac_suffix = address.replace(":", "")[-5:].upper()
        return f"{device_name} ({mac_suffix})"

    async def _start_mpd_if_enabled(self, address: str) -> None:
        """Start a per-device MPD instance if mpd_enabled in its settings.

        Serialised per device: the connect path, the reconnect signal
        handler, settings changes and the sink-poll self-heal can all ask for
        a start at nearly the same moment.  Without the lock two callers can
        both see "no instance", both allocate and both spawn a daemon,
        leaving an orphan process bound to the port.
        """
        lock = self._mpd_start_locks.get(address)
        if lock is None:
            lock = asyncio.Lock()
            self._mpd_start_locks[address] = lock
        async with lock:
            await self._start_mpd_if_enabled_locked(address)

    async def _start_mpd_if_enabled_locked(self, address: str) -> None:
        settings = self.store.get_device_settings(address)
        if not settings.get("mpd_enabled", False):
            return
        existing = self._mpd_instances.get(address)
        if existing is not None:
            if existing.is_running:
                return  # already running
            # Daemon exited on its own (e.g. its PA sink vanished mid-drop).
            # Drop the corpse so the restart below can take over — otherwise
            # every later connect sees "already running" and MPD stays dead.
            logger.warning(
                "MPD for %s is no longer running — restarting it", address
            )
            await self._stop_mpd(address)
        if not self.pulse:
            return

        sink_name = await self.pulse.get_sink_for_address(address)
        if not sink_name:
            logger.debug("No PA sink for %s yet, MPD start deferred", address)
            return

        # Allocate a port from the pool
        port = await self.store.allocate_mpd_port(address)
        if port is None:
            logger.warning("Cannot start MPD for %s: all 10 ports in use", address)
            return

        mpd_name = self._mpd_output_name(address)

        mpd_password = self._get_mpd_password()

        mpd = MPDManager(
            address=address,
            port=port,
            speaker_name=mpd_name,
            password=mpd_password,
            log_level=self.config.log_level,
            wake_sink=self._wake_sink,
        )
        try:
            await mpd.start(sink_name)
            self._mpd_instances[address] = mpd
            # Tell speaker we're Playing so it enables AVRCP volume buttons
            if self.media_player and self._is_avrcp_enabled(address):
                self.media_player.set_playback_status("Playing")
            await self._init_mpd_volume(address, mpd, sink_name)
        except Exception as e:
            logger.warning("MPD start failed for %s: %s", address, e)

    async def _wake_sink(self, sink_name: str) -> bool:
        """End a Power Save suspend for an MPD that wants to play."""
        return self.pulse is not None and await self.pulse.wake_sink(sink_name)

    async def _init_mpd_volume(
        self, address: str, mpd: "MPDManager", sink_name: str
    ) -> None:
        """Set hardware volume to configured level when no stream is active.

        Makes MPD the single volume control — HA automations can then
        reliably set volume via ``media_player.volume_set`` before TTS.
        If a stream IS active (another player), the speaker is left alone.
        MPD itself starts at 100% either way: its volume comes on top of the
        speaker's.
        """
        if not self.pulse:
            return
        try:
            settings = self.store.get_device_settings(address)
            hw_vol = settings.get("mpd_hw_volume", 100)
            vol_state = await self.pulse.get_sink_volume(sink_name)
            if not vol_state:
                return
            current_vol, state = vol_state
            if state != "running":
                # No active stream — safe to set hardware to configured level
                self._last_pa_volume[address] = hw_vol
                self._hw_volume_set_at[address] = time.monotonic()
                await self.pulse.set_sink_volume(sink_name, hw_vol)
                self._hw_volume_set_at[address] = time.monotonic()
                logger.info(
                    "Hardware volume set to %d%% for %s (was %d%%, state=%s)",
                    hw_vol, address, current_vol, state,
                )
            else:
                # Known already, so the next event does not copy it to MPD
                self._last_pa_volume[address] = current_vol
                logger.info(
                    "Hardware volume of %s left at %d%%: something is playing",
                    address, current_vol,
                )
        except Exception as e:
            logger.debug("MPD volume init for %s failed: %s", address, e)

    async def _stop_mpd(self, address: str) -> None:
        """Stop the MPD instance for a specific device (keeps port assigned)."""
        mpd = self._mpd_instances.pop(address, None)
        if mpd:
            # Unconditional: a daemon that already exited still leaves a
            # connected client and a stderr reader task behind.
            await mpd.stop()

    async def update_device_settings(self, address: str, settings: dict) -> dict | None:
        """Update per-device settings and react to changes immediately."""
        device_info = await self.store.update_device_settings(address, settings)
        if device_info is None:
            return None

        # React to audio profile changes — fire as background task so
        # the settings API returns immediately and the modal can close.
        # Gated behind HFP_SWITCHING_ENABLED feature flag (issue #98).
        from .bluez.constants import HFP_SWITCHING_ENABLED
        if HFP_SWITCHING_ENABLED and "audio_profile" in settings:
            new_profile = settings["audio_profile"]
            if new_profile == "hfp" and self._null_hfp_registered:
                await self._unregister_null_hfp_handler()

            if address in self._device_connect_time and self.pulse:
                asyncio.create_task(
                    self._apply_audio_profile(address, new_profile)
                )

        # React to idle mode changes if device is connected
        idle_keys = {"idle_mode", "keep_alive_method", "power_save_delay", "auto_disconnect_minutes"}
        if address in self._device_connect_time and idle_keys.intersection(settings):
            new_mode = self.store.get_device_settings(address).get("idle_mode", "default")

            # Stop old handlers — but skip the sink resume when staying in
            # power_save, otherwise resume + immediate re-suspend race and
            # the suspend can silently fail (delay=0 case).
            staying_in_power_save = new_mode == "power_save"
            await self._stop_keepalive(address)
            self._cancel_pending_suspend(address)
            self._cancel_auto_disconnect_timer(address)
            if not staying_in_power_save and address in self._suspended_sinks and self.pulse:
                sink_name = await self.pulse.get_sink_for_address(address)
                if sink_name:
                    await self.pulse.resume_sink(sink_name)
                self._suspended_sinks.discard(address)

            # Apply new idle mode
            await self._apply_idle_mode(address)

            # If in power_save and sink is currently idle → schedule suspend
            if new_mode == "power_save" and self.pulse:
                sink_name = await self.pulse.get_sink_for_address(address)
                if sink_name:
                    vol_info = await self.pulse.get_sink_volume(sink_name)
                    if vol_info and vol_info[1] != "running":
                        s = self.store.get_device_settings(address)
                        delay = s.get("power_save_delay", 0)
                        self._schedule_sink_suspend(address, sink_name, delay)

        # React to MPD changes
        mpd_changed = {"mpd_enabled", "mpd_port", "mpd_hw_volume"}.intersection(settings)
        if mpd_changed:
            if device_info.get("mpd_enabled", False):
                # Restart to pick up config changes (port, name) — only if connected
                if address in self._device_connect_time:
                    await self._stop_mpd(address)
                    await self._start_mpd_if_enabled(address)
            else:
                # Always stop + release port, even if disconnected
                await self._stop_mpd(address)
                await self.store.release_mpd_port(address)

        # Eagerly allocate a port when MPD is enabled so the UI shows it
        # immediately (even if the device isn't connected yet / no PA sink)
        if "mpd_enabled" in settings and device_info.get("mpd_enabled", False):
            if self.store.get_device_settings(address).get("mpd_port") is None:
                await self.store.allocate_mpd_port(address)

        # React to AVRCP changes if device is connected
        if address in self._device_connect_time and "avrcp_enabled" in settings:
            if self.media_player:
                if not device_info.get("avrcp_enabled", True):
                    # AVRCP just disabled — set Stopped
                    self.media_player.set_playback_status("Stopped")
                    logger.info("AVRCP disabled for %s — set PlaybackStatus=Stopped", address)
                else:
                    # AVRCP just enabled — set Playing if sink is currently running
                    if self.pulse:
                        sink_name = await self.pulse.get_sink_for_address(address)
                        if sink_name:
                            vol_info = await self.pulse.get_sink_volume(sink_name)
                            if vol_info and vol_info[1] == "running":
                                self.media_player.set_playback_status("Playing")
                                logger.info("AVRCP enabled for %s — sink running, set PlaybackStatus=Playing", address)

        await self._broadcast_devices()
        return device_info
