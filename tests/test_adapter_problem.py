"""A missing or replaced adapter must be reported until the user resolves it.

Pairings belong to an adapter.  After a swap the app used to keep retrying
speakers that could not connect ("Method Connect ... doesn't exist") and, since
the new adapter had taken the old one's hciN slot, the adapter dialog called it
"In Use" and offered no way to select it.
"""

import asyncio
import inspect
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

try:
    from bt_audio_manager.manager import BluetoothAudioManager
except OSError as exc:  # libpulse.so.0 is absent on non-Linux dev machines
    raise unittest.SkipTest(f"libpulse not available: {exc}") from exc

from bt_audio_manager import config as config_module
from bt_audio_manager.config import AppConfig
from bt_audio_manager.reconnect import ReconnectService
from tests.test_adapter_reindex import added, removed

OLD = "00:1A:7D:DA:71:13"
NEW = "8C:F8:C5:11:22:33"
THIRD = "78:20:51:AA:BB:CC"
SPEAKER = "AA:BB:CC:DD:EE:FF"


def build(*, address=OLD, bt_adapter="auto", last_adapter="", stored=(SPEAKER,)):
    manager = BluetoothAudioManager.__new__(BluetoothAudioManager)
    manager.config = AppConfig(bt_adapter=bt_adapter, last_adapter=last_adapter)
    manager.config.save_settings = MagicMock()
    manager.bus = MagicMock()
    manager.store = SimpleNamespace(devices=[{"address": a} for a in stored])
    manager._adapter_path = "/org/bluez/hci0"
    manager._adapter_address = address
    manager._adapter_lost = False
    manager._adapter_problem = None
    manager._adapter_unpaired = False
    manager._adapter_restart_task = None
    manager._extra_adapters = {}
    manager._restart_after_adapter_return = AsyncMock()
    manager.reconnect_service = MagicMock()
    manager.event_bus = MagicMock()
    return manager


def emitted(manager):
    return [c.args[1]["problem"] for c in manager.event_bus.emit.call_args_list
            if c.args[0] == "adapter_problem"]


class SwapWhileRunningTest(unittest.IsolatedAsyncioTestCase):

    async def test_unplugging_reports_missing_and_stops_retries(self):
        m = build()
        m._on_adapter_lifecycle_signal(removed("/org/bluez/hci0"))
        self.assertEqual(m.adapter_problem["kind"], "missing")
        self.assertTrue(m.adapter_unusable)
        m.reconnect_service.cancel_all.assert_called_once()

    async def test_replacement_in_the_same_slot_reports_changed(self):
        m = build()
        m._on_adapter_lifecycle_signal(removed("/org/bluez/hci0"))
        m._on_adapter_lifecycle_signal(added("/org/bluez/hci0", NEW))
        m._on_adapter_lifecycle_signal(added("/org/bluez/hci1", THIRD))
        self.assertEqual(m.adapter_problem["kind"], "changed")
        self.assertEqual(m.adapter_problem["expected"], OLD)
        self.assertIn("Settings > Bluetooth Adapters", m.adapter_problem["message"])
        self.assertEqual([p["kind"] for p in emitted(m)], ["missing", "changed", "changed"])
        self.assertIsNone(m._adapter_restart_task)

    async def test_extra_adapter_while_ours_is_fine_is_not_a_problem(self):
        m = build()
        m._on_adapter_lifecycle_signal(added("/org/bluez/hci1", NEW))
        self.assertIsNone(m.adapter_problem)

    async def test_original_returning_after_a_swap_restarts(self):
        m = build()
        m._on_adapter_lifecycle_signal(removed("/org/bluez/hci0"))
        m._on_adapter_lifecycle_signal(added("/org/bluez/hci0", NEW))
        m._on_adapter_lifecycle_signal(added("/org/bluez/hci1", OLD))
        await m._adapter_restart_task
        m._restart_after_adapter_return.assert_awaited_once()

    async def test_actions_explain_themselves(self):
        m = build()
        m._on_adapter_lifecycle_signal(removed("/org/bluez/hci0"))
        for action in (m.pair_device(SPEAKER), m.connect_device(SPEAKER), m.scan_devices()):
            with self.assertRaisesRegex(RuntimeError, "Bluetooth Adapters"):
                await action

    async def test_replacement_is_not_shown_as_in_use(self):
        m = build()
        m._get_ha_bluetooth_macs = AsyncMock(return_value=set())
        listing = [{"path": "/org/bluez/hci0", "address": NEW, "hw_model": "x",
                    "modalias": "", "discovering": False}]
        with patch("bt_audio_manager.manager.BluezAdapter.list_all",
                   new=AsyncMock(side_effect=lambda bus: [dict(a) for a in listing])):
            self.assertFalse((await m.list_adapters())[0]["selected"])
            listing[0]["address"] = OLD
            self.assertTrue((await m.list_adapters())[0]["selected"])
            # Swapped while stopped: we run on it, but it still needs selecting.
            m._adapter_problem = {"kind": "changed"}
            self.assertFalse((await m.list_adapters())[0]["selected"])


