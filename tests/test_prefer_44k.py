"""Prefer 44.1 kHz: reconnect a speaker that opened its stream at 48 kHz."""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase
from dbus_next import Variant

from bt_audio_manager import config as config_module
from bt_audio_manager.config import AppConfig
from bt_audio_manager.web.api import create_api_routes

try:
    from bt_audio_manager.audio.mpd import MPDManager
    from bt_audio_manager.manager import BluetoothAudioManager
except OSError as exc:  # libpulse.so.0 is absent on non-Linux dev machines
    raise unittest.SkipTest(f"libpulse not available: {exc}") from exc

ADDR = "AA:BB:CC:DD:EE:FF"
OTHER = "AA:BB:CC:DD:EE:00"
SBC_48K = b"\x11\x15\x02\x35"  # joint stereo, bitpool 2-53
SBC_44K = b"\x21\x15\x02\x35"
RADIO = {"queue": ["http://radio.example/live"], "song": "0", "volume": "30"}


def transport(configuration, *, address=ADDR, codec=0):
    path = f"/org/bluez/hci0/dev_{address.replace(':', '_')}/fd0"
    return {path: {"org.bluez.MediaTransport1": {
        "Codec": Variant("y", codec), "Configuration": Variant("ay", configuration)}}}


def build(*rates, playing=None):
    """A manager with the setting on whose speaker is read at *rates* in turn."""
    m = BluetoothAudioManager(AppConfig(a2dp_prefer_44k=True))
    m.A2DP_RATE_CHECK_DELAY = 0
    m._sbc_sample_rate = AsyncMock(side_effect=rates)
    m.force_reconnect_device = AsyncMock(return_value=True)
    m.mpd = MagicMock(is_running=True, stop=AsyncMock(), playing_now=AsyncMock(return_value=playing))
    m._mpd_instances[ADDR] = m.mpd
    return m


class SampleRateTest(unittest.IsolatedAsyncioTestCase):

    async def rate(self, objects):
        m = BluetoothAudioManager(AppConfig())
        interface = MagicMock(call_get_managed_objects=AsyncMock(return_value=objects))
        m.bus = MagicMock(introspect=AsyncMock())
        m.bus.get_proxy_object.return_value.get_interface.return_value = interface
        return await m._sbc_sample_rate(ADDR)

    async def test_rate_is_read_from_the_configuration(self):
        self.assertEqual(await self.rate(transport(SBC_48K)), 48000)
        self.assertEqual(await self.rate(transport(SBC_44K)), 44100)

    async def test_other_codecs_and_speakers_do_not_count(self):
        self.assertIsNone(await self.rate(transport(SBC_48K, codec=2)))
        self.assertIsNone(await self.rate(transport(SBC_48K, address=OTHER)))
        self.assertIsNone(await self.rate(transport(b"")))
        self.assertIsNone(await self.rate({}))


class ReconnectTest(unittest.IsolatedAsyncioTestCase):

    async def test_nothing_is_checked_unless_switched_on(self):
        for on in (False, True):
            with self.subTest(on=on):
                m = BluetoothAudioManager(AppConfig(a2dp_prefer_44k=on))
                m._start_mpd_if_enabled_locked = AsyncMock()
                m._check_a2dp_rate_later = AsyncMock()
                await m._start_mpd_if_enabled(ADDR)
                self.assertEqual(m._check_a2dp_rate_later.call_count, int(on))
        self.assertFalse(AppConfig().a2dp_prefer_44k)

    async def test_48k_is_reconnected(self):
        m = build(48000, 44100)
        await m._check_a2dp_rate_later(ADDR)
        m.mpd.stop.assert_awaited_once_with()
        m.force_reconnect_device.assert_awaited_once_with(ADDR)

    async def test_everything_else_is_left_alone(self):
        for rate in (44100, None):
            with self.subTest(rate=rate):
                m = build(rate)
                await m._check_a2dp_rate_later(ADDR)
                m.mpd.stop.assert_not_called()
                m.force_reconnect_device.assert_not_called()

    async def test_a_connect_under_way_is_not_interrupted(self):
        m = build(48000)
        m._connecting.add(ADDR)
        await m._check_a2dp_rate_later(ADDR)
        m.force_reconnect_device.assert_not_called()

    async def test_a_check_from_an_earlier_connection_is_dropped(self):
        m = build(48000)
        m._device_connect_time[ADDR] = time.time() + 60  # reconnected meanwhile
        await m._check_a2dp_rate_later(ADDR)
        m.force_reconnect_device.assert_not_called()

    async def test_only_one_check_at_a_time(self):
        m = build(48000, 44100)

        async def second_check(_address):
            await m._check_a2dp_rate_later(ADDR)
            return True

        m.force_reconnect_device.side_effect = second_check
        await m._check_a2dp_rate_later(ADDR)
        m.force_reconnect_device.assert_awaited_once_with(ADDR)

    async def test_a_speaker_that_insists_on_48k_is_left_alone(self):
        m = build(*[48000] * 5)
        for _ in range(3):
            await m._check_a2dp_rate_later(ADDR)
        self.assertEqual(m.force_reconnect_device.await_count, 2)

    async def test_a_failed_reconnect_does_not_block_later_checks(self):
        m = build(48000, 44100)
        m.force_reconnect_device.side_effect = RuntimeError("br-connection-page-timeout")
        await m._check_a2dp_rate_later(ADDR)
        self.assertEqual(m._rate_fix_running, set())


