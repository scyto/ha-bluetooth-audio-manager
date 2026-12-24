"""Repeat mode for live radio, and the guard against a reconnect loop.

A radio server closing the connection made MPD log "player: played <url>"
and stop; the speaker stayed silent until an outside watchdog played again
(observed: 3 minutes).  Repeat re-opens the stream at once.  It is only on
for live streams: with repeat always on, an announcement started over until
something stopped it (24.12.2026, reproduced with a real MPD).
"""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

try:
    from bt_audio_manager.audio.mpd import MPDManager
except OSError as exc:  # libpulse.so.0 is absent on non-Linux dev machines
    raise unittest.SkipTest(f"libpulse not available: {exc}") from exc

PLAYED = '2026-10-31T22:22:08 player: played "http://streams.radiobob.de/x/mp3-192/mediaplayer/"'


class FakeStderr:
    def __init__(self, lines):
        self._lines = [l.encode() + b"\n" for l in lines]

    async def readline(self):
        return self._lines.pop(0) if self._lines else b""


def build():
    mpd = MPDManager(address="AA:BB:CC:DD:EE:FF", port=6601, speaker_name="Speaker")
    mpd._client = MagicMock()
    mpd._client.repeat = AsyncMock()
    mpd._client.single = AsyncMock()
    mpd._ensure_connected = AsyncMock()
    return mpd


RADIO = "http://streams.radiobob.de/x/mp3-192/mediaplayer/"
CLIP = "http://homeassistant.local:8123/api/tts_proxy/x.mp3"


def playing(mpd, uri, *, elapsed, duration=None, entries=1, state="play"):
    """Let the fake MPD report this entry."""
    status = {"state": state, "elapsed": str(elapsed), "playlistlength": str(entries)}
    if duration is not None:
        status["duration"] = str(duration)
    mpd._client.status = AsyncMock(return_value=status)
    mpd._client.currentsong = AsyncMock(return_value={"file": uri} if uri else {})


class LiveOnlyTest(unittest.IsolatedAsyncioTestCase):
    """Repeat follows what is playing: on for live radio, off for the rest."""

    async def live(self):
        mpd = build()
        playing(mpd, RADIO, elapsed=MPDManager.LIVE_SECONDS)
        await mpd._update_repeat()
        self.assertTrue(mpd._repeat_on)
        mpd._client.repeat.reset_mock()
        return mpd

    async def test_live_stream_switches_repeat_on_once(self):
        mpd = await self.live()
        await mpd._update_repeat()
        mpd._client.repeat.assert_not_called()

    async def test_file_with_a_length_never_gets_repeat(self):
        mpd = build()
        playing(mpd, CLIP, elapsed=200, duration=240)
        await mpd._update_repeat()
        mpd._client.repeat.assert_not_called()

    async def test_announcement_without_a_length_is_not_live_yet(self):
        mpd = build()
        playing(mpd, CLIP, elapsed=MPDManager.LIVE_SECONDS - 1)
        await mpd._update_repeat()
        mpd._client.repeat.assert_not_called()

    async def test_zero_duration_means_unknown(self):
        mpd = build()
        playing(mpd, RADIO, elapsed=75150, duration=0)
        await mpd._update_repeat()
        mpd._client.repeat.assert_awaited_once_with(1)

    async def test_announcement_after_radio_switches_repeat_off(self):
        mpd = await self.live()
        playing(mpd, CLIP, elapsed=0)
        await mpd._update_repeat()
        mpd._client.repeat.assert_awaited_once_with(0)

    async def test_second_queue_entry_switches_repeat_off(self):
        mpd = await self.live()
        playing(mpd, RADIO, elapsed=60, entries=2)
        await mpd._update_repeat()
        mpd._client.repeat.assert_awaited_once_with(0)

    async def test_reopened_stream_keeps_repeat(self):
        mpd = await self.live()
        playing(mpd, RADIO, elapsed=0)
        await mpd._update_repeat()
        mpd._client.repeat.assert_not_called()

    async def test_known_station_gets_repeat_back_at_once(self):
        mpd = await self.live()
        playing(mpd, None, elapsed=0, state="stop", entries=0)
        await mpd._update_repeat()
        playing(mpd, RADIO, elapsed=1)
        await mpd._update_repeat()
        self.assertEqual(
            [c.args for c in mpd._client.repeat.await_args_list], [(0,), (1,)]
        )

    async def test_repeat_set_by_the_user_is_left_alone(self):
        mpd = build()
        playing(mpd, CLIP, elapsed=5, duration=240)  # repeat=1 came from outside
        await mpd._update_repeat()
        mpd._client.repeat.assert_not_called()

    async def test_guard_keeps_repeat_off_during_the_cooldown(self):
        mpd = await self.live()
        mpd._repeat_on, mpd._repeat_paused = False, True
        await mpd._update_repeat()
        mpd._client.repeat.assert_not_called()

    async def test_lost_connection_changes_nothing(self):
        mpd = await self.live()
        mpd._client.status = AsyncMock(side_effect=ConnectionError("gone"))
        await mpd._update_repeat()
        self.assertTrue(mpd._repeat_on)
        mpd._client.repeat.assert_not_called()