class SwapWhileStoppedTest(unittest.IsolatedAsyncioTestCase):

    async def check(self, m, *, paired_here=False):
        m._stored_device_paired_here = AsyncMock(return_value=paired_here)
        await m._check_adapter_at_startup()

    async def test_auto_mode_with_unpaired_speakers_is_reported(self):
        m = build(address=NEW, last_adapter=OLD)
        await self.check(m)
        self.assertEqual(m.adapter_problem["kind"], "changed")
        self.assertTrue(m.adapter_unusable)
        self.assertEqual(m.config.last_adapter, OLD)  # still reported next restart

    async def test_startup_checks_after_import_and_before_reconnecting(self):
        # A speaker paired with the replacement outside the app is only in the
        # store once imported; checking earlier would block connecting to it.
        source = inspect.getsource(BluetoothAudioManager.start)
        steps = ["Auto-imported paired device", "_check_adapter_at_startup()",
                 "self.reconnect_service = ReconnectService"]
        positions = [source.index(step) for step in steps]
        self.assertEqual(positions, sorted(positions))

    async def test_auto_mode_is_quiet_when_nothing_is_broken(self):
        for name, m, paired in (
            ("first run", build(address=NEW), False),
            ("same adapter", build(address=OLD, last_adapter=OLD), False),
            ("no speakers", build(address=NEW, last_adapter=OLD, stored=()), False),
            ("paired there too", build(address=NEW, last_adapter=OLD), True),
        ):
            with self.subTest(name):
                await self.check(m, paired_here=paired)
                self.assertIsNone(m.adapter_problem)
                self.assertFalse(m.adapter_unusable)
                self.assertEqual(m.config.last_adapter, m._adapter_address)

    async def test_chosen_adapter_absent_is_always_reported(self):
        m = build(address=NEW, bt_adapter=OLD)
        await self.check(m, paired_here=True)
        self.assertEqual(m.adapter_problem["kind"], "fallback")
        self.assertFalse(m.adapter_unusable)  # speakers paired here still work
        # The advice must not lead to Select, which clears those pairings.
        self.assertIn("Always use this", m.adapter_problem["message"])
        self.assertNotIn("pair your", m.adapter_problem["message"])

        m._get_ha_bluetooth_macs = AsyncMock(return_value=set())
        listing = [{"path": "/org/bluez/hci0", "address": NEW, "hw_model": "x",
                    "modalias": "", "discovering": False}]
        with patch("bt_audio_manager.manager.BluezAdapter.list_all",
                   new=AsyncMock(return_value=listing)):
            (entry,) = await m.list_adapters()
        self.assertEqual((entry["selected"], entry["locked"]), (True, False))

    async def test_chosen_adapter_absent_and_unpaired_still_asks_to_select(self):
        m = build(address=NEW, bt_adapter=OLD)
        await self.check(m)
        self.assertEqual(m.adapter_problem["kind"], "changed")
        self.assertFalse(m.is_adapter_in_use(NEW))
        # Once a speaker is paired here, selecting would clear it again.
        m._adapter_accepted_by_pairing()
        self.assertEqual(m.adapter_problem["kind"], "fallback")
        self.assertEqual(m.adapter_problem["expected"], OLD)
        self.assertFalse(m.adapter_unusable)

    async def test_chosen_adapter_plugged_in_later_restarts(self):
        m = build(address=NEW, bt_adapter=OLD)
        await self.check(m)
        m._on_adapter_lifecycle_signal(added("/org/bluez/hci1", OLD))
        await m._adapter_restart_task
        m._restart_after_adapter_return.assert_awaited_once()

    async def test_pairing_on_the_replacement_accepts_it(self):
        m = build(address=NEW, last_adapter=OLD)
        await self.check(m)
        m._require_usable_adapter(pairing=True)  # allowed
        m._adapter_accepted_by_pairing()
        self.assertIsNone(m.adapter_problem)
        self.assertIsNone(emitted(m)[-1])
        self.assertFalse(m.adapter_unusable)
        self.assertEqual(m.config.last_adapter, NEW)

    async def test_paired_lookup_only_counts_this_adapter(self):
        m = build(address=NEW)
        device = {"org.bluez.Device1": {"Address": SPEAKER, "Paired": True}}
        manager_iface = MagicMock()
        m.bus.introspect = AsyncMock()
        m.bus.get_proxy_object.return_value.get_interface.return_value = manager_iface
        for path, expected in (("/org/bluez/hci0/dev_X", True), ("/org/bluez/hci1/dev_X", False)):
            manager_iface.call_get_managed_objects = AsyncMock(return_value={path: device})
            self.assertIs(await m._stored_device_paired_here(), expected)


class RetryTest(unittest.IsolatedAsyncioTestCase):

    def service(self, *, unusable=False):
        mgr = MagicMock()
        mgr.config.auto_reconnect = True
        mgr.config.reconnect_interval_seconds = 0
        mgr.config.reconnect_max_backoff_seconds = 0
        mgr.managed_devices = {}
        mgr.adapter_unusable = unusable
        mgr.last_played_at = float("-inf")
        mgr.sink_names = set()
        svc = ReconnectService(mgr)
        svc._running = True
        svc.QUICK_RETRY_DELAY = 0
        return svc, mgr

    async def test_unusable_adapter_pauses_reconnection(self):
        svc, _ = self.service(unusable=True)
        self.assertFalse(svc._reconnect_enabled())

    async def test_any_connect_error_keeps_the_loop_alive(self):
        # InterfaceNotFoundError is not a DBusError and used to kill the task.
        from dbus_next.errors import InterfaceNotFoundError
        svc, mgr = self.service()
        mgr.connect_device = AsyncMock(side_effect=[
            InterfaceNotFoundError("x"), InterfaceNotFoundError("x"), True])
        await asyncio.wait_for(svc._reconnect_loop(SPEAKER), 5)
        self.assertEqual(mgr.connect_device.await_count, 3)


class LastAdapterSettingTest(unittest.TestCase):

    def test_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "settings.json"
            with patch.object(config_module, "SETTINGS_PATH", str(path)):
                AppConfig(last_adapter=OLD).save_settings()
                self.assertEqual(json.loads(path.read_text())["last_adapter"], OLD)
                self.assertEqual(AppConfig.load().last_adapter, OLD)


if __name__ == "__main__":
    unittest.main()
