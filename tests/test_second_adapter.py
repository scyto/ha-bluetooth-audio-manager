"""Speakers on a second Bluetooth adapter.

A speaker paired with ``POST /api/pair`` and an ``adapter`` stays on that
adapter: its MAC is stored with the speaker, and everything that belongs to the
speaker (its device object, reconnects, "off / out of range", Forget) follows.
These tests pin the decisions; BlueZ is mocked.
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
from dbus_next import MessageType, Variant

from bt_audio_manager.bluez.adapter import SpeakerAdapterError
from bt_audio_manager.bluez.media_player import AVRCPMediaPlayer
from bt_audio_manager.config import AppConfig
from bt_audio_manager.web.api import create_api_routes

MAIN, SECOND, FOREIGN = "00:1A:7D:00:00:01", "00:1A:7D:00:00:02", "00:1A:7D:00:00:03"
KITCHEN, BATH = "AA:BB:CC:00:00:01", "AA:BB:CC:00:00:02"
HCI0, HCI1 = "/org/bluez/hci0", "/org/bluez/hci1"
A2DP_SINK = "0000110b-0000-1000-8000-00805f9b34fb"


def dev_path(adapter_path, address):
    return f"{adapter_path}/dev_{address.replace(':', '_')}"


def fake_adapter(path):
    adapter = MagicMock(adapter_path=path, speakers_not_pairing={})
    for name in ("initialize", "start_discovery", "stop_discovery",
                 "start_rssi_refresh", "stop_rssi_refresh"):
        setattr(adapter, name, AsyncMock())
    adapter.get_audio_devices = AsyncMock(return_value=[])
    return adapter


def fake_device(path):
    device = MagicMock(path=path)
    for name in ("initialize", "pair", "set_trusted", "set_blocked", "disconnect"):
        setattr(device, name, AsyncMock())
    device.is_connected = AsyncMock(return_value=False)
    device.get_name = AsyncMock(return_value="Speaker")
    device.get_uuids = AsyncMock(return_value=[A2DP_SINK])
    return device


def fake_store(records):
    store = MagicMock(devices=records)

    async def update(address, settings):
        record = next(d for d in records if d["address"] == address)
        record.update(settings)
        return record

    store.update_device_settings = AsyncMock(side_effect=update)
    store.add_device = AsyncMock()
    store.get_device.side_effect = lambda a: next((d for d in records if d["address"] == a), None)
    store.get_device_settings.side_effect = lambda a: {"keep_alive_method": "infrasound"}
    store.get_friendly_name.return_value = ""
    return store


def build(*, bath_on=SECOND, bound=True):
    """A manager on MAIN with two speakers, the bath one on the second adapter."""
    m = BluetoothAudioManager(AppConfig())
    m.config.save_settings = MagicMock()
    m.bus = MagicMock()
    m.event_bus = MagicMock()
    m.reconnect_service = MagicMock()
    m._adapter_path, m._adapter_address = HCI0, MAIN
    m.adapter = fake_adapter(HCI0)
    if bound:
        m._extra_adapters[SECOND] = fake_adapter(HCI1)
    m.store = fake_store([
        {"address": KITCHEN, "name": "Kitchen"},
        {"address": BATH, "name": "Bath", "adapter": bath_on},
    ])
    m.connect_device = AsyncMock(return_value=True)
    m.MOVE_SEARCH_TIME = 2
    return m


def listed(*adapters):
    return AsyncMock(return_value=[
        {"path": p, "name": p.rsplit("/", 1)[-1], "address": a, "powered": True,
         "hw_model": "USB", "modalias": "", "usb_id": "", "discovering": False}
        for p, a in adapters
    ])


def signal(member, path, body):
    return SimpleNamespace(message_type=MessageType.SIGNAL, member=member, path="/", body=[path, body])


def removed(path):
    return signal("InterfacesRemoved", path, ["org.bluez.Adapter1"])


def added(path, address):
    return signal("InterfacesAdded", path, {"org.bluez.Adapter1": {"Address": Variant("s", address)}})


class WhichAdapterTest(unittest.IsolatedAsyncioTestCase):

    def test_each_speaker_has_its_own_adapter(self):
        m = build()
        self.assertEqual(m._adapter_path_for(KITCHEN), HCI0)
        self.assertEqual(m._adapter_path_for(BATH), HCI1)
        self.assertTrue(m._on_adapter_in_use(dev_path(HCI1, BATH)))
        self.assertFalse(m._on_adapter_in_use(dev_path(HCI0, BATH)))
        self.assertFalse(m._on_adapter_in_use(dev_path(HCI1, KITCHEN)))

    def test_no_assignment_means_only_the_main_adapter(self):
        m = build(bath_on="", bound=False)
        self.assertEqual(m._extra_assignments(), {})
        self.assertEqual(m._adapters_in_use(), [m.adapter])

    def test_the_main_adapter_is_never_an_additional_one(self):
        m = build(bath_on=MAIN, bound=False)
        self.assertEqual(m._extra_assignments(), {})

    async def test_a_missing_adapter_is_not_replaced_by_the_main_one(self):
        m = build(bound=False)
        with self.assertRaises(SpeakerAdapterError):
            await m._get_or_create_device(BATH)

    async def test_the_main_adapter_missing_stops_only_its_speakers(self):
        m = build()
        m._adapter_lost = True
        self.assertFalse(m.adapter_unusable)
        m._require_usable_adapter(BATH)
        with self.assertRaises(RuntimeError):
            m._require_usable_adapter(KITCHEN)

    async def test_device_list(self):
        m = build()

        def entry(path, address, **kw):
            return {"path": dev_path(path, address), "adapter": path[-4:], "address": address,
                    "name": "x", "paired": True, "connected": False, "rssi": None, **kw}

        m.adapter.get_audio_devices.return_value = [
            entry(HCI0, KITCHEN), entry(HCI1, BATH, connected=True), entry(HCI0, BATH),
            entry(HCI1, "AA:BB:CC:00:00:09", paired=False),  # heard while moving a speaker
        ]
        found = {(d["adapter"], d["address"]): d for d in await m.get_all_devices()}
        self.assertEqual(set(found), {("hci0", KITCHEN), ("hci1", BATH), ("hci0", BATH)})
        bath = found["hci1", BATH]
        self.assertFalse(bath["other_adapter"])
        self.assertEqual(bath["assigned_adapter"], SECOND)
        self.assertTrue(found["hci0", BATH]["leftover"])
        self.assertEqual(found["hci0", KITCHEN]["assigned_adapter"], "")

    async def test_adapter_list(self):
        m = build()
        m._get_ha_bluetooth_macs = AsyncMock(return_value=set())
        with patch("bt_audio_manager.manager.BluezAdapter.list_all",
                   listed((HCI0, MAIN), (HCI1, SECOND), ("/org/bluez/hci2", FOREIGN))):
            main, second, foreign = await m.list_adapters()
        self.assertEqual((main["in_use"], main["assigned_devices"]), (True, [KITCHEN]))
        self.assertEqual((second["in_use"], second["assigned_devices"]), (True, [BATH]))
        self.assertEqual((foreign["in_use"], foreign["assigned_devices"]), (False, []))


class MoveTest(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.m = m = build(bath_on="", bound=False)
        self.second = fake_adapter(HCI1)
        self.old = m.managed_devices[BATH] = fake_device(dev_path(HCI0, BATH))
        self.new = fake_device(dev_path(HCI1, BATH))
        self.second.get_audio_devices.side_effect = [[], [], [{"path": self.new.path}]]
        for target, value in (
            ("BluezAdapter.list_all", listed((HCI0, MAIN), (HCI1, SECOND))),
            ("BluezAdapter.initialize", AsyncMock()),
            ("BluezAdapter.remove_device_any_adapter", AsyncMock()),
            ("BluezDevice", MagicMock(return_value=self.new)),
        ):
            p = patch(f"bt_audio_manager.manager.{target}", value)
            setattr(self, target.rsplit(".", 1)[-1], p.start())
            self.addCleanup(p.stop)
        real_sleep = asyncio.sleep
        p = patch("bt_audio_manager.manager.asyncio.sleep", lambda s: real_sleep(0))
        p.start()
        self.addCleanup(p.stop)

        async def use(mac):
            m._extra_adapters[mac] = self.second
            return self.second
        m._use_adapter = AsyncMock(side_effect=use)

    async def test_move(self):
        result = await self.m.pair_device(BATH, SECOND)
        self.assertTrue(result["connected"])
        self.old.set_blocked.assert_awaited_once_with(True)
        self.second.start_discovery.assert_awaited_once()
        self.second.stop_discovery.assert_awaited_once()
        self.new.pair.assert_awaited_once()
        self.assertIs(self.m.managed_devices[BATH], self.new)
        self.assertEqual(self.m._extra_assignments(), {BATH: SECOND})
        self.remove_device_any_adapter.assert_awaited_once_with(self.m.bus, BATH, HCI0)
        self.old.cleanup.assert_called_once()

    async def test_first_move_pins_an_automatic_main_adapter(self):
        await self.m.pair_device(BATH, SECOND)
        self.assertEqual(self.m.config.bt_adapter, MAIN)
        self.m.config.save_settings.assert_called_once()

    async def test_a_speaker_that_is_not_found_stays_where_it_was(self):
        self.second.get_audio_devices.side_effect = None
        with self.assertRaises(SpeakerAdapterError):
            await self.m.pair_device(BATH, SECOND)
        self.assertEqual([c.args for c in self.old.set_blocked.await_args_list], [(True,), (False,)])
        self.second.stop_discovery.assert_awaited_once()
        self.assertIs(self.m.managed_devices[BATH], self.old)
        self.assertEqual(self.m._extra_assignments(), {})
        self.assertEqual(self.m.config.bt_adapter, "auto")
        self.remove_device_any_adapter.assert_not_awaited()
        self.m.reconnect_service.handle_disconnect.assert_called_once_with(BATH)
        self.assertNotIn(BATH, self.m._connecting)

    async def test_a_failed_pairing_also_goes_back(self):
        self.new.pair.side_effect = RuntimeError("rejected")
        with self.assertRaises(RuntimeError):
            await self.m.pair_device(BATH, SECOND)
        self.new.cleanup.assert_called_once()
        self.assertIs(self.m.managed_devices[BATH], self.old)

    async def test_a_connect_in_progress_ends_first(self):
        self.m._connecting.add(BATH)

        async def blocked(_):
            self.assertFalse(connect_running)
        self.old.set_blocked.side_effect = blocked
        connect_running = True
        move = asyncio.ensure_future(self.m.pair_device(BATH, SECOND))
        for _ in range(5):
            await asyncio.sleep(0)
        self.m.reconnect_service.cancel_reconnect.assert_called_once_with(BATH)
        connect_running = False
        self.m._connecting.discard(BATH)
        self.assertTrue((await move)["connected"])

    async def test_an_unknown_adapter_changes_nothing(self):
        self.m._use_adapter.side_effect = SpeakerAdapterError("not available")
        with self.assertRaises(SpeakerAdapterError):
            await self.m.pair_device(BATH, SECOND)
        self.old.set_blocked.assert_not_awaited()
        self.assertIs(self.m.managed_devices[BATH], self.old)
        self.m.reconnect_service.handle_disconnect.assert_called_once_with(BATH)

    async def test_already_paired_there_needs_no_search(self):
        self.m.managed_devices[BATH] = self.new
        self.second.get_audio_devices.side_effect = [[{"path": self.new.path}]]
        await self.m.pair_device(BATH, SECOND)
        self.second.start_discovery.assert_not_awaited()
        self.new.set_blocked.assert_not_awaited()
        self.remove_device_any_adapter.assert_not_awaited()
        self.assertEqual(self.m._extra_assignments(), {BATH: SECOND})

    async def test_only_streams_on_that_adapter_are_restarted(self):
        self.m.store.devices.append({"address": FOREIGN, "adapter": SECOND})
        self.m._playing_mpd_addresses = AsyncMock(return_value=[KITCHEN, FOREIGN])
        self.m._resume_after_scan = AsyncMock()
        await self.m.pair_device(BATH, SECOND)
        await asyncio.sleep(0)
        self.m._resume_after_scan.assert_awaited_once_with([FOREIGN])

    async def test_pairing_without_an_adapter_stores_none(self):
        await self.m.pair_device(BATH)
        self.m.store.update_device_settings.assert_not_awaited()
        self.m._use_adapter.assert_not_awaited()
        self.old.set_blocked.assert_not_awaited()
        self.assertEqual(self.m.config.bt_adapter, "auto")


class AdapterGoneTest(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.m = m = build()
        m._restart_after_adapter_return = AsyncMock()
        m._on_device_disconnected = MagicMock(
            side_effect=lambda a: m._device_connect_time.pop(a))
        m._on_device_connected = MagicMock()
        m._broadcast_devices = AsyncMock()
        m.ADAPTER_WAIT_INTERVAL = 0
        m._device_connect_time = {KITCHEN: 1.0, BATH: 1.0}
        self.kitchen = m.managed_devices[KITCHEN] = fake_device(dev_path(HCI0, KITCHEN))
        self.bath = m.managed_devices[BATH] = fake_device(dev_path(HCI1, BATH))

    async def test_only_its_speakers_are_dropped(self):
        self.m._on_adapter_lifecycle_signal(removed(HCI1))
        self.m._on_device_disconnected.assert_called_once_with(BATH)
        self.bath.cleanup.assert_called_once()
        self.assertEqual(self.m.managed_devices, {KITCHEN: self.kitchen})
        self.assertFalse(self.m._adapter_lost)
        self.assertIsNone(self.m.adapter_problem)
        self.m._extra_wait_tasks[SECOND].cancel()

    async def test_its_speakers_come_back_without_a_restart(self):
        self.m._on_adapter_lifecycle_signal(removed(HCI1))
        back = fake_device(dev_path("/org/bluez/hci2", BATH))
        with (
            patch("bt_audio_manager.manager.BluezAdapter.list_all",
                  AsyncMock(side_effect=[
                      await listed((HCI0, MAIN))(),
                      await listed((HCI0, MAIN), ("/org/bluez/hci2", SECOND))(),
                  ])),
            patch("bt_audio_manager.manager.BluezAdapter.initialize", AsyncMock()),
            patch("bt_audio_manager.manager.BluezDevice", return_value=back) as cls,
        ):
            await asyncio.wait_for(self.m._extra_wait_tasks[SECOND], 5)
        self.assertEqual(cls.call_args.args[1:], (BATH, "/org/bluez/hci2"))
        self.m.reconnect_service.handle_disconnect.assert_called_once_with(BATH)
        self.m._restart_after_adapter_return.assert_not_called()

    async def test_a_speaker_that_is_already_back_is_set_up(self):
        self.m._extra_adapters.clear()
        self.bath.is_connected.return_value = True
        self.m._use_adapter = AsyncMock()
        await self.m._wait_for_extra_adapter(SECOND)
        self.m._on_device_connected.assert_called_once_with(BATH)
        self.m.reconnect_service.handle_disconnect.assert_not_called()

    async def test_waiting_ends_when_no_speaker_uses_it_any_more(self):
        self.m.store.devices.pop()
        self.m._use_adapter = AsyncMock()
        await self.m._wait_for_extra_adapter(SECOND)
        self.m._use_adapter.assert_not_awaited()

    async def test_its_return_is_no_swap_of_the_main_adapter(self):
        self.m._on_adapter_lifecycle_signal(removed(HCI0))
        self.m._on_adapter_lifecycle_signal(added(HCI1, SECOND))
        self.assertEqual(self.m.adapter_problem["kind"], "missing")
        self.m._on_adapter_lifecycle_signal(added(HCI1, FOREIGN))
        self.assertEqual(self.m.adapter_problem["kind"], "changed")


class ApiTest(unittest.IsolatedAsyncioTestCase):

    async def post(self, manager, body):
        request = make_mocked_request("POST", "/api/pair")
        request.json = AsyncMock(return_value=body)
        handler = next(r.handler for r in create_api_routes(manager) if r.path == "/api/pair")
        response = await handler(request)
        return response.status, json.loads(response.body)

    async def test_adapter_is_passed_on(self):
        m = MagicMock(pair_device=AsyncMock(return_value={}))
        await self.post(m, {"address": BATH, "adapter": SECOND.lower()})
        m.pair_device.assert_awaited_once_with(BATH, SECOND)

    async def test_adapter_must_be_a_mac(self):
        m = MagicMock(pair_device=AsyncMock())
        for bad in ("hci1", 1, ["x"]):
            self.assertEqual((await self.post(m, {"address": BATH, "adapter": bad}))[0], 400)
        m.pair_device.assert_not_awaited()

    async def test_the_user_sees_why_a_move_failed(self):
        m = MagicMock(pair_device=AsyncMock(side_effect=SpeakerAdapterError("not found on hci1")))
        status, body = await self.post(m, {"address": BATH, "adapter": SECOND})
        self.assertEqual((status, body["error"]), (500, "not found on hci1"))


class ButtonsTest(unittest.IsolatedAsyncioTestCase):

    async def test_player_is_registered_on_every_adapter(self):
        bus = MagicMock(introspect=AsyncMock())
        media = bus.get_proxy_object.return_value.get_interface.return_value
        media.call_register_player = AsyncMock()
        media.call_unregister_player = AsyncMock()

        def paths():
            seen = [c.args[1] for c in bus.introspect.await_args_list]
            bus.introspect.reset_mock()
            return seen

        player = AVRCPMediaPlayer(bus, MagicMock(), HCI0)
        await player.register()
        self.assertEqual(paths(), [HCI0])
        await player.add_adapter(HCI1)
        self.assertEqual(paths(), [HCI1])
        await player.unregister()
        self.assertEqual(paths(), [HCI0, HCI1])
        player.forget_adapter(HCI1)
        await player.register()
        self.assertEqual(paths(), [HCI0])


if __name__ == "__main__":
    unittest.main()
