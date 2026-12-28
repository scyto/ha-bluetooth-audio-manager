"""Pairing next to a scan, a slow speaker, and a second adapter's leftovers.

Seen on real hardware: a scan was still running when Pair was pressed and the
speaker missed the page ("Page Timeout"); a speaker out of pairing mode was
silently absent; and Forget on another adapter's leftover card would have
unpaired the working speaker too.
"""

import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

try:
    from bt_audio_manager.manager import BluetoothAudioManager
except OSError as exc:  # libpulse.so.0 is absent on non-Linux dev machines
    raise unittest.SkipTest(f"libpulse not available: {exc}") from exc

from aiohttp.test_utils import make_mocked_request
from dbus_next import Variant
from dbus_next.errors import DBusError

from bt_audio_manager.bluez.adapter import BluezAdapter
from bt_audio_manager.config import AppConfig
from bt_audio_manager.web.api import create_api_routes

SPK = "2C:41:A1:ED:84:29"
MAC = "8C:68:8B:A2:CF:BF"
A2DP_SINK = "0000110b-0000-1000-8000-00805f9b34fb"
PAGE_TIMEOUT = DBusError("org.bluez.Error.ConnectionAttemptFailed", "Page Timeout")


def wrapper(path):
    return SimpleNamespace(
        path=path, pair=AsyncMock(), set_trusted=AsyncMock(), cleanup=MagicMock(),
        disconnect=AsyncMock(), get_name=AsyncMock(return_value="Bose"),
        get_uuids=AsyncMock(return_value=[A2DP_SINK]),
    )


def build():
    m = BluetoothAudioManager.__new__(BluetoothAudioManager)
    m._unreachable = set()
    m._scan_found = set()
    m.config = AppConfig()
    m.config.save_settings = MagicMock()
    m.bus = MagicMock()
    m.event_bus = MagicMock()
    m.adapter = MagicMock()
    for name in ("start_discovery", "stop_discovery", "stop_rssi_refresh"):
        setattr(m.adapter, name, AsyncMock())
    m.adapter.speakers_not_pairing = {}
    m.store = MagicMock()
    m.store.devices = []
    for name in ("add_device", "remove_device", "release_mpd_port"):
        setattr(m.store, name, AsyncMock())
    m.reconnect_service = MagicMock()
    m._adapter_path, m._adapter_address = "/org/bluez/hci0", MAC
    m._adapter_lost = m._adapter_unpaired = False
    m._adapter_problem = None
    m._scanning, m._scan_task, m._scan_resume = False, None, []
    m._scan_debounce_handle = None
    m._mpd_instances, m.managed_devices, m._connecting = {}, {}, set()
    for name in ("_a2dp_attempts", "_device_connect_time", "_last_signaled_volume",
                 "_last_pa_volume", "_device_lifecycle_locks", "_connected_rssi",
                 "_rssi_timestamp", "_keepalives", "_rate_fix_attempts", "_rate_fix_playback"):
        setattr(m, name, {})
    m._last_rssi_refresh_start = 0.0
    m._clear_auto_reconnect_suppression = MagicMock()
    for name in ("_broadcast_devices", "_broadcast_all", "_resume_after_scan",
                 "_stop_idle_handler", "_stop_mpd"):
        setattr(m, name, AsyncMock())
    m.connect_device = AsyncMock(return_value=True)
    m._find_device_adapter = AsyncMock(return_value="/org/bluez/hci0")
    m._fire_and_forget = asyncio.ensure_future
    m.PAIR_RETRY_DELAY = 0
    return m


def events(m, name):
    return [c.args[1] for c in m.event_bus.emit.call_args_list if c.args[0] == name]


