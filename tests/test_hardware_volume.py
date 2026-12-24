"""MPD's Hardware Volume goes to the speaker only, not to MPD's own volume too."""

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

try:
    from bt_audio_manager.manager import BluetoothAudioManager
except OSError as exc:  # libpulse.so.0 is absent on non-Linux dev machines
    raise unittest.SkipTest(f"libpulse not available: {exc}") from exc

from bt_audio_manager.config import AppConfig

ADDR, SINK = "AA:BB:CC:DD:EE:FF", "bluez_sink.AA_BB_CC_DD_EE_FF.a2dp_sink"


class HardwareVolumeTest(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.m = BluetoothAudioManager(AppConfig())
        self.m.store = MagicMock(get_device_settings=lambda a: {"mpd_hw_volume": 20})
        self.m.event_bus = MagicMock()
        self.m._fire_and_forget = lambda coro: coro.close()
        self.m.pulse = MagicMock(set_sink_volume=AsyncMock(return_value=True),
                                 get_sink_volume=AsyncMock(return_value=(100, "idle")))
        self.mpd = self.m._mpd_instances[ADDR] = MagicMock(is_running=True, set_volume=AsyncMock())
        self.now = 1000.0
        p = patch("bt_audio_manager.manager.time.monotonic", lambda: self.now)
        p.start()
        self.addCleanup(p.stop)

    def report(self, volume, after=5.0):
        self.now += after
        self.m._on_pa_volume_change(SINK, volume, False)

    async def test_own_change_is_not_copied_to_mpd(self):
        await self.m._init_mpd_volume(ADDR, self.mpd, SINK)
        self.m.pulse.set_sink_volume.assert_awaited_once_with(SINK, 20)
        self.report(20, after=0.1)
        self.report(20)  # any later event, e.g. playback starting
        self.mpd.set_volume.assert_not_called()

    async def test_report_during_the_change_is_not_copied(self):
        self.m.pulse.set_sink_volume.side_effect = lambda *a: self.report(18, after=0)
        await self.m._init_mpd_volume(ADDR, self.mpd, SINK)
        self.mpd.set_volume.assert_not_called()

    async def test_nearest_step_of_the_speaker_is_not_copied(self):
        await self.m._init_mpd_volume(ADDR, self.mpd, SINK)
        self.report(18, after=0.3)
        self.report(18)
        self.mpd.set_volume.assert_not_called()

    async def test_buttons_still_reach_mpd(self):
        await self.m._init_mpd_volume(ADDR, self.mpd, SINK)
        self.report(35)
        self.mpd.set_volume.assert_called_once_with(35)

    async def test_speaker_in_use_is_left_alone(self):
        self.m.pulse.get_sink_volume.return_value = (60, "running")
        await self.m._init_mpd_volume(ADDR, self.mpd, SINK)
        self.report(60)
        self.m.pulse.set_sink_volume.assert_not_awaited()
        self.mpd.set_volume.assert_not_called()


if __name__ == "__main__":
    unittest.main()
