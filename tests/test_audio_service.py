"""PulseAudio or MPD misbehaving must not leave the app without audio."""

import asyncio
import os
import stat
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

try:
    from bt_audio_manager.manager import BluetoothAudioManager
except OSError as exc:  # libpulse.so.0 is absent on non-Linux dev machines
    raise unittest.SkipTest(f"libpulse not available: {exc}") from exc

from bt_audio_manager.audio import keepalive, pulse
from bt_audio_manager.audio.mpd import MPDManager
from bt_audio_manager.config import AppConfig

ADDR = "AA:BB:CC:DD:EE:FF"
SINKS = [{"name": "bluez_sink.AA_BB_CC_DD_EE_FF.a2dp_sink", "state": "running"}]


class PulseRecoveryTest(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.m = BluetoothAudioManager(AppConfig())
        self.m.event_bus = MagicMock()
        self.m.PULSE_RETURN_SETTLE = 0
        self.m._on_device_connected_async = AsyncMock()
        self.m.store = MagicMock()
        self.pulse = MagicMock(connected=True, reconnect=AsyncMock(),
                               list_bt_sinks=AsyncMock(return_value=SINKS))
        self.m.pulse = self.pulse

    async def settle(self):
        for _ in range(5):
            await asyncio.sleep(0)

    async def test_nothing_happens_while_connected(self):
        self.assertTrue(await self.m._pulse_ready())
        self.pulse.reconnect.assert_not_awaited()
        self.m.event_bus.emit.assert_not_called()

    async def test_lost_connection_is_reported_once_and_restored(self):
        self.m._running_sinks = {SINKS[0]["name"]}
        self.m._poll_running_sinks = {SINKS[0]["name"]}
        speaker = MagicMock(is_connected=AsyncMock(return_value=True))
        gone = MagicMock(is_connected=AsyncMock(return_value=False))
        broken = MagicMock(is_connected=AsyncMock(side_effect=RuntimeError))
        self.m.managed_devices = {"1": broken, "2": gone, ADDR: speaker}
        self.pulse.connected = False
        self.pulse.reconnect.side_effect = ConnectionError
        self.assertFalse(await self.m._pulse_ready())
        self.assertFalse(await self.m._pulse_ready())
        self.m.event_bus.emit.assert_called_once_with("sinks_changed", {"sinks": []})
        self.assertFalse(self.m._running_sinks or self.m._poll_running_sinks)
        self.assertEqual(await self.m.get_audio_sinks(), [])
        self.m._on_device_connected_async.assert_not_awaited()

        self.pulse.reconnect.side_effect = None
        self.assertTrue(await self.m._pulse_ready())
        await self.settle()
        self.m._on_device_connected_async.assert_awaited_once_with(ADDR)

    async def test_speakers_we_do_not_manage_are_left_alone(self):
        self.m.store.get_device.return_value = None
        self.m.managed_devices = {ADDR: MagicMock(is_connected=AsyncMock(return_value=True))}
        await self.m._restore_audio()
        self.m._on_device_connected_async.assert_not_awaited()

    async def test_pulseaudio_missing_at_startup_is_connected_later(self):
        self.m.pulse, self.m._pulse_down = None, True
        new = MagicMock(connect=AsyncMock(side_effect=ConnectionError), start_event_monitor=AsyncMock(),
                        list_bt_sinks=AsyncMock(return_value=[]))
        with patch("bt_audio_manager.manager.PulseAudioManager", return_value=new):
            self.assertFalse(await self.m._pulse_ready())
            self.assertIsNone(self.m.pulse)
            new.connect.side_effect = None
            self.assertTrue(await self.m._pulse_ready())
        self.assertIs(self.m.pulse, new)
        new.on_sink_state_change.assert_called_once()
        new.start_event_monitor.assert_awaited_once()

    async def test_unanswered_poll_drops_the_connection(self):
        self.m.SINK_POLL_TIMEOUT = 0.01
        answer = asyncio.get_running_loop().create_future()
        self.pulse.list_bt_sinks = lambda: answer
        self.pulse.drop_connection.side_effect = lambda: answer.set_exception(ConnectionError())
        with self.assertRaises(ConnectionError):  # not cancelled: see drop_connection()
            await asyncio.wait_for(self.m._poll_bt_sinks(), 1)
        self.pulse.drop_connection.assert_called_once()

    async def test_concurrent_reconnects_connect_once(self):
        p = pulse.PulseAudioManager()
        p._pulse = MagicMock(connected=False)
        p.start_event_monitor = AsyncMock()
        client = MagicMock(connected=True)

        async def connect(**_):
            await asyncio.sleep(0)

        client.connect = connect
        p._bound_streams.add(7)
        with patch.object(pulse, "PulseAsync", return_value=client) as new:
            await asyncio.gather(p.reconnect(), p.reconnect())
        new.assert_called_once()
        self.assertTrue(p.connected)
        self.assertFalse(p._bound_streams)


class HungCommandTest(unittest.IsolatedAsyncioTestCase):
    """With PulseAudio not answering, pactl and pacat never return."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.pid = os.path.join(d.name, "pid")
        for name in ("pactl", "pacat"):
            path = os.path.join(d.name, name)
            with open(path, "w") as f:
                f.write(f"#!/bin/sh\necho $$ > {self.pid}\nexec sleep 30\n")
            os.chmod(path, stat.S_IRWXU)
        p = patch.dict(os.environ, PATH=f"{d.name}:{os.environ['PATH']}")
        p.start()
        self.addCleanup(p.stop)

    async def assert_killed(self):
        with open(self.pid) as f:
            pid = int(f.read())
        for _ in range(100):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            await asyncio.sleep(0.01)
        self.fail("still running")

    async def test_pactl_is_killed(self):
        start = time.monotonic()
        with patch.object(pulse, "PACTL_TIMEOUT", 0.3):
            self.assertEqual(await pulse.run_pactl("list"), (None, b"", b""))
            self.assertEqual(await pulse.PulseAudioManager()._pactl_sample_specs(), {})
            self.assertFalse(await pulse.PulseAudioManager().set_sink_volume("s", 50))
        self.assertLess(time.monotonic() - start, 5)
        await self.assert_killed()

    async def test_keep_alive_burst_is_killed(self):
        ka = keepalive.KeepAliveService(method="silence")
        ka.set_target_sink("s")
        with patch.object(keepalive, "STREAM_TIMEOUT", 0.3), patch.object(keepalive, "STREAM_INTERVAL", 30):
            await ka.start()
            await asyncio.sleep(0.6)
            await self.assert_killed()
            await ka.stop()


class MpdLogReaderTest(unittest.IsolatedAsyncioTestCase):

    async def test_odd_lines_do_not_stop_the_reader(self):
        reader = asyncio.StreamReader(limit=64)
        reader.feed_data(b"Bj\xf6rk\n" + b"x" * 500 + b"\nlast\n")
        reader.feed_eof()
        mpd = MPDManager(address=ADDR, port=6600, speaker_name="s")
        mpd._process = SimpleNamespace(stderr=reader)
        with patch("bt_audio_manager.audio.mpd.logger") as log:
            await asyncio.wait_for(mpd._stream_stderr(), 2)
        lines = [c.args[2] for c in log.info.call_args_list]
        self.assertEqual(lines[0], "Bj\ufffdrk")
        self.assertEqual(lines[-1], "last")


if __name__ == "__main__":
    unittest.main()
