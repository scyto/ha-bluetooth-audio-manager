"""Starting without a usable Bluetooth adapter (#323).

The app used to fall back to hci0, crash with "interface not found on this
object: org.bluez.Adapter1" and be restarted in a loop, web UI included.
"""

import asyncio
import logging
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

try:
    from bt_audio_manager.manager import BluetoothAudioManager
except OSError as exc:  # libpulse.so.0 is absent on non-Linux dev machines
    raise unittest.SkipTest(f"libpulse not available: {exc}") from exc

from dbus_next.errors import DBusError, InterfaceNotFoundError

from bt_audio_manager.config import AppConfig

ONE, TWO = "00:1A:7D:DA:71:13", "8C:F8:C5:11:22:33"


def adapter(name="hci0", address=ONE, powered=True):
    return {"path": f"/org/bluez/{name}", "name": name, "address": address, "powered": powered}


class NoAdapterTest(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.m = BluetoothAudioManager(AppConfig())
        self.m.ADAPTER_WAIT_INTERVAL = 0
        self.m.event_bus = MagicMock()
        self.m._restart_after_adapter_return = AsyncMock()
        self.m._resolve_adapter_path = AsyncMock(side_effect=RuntimeError("went on"))
        bus = MagicMock(call=AsyncMock())
        self.store = MagicMock(load=AsyncMock())
        self.list_all = AsyncMock(return_value=[])
        for target, new in (
            ("MessageBus", MagicMock(return_value=MagicMock(connect=AsyncMock(return_value=bus)))),
            ("PersistenceStore", MagicMock(return_value=self.store)),
            ("BluezAdapter.list_all", self.list_all),
        ):
            p = patch(f"bt_audio_manager.manager.{target}", new)
            p.start()
            self.addCleanup(p.stop)

    async def test_stays_up_and_explains(self):
        await self.m.start()
        self.assertEqual(self.m.adapter_problem["kind"], "none")
        self.store.load.assert_awaited_once()
        self.assertEqual(await self.m.get_all_devices(), [])
        for action in (self.m.scan_devices(), self.m.pair_device(ONE), self.m.connect_device(ONE)):
            with self.assertRaisesRegex(RuntimeError, "Plug one in"):
                await action
        await self.m.shutdown()
        self.assertTrue(self.m._adapter_wait_task.cancelled())

    async def test_bluez_not_running_or_not_ready_counts_as_no_adapter(self):
        for error in (DBusError("org.freedesktop.DBus.Error.ServiceUnknown", "x"),
                      InterfaceNotFoundError("x")):
            with self.subTest(type(error).__name__):
                self.m._adapter_problem = None
                self.list_all.side_effect = error
                with patch("bt_audio_manager.manager.logger") as logger:
                    await self.m.start()
                    for _ in range(20):
                        await asyncio.sleep(0)
                self.assertEqual(self.m.adapter_problem["kind"], "none")
                # Said once, not on every look
                levels = [call.args[0] for call in logger.log.call_args_list]
                self.assertEqual(levels.count(logging.WARNING), 1)
                self.assertGreater(len(levels), 1)
                await self.m.shutdown()

    async def test_restarts_only_once_the_adapter_is_on(self):
        await self.m.start()
        self.list_all.return_value = [adapter(powered=False)]
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertEqual(self.m.adapter_problem["kind"], "off")
        self.assertIn(ONE, self.m.adapter_problem["message"])
        self.m._restart_after_adapter_return.assert_not_awaited()
        # Reported once per state, not on every look
        self.assertEqual(self.m.event_bus.emit.call_count, 2)

        self.list_all.return_value = [adapter()]
        await asyncio.wait_for(self.m._adapter_wait_task, 5)
        self.m._restart_after_adapter_return.assert_awaited_once()

    async def test_waiting_survives_an_unexpected_error(self):
        await self.m.start()
        self.list_all.side_effect = [ValueError("x"), [adapter()]]
        await asyncio.wait_for(self.m._adapter_wait_task, 5)
        self.m._restart_after_adapter_return.assert_awaited_once()

    async def test_usable_adapter_starts_as_before(self):
        for name, setting, adapters in (
            ("auto", "auto", [adapter(powered=False), adapter("hci1", TWO)]),
            ("selected", TWO, [adapter(), adapter("hci1", TWO)]),
            ("selected is absent", TWO, [adapter()]),
        ):
            with self.subTest(name):
                self.m.config.bt_adapter = setting
                self.list_all.return_value = adapters
                with self.assertRaisesRegex(RuntimeError, "went on"):
                    await self.m.start()
                self.assertIsNone(self.m.adapter_problem)

    async def test_selected_adapter_that_is_off_is_reported(self):
        # Startup binds to it regardless of others, and would crash.
        for setting in (TWO, TWO.lower(), "hci1"):
            with self.subTest(setting):
                self.m._adapter_problem = None
                self.m.config.bt_adapter = setting
                self.list_all.return_value = [adapter(), adapter("hci1", TWO, powered=False)]
                self.assertFalse(await self.m._adapter_ready_at_startup())
                self.assertEqual(self.m.adapter_problem["kind"], "off")


if __name__ == "__main__":
    unittest.main()
