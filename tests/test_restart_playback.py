"""Re-opening an MPD output must not undo what the user did or lose the position."""

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

try:
    from bt_audio_manager.audio.mpd import MPDManager
    from bt_audio_manager.manager import BluetoothAudioManager
except OSError as exc:  # libpulse.so.0 is absent on non-Linux dev machines
    raise unittest.SkipTest(f"libpulse not available: {exc}") from exc

ADDR = "AA:BB:CC:DD:EE:FF"


class RestartPlaybackTest(unittest.IsolatedAsyncioTestCase):

    async def restart(self, status, **client):
        mpd = MPDManager(address=ADDR, port=6600, speaker_name="Speaker")
        mpd._ensure_connected = AsyncMock()
        mpd._client = MagicMock(
            status=AsyncMock(return_value=status), stop=AsyncMock(),
            play=AsyncMock(), seek=client.get("seek", AsyncMock()),
        )
        with patch("bt_audio_manager.audio.mpd.asyncio.sleep", AsyncMock()) as sleep:
            result = await mpd.restart_playback()
        # A gap after our stop would let us override what the user does in it.
        sleep.assert_not_called()
        return result, mpd._client

    async def test_stopped_or_paused_playback_is_left_alone(self):
        for state in ("stop", "pause"):
            with self.subTest(state=state):
                done, client = await self.restart({"state": state, "song": "0"})
                self.assertFalse(done)
                client.stop.assert_not_called()
                client.play.assert_not_called()

    async def test_media_with_a_length_continues_where_it_was(self):
        done, client = await self.restart(
            {"state": "play", "song": "2", "elapsed": "60.5", "duration": "180.0"})
        self.assertTrue(done)
        client.seek.assert_awaited_once_with("2", "60.5")
        client.play.assert_not_called()

    async def test_live_stream_is_simply_played_again(self):
        done, client = await self.restart({"state": "play", "song": "0", "elapsed": "900.1"})
        self.assertTrue(done)
        client.seek.assert_not_called()
        client.play.assert_awaited_once_with()

    async def test_unseekable_media_still_resumes(self):
        done, client = await self.restart(
            {"state": "play", "song": "0", "elapsed": "5", "duration": "9"},
            seek=AsyncMock(side_effect=ValueError("not seekable")))
        self.assertTrue(done)
        client.play.assert_awaited_once_with()


class MovedStreamTest(unittest.IsolatedAsyncioTestCase):

    async def test_output_is_reopened_once_per_burst_of_moves(self):
        manager = BluetoothAudioManager.__new__(BluetoothAudioManager)
        manager.STREAM_MOVE_RESTART_DELAY = 0
        manager._stream_restart_tasks = {}
        mpd = MagicMock(is_running=True, restart_playback=AsyncMock(return_value=True))
        manager._mpd_instances = {ADDR: mpd}
        manager._on_mpd_stream_moved_back(ADDR)
        manager._on_mpd_stream_moved_back(ADDR)
        await manager._stream_restart_tasks[ADDR]
        mpd.restart_playback.assert_awaited_once_with()


if __name__ == "__main__":
    unittest.main()
