"""Link diagnostics: how well the Bluetooth link keeps up with the audio.

PulseAudio knows, but only says so in its debug log:

- ``Skipping N us (= N bytes) in audio stream``: the link could not take the
  audio in time, so N microseconds of it were thrown away.
- ``Bitpool has changed to N``: the SBC quality in use. It drops with every
  skip and climbs back slowly while there are none.

HAOS runs PulseAudio with debug logging when the Supervisor's own log level is
``debug``, read when the audio service starts. So switching this on or off
means changing that level and restarting the audio service.

The lines do not say which speaker they are about.
"""

import asyncio
import collections
import logging
import os
import re
import time
from collections.abc import Callable

import aiohttp

logger = logging.getLogger(__name__)

_SKIP = re.compile(r"Skipping (\d+) us \(= \d+ bytes\) in audio stream")
_BITPOOL = re.compile(r"Bitpool has changed to (\d+)")
_SBC_SETUP = re.compile(r"SBC parameters: .*\bbitpool=(\d+)")
_HOSTS = ("http://supervisor", "http://172.30.32.2")


class LinkDiagnosticsError(Exception):
    """The Supervisor did not do what was asked."""


class LinkDiagnostics:
    """Switches PulseAudio's debug log on or off and reads the link state from it."""

    WINDOW = 60.0  # seconds of skips shown on the card
    LOG_EVERY = 10.0  # seconds of skips summed up in one log line
    TICK = 1.0
    RECHECK = 60.0  # seconds between looks at the Supervisor's log level
    RETRY = 5.0  # seconds before reading a log stream that ended again
    REPLAYED_LINES = 2  # old lines the Supervisor sends first; 2 is its minimum

    def __init__(self, config, event_bus, toast: Callable[[str, str], None]):
        self._config = config
        self._event_bus = event_bus
        self._toast = toast
        self.enabled: bool | None = None  # None: not known (yet)
        self._sinks: dict[str, str] = {}  # active sinks → name for the log
        self._bitpool: int | None = None
        self._bitpool_max: int | None = None
        self._skips: collections.deque[tuple[float, int]] = collections.deque()
        self._unlogged: list[int] = []
        self._unlogged_since = 0.0
        self._last_sent: dict | None = None
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self._restart_task: asyncio.Task | None = None

    # -- State --

    def snapshot(self) -> dict:
        """What the UI shows."""
        oldest = time.monotonic() - self.WINDOW
        while self._skips and self._skips[0][0] < oldest:
            self._skips.popleft()
        # Two streams' bitpools are mixed up in the log: no use to anyone
        single = len(self._sinks) == 1
        return {
            "enabled": self.enabled,
            "sinks": sorted(self._sinks),
            "bitpool": self._bitpool if single else None,
            "bitpool_max": self._bitpool_max if single else None,
            "skips": len(self._skips),
            "skipped_ms": sum(us for _, us in self._skips) // 1000,
        }

    def note_sinks(self, sinks: dict[str, str]) -> None:
        """Tell which speakers are active (sink name → speaker name)."""
        if sinks.keys() != self._sinks.keys():
            self._log_skips(now=True)  # they belong to the speakers so far
            # A stream that starts goes back to full quality without a log line
            self._bitpool = None
            self._skips.clear()
        self._sinks = dict(sinks)

    def feed(self, line: str) -> None:
        """Take in one line of PulseAudio's log."""
        if m := _SKIP.search(line):
            now = time.monotonic()
            self._skips.append((now, int(m[1])))
            if not self._unlogged:
                self._unlogged_since = now
            self._unlogged.append(int(m[1]))
        elif m := _BITPOOL.search(line):
            self._bitpool = int(m[1])
            if self._bitpool_max is not None:
                self._bitpool_max = max(self._bitpool_max, self._bitpool)
        elif m := _SBC_SETUP.search(line):
            self._bitpool_max = int(m[1])

    def _clear(self) -> None:
        self._bitpool = self._bitpool_max = None
        self._skips.clear()
        self._unlogged.clear()

    def _publish(self) -> None:
        state = self.snapshot()
        if state != self._last_sent:
            self._last_sent = state
            self._event_bus.emit("link_diagnostics", state)

    def _log_skips(self, now: bool = False) -> None:
        elapsed = time.monotonic() - self._unlogged_since
        if not self._unlogged or (elapsed < self.LOG_EVERY and not now):
            return
        state = self.snapshot()
        quality = ""
        if state["bitpool"] is not None:
            quality = f", quality now {state['bitpool']}"
            if state["bitpool_max"]:
                quality += f" of {state['bitpool_max']}"
        logger.info(
            "Link diagnostics: audio skipped %d time(s) in %d s, %.2f s lost%s (%s)",
            len(self._unlogged), max(1, round(elapsed)), sum(self._unlogged) / 1e6, quality,
            ", ".join(self._sinks.values()) or "no active speaker",
        )
        self._unlogged.clear()

    # -- Following the log --

    async def run(self) -> None:
        """Read the audio service's log whenever debug logging is on."""
        while True:
            self._wake.clear()
            await self.refresh()
            if self.enabled:
                await self._watch()
                continue
            try:
                # The level can also be changed outside the app
                await asyncio.wait_for(self._wake.wait(), self.RECHECK)
            except TimeoutError:
                pass

    async def _watch(self) -> None:
        logger.info("Link diagnostics on: reading the audio service's debug log")
        follow = asyncio.create_task(self._follow())
        checked = time.monotonic()
        ended = None
        try:
            while self.enabled:
                await asyncio.sleep(self.TICK)
                now = time.monotonic()
                if follow.done():
                    if ended is None:
                        ended = now
                        logger.debug("Audio log stream ended: %r", follow.exception())
                    elif now - ended >= self.RETRY:
                        ended = None
                        follow = asyncio.create_task(self._follow())
                if now - checked >= self.RECHECK:
                    checked = now
                    await self.refresh()
                self._log_skips()
                self._publish()
        finally:
            follow.cancel()
            await asyncio.gather(follow, return_exceptions=True)
            self._clear()
        logger.info("Link diagnostics off")
        self._publish()

    async def _follow(self) -> None:
        async with aiohttp.ClientSession() as session:
            async with await self._request(
                session, "GET", f"/audio/logs/follow?lines={self.REPLAYED_LINES}",
                accept="text/plain",
                timeout=aiohttp.ClientTimeout(total=None, sock_connect=10),
            ) as resp:
                seen = 0
                async for raw in resp.content:
                    seen += 1
                    if seen > self.REPLAYED_LINES:
                        self.feed(raw.decode("utf-8", "replace"))

    # -- Supervisor --

    async def _request(self, session, method, path, *, accept="application/json",
                       timeout=None, body=None):
        """Send a request to the Supervisor; returns the open 200 response."""
        token = os.environ.get("SUPERVISOR_TOKEN")
        if not token:
            raise LinkDiagnosticsError("Supervisor API not available")
        error = None
        for host in _HOSTS:
            try:
                resp = await session.request(
                    method, host + path, json=body,
                    headers={"Authorization": f"Bearer {token}", "Accept": accept},
                    timeout=timeout or aiohttp.ClientTimeout(total=10),
                )
            except (aiohttp.ClientError, TimeoutError) as e:
                error = repr(e)
                if isinstance(e, aiohttp.ClientConnectorError):
                    continue  # never arrived, so the other address is worth a try
                break
            if resp.status == 200:
                return resp
            error = f"HTTP {resp.status}: {(await resp.text())[:200]}"
            resp.release()
            break
        raise LinkDiagnosticsError(f"{method} {path.split('?')[0]} failed: {error}")

    async def _call(self, method: str, path: str, **kwargs) -> dict:
        async with aiohttp.ClientSession() as session:
            async with await self._request(session, method, path, **kwargs) as resp:
                return (await resp.json()).get("data") or {}

    async def _log_level(self) -> str:
        level = (await self._call("GET", "/supervisor/info")).get("logging")
        if not level:
            raise LinkDiagnosticsError("The Supervisor did not report its log level")
        return level

    async def refresh(self) -> None:
        """Look up whether debug logging is on; it can be changed outside the app."""
        try:
            enabled = await self._log_level() == "debug"
        except Exception as e:
            logger.debug("Supervisor log level unknown: %s", e)
            return  # keep what we knew
        self._set_state(enabled)

    def _set_state(self, enabled: bool) -> None:
        if enabled != self.enabled:
            self.enabled = enabled
            self._wake.set()
            self._publish()

    async def set_enabled(self, enabled: bool) -> None:
        """Change the Supervisor's log level, then restart the audio service."""
        async with self._lock:
            level = await self._log_level()
            if enabled == (level == "debug"):
                self._set_state(enabled)
                return
            if self._restart_task and not self._restart_task.done():
                raise LinkDiagnosticsError("The audio service is still restarting")
            if enabled:
                self._config.log_level_before_diag = level
                self._config.save_settings()
                new = "debug"
            else:
                new = self._config.log_level_before_diag or "info"
            await self._call("POST", "/supervisor/options", body={"logging": new})
            logger.info("Supervisor log level changed from %s to %s", level, new)
            self._set_state(enabled)
            self._restart_task = asyncio.create_task(self._restart_audio())

    async def _restart_audio(self) -> None:
        self._toast("Restarting the audio service...", "info")
        try:
            await self._call(
                "POST", "/audio/restart", timeout=aiohttp.ClientTimeout(total=120),
            )
            logger.info("Audio service restarted for link diagnostics")
        except Exception as e:
            logger.error("Audio service restart failed: %s", e)
            self._toast(
                "Could not restart the audio service. "
                "The change takes effect at its next restart.", "error",
            )

    async def stop(self) -> None:
        if self._restart_task and not self._restart_task.done():
            self._restart_task.cancel()
            await asyncio.gather(self._restart_task, return_exceptions=True)
