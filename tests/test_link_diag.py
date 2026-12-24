"""Link diagnostics: reading PulseAudio's debug log and switching it on and off."""

import asyncio
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import AioHTTPTestCase, TestServer

from bt_audio_manager.audio import link_diag
from bt_audio_manager.audio.link_diag import LinkDiagnostics, LinkDiagnosticsError
from bt_audio_manager.config import AppConfig
from bt_audio_manager.web.api import create_api_routes

SKIP = "D: [bluetooth] module-bluez5-device.c: Skipping 250000 us (= 44100 bytes) in audio stream"
POOL = "D: [bluetooth] a2dp-codec-sbc.c: Bitpool has changed to %d"
SETUP = ("I: [pulseaudio] a2dp-codec-sbc.c: SBC parameters: allocation=Loudness, subbands=8, "
         "blocks=16, mode=JointStereo bitpool=53 codesize=512 frame_length=119")


def make(**kwargs):
    config = AppConfig(**kwargs)
    config.save_settings = MagicMock()
    return LinkDiagnostics(config, MagicMock(), MagicMock())


class ReadingTest(unittest.TestCase):

    def setUp(self):
        self.d = make()
        self.d.note_sinks({"a": "Kitchen"})

    def test_skips_and_quality(self):
        for line in (SETUP, SKIP, POOL % 48, SKIP, POOL % 43, "D: something else"):
            self.d.feed(line)
        s = self.d.snapshot()
        self.assertEqual((s["bitpool"], s["bitpool_max"], s["skips"], s["skipped_ms"]),
                         (43, 53, 2, 500))

    def test_skips_expire(self):
        with patch.object(link_diag.time, "monotonic", return_value=100.0) as now:
            self.d.feed(SKIP)
            now.return_value = 161.0
            self.assertEqual(self.d.snapshot()["skips"], 0)

    def test_no_quality_with_two_speakers(self):
        self.d.note_sinks({"a": "Kitchen", "b": "Study"})
        self.d.feed(POOL % 30)
        s = self.d.snapshot()
        self.assertIsNone(s["bitpool"])
        self.assertEqual(s["sinks"], ["a", "b"])

    def test_quality_forgotten_when_the_speakers_change(self):
        self.d.feed(POOL % 30)
        self.d.note_sinks({"a": "Kitchen"})
        self.assertEqual(self.d.snapshot()["bitpool"], 30)
        self.d.note_sinks({"b": "Study"})
        self.assertIsNone(self.d.snapshot()["bitpool"])

    def test_log_line_sums_up_ten_seconds(self):
        with patch.object(link_diag.time, "monotonic", return_value=100.0) as now:
            for line in (SETUP, SKIP, POOL % 48, SKIP, POOL % 43):
                self.d.feed(line)
            with patch.object(link_diag.logger, "info") as info:
                self.d._log_skips()
                info.assert_not_called()  # still adding up
                now.return_value = 110.0
                self.d._log_skips()
                self.d._log_skips()
        info.assert_called_once()
        self.assertIn("skipped 2 time(s) in 10 s, 0.50 s lost, quality now 43 of 53 (Kitchen)",
                      info.call_args.args[0] % info.call_args.args[1:])

    def test_pending_skips_are_logged_for_the_speaker_that_had_them(self):
        self.d.feed(SKIP)
        with patch.object(link_diag.logger, "info") as info:
            self.d.note_sinks({"b": "Study"})
            self.d._log_skips(now=True)
        info.assert_called_once()
        self.assertIn("(Kitchen)", info.call_args.args[0] % info.call_args.args[1:])


