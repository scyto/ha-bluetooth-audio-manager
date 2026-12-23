"""A speaker suspended by Power Save must play again.

PulseAudio keeps a sink that a client suspended silent until a client resumes
it, whatever plays on it.
"""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

try:
    from bt_audio_manager.manager import BluetoothAudioManager
except OSError as exc:  # libpulse.so.0 is absent on non-Linux dev machines
    raise unittest.SkipTest(f"libpulse not available: {exc}") from exc

from bt_audio_manager.audio.mpd import MPDManager
from bt_audio_manager.audio.pulse import PulseAudioManager
from bt_audio_manager.config import AppConfig

ADDR, SINK = "AA:BB:CC:DD:EE:FF", "bluez_sink.AA_BB_CC_DD_EE_FF.a2dp_sink"


class FakePulse:
    """Two sinks: ours (1) and another one (2)."""

    def __init__(self):
        self.sinks = [SimpleNamespace(index=1, name=SINK), SimpleNamespace(index=2, name="other")]
        self.streams = {}
        self.calls = []

    async def sink_list(self):
        return self.sinks

    async def sink_info(self, index):
        return self.sinks[index - 1]

    async def sink_input_list(self):
        return list(self.streams.values())

    async def sink_input_info(self, index):
        return self.streams[index]

    async def sink_suspend(self, index, suspend):
        self.calls.append((index, suspend))

    def stream(self, index, sink, corked=False):
        self.streams[index] = SimpleNamespace(index=index, sink=sink, corked=corked)


class WakeTest(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.p = PulseAudioManager()
        self.fake = self.p._pulse = FakePulse()

    async def test_only_a_playing_stream_on_the_suspended_sink_wakes_it(self):
        self.fake.stream(1, sink=1, corked=True)
        self.fake.stream(2, sink=2)
        self.assertTrue(await self.p.suspend_sink(SINK))
        for index in (1, 2, 99):  # paused, elsewhere, already gone
            await self.p._wake_sink_for_stream(index)
        self.assertEqual(self.fake.calls, [(1, True)])
        self.fake.stream(1, sink=1)
        await self.p._wake_sink_for_stream(1)
        await self.p._wake_sink_for_stream(1)  # once is enough
        self.assertEqual(self.fake.calls, [(1, True), (1, False)])

    async def test_stream_that_started_just_before_is_not_silenced(self):
        self.fake.stream(1, sink=1)
        self.assertFalse(await self.p.suspend_sink(SINK))
        self.assertEqual(self.fake.calls, [(1, True), (1, False)])

    async def test_stopping_the_app_resumes_the_speaker(self):
        m = BluetoothAudioManager(AppConfig())
        m.pulse = MagicMock(get_sink_for_address=AsyncMock(return_value=SINK),
                            resume_sink=AsyncMock(), disconnect=AsyncMock())
        m._suspended_sinks = {ADDR}
        await m.shutdown()
        m.pulse.resume_sink.assert_awaited_once_with(SINK)

    async def test_starting_the_app_resumes_what_a_killed_one_left(self):
        m = BluetoothAudioManager(AppConfig())
        pulse = MagicMock(connect=AsyncMock(), start_event_monitor=AsyncMock(), resume_sink=AsyncMock(),
                          list_bt_sinks=AsyncMock(return_value=[
                              {"name": SINK, "state": "suspended"}, {"name": "b", "state": "idle"}]))
        with patch("bt_audio_manager.manager.PulseAudioManager", return_value=pulse):
            await m._connect_pulse()
        pulse.resume_sink.assert_awaited_once_with(SINK)

    async def test_starting_does_not_wait_forever_for_a_hung_pulseaudio(self):
        m = BluetoothAudioManager(AppConfig())
        m.SINK_POLL_TIMEOUT = 0.01
        dropped = asyncio.get_running_loop().create_future()

        async def list_bt_sinks():
            await dropped
            return []

        pulse = MagicMock(connect=AsyncMock(), start_event_monitor=AsyncMock(), list_bt_sinks=list_bt_sinks,
                          drop_connection=MagicMock(side_effect=lambda: dropped.set_result(None)))
        with patch("bt_audio_manager.manager.PulseAudioManager", return_value=pulse):
            await asyncio.wait_for(m._connect_pulse(), 2)
        pulse.drop_connection.assert_called_once()


class MpdRetryTest(unittest.IsolatedAsyncioTestCase):
    """MPD pauses with an error instead of playing on a suspended sink."""

    FAILED = {"state": "pause", "error": "Failed to open audio output"}

    async def run_log(self, line, statuses, running=True):
        self.wake = AsyncMock(return_value=True)
        mpd = MPDManager(ADDR, 6600, "Speaker", wake_sink=self.wake)
        mpd._sink_name, mpd._running = SINK, running
        mpd._process = MagicMock()
        mpd._process.stderr.readline = AsyncMock(side_effect=[line, line, b""])
        mpd.get_status = AsyncMock(side_effect=statuses)
        mpd.handle_command = AsyncMock()
        with patch("bt_audio_manager.audio.mpd.asyncio.sleep", AsyncMock()):
            await mpd._stream_stderr()
            if mpd._wake_task:
                await mpd._wake_task
        return mpd.handle_command.await_count

    async def test_wakes_the_speaker_and_plays_until_it_works(self):
        line = b'output: Failed to play on "x" (pulse): suspended\n'
        plays = await self.run_log(line, [{"state": "play"}, self.FAILED, self.FAILED, {"state": "play"}])
        self.assertEqual(plays, 2)
        self.wake.assert_awaited_once_with(SINK)  # one attempt at a time

    async def test_gives_up(self):
        self.assertEqual(await self.run_log(b"(pulse): suspended\n", [self.FAILED] * 6), 5)

    async def test_user_pause_or_stop_and_a_stopped_mpd_are_left_alone(self):
        for status in ({"state": "pause"}, {"state": "stop", "error": "x"}):
            self.assertEqual(await self.run_log(b"(pulse): suspended\n", [status]), 0)
        self.assertEqual(await self.run_log(b"(pulse): suspended\n", [self.FAILED], running=False), 0)

    async def test_other_log_lines_do_nothing(self):
        await self.run_log(b"player: played suspended\n", [])
        self.wake.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
