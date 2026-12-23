"""Volume lock: hold a speaker's own volume at a level the user chose."""

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase

try:
    from bt_audio_manager.manager import BluetoothAudioManager
except OSError as exc:  # libpulse.so.0 is absent on non-Linux dev machines
    raise unittest.SkipTest(f"libpulse not available: {exc}") from exc

from bt_audio_manager.config import AppConfig
from bt_audio_manager.web.api import create_api_routes

ADDR, SINK = "AA:BB:CC:DD:EE:FF", "bluez_sink.AA_BB_CC_DD_EE_FF.a2dp_sink"


class HoldTest(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.m = BluetoothAudioManager(AppConfig())
        self.settings = {"volume_lock": 40}
        self.m.store = MagicMock(get_device_settings=lambda a: self.settings if a == ADDR else {})
        self.m.event_bus = MagicMock()
        self.m.pulse = MagicMock(
            set_sink_volume=AsyncMock(return_value=True), connected=True,
            get_sink_for_address=AsyncMock(return_value=SINK),
            get_sink_volume=AsyncMock(return_value=(100, "idle")))
        self.now = 1000.0
        p = patch("bt_audio_manager.manager.time.monotonic", lambda: self.now)
        p.start()
        self.addCleanup(p.stop)

    async def report(self, volume, after=5.0):
        """The speaker reports *volume*; returns how often it was set back."""
        self.now += after
        before = self.m.pulse.set_sink_volume.await_count
        await self.m._hold_volume(SINK, volume)
        return self.m.pulse.set_sink_volume.await_count - before

    async def test_changes_are_undone_and_the_level_is_left_alone(self):
        self.assertEqual(await self.report(40), 0)
        self.assertEqual(await self.report(80), 1)
        self.m.pulse.set_sink_volume.assert_awaited_with(SINK, 40)
        self.assertEqual(await self.report(10), 1)

    async def test_unlocked_speakers_are_left_alone(self):
        self.settings = {"volume_lock": None}
        self.assertEqual(await self.report(80), 0)

    async def test_speaker_with_coarse_steps_is_believed_the_second_time(self):
        self.assertEqual(await self.report(80), 1)
        self.assertEqual(await self.report(43, after=0.1), 0)  # its answer
        self.assertEqual(await self.report(43, after=0.1), 0)  # repeated event
        self.assertEqual(await self.report(43), 1)  # sink poll: tried once more
        self.assertEqual(await self.report(43, after=0.1), 0)  # same answer
        self.assertEqual(await self.report(43), 0)  # accepted
        self.assertEqual(await self.report(49), 1)

    async def test_coarse_answer_during_the_write_is_not_lost(self):
        async def answer_at_once(sink, level):
            for volume in (level, 43):
                await self.m._hold_volume(sink, volume)
            return True
        self.m.pulse.set_sink_volume.side_effect = answer_at_once
        self.assertEqual(await self.report(80), 1)
        self.assertEqual(await self.report(43), 1)  # sink poll: tried once more
        self.assertEqual(await self.report(43), 0)  # accepted

    async def test_far_off_answer_is_never_accepted(self):
        await self.report(80)
        for _ in range(3):
            self.assertEqual(await self.report(60, after=0.1), 0)
            self.assertEqual(await self.report(60), 1)

    async def test_new_level_forgets_the_accepted_step(self):
        self.m._volume_lock_step[ADDR] = 43
        self.settings = {"volume_lock": 50}
        await self.m._apply_volume_lock(ADDR)
        self.m.pulse.set_sink_volume.assert_awaited_once_with(SINK, 50)
        self.assertEqual(await self.report(43), 1)

    async def test_buttons_do_not_change_mpd_while_locked(self):
        mpd = self.m._mpd_instances[ADDR] = MagicMock(is_running=True, set_volume=AsyncMock())
        self.m._fire_and_forget = lambda coro: coro.close()
        self.m._on_pa_volume_change(SINK, 80, False)
        mpd.set_volume.assert_not_called()
        self.settings = {"volume_lock": None}
        self.m._on_pa_volume_change(SINK, 80, False)  # unlocked, nothing changed
        mpd.set_volume.assert_not_called()
        self.m._on_pa_volume_change(SINK, 70, False)
        mpd.set_volume.assert_called_once_with(70)

    async def test_mpd_starts_at_the_locked_volume(self):
        self.settings["mpd_hw_volume"] = 100
        mpd = MagicMock(set_volume=AsyncMock())
        await self.m._init_mpd_volume(ADDR, mpd, SINK)
        self.m.pulse.set_sink_volume.assert_awaited_once_with(SINK, 40)
        mpd.set_volume.assert_not_called()

    async def test_saving_applies_it_right_away(self):
        self.m.store.update_device_settings = AsyncMock(return_value={"address": ADDR})
        self.m._broadcast_devices = AsyncMock()
        await self.m.update_device_settings(ADDR, {"volume_lock": 40})
        self.m.pulse.set_sink_volume.assert_awaited_once_with(SINK, 40)

    async def test_saving_without_pulseaudio_does_not_fail(self):
        self.m.pulse.connected = False
        await self.m._apply_volume_lock(ADDR)
        self.m.pulse.set_sink_volume.assert_not_awaited()


class ApiTest(AioHTTPTestCase):

    async def get_application(self):
        self.manager = MagicMock(update_device_settings=AsyncMock(return_value={}))
        self.manager.store.get_device_settings.return_value = {}
        self.manager.store.get_friendly_name.return_value = ""
        app = web.Application()
        app.router.add_routes(create_api_routes(self.manager))
        return app

    async def test_accepts_a_level_or_null_only(self):
        for value, status in ((1, 200), (100, 200), (None, 200), (0, 400), (101, 400),
                              (True, 400), (False, 400), ("40", 400), (40.5, 400)):
            with self.subTest(value=value):
                self.manager.update_device_settings.reset_mock()
                resp = await self.client.put(f"/api/devices/{ADDR}/settings", json={"volume_lock": value})
                self.assertEqual(resp.status, status)
                if status == 200:
                    self.manager.update_device_settings.assert_awaited_once_with(ADDR, {"volume_lock": value})
                else:
                    self.manager.update_device_settings.assert_not_called()


if __name__ == "__main__":
    unittest.main()