class SupervisorTest(unittest.IsolatedAsyncioTestCase):
    """Against a stand-in Supervisor."""

    async def asyncSetUp(self):
        self.level, self.calls, self.fail = "warning", [], set()
        self.stream = asyncio.Queue()

        async def info(request):
            self.assertEqual(request.headers["Authorization"], "Bearer t")
            return web.json_response({"result": "ok", "data": {"logging": self.level}})

        async def options(request):
            if "options" in self.fail:
                return web.json_response({"result": "error"}, status=400)
            self.level = (await request.json())["logging"]
            self.calls.append(self.level)
            return web.json_response({"result": "ok", "data": {}})

        async def restart(request):
            self.calls.append("restart")
            return web.json_response({"result": "ok"}, status=500 if "restart" in self.fail else 200)

        async def follow(request):
            self.calls.append("follow")
            resp = web.StreamResponse()
            await resp.prepare(request)
            for _ in range(int(request.query["lines"])):
                await resp.write(SKIP.encode() + b"\n")  # old ones
            while (line := await self.stream.get()) is not None:
                await resp.write(line.encode() + b"\n")
            return resp

        app = web.Application()
        app.add_routes([
            web.get("/supervisor/info", info), web.post("/supervisor/options", options),
            web.post("/audio/restart", restart), web.get("/audio/logs/follow", follow),
        ])
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        for p in (patch.object(link_diag, "_HOSTS", (str(server.make_url("")).rstrip("/"),)),
                  patch.dict(os.environ, SUPERVISOR_TOKEN="t")):
            p.start()
            self.addCleanup(p.stop)
        self.d = make()

    async def until(self, condition):
        async with asyncio.timeout(5):
            while not condition():
                await asyncio.sleep(0.01)

    async def test_on_and_off_restores_the_previous_level(self):
        await self.d.set_enabled(True)
        await self.d._restart_task
        self.assertTrue(self.d.enabled)
        self.assertEqual(self.d._config.log_level_before_diag, "warning")
        self.d._config.save_settings.assert_called_once()
        await self.d.set_enabled(False)
        await self.d._restart_task
        self.assertFalse(self.d.enabled)
        self.assertEqual(self.calls, ["debug", "restart", "warning", "restart"])

    async def test_off_when_debug_was_set_outside_the_app(self):
        self.level = "debug"
        await self.d.set_enabled(False)
        await self.d._restart_task
        self.assertEqual(self.calls, ["info", "restart"])

    async def test_already_on_changes_nothing(self):
        self.level = "debug"
        await self.d.set_enabled(True)
        self.assertTrue(self.d.enabled)
        self.assertEqual(self.calls, [])

    async def test_refused_change_does_not_restart_audio(self):
        self.fail.add("options")
        with self.assertRaises(LinkDiagnosticsError):
            await self.d.set_enabled(True)
        self.assertEqual(self.calls, [])
        self.assertFalse(self.d.enabled)

    async def test_failed_restart_is_reported(self):
        self.fail.add("restart")
        await self.d.set_enabled(True)
        await self.d._restart_task
        self.assertEqual(self.d._toast.call_args.args[1], "error")

    async def test_no_supervisor(self):
        with patch.dict(os.environ, clear=True):
            await self.d.refresh()
        self.assertIsNone(self.d.enabled)

    async def test_notices_debug_logging_switched_on_outside_the_app(self):
        self.d.RECHECK = 0.01
        task = asyncio.create_task(self.d.run())
        try:
            await self.until(lambda: self.d.enabled is False)
            self.level = "debug"
            await self.until(lambda: "follow" in self.calls)
            self.assertTrue(self.d.enabled)
        finally:
            self.stream.put_nowait(None)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def test_follows_the_log_while_on(self):
        self.d.TICK = self.d.RETRY = 0.01
        self.level = "debug"
        self.d.note_sinks({"a": "Kitchen"})
        task = asyncio.create_task(self.d.run())
        try:
            self.stream.put_nowait(POOL % 48)
            await self.until(lambda: self.d.snapshot()["bitpool"] == 48)
            self.assertEqual(self.d.snapshot()["skips"], 0)  # the old lines do not count
            self.stream.put_nowait(SKIP)
            await self.until(lambda: self.d.snapshot()["skips"] == 1)
            self.stream.put_nowait(None)  # the stream ends, and is read again
            await self.until(lambda: self.calls.count("follow") == 2)
            await self.d.set_enabled(False)
            await self.until(lambda: self.d.snapshot()["skips"] == 0)
            await self.d.set_enabled(False)
            self.assertFalse(self.d._event_bus.emit.call_args.args[1]["enabled"])
        finally:
            self.stream.put_nowait(None)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


class ApiTest(AioHTTPTestCase):

    async def get_application(self):
        self.manager = MagicMock()
        self.manager.link_diag.refresh = AsyncMock()
        self.manager.link_diag.set_enabled = AsyncMock()
        self.manager.link_diag.snapshot.return_value = {"enabled": True}
        app = web.Application()
        app.router.add_routes(create_api_routes(self.manager))
        return app

    async def test_get_and_put(self):
        resp = await self.client.get("/api/link-diagnostics")
        self.assertEqual(await resp.json(), {"enabled": True})
        resp = await self.client.put("/api/link-diagnostics", json={"enabled": True})
        self.assertEqual(resp.status, 200)
        self.manager.link_diag.set_enabled.assert_awaited_once_with(True)

    async def test_rejects_anything_but_a_boolean(self):
        for body in ({"enabled": "yes"}, {}, []):
            resp = await self.client.put("/api/link-diagnostics", json=body)
            self.assertEqual(resp.status, 400)
        self.manager.link_diag.set_enabled.assert_not_awaited()

    async def test_supervisor_failure(self):
        self.manager.link_diag.set_enabled.side_effect = LinkDiagnosticsError("x")
        resp = await self.client.put("/api/link-diagnostics", json={"enabled": True})
        self.assertEqual(resp.status, 500)


if __name__ == "__main__":
    unittest.main()