class PlaybackTest(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.m = build(48000, 44100, playing=RADIO)
        self.m.store = MagicMock(allocate_mpd_port=AsyncMock(return_value=6600))
        self.m.store.get_device_settings.return_value = {"mpd_enabled": True}
        self.m.pulse = MagicMock(get_sink_for_address=AsyncMock(return_value="bluez_sink.x"))
        self.m._init_mpd_volume = AsyncMock()

    async def start_new_daemon(self):
        """What connecting the speaker does; returns what the daemon was told to play."""
        new = MagicMock(start=AsyncMock(), resume=AsyncMock(return_value=True))
        with patch("bt_audio_manager.manager.MPDManager", return_value=new):
            await self.m._start_mpd_if_enabled_locked(ADDR)
        return [call.args[0] for call in new.resume.await_args_list]

    async def test_plays_on_after_the_reconnect(self):
        played = []

        async def reconnect(_address):
            played.extend(await self.start_new_daemon())
            return True

        self.m.force_reconnect_device.side_effect = reconnect
        await self.m._check_a2dp_rate_later(ADDR)
        self.assertEqual(played, [RADIO])
        self.assertEqual(await self.start_new_daemon(), [])  # once only

    async def test_plays_on_when_the_speaker_takes_longer(self):
        self.m.force_reconnect_device.side_effect = RuntimeError("br-connection-page-timeout")
        await self.m._check_a2dp_rate_later(ADDR)
        self.assertEqual(await self.start_new_daemon(), [RADIO])

    async def test_does_not_start_by_surprise_much_later(self):
        self.m.force_reconnect_device.side_effect = RuntimeError("br-connection-page-timeout")
        await self.m._check_a2dp_rate_later(ADDR)
        self.m.A2DP_RATE_FIX_WINDOW = 0
        self.assertEqual(await self.start_new_daemon(), [])

    async def test_a_disconnect_by_the_user_ends_it(self):
        self.m._get_or_create_device = AsyncMock()
        self.m._broadcast_all = AsyncMock()
        self.m.force_reconnect_device.side_effect = RuntimeError("br-connection-page-timeout")
        await self.m._check_a2dp_rate_later(ADDR)
        await self.m.disconnect_device(ADDR)
        self.assertEqual(await self.start_new_daemon(), [])

    async def test_the_disconnect_of_the_reconnect_itself_does_not(self):
        self.m._get_or_create_device = AsyncMock()
        self.m._broadcast_all = AsyncMock()
        self.m.force_reconnect_device.side_effect = self.m.disconnect_device
        await self.m._check_a2dp_rate_later(ADDR)
        self.assertEqual(await self.start_new_daemon(), [RADIO])

    async def test_idle_speaker_stays_idle(self):
        self.m.mpd.playing_now.return_value = None
        await self.m._check_a2dp_rate_later(ADDR)
        self.assertEqual(await self.start_new_daemon(), [])


class MpdTest(unittest.IsolatedAsyncioTestCase):

    def build(self, status, queue=()):
        mpd = MPDManager(address=ADDR, port=6600, speaker_name="Speaker")
        mpd._ensure_connected = AsyncMock()
        self.calls = []
        client = MagicMock(status=AsyncMock(return_value=status),
                           playlistinfo=AsyncMock(return_value=[{"file": f} for f in queue]))
        for name in ("setvol", "add", "play"):
            setattr(client, name, AsyncMock(
                side_effect=lambda *args, name=name: self.calls.append((name, *args))))
        mpd._client = client
        return mpd

    async def test_what_plays_is_noted(self):
        mpd = self.build({"state": "play", "song": "1", "volume": "30"}, ["a", "b"])
        self.assertEqual(await mpd.playing_now(), {"queue": ["a", "b"], "song": "1", "volume": "30"})

    async def test_stopped_or_paused_is_not_noted(self):
        for state in ("stop", "pause"):
            with self.subTest(state=state):
                self.assertIsNone(await self.build({"state": state}, ["a"]).playing_now())

    async def test_resume_sets_the_volume_before_playing(self):
        mpd = self.build({"state": "stop", "playlistlength": "0"})
        self.assertTrue(await mpd.resume({"queue": ["a", "b"], "song": "1", "volume": "30"}))
        self.assertEqual(self.calls, [("setvol", 30), ("add", "a"), ("add", "b"), ("play", "1")])

    async def test_resume_does_not_replace_something_newer(self):
        mpd = self.build({"state": "play", "playlistlength": "1"})
        self.assertFalse(await mpd.resume(RADIO))
        self.assertEqual(self.calls, [])


class SettingTest(AioHTTPTestCase):

    async def get_application(self):
        self.manager = MagicMock(config=AppConfig())
        app = web.Application()
        app.router.add_routes(create_api_routes(self.manager))
        return app

    async def test_is_applied_and_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            with patch.object(config_module, "SETTINGS_PATH", str(path)):
                resp = await self.client.put("/api/settings", json={"a2dp_prefer_44k": True})
                self.assertIs((await resp.json())["a2dp_prefer_44k"], True)
                self.assertIs(AppConfig.load().a2dp_prefer_44k, True)
                # Settings saved by an older version do not have it
                path.write_text(json.dumps({"auto_reconnect": True}))
                self.assertIs(AppConfig.load().a2dp_prefer_44k, False)

    async def test_must_be_a_boolean(self):
        resp = await self.client.put("/api/settings", json={"a2dp_prefer_44k": "yes"})
        self.assertEqual(resp.status, 400)
        self.assertIs(self.manager.config.a2dp_prefer_44k, False)


if __name__ == "__main__":
    unittest.main()