class PairTest(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.m = build()
        self.dev = wrapper(f"/org/bluez/hci0/dev_{SPK.replace(':', '_')}")
        self.m.managed_devices[SPK] = self.dev

    async def _scan_then_pair(self, *, started):
        self.m._playing_mpd_addresses = AsyncMock(return_value=["X"])
        await self.m.scan_devices(60)
        if started:
            await asyncio.sleep(0)
        scanning_during_pair = []
        self.dev.pair.side_effect = lambda: scanning_during_pair.append(self.m._scanning)
        await self.m.pair_device(SPK)
        await asyncio.sleep(0)
        self.assertEqual(scanning_during_pair, [False])
        self.m.adapter.stop_discovery.assert_awaited()
        self.assertEqual(events(self.m, "scan_finished"), [{}])
        self.m._resume_after_scan.assert_awaited_once_with(["X"])

    async def test_pairing_stops_a_running_scan_and_resumes_playback(self):
        await self._scan_then_pair(started=True)

    async def test_pairing_stops_a_scan_that_has_not_begun(self):
        await self._scan_then_pair(started=False)

    async def test_pairing_without_a_scan_reports_none(self):
        await self.m.pair_device(SPK)
        self.assertEqual(events(self.m, "scan_finished"), [])
        self.m.adapter.stop_rssi_refresh.assert_awaited_once()

    async def test_page_timeout_is_tried_once_more(self):
        self.dev.pair.side_effect = [PAGE_TIMEOUT, None]
        self.assertTrue((await self.m.pair_device(SPK))["connected"])
        self.assertEqual(self.dev.pair.await_count, 2)

    async def test_second_page_timeout_is_reported(self):
        self.dev.pair.side_effect = PAGE_TIMEOUT
        with self.assertRaises(DBusError):
            await self.m.pair_device(SPK)
        self.assertEqual(self.dev.pair.await_count, 2)
        self.assertNotIn(SPK, self.m._connecting)

    async def test_other_errors_are_not_retried(self):
        self.dev.pair.side_effect = DBusError("org.bluez.Error.AuthenticationRejected", "Rejected")
        with self.assertRaises(DBusError):
            await self.m.pair_device(SPK)
        self.assertEqual(self.dev.pair.await_count, 1)

    async def test_pairs_here_despite_a_copy_on_another_adapter(self):
        old = wrapper(f"/org/bluez/hci1/dev_{SPK.replace(':', '_')}")
        self.m.managed_devices[SPK] = old
        with patch("bt_audio_manager.manager.BluezDevice") as cls:
            cls.return_value = MagicMock(**vars(self.dev), initialize=AsyncMock())
            await self.m.pair_device(SPK)
            cls.assert_called_once_with(self.m.bus, SPK, "/org/bluez/hci0")
        old.cleanup.assert_called_once()
        old.pair.assert_not_awaited()

    async def test_background_scan_waits_for_pairing(self):
        m = self.m
        m._connecting.add(SPK)
        m._audio_running = MagicMock(return_value=False)
        m._device_connect_time = {SPK: 1.0}
        m.RSSI_REFRESH_INTERVAL = m.RSSI_REFRESH_DURATION = 0
        m.adapter.start_rssi_refresh = AsyncMock()
        task = asyncio.ensure_future(m._rssi_refresh_loop())
        for _ in range(5):
            await asyncio.sleep(0)
        task.cancel()
        m.adapter.start_rssi_refresh.assert_not_awaited()


class ForgetTest(unittest.IsolatedAsyncioTestCase):

    async def _forget(self, m, adapter):
        with patch("bt_audio_manager.manager.BluezAdapter.remove_device_any_adapter",
                   new=AsyncMock()) as remove:
            await m.forget_device(SPK, adapter)
        return remove

    async def test_leftover_goes_without_touching_the_working_speaker(self):
        m = build()
        dev = m.managed_devices[SPK] = wrapper("/org/bluez/hci0/dev_x")
        remove = await self._forget(m, "hci1")
        remove.assert_awaited_once_with(m.bus, SPK, "/org/bluez/hci1")
        dev.disconnect.assert_not_awaited()
        m._stop_mpd.assert_not_awaited()
        m.store.remove_device.assert_not_awaited()

    async def test_working_card_leaves_the_other_adapter_alone(self):
        m = build()
        m.managed_devices[SPK] = wrapper("/org/bluez/hci0/dev_x")
        remove = await self._forget(m, "hci0")
        remove.assert_awaited_once_with(m.bus, SPK, "/org/bluez/hci0")
        m.store.remove_device.assert_awaited_once_with(SPK)

    async def test_only_copy_on_another_adapter_is_fully_forgotten(self):
        m = build()
        m._find_device_adapter = AsyncMock(return_value="/org/bluez/hci1")
        m.managed_devices[SPK] = wrapper("/org/bluez/hci1/dev_x")
        await self._forget(m, "hci1")
        m.store.remove_device.assert_awaited_once_with(SPK)

    async def test_no_adapter_means_all(self):
        m = build()
        m.managed_devices[SPK] = wrapper("/org/bluez/hci0/dev_x")
        (await self._forget(m, None)).assert_awaited_once_with(m.bus, SPK, None)


def bus_with(objects, removed=None):
    """A bus whose BlueZ holds *objects* (path -> Device1 properties)."""
    def proxy(_service, path, _intro):
        iface = MagicMock()
        iface.call_get_managed_objects = AsyncMock(return_value={
            p: {"org.bluez.Device1": {k: Variant(t, v) for k, (t, v) in props.items()}}
            for p, props in objects.items()
        })
        iface.call_remove_device = AsyncMock(side_effect=lambda p: removed.append(p))
        iface.call_set_discovery_filter = AsyncMock()
        iface.call_start_discovery = AsyncMock()
        return SimpleNamespace(get_interface=lambda _name: iface)
    return SimpleNamespace(introspect=AsyncMock(), get_proxy_object=proxy)


def le_speaker(**over):
    props = {"Address": ("s", SPK), "Name": ("s", "LE-Bose Micro SoundLink"), "RSSI": ("n", -54)}
    props.update(over)
    return {k: v for k, v in props.items() if v}


class AdapterModuleTest(unittest.IsolatedAsyncioTestCase):

    async def test_remove_can_be_limited_to_one_adapter(self):
        suffix = f"/dev_{SPK.replace(':', '_')}"
        objects = {f"/org/bluez/{h}{suffix}": {} for h in ("hci0", "hci1")}
        for only, count in (("/org/bluez/hci1", 1), (None, 2)):
            removed = []
            await BluezAdapter.remove_device_any_adapter(bus_with(objects, removed), SPK, only)
            self.assertEqual(len(removed), count)

    async def _heard(self, *, path="/org/bluez/hci0/dev_x", scan=True, **over):
        adapter = BluezAdapter(bus_with({path: le_speaker(**over)}), "/org/bluez/hci0")
        await adapter.get_audio_devices(cod_fallback=scan)
        return list(adapter.speakers_not_pairing.values())

    async def test_speaker_outside_pairing_mode_is_named(self):
        self.assertEqual(await self._heard(), ["Bose Micro SoundLink"])
        self.assertEqual(await self._heard(Name=("s", "LE_WH-1000XM4")), ["WH-1000XM4"])

    async def test_hint_stays_quiet_otherwise(self):
        self.assertEqual(await self._heard(Name=("s", "LEDs in the hall")), [])
        self.assertEqual(await self._heard(Name=None), [])
        self.assertEqual(await self._heard(RSSI=None), [])          # cached, not heard
        self.assertEqual(await self._heard(Paired=("b", True)), [])
        self.assertEqual(await self._heard(Class=("u", 0x5A020C)), [])  # a phone
        self.assertEqual(await self._heard(path="/org/bluez/hci1/dev_x"), [])
        self.assertEqual(await self._heard(scan=False), [])

    async def test_hint_is_dropped_once_the_speaker_enters_pairing_mode(self):
        adapter = BluezAdapter(bus_with({"/org/bluez/hci0/dev_x": le_speaker()}), "/org/bluez/hci0")
        await adapter.get_audio_devices(cod_fallback=True)
        adapter._bus = bus_with({"/org/bluez/hci0/dev_x": le_speaker(UUIDs=("as", [A2DP_SINK]))})
        await adapter.get_audio_devices(cod_fallback=True)
        self.assertEqual(adapter.speakers_not_pairing, {})

    async def test_hint_is_dropped_when_classic_uses_another_address(self):
        def classic(name):
            return {"Address": ("s", "AA:BB:CC:DD:EE:FF"), "Name": ("s", name),
                    "UUIDs": ("as", [A2DP_SINK])}
        for name, left in (("Bose Micro SoundLink", 0), ("Jabra", 1)):
            for order in (1, -1):  # whichever BlueZ lists first
                objects = dict([("/org/bluez/hci0/dev_le", le_speaker()),
                                ("/org/bluez/hci0/dev_classic", classic(name))][::order])
                adapter = BluezAdapter(bus_with(objects), "/org/bluez/hci0")
                await adapter.get_audio_devices(cod_fallback=True)
                self.assertEqual(len(adapter.speakers_not_pairing), left)

    async def test_scan_cancelled_while_starting_can_be_stopped(self):
        adapter = BluezAdapter(MagicMock(), "/org/bluez/hci0")
        iface = adapter._adapter_iface = MagicMock()
        iface.call_set_discovery_filter = AsyncMock()
        iface.call_stop_discovery = AsyncMock()
        iface.call_start_discovery = AsyncMock(side_effect=asyncio.CancelledError)
        with self.assertRaises(asyncio.CancelledError):
            await adapter.start_discovery()
        await adapter.stop_discovery()
        iface.call_stop_discovery.assert_awaited_once()


class ScanHintTest(unittest.IsolatedAsyncioTestCase):

    async def test_scan_end_carries_the_names_and_looks_while_discovering(self):
        m = build()
        m.adapter.speakers_not_pairing = {SPK: "Bose"}
        order = []
        m._broadcast_devices.side_effect = lambda **_: order.append("look")
        m.adapter.stop_discovery.side_effect = lambda: order.append("stop")
        await m._run_scan(0)
        self.assertEqual(events(m, "scan_finished"), [{"not_pairing": ["Bose"]}])
        self.assertEqual(order, ["look", "stop", "look"])


class ListingTest(unittest.IsolatedAsyncioTestCase):

    async def _list(self, *copies):
        m = build()
        m.store.devices = [{"address": SPK, "name": "Bose"}]
        m.store.get_device_settings.return_value = {"keep_alive_method": "infrasound"}
        m.store.get_device.return_value = {"name": "Bose"}
        m._connected_rssi = {SPK: -40}
        m.adapter.get_audio_devices = AsyncMock(return_value=[
            {"address": SPK, "name": "Bose", "adapter": a, "paired": p, "connected": c,
             "rssi": None, "uuids": []} for a, p, c in copies])
        return await m.get_all_devices()

    async def test_second_copy_is_marked_leftover(self):
        here, there = await self._list(("hci0", True, True), ("hci1", True, False))
        self.assertEqual((here["leftover"], here["stored"], here["rssi"]), (False, True, -40))
        self.assertEqual((there["leftover"], there["stored"], there["rssi"]), (True, False, None))

    async def test_only_copy_on_another_adapter_is_not_leftover(self):
        (d,) = await self._list(("hci1", True, False))
        self.assertEqual((d["other_adapter"], d["leftover"], d["stored"]), (True, False, True))

    async def test_unpaired_speaker_seen_by_another_adapter_is_hidden(self):
        (d,) = await self._list(("hci1", False, False))
        self.assertEqual(d["adapter"], "")  # only the stored entry remains

    async def test_only_a_user_scan_adds_nearby_speakers(self):
        """The background signal scan must not make strangers come and go."""
        m = build()
        m.store.get_device.return_value = None
        m.store.get_friendly_name.return_value = ""

        def heard(*names, **state):
            m.adapter.get_audio_devices = AsyncMock(return_value=[
                {"address": n, "name": n, "adapter": "hci0", "paired": False, "connected": False,
                 "rssi": None, "uuids": [], **state} for n in names])

        async def shown():
            return [d["name"] for d in await m.get_all_devices()]

        heard("TV")
        self.assertEqual(await shown(), [])
        m._scanning = True
        self.assertEqual(await shown(), ["TV"])
        m._scanning = False
        heard("TV", "Phone")
        self.assertEqual(await shown(), ["TV"])  # stays, and Phone is not added
        # One found by its device class must not drop out right after the scan
        self.assertTrue(m.adapter.get_audio_devices.await_args.kwargs["cod_fallback"])
        heard()
        self.assertEqual(await shown(), [])
        heard("TV")
        self.assertEqual(await shown(), [])  # gone until the next scan
        heard("TV", paired=True)
        self.assertEqual(await shown(), ["TV"])
        heard("TV", connected=True)
        self.assertEqual(await shown(), ["TV"])

    async def test_a_new_scan_starts_with_an_empty_list(self):
        m = build()
        m._require_usable_adapter = MagicMock()
        m._run_scan = AsyncMock()
        m._scan_found = {"TV"}
        await m.scan_devices(5)
        self.assertEqual(m._scan_found, set())
        await m._scan_task


class ApiTest(unittest.IsolatedAsyncioTestCase):

    async def _post(self, m, path, body):
        handler = next(r.handler for r in create_api_routes(m)
                       if r.path == path and r.method == "POST")
        request = make_mocked_request("POST", path)
        request.json = AsyncMock(return_value=body)
        response = await handler(request)
        return response.status, json.loads(response.body)

    async def test_locking_in_the_adapter_in_use_needs_no_restart(self):
        m = build()
        m.clear_all_devices = AsyncMock()
        _, body = await self._post(m, "/api/set-adapter", {"adapter": MAC})
        self.assertFalse(body["restart_required"])
        self.assertEqual(m.config.bt_adapter, MAC)
        m.clear_all_devices.assert_not_awaited()

    async def test_locking_in_a_fallback_clears_the_error_and_keeps_pairings(self):
        m = build()
        m.config.bt_adapter = SPK  # the selected adapter, now absent
        m.clear_all_devices = AsyncMock()
        m._set_adapter_problem("fallback", SPK, MAC)
        _, body = await self._post(m, "/api/set-adapter", {"adapter": MAC})
        self.assertFalse(body["restart_required"])
        self.assertIsNone(m.adapter_problem)
        self.assertEqual(events(m, "adapter_problem")[-1], {"problem": None})
        m.clear_all_devices.assert_not_awaited()

    async def test_every_other_choice_still_restarts(self):
        for body in ({"adapter": "auto"}, {"adapter": SPK}, {"adapter": MAC, "clean": True}):
            m = build()
            m.clear_all_devices = AsyncMock()
            self.assertTrue((await self._post(m, "/api/set-adapter", body))[1]["restart_required"])
        m = build()
        m._adapter_problem = {"kind": "changed"}
        self.assertTrue((await self._post(m, "/api/set-adapter", {"adapter": MAC}))[1]["restart_required"])

    async def test_forget_passes_a_valid_adapter_only(self):
        m = build()
        m.forget_device = AsyncMock()
        await self._post(m, "/api/forget", {"address": SPK, "adapter": "hci1"})
        await self._post(m, "/api/forget", {"address": SPK, "adapter": ""})
        self.assertEqual([c.args for c in m.forget_device.await_args_list],
                         [(SPK, "hci1"), (SPK, None)])
        for bad in ("../hci1", "hci1\n", 5):
            self.assertEqual((await self._post(m, "/api/forget", {"address": SPK, "adapter": bad}))[0], 400)

    async def test_adapter_list_says_whether_it_is_locked(self):
        m = build()
        m._get_ha_bluetooth_macs = AsyncMock(return_value=set())
        listing = [{"path": "/org/bluez/hci0", "address": MAC, "hw_model": "x",
                    "modalias": "", "discovering": False}]
        with patch("bt_audio_manager.manager.BluezAdapter.list_all",
                   new=AsyncMock(side_effect=lambda bus: [dict(a) for a in listing])):
            self.assertFalse((await m.list_adapters())[0]["locked"])
            m.config.bt_adapter = MAC
            self.assertTrue((await m.list_adapters())[0]["locked"])


if __name__ == "__main__":
    unittest.main()
