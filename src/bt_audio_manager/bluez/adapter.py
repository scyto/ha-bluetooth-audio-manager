"""BlueZ Adapter1 D-Bus wrapper with coexistence-safe discovery."""

import asyncio
import logging
import os
import re

from dbus_next import Variant
from dbus_next.aio import MessageBus
from dbus_next.errors import DBusError

from .constants import (
    A2DP_SOURCE_UUID,
    ADAPTER_INTERFACE,
    AUDIO_UUIDS,
    AVRCP_CONTROLLER_UUID,
    AVRCP_TARGET_UUID,
    BLUEZ_SERVICE,
    COD_MAJOR_AUDIO,
    DEFAULT_ADAPTER_PATH,
    DEVICE_INTERFACE,
    LE_AUDIO_UUIDS,
    OBJECT_MANAGER_INTERFACE,
    PROPERTIES_INTERFACE,
    SINK_UUIDS,
    cod_major_class,
    cod_major_label,
    is_cod_audio_sink,
)

logger = logging.getLogger(__name__)

_AVRCP_ONLY = frozenset({AVRCP_TARGET_UUID, AVRCP_CONTROLLER_UUID})
_SOURCE_UUIDS = frozenset({A2DP_SOURCE_UUID})


def _classify_rejection(uuids: set[str]) -> str:
    """Return a human-readable reason why a device was not surfaced."""
    if uuids.intersection(LE_AUDIO_UUIDS):
        return "LE Audio device, not yet supported"
    if uuids.intersection(_SOURCE_UUIDS) and not uuids.intersection(SINK_UUIDS):
        return "audio source only (e.g. phone), not a speaker"
    if uuids and uuids.issubset(_AVRCP_ONLY):
        return "AVRCP remote control only, no audio playback"
    if not uuids:
        return "no UUIDs advertised (incomplete SDP)"
    return "no audio sink profile"


class AdapterNotPoweredError(Exception):
    """Raised when the Bluetooth adapter is not powered on."""


class SpeakerAdapterError(Exception):
    """A speaker cannot use the adapter it should; the message is for the user."""


# "LE-Bose Micro SoundLink", "LE_WH-1000XM4": the LE side of a dual-mode speaker
_LE_NAME_RE = re.compile(r"^LE[-_]\s*(\S.*)$")