class RepeatTest(unittest.IsolatedAsyncioTestCase):

    async def test_enable_repeat_sets_repeat_and_clears_single(self):
        mpd = build()
        self.assertTrue(await mpd.enable_repeat())
        mpd._client.repeat.assert_awaited_once_with(1)
        mpd._client.single.assert_awaited_once_with(0)

    async def test_played_lines_from_stderr_count_as_stream_ends(self):
        mpd = build()
        mpd._repeat_on = True
        mpd._process = MagicMock()
        mpd._process.stderr = FakeStderr([PLAYED, "decoder: something else", PLAYED])
        await mpd._stream_stderr()
        self.assertEqual(len(mpd._stream_ends), 2)

    async def test_files_that_end_do_not_count(self):
        mpd = build()
        for _ in range(mpd.REPEAT_GUARD_MAX_ENDS + 3):
            mpd._on_stream_end()
        self.assertEqual(mpd._stream_ends, [])
        self.assertIsNone(mpd._repeat_guard_task)

    async def test_occasional_stream_ends_keep_repeat_on(self):
        mpd = build()
        mpd._repeat_on = True
        for _ in range(mpd.REPEAT_GUARD_MAX_ENDS):
            mpd._on_stream_end()
        self.assertIsNone(mpd._repeat_guard_task)
        mpd._client.repeat.assert_not_called()

    async def test_too_many_ends_switch_repeat_off_then_back_on(self):
        mpd = build()
        playing(mpd, RADIO, elapsed=100)
        await mpd._update_repeat()
        mpd._client.repeat.reset_mock()
        mpd.REPEAT_GUARD_COOLDOWN = 0
        mpd._running = True
        mpd._process = MagicMock(returncode=None)
        for _ in range(mpd.REPEAT_GUARD_MAX_ENDS + 1):
            mpd._on_stream_end()
        self.assertIsNotNone(mpd._repeat_guard_task)
        await mpd._repeat_guard_task
        self.assertEqual(
            [c.args for c in mpd._client.repeat.await_args_list], [(0,), (1,)]
        )

    async def test_ends_outside_the_window_do_not_add_up(self):
        mpd = build()
        mpd._repeat_on = True
        loop = asyncio.get_running_loop()
        for i in range(mpd.REPEAT_GUARD_MAX_ENDS + 3):
            with patch.object(loop, "time", return_value=i * (mpd.REPEAT_GUARD_WINDOW / 2)):
                mpd._on_stream_end()
        self.assertIsNone(mpd._repeat_guard_task)

    async def test_stop_cancels_a_pending_cooldown(self):
        mpd = build()
        mpd._repeat_guard_task = asyncio.ensure_future(asyncio.sleep(3600))
        task = mpd._repeat_guard_task
        await mpd.stop()
        await asyncio.sleep(0)
        self.assertTrue(task.cancelled())



class FakeClock:
    now = 0.0


class RetryAfterErrorTest(unittest.IsolatedAsyncioTestCase):
    """Internet outage: MPD stops with an error and must be retried (with backoff)."""

    ERR = {"state": "stop", "error": 'Failed to open "http://streams.radiobob.de/x": Could not resolve host'}

    async def run_watch(self, statuses):
        mpd = build()
        mpd._running = True
        mpd._retry_play = AsyncMock()
        queue = list(statuses)

        async def get_status():
            if not queue:
                mpd._running = False
                return {"state": "unknown"}
            return queue.pop(0)

        mpd.get_status = get_status
        clock = FakeClock()
        real_sleep = asyncio.sleep

        async def fake_sleep(delay):
            clock.now += delay
            await real_sleep(0)

        loop = asyncio.get_running_loop()
        with patch("bt_audio_manager.audio.mpd.asyncio.sleep", fake_sleep), \
             patch.object(loop, "time", side_effect=lambda: clock.now):
            await mpd._watch_playback()
        return mpd

    async def test_outage_is_retried_with_backoff_until_it_plays(self):
        mpd = await self.run_watch(
            [{"state": "play"}] + [self.ERR] * 5 + [{"state": "play"}]
        )
        # t=10 schedule (+5) → t=15 retry 1 → t=20 schedule (+10) → t=30 retry 2
        self.assertEqual(mpd._retry_play.await_count, 2)

    async def test_backoff_caps_at_a_minute(self):
        mpd = await self.run_watch([self.ERR] * 60)  # 5 minutes of outage
        # retries at ~+5, +10, +20, then every 60 s
        self.assertGreaterEqual(mpd._retry_play.await_count, 5)
        self.assertLessEqual(mpd._retry_play.await_count, 7)

    async def test_deliberate_stop_is_not_retried(self):
        mpd = await self.run_watch([{"state": "stop"}] * 10)
        mpd._retry_play.assert_not_called()

    async def test_pause_is_not_retried(self):
        mpd = await self.run_watch([{"state": "pause", "error": "x"}] * 10)
        mpd._retry_play.assert_not_called()

    async def test_retry_clears_the_error_then_plays(self):
        mpd = build()
        mpd._client.clearerror = AsyncMock()
        mpd._client.play = AsyncMock()
        await mpd._retry_play()
        mpd._client.clearerror.assert_awaited_once()
        mpd._client.play.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
