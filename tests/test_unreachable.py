"""Speakers that are off or out of range, which the UI dims."""

import unittest
from unittest.mock import AsyncMock, MagicMock

from dbus_next.errors import DBusError

try:
    from bt_audio_manager.manager import BluetoothAudioManager
except OSError as exc:  # libpulse.so.0 is absent on non-Linux dev machines
    raise unittest.SkipTest(f"libpulse not available: {exc}") from exc

A = "41:42:00:00:08:75"
PATH = "/org/bluez/hci0/dev_41_42_00_00_08_75"


class UnreachableTest(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.manager = m = BluetoothAudioManager(MagicMock())
        m._adapter_path = "/org/bluez/hci0"
        m._require_usable_adapter = MagicMock()
        m._broadcast_devices = MagicMock()
        m._broadcast_all = MagicMock()
        m._fire_and_forget = MagicMock()
        m._reschedule_failed_explicit_connect = MagicMock()

    def ended(self, reason, path=PATH):
        self.manager._on_disconnect_reason(path, [f"org.bluez.Reason.{reason}", ""])
        return A in self.manager._unreachable

    def test_speaker_that_hangs_up_or_times_out_is_off(self):
        for reason in ("Remote", "Timeout"):
            self.manager._unreachable.clear()
            self.assertTrue(self.ended(reason), reason)

    def test_other_reasons_say_nothing_about_the_speaker(self):
        for reason in ("Local", "Unknown", "Authentication", "Suspend"):
            self.assertFalse(self.ended(reason), reason)

    def test_link_on_another_adapter_is_ignored(self):
        self.assertFalse(self.ended("Remote", PATH.replace("hci0", "hci1")))

    def test_signal_without_a_reason_is_ignored(self):
        self.manager._on_disconnect_reason(PATH, [])
        self.assertFalse(self.manager._unreachable)

    def test_hearing_it_in_a_scan_brings_it_back(self):
        self.ended("Remote")
        self.manager._handle_rssi_update(PATH, -60)
        self.assertNotIn(A, self.manager._unreachable)

    def test_connecting_brings_it_back(self):
        self.ended("Remote")
        self.manager._on_device_connected(A)
        self.assertNotIn(A, self.manager._unreachable)

    def test_ui_is_updated_only_on_a_change(self):
        self.ended("Remote")
        self.ended("Timeout")
        self.manager._fire_and_forget.assert_called_once()

    async def connect_failing_with(self, text):
        device = MagicMock()
        device.is_connected = AsyncMock(return_value=False)
        device.connect = AsyncMock(side_effect=DBusError("org.bluez.Error.Failed", text))
        self.manager._get_or_create_device = AsyncMock(return_value=device)
        with self.assertRaises(DBusError):
            await self.manager.connect_device(A)
        return A in self.manager._unreachable

    async def test_no_answer_to_a_connect_is_off(self):
        for text in ("br-connection-page-timeout", "le-connection-abort-by-local", "Host is down"):
            self.manager._unreachable.clear()
            self.assertTrue(await self.connect_failing_with(text), text)

    async def test_other_connect_errors_are_not(self):
        for text in ("br-connection-busy", "br-connection-key-missing", "br-connection-refused"):
            self.assertFalse(await self.connect_failing_with(text), text)


if __name__ == "__main__":
    unittest.main()