class BluezAdapter:
    """Wraps org.bluez.Adapter1 for A2DP device discovery.

    COEXISTENCE: BlueZ reference-counts StartDiscovery/StopDiscovery per
    D-Bus client.  Our discovery session is independent of HA's passive
    BLE scanning.
    """

    def __init__(self, bus: MessageBus, adapter_path: str = DEFAULT_ADAPTER_PATH):
        self._bus = bus
        self._adapter_path = adapter_path
        self._adapter_iface = None
        self._properties_iface = None
        self._discovering = False
        self._rssi_refreshing = False
        # Tracks addresses already logged during this scan session,
        # so each device is logged at INFO only once per scan.
        self._logged_cache: set[str] = set()
        # Speakers heard during this scan that are not in pairing mode
        # (address -> display name).
        self._not_pairing: dict[str, str] = {}

    async def initialize(self) -> None:
        """Connect to the adapter's D-Bus interfaces.

        Verifies the adapter is powered but NEVER modifies adapter state
        (Powered, Discoverable, Pairable) — those are managed by HAOS.
        """
        introspection = await self._bus.introspect(BLUEZ_SERVICE, self._adapter_path)
        proxy = self._bus.get_proxy_object(
            BLUEZ_SERVICE, self._adapter_path, introspection
        )
        self._adapter_iface = proxy.get_interface(ADAPTER_INTERFACE)
        self._properties_iface = proxy.get_interface(PROPERTIES_INTERFACE)

        powered = await self._properties_iface.call_get(ADAPTER_INTERFACE, "Powered")
        if not powered.value:
            raise AdapterNotPoweredError(
                "Bluetooth adapter is not powered. "
                "Enable Bluetooth in HAOS settings — this app does not "
                "modify adapter power state."
            )

        address = await self._properties_iface.call_get(ADAPTER_INTERFACE, "Address")
        logger.info("Adapter %s initialized at %s", address.value, self._adapter_path)

    async def start_discovery(self) -> None:
        """Start unfiltered discovery on all transports (BR/EDR + BLE).

        No UUID filter is set so BlueZ reports ALL nearby devices.  The
        app-level filter in get_audio_devices() then decides which to
        surface, logging every rejection at INFO so support can see
        exactly what was discovered and why it was excluded.

        BlueZ reference-counts discovery per D-Bus client, so our session
        does not interfere with HA's passive BLE scanning.
        """
        # Stop any in-progress RSSI refresh burst so we don't hit
        # BlueZ's "Already discovering" error
        if self._rssi_refreshing:
            await self.stop_rssi_refresh()

        await self._adapter_iface.call_set_discovery_filter(
            {
                "Transport": Variant("s", "auto"),
            }
        )
        self._logged_cache.clear()
        self._not_pairing.clear()
        # Set first: a scan cancelled during this call must still be stopped.
        self._discovering = True
        try:
            await self._adapter_iface.call_start_discovery()
        except DBusError:
            self._discovering = False
            raise
        logger.info("Device discovery started (all transports, no UUID filter)")

    async def stop_discovery(self) -> None:
        """Stop our discovery session.

        BlueZ reference-counts StartDiscovery/StopDiscovery per D-Bus client.
        Our stop only affects our session, not HA's passive LE scanning.
        """
        if not self._discovering:
            return
        try:
            await self._adapter_iface.call_stop_discovery()
        except DBusError as e:
            if "No discovery started" not in str(e):
                raise
        finally:
            self._discovering = False
        logger.info("Device discovery stopped")

    async def start_rssi_refresh(self) -> None:
        """Start a silent discovery burst to refresh RSSI values.

        Unlike start_discovery(), this does NOT clear the logged-device
        cache (avoiding INFO-level "Skipping device" spam) and does not
        set _discovering (so stop_discovery() won't interfere).  The
        manager calls this without setting _scanning=True, so no UI
        scan events are triggered.
        """
        if self._discovering or self._rssi_refreshing:
            return
        try:
            await self._adapter_iface.call_set_discovery_filter(
                {"Transport": Variant("s", "auto")}
            )
            await self._adapter_iface.call_start_discovery()
            self._rssi_refreshing = True
        except DBusError as e:
            logger.debug("RSSI refresh start failed: %s", e)

    async def stop_rssi_refresh(self) -> None:
        """Stop the silent RSSI discovery burst."""
        if not self._rssi_refreshing:
            return
        try:
            await self._adapter_iface.call_stop_discovery()
        except DBusError as e:
            if "No discovery started" not in str(e):
                logger.debug("RSSI refresh stop failed: %s", e)
        finally:
            self._rssi_refreshing = False

    @property
    def speakers_not_pairing(self) -> dict[str, str]:
        """Speakers heard in the last scan that are not in pairing mode."""
        return dict(self._not_pairing)

    def _note_not_pairing(self, path: str, props: dict) -> None:
        """Remember a speaker that is in range but not in pairing mode.

        Dual-mode speakers advertise over LE all the time, commonly under their
        own name with an "LE-" or "LE_" prefix, but only answer the classic
        inquiry (which supplies the Class of Device) in pairing mode.  RSSI is
        present only while discovery hears the device, so cached ones are out.
        """
        def val(key):
            v = props.get(key)
            return v.value if v is not None else None

        match = _LE_NAME_RE.match(val("Name") or "")
        if (
            match
            and path.startswith(self._adapter_path + "/")
            and val("RSSI") is not None
            and not val("Class")
            and not val("Paired")
        ):
            self._not_pairing[val("Address")] = match.group(1)

    def clear_logged_cache(self) -> None:
        """Clear the per-scan device log cache to prevent unbounded growth."""
        self._logged_cache.clear()

    def trim_logged_cache(self, max_size: int = 200) -> None:
        """Trim the log cache if it has grown too large (rotating BLE addresses).

        Unlike clear_logged_cache(), this preserves most entries so that
        subsequent get_audio_devices() calls don't re-log every device.
        """
        if len(self._logged_cache) > max_size:
            self._logged_cache.clear()

    async def get_audio_devices(self, *, cod_fallback: bool = False) -> list[dict]:
        """Enumerate discovered devices that can receive/play audio.

        Uses ObjectManager to list all /org/bluez/hci0/dev_* objects
        and filters for those with a sink-capable profile (A2DP Sink,
        HFP, or HSP).  Devices that only advertise A2DP Source (e.g.
        phones) are excluded since this add-on manages speakers.

        When cod_fallback=True, devices that advertise no recognised audio
        UUID but have an audio-sink Class of Device are also accepted.
        This should only be enabled during scan sessions to avoid
        surfacing stale BlueZ cache entries as ghost devices.
        """
        introspection = await self._bus.introspect(BLUEZ_SERVICE, "/")
        proxy = self._bus.get_proxy_object(BLUEZ_SERVICE, "/", introspection)
        obj_manager = proxy.get_interface(OBJECT_MANAGER_INTERFACE)
        objects = await obj_manager.call_get_managed_objects()

        devices = []
        skipped = 0
        cod_accepted = 0
        for path, interfaces in objects.items():
            if DEVICE_INTERFACE not in interfaces:
                continue

            props = interfaces[DEVICE_INTERFACE]
            uuids_variant = props.get("UUIDs")
            uuids = set(uuids_variant.value) if uuids_variant else set()

            # Read Class of Device for diagnostics and CoD fallback
            class_variant = props.get("Class")
            cod_raw = class_variant.value if class_variant else 0

            uuid_matched = bool(uuids.intersection(SINK_UUIDS))

            # CoD fallback (scan-only): device advertises nothing we
            # recognise as an audio profile, but has an audio-sink CoD
            # (headphones, speaker, etc.).  Pre-pairing, Device1.UUIDs
            # comes from the inquiry-response EIR rather than SDP, so it
            # is either empty (budget BR/EDR devices that only expose
            # profiles once pairing triggers SDP) or carries whatever the
            # vendor chose to broadcast — e.g. Anker Soundcore advertises
            # only Apple's iAP2/MFi accessory UUID.  Both cases are "no
            # profile information", so fall back to the CoD.
            #
            # Devices that DO advertise a recognised audio UUID are left
            # alone: A2DP Source (phones, projectors, TVs), AVRCP-only
            # remotes and LE Audio devices all still fall through to
            # their own rejection branches in _classify_rejection().
            # Gated to cod_fallback=True to avoid surfacing stale BlueZ
            # cache entries as ghost devices.  (#286)
            cod_matched = (
                cod_fallback
                and not uuid_matched
                and not uuids.intersection(AUDIO_UUIDS)
                and is_cod_audio_sink(cod_raw)
            )

            if not uuid_matched and not cod_matched:
                skipped += 1
                if cod_fallback:
                    self._note_not_pairing(path, props)
                addr_v = props.get("Address")
                addr = addr_v.value if addr_v else "??:??"
                name_v = props.get("Name")
                name = name_v.value if name_v else "unknown"
                # User scans (cod_fallback=True): log at INFO, dedup via cache.
                # Background calls: log at DEBUG, don't populate cache so
                # they can't steal dedup slots from the next user scan.
                if addr not in self._logged_cache:
                    if cod_fallback:
                        self._logged_cache.add(addr)
                    reason = _classify_rejection(uuids)
                    cod_str = (
                        f"0x{cod_raw:06X}({cod_major_label(cod_raw)})"
                        if cod_raw else "(none)"
                    )
                    _log = logger.info if cod_fallback else logger.debug
                    _log(
                        "Skipping device %s (%s) — %s. UUIDs: %s CoD: %s",
                        name, addr, reason,
                        sorted(uuids) if uuids else "(none)",
                        cod_str,
                    )
                continue

            if cod_matched:
                cod_accepted += 1

            address_variant = props.get("Address")
            name_variant = props.get("Name")
            paired_variant = props.get("Paired")
            connected_variant = props.get("Connected")
            rssi_variant = props.get("RSSI")

            paired = paired_variant.value if paired_variant else False
            connected = connected_variant.value if connected_variant else False
            rssi = rssi_variant.value if rssi_variant else None

            # Log accepted devices once per scan so the full picture is visible
            addr = address_variant.value if address_variant else "??:??"
            name = name_variant.value if name_variant else "unknown"
            self._not_pairing.pop(addr, None)  # it entered pairing mode
            if addr not in self._logged_cache:
                self._logged_cache.add(addr)
                cod_str = (
                    f"0x{cod_raw:06X}({cod_major_label(cod_raw)})"
                    if cod_raw else "(none)"
                )
                if connected:
                    state = "connected"
                elif paired:
                    state = "paired (offline)"
                else:
                    state = "unpaired"
                if cod_matched:
                    uuid_note = (
                        f"unrecognised UUIDs advertised: {sorted(uuids)}."
                        if uuids else "no UUIDs advertised."
                    )
                    logger.info(
                        "Accepted device %s (%s) [%s] — CoD fallback %s. "
                        "%s Audio profiles will resolve after pairing.",
                        name, addr, state, cod_str, uuid_note,
                    )
                else:
                    matched = sorted(uuids.intersection(SINK_UUIDS))
                    logger.info(
                        "Accepted device %s (%s) [%s] — matched %s. CoD: %s",
                        name, addr, state, matched, cod_str,
                    )

            # Detect active bearers (BR/EDR vs LE)
            bearers = []
            for iface_name in interfaces:
                if not iface_name.startswith("org.bluez.Bearer."):
                    continue
                bearer_props = interfaces[iface_name]
                conn_var = bearer_props.get("Connected")
                if conn_var and (conn_var.value if hasattr(conn_var, "value") else conn_var):
                    # e.g. "org.bluez.Bearer.BREDR1" → "BR/EDR"
                    short = iface_name.rsplit(".", 1)[-1]  # "BREDR1", "LE1"
                    if "BREDR" in short:
                        bearers.append("BR/EDR")
                    elif "LE" in short:
                        bearers.append("LE")
                    else:
                        bearers.append(short)

            # Check for MediaTransport1 at sub-paths (e.g. .../fd0)
            has_transport = False
            dev_fragment = path + "/"
            for obj_path in objects:
                if obj_path.startswith(dev_fragment) and "org.bluez.MediaTransport1" in objects[obj_path]:
                    has_transport = True
                    break

            # Extract adapter name from path: /org/bluez/hci0/dev_XX → hci0
            adapter_name = path.split("/")[3] if len(path.split("/")) > 3 else "unknown"

            devices.append(
                {
                    "path": path,
                    "adapter": adapter_name,
                    "address": address_variant.value if address_variant else "unknown",
                    "name": name_variant.value if name_variant else "Unknown Device",
                    "paired": paired,
                    "connected": connected,
                    "rssi": rssi,
                    "uuids": list(uuids),
                    "bearers": bearers,
                    "has_transport": has_transport,
                    "cod_matched": cod_matched,
                }
            )

        # Some speakers use a different address for LE, so match by name too.
        accepted = {d["name"].casefold() for d in devices}
        self._not_pairing = {
            addr: name for addr, name in self._not_pairing.items()
            if name.casefold() not in accepted
        }

        if not self._discovering:
            parts = [
                f"{len(objects)} BlueZ objects scanned",
                f"{skipped} unsupported skipped",
            ]
            uuid_count = len(devices) - cod_accepted
            if uuid_count:
                parts.append(f"{uuid_count} matched by UUID")
            if cod_accepted:
                parts.append(f"{cod_accepted} matched by CoD fallback")
            logger.info("get_audio_devices: %s", ", ".join(parts))
        return devices


    async def remove_device(self, device_path: str) -> None:
        """Remove a device from the adapter (unpair)."""
        try:
            await self._adapter_iface.call_remove_device(device_path)
            logger.info("Removed device %s", device_path)
        except DBusError as e:
            logger.warning("Failed to remove device %s: %s", device_path, e)

    @staticmethod
    async def remove_device_any_adapter(
        bus: MessageBus, address: str, only_adapter: str | None = None,
    ) -> bool:
        """Find and remove a device from ALL adapters that have it.

        Searches all adapters via ObjectManager for a device with the given
        MAC address and calls RemoveDevice on every owning adapter, or just
        on *only_adapter* (a D-Bus path) when given.
        Returns True if the device was removed from at least one adapter.
        """
        dev_suffix = f"/dev_{address.replace(':', '_')}"
        introspection = await bus.introspect(BLUEZ_SERVICE, "/")
        proxy = bus.get_proxy_object(BLUEZ_SERVICE, "/", introspection)
        obj_manager = proxy.get_interface(OBJECT_MANAGER_INTERFACE)
        objects = await obj_manager.call_get_managed_objects()

        removed_any = False
        for path in list(objects):
            if not path.endswith(dev_suffix):
                continue
            # Found the device — extract adapter path (e.g. /org/bluez/hci0)
            adapter_path = path[: path.rfind("/")]
            if only_adapter and adapter_path != only_adapter:
                continue
            try:
                intr = await bus.introspect(BLUEZ_SERVICE, adapter_path)
                adapter_proxy = bus.get_proxy_object(BLUEZ_SERVICE, adapter_path, intr)
                adapter_iface = adapter_proxy.get_interface(ADAPTER_INTERFACE)
                await adapter_iface.call_remove_device(path)
                logger.info("Removed device %s from adapter %s", path, adapter_path)
                removed_any = True
            except DBusError as e:
                logger.warning("Failed to remove %s from %s: %s", path, adapter_path, e)
        if not removed_any:
            logger.warning("Device %s not found on %s", address, only_adapter or "any adapter")
        return removed_any

    async def discover_for_duration(self, seconds: int) -> list[dict]:
        """Run discovery for a fixed duration and return found audio devices."""
        await self.start_discovery()
        await asyncio.sleep(seconds)
        await self.stop_discovery()
        return await self.get_audio_devices(cod_fallback=True)

    @property
    def adapter_path(self) -> str:
        return self._adapter_path

    @staticmethod
    def _read_sysfs_hw_info(hci_name: str) -> str | None:
        """Read hardware manufacturer + product from sysfs for a BT adapter.

        Walks up from /sys/class/bluetooth/hciX/device to find the USB
        (or platform) device's manufacturer and product files.
        Returns e.g. "cyber-blue(HK)Ltd CSR8510 A10" or None.
        """
        base = f"/sys/class/bluetooth/{hci_name}"
        if not os.path.exists(base):
            return None
        try:
            device_path = os.path.realpath(os.path.join(base, "device"))
            # Walk up directories to find manufacturer/product files
            # (USB devices have them one level up from the BT device)
            for path in [device_path, os.path.dirname(device_path)]:
                mfr_file = os.path.join(path, "manufacturer")
                prod_file = os.path.join(path, "product")
                if os.path.isfile(prod_file):
                    with open(prod_file) as f:
                        prod = f.read().strip()
                    if not prod:
                        continue
                    # Include manufacturer only if non-empty
                    if os.path.isfile(mfr_file):
                        with open(mfr_file) as f:
                            mfr = f.read().strip()
                        if mfr:
                            return f"{mfr} {prod}"
                    return prod
        except OSError:
            pass
        return None

    @staticmethod
    def _read_sysfs_usb_id(hci_name: str) -> str | None:
        """Read the real USB vendor:product ID from sysfs for a BT adapter.

        Walks the same path as _read_sysfs_hw_info but reads idVendor and
        idProduct files, which are always present for USB devices (unlike
        manufacturer/product string descriptors).

        Returns e.g. "2357:0604" (lowercase) or None for non-USB adapters.
        """
        base = f"/sys/class/bluetooth/{hci_name}"
        if not os.path.exists(base):
            return None
        try:
            device_path = os.path.realpath(os.path.join(base, "device"))
            for path in [device_path, os.path.dirname(device_path)]:
                vid_file = os.path.join(path, "idVendor")
                pid_file = os.path.join(path, "idProduct")
                if os.path.isfile(vid_file) and os.path.isfile(pid_file):
                    with open(vid_file) as f:
                        vid = f.read().strip().lower()
                    with open(pid_file) as f:
                        pid = f.read().strip().lower()
                    if vid and pid:
                        return f"{vid}:{pid}"
        except OSError:
            pass
        return None

    @staticmethod
    async def list_all(bus: MessageBus) -> list[dict]:
        """Enumerate all Bluetooth adapters on the system.

        Returns a list of dicts with adapter info including path, address,
        name, powered state, hardware model, and whether discovery is
        active (indicating HA BLE scanning).
        """
        introspection = await bus.introspect(BLUEZ_SERVICE, "/")
        proxy = bus.get_proxy_object(BLUEZ_SERVICE, "/", introspection)
        obj_manager = proxy.get_interface(OBJECT_MANAGER_INTERFACE)
        objects = await obj_manager.call_get_managed_objects()

        adapters = []
        for path, interfaces in objects.items():
            if ADAPTER_INTERFACE not in interfaces:
                continue
            props = interfaces[ADAPTER_INTERFACE]

            def _val(key, _props=props):
                v = _props.get(key)
                if v is None:
                    return None
                return v.value if hasattr(v, "value") else v

            hci_name = path.rsplit("/", 1)[-1]  # e.g. "hci0"

            # Try to get hardware model from sysfs (USB manufacturer + product)
            hw_model = BluezAdapter._read_sysfs_hw_info(hci_name)

            # Read real USB vendor:product ID from sysfs
            usb_id = BluezAdapter._read_sysfs_usb_id(hci_name)

            # Fall back to BlueZ Modalias property (e.g. "usb:v0A12p0001d0678")
            modalias = _val("Modalias") or ""
            if not hw_model and modalias:
                hw_model = modalias

            adapters.append({
                "path": path,
                "name": hci_name,
                "address": _val("Address") or "unknown",
                "alias": _val("Alias") or "",
                "hw_model": hw_model or "",
                "modalias": modalias,
                "usb_id": usb_id or "",
                "powered": bool(_val("Powered")),
                "discovering": bool(_val("Discovering")),
            })

        # Sort by path so hci0 comes first
        adapters.sort(key=lambda a: a["path"])
        return adapters
