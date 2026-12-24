"""Auto-reconnection service with exponential backoff.

Monitors D-Bus PropertiesChanged signals for Connected=false events
and attempts to reconnect paired devices automatically.
"""

import asyncio
import logging
import random
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .manager import BluetoothAudioManager

logger = logging.getLogger(__name__)


class ReconnectService:
    """Manages automatic reconnection of disconnected Bluetooth audio devices."""

    QUICK_RETRY_DELAY = 10  # seconds — fast first attempt for transient glitches
    QUIET_POLL = 5  # seconds between checks whether audio still plays
    QUIET_TIME = 60  # seconds without audio before retrying; longer than a pause between tracks

    def __init__(self, manager: "BluetoothAudioManager"):
        self._manager = manager
        self._tasks: dict[str, asyncio.Task] = {}
        self._running = False

    async def start(self) -> None:
        """Start monitoring for disconnections."""
        self._running = True
        logger.info("Reconnect service started")

    async def stop(self) -> None:
        """Stop all reconnection attempts."""
        self._running = False
        for address, task in self._tasks.items():
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._tasks.clear()
        logger.info("Reconnect service stopped")

    def _reconnect_enabled(self) -> bool:
        """Whether reconnection may proceed right now.

        Checked before scheduling work *and* again after every sleep, so
        turning Force Reconnection off stops attempts that are already in flight
        rather than only preventing new ones.
        """
        return (
            self._running
            and self._manager.config.auto_reconnect
            and not self._manager.adapter_unusable
        )

    def handle_disconnect(self, address: str) -> None:
        """Called when a device disconnects. Schedules reconnection."""
        if not self._reconnect_enabled():
            return

        # Check if device is in our persistent store with auto_connect
        device_info = self._manager.store.get_device(address)
        if not device_info or not device_info.get("auto_connect", True):
            logger.debug("Skipping reconnect for %s (not auto-connect)", address)
            return

        if address in self._tasks and not self._tasks[address].done():
            logger.debug("Already reconnecting to %s", address)
            return

        self._tasks[address] = asyncio.create_task(self._reconnect_loop(address))

    def cancel_reconnect(self, address: str) -> None:
        """Cancel any pending reconnection for a device."""
        task = self._tasks.pop(address, None)
        if task and not task.done():
            task.cancel()

    def cancel_all(self) -> None:
        """Cancel every pending reconnection. Called when Force Reconnection is off.

        Checking the setting between attempts is not sufficient on its own:
        ``connect_device()`` may already be running, and it takes tens of
        seconds (BlueZ connect, then waiting for services and an audio sink).
        Without cancelling, the speaker is still seized well after the user
        asked us to stop.
        """
        cancelled = 0
        for task in self._tasks.values():
            if not task.done():
                task.cancel()
                cancelled += 1
        self._tasks.clear()
        if cancelled:
            logger.info("Cancelled %d in-flight reconnect attempt(s)", cancelled)
        self._manager._broadcast_status("")

    def _abandon(self, address: str) -> None:
        """Drop a reconnect task and clear its status banner.

        The UI keeps a non-empty status visible until it is sent an empty one
        (see the ``status`` handler in web/static/app.js), so a loop that exits
        without clearing leaves a spinner claiming a reconnect is still pending.
        Only clear when nothing else is retrying, or we would hide another
        device's live status.
        """
        self._tasks.pop(address, None)
        if not any(not t.done() for t in self._tasks.values()):
            self._manager._broadcast_status("")

    async def reconnect_all(self) -> None:
        """Attempt to reconnect all auto-connect devices (called on startup).

        Honours the Force Reconnection setting.  Without this guard the add-on
        seized every stored device on startup even with the toggle off, so a
        restart or host reboot would take back a speaker the user had
        deliberately left free for another source (#281).
        """
        if not self._reconnect_enabled():
            logger.info(
                "Force Reconnection is off — not reconnecting stored devices at startup"
            )
            return

        devices = self._manager.store.auto_connect_devices
        if not devices:
            return

        logger.info("Attempting to reconnect %d stored device(s)...", len(devices))
        for device_info in devices:
            address = device_info["address"]
            self._tasks[address] = asyncio.create_task(
                self._reconnect_loop(address)
            )

    async def _is_back(self, address: str) -> bool:
        """Whether the speaker has connected by itself and has its sink."""
        device = self._manager.managed_devices.get(address)
        try:
            if not device or not await device.is_connected():
                return False
            mac = address.replace(":", "_")
            return any(mac in name for name in self._manager.sink_names)
        except Exception as e:
            logger.debug("Connection check failed for %s: %s", address, e)
            return False

    def _recently_played(self) -> bool:
        return time.monotonic() - self._manager.last_played_at < self.QUIET_TIME

    async def _wait_while_playing(self, address: str) -> None:
        """Hold a retry back while a speaker is playing.

        Calling a speaker that is off keeps the radio busy for some 45 s (page
        timeout, then BlueZ falls back to LE), which makes the playing one drop
        out.  Most speakers connect by themselves when switched on, and BlueZ
        reports that without any calling.
        """
        if not self._recently_played():
            return
        logger.info("Reconnect to %s: waiting until playback stops", address)
        self._manager._broadcast_status("")
        while self._recently_played() and self._reconnect_enabled():
            await asyncio.sleep(self.QUIET_POLL)
            if await self._is_back(address):
                return

    async def _reconnect_loop(self, address: str) -> None:
        """Attempt reconnection with exponential backoff and jitter."""
        # Check if already connected (e.g. device persisted across app restart)
        device = self._manager.managed_devices.get(address)
        if device:
            try:
                if await device.is_connected():
                    logger.info("Device %s already connected, skipping reconnect", address)
                    self._tasks.pop(address, None)
                    return
            except Exception as e:
                logger.debug("is_connected check failed for %s: %s", address, e)

        # Quick first attempt — handles transient glitches (e.g. AVRCP bugs)
        logger.info(
            "Quick reconnect to %s in %ds...", address, self.QUICK_RETRY_DELAY
        )
        self._manager._broadcast_status(
            f"Quick reconnect to {address} in {self.QUICK_RETRY_DELAY}s..."
        )
        await asyncio.sleep(self.QUICK_RETRY_DELAY)

        if not self._reconnect_enabled():
            self._abandon(address)
            return

        try:
            success = await self._manager.connect_device(
                address, _from_reconnect=True
            )
            if success:
                logger.info("Quick reconnect to %s succeeded", address)
                self._manager._broadcast_status(f"Reconnected to {address}")
                self._tasks.pop(address, None)
                return
            logger.info(
                "Quick reconnect to %s failed (no sink) — falling back to backoff",
                address,
            )
        except Exception as e:  # e.g. InterfaceNotFoundError is no DBusError; must not end the loop
            logger.info(
                "Quick reconnect to %s failed: %s — falling back to backoff",
                address, e,
            )

        interval = self._manager.config.reconnect_interval_seconds
        max_backoff = self._manager.config.reconnect_max_backoff_seconds
        attempt = 0

        while self._reconnect_enabled():
            wait = min(interval * (2 ** attempt), max_backoff)
            jitter = random.uniform(0, wait * 0.1)
            total_wait = wait + jitter

            logger.info(
                "Reconnect to %s: attempt %d in %.0fs",
                address, attempt + 1, total_wait,
            )
            self._manager._broadcast_status(
                f"Reconnecting to {address} in {int(total_wait)}s "
                f"(attempt {attempt + 1})..."
            )
            await asyncio.sleep(total_wait)
            await self._wait_while_playing(address)

            if not self._reconnect_enabled():
                self._abandon(address)
                return
            if await self._is_back(address):
                logger.info("%s connected by itself, no more retries needed", address)
                self._abandon(address)
                return

            try:
                success = await self._manager.connect_device(
                    address, _from_reconnect=True
                )
                if success:
                    logger.info(
                        "Reconnected to %s after %d attempt(s)", address, attempt + 1
                    )
                    self._manager._broadcast_status(
                        f"Reconnected to {address}"
                    )
                    self._tasks.pop(address, None)
                    return
            except Exception as e:  # e.g. InterfaceNotFoundError is no DBusError; must not end the loop
                logger.warning(
                    "Reconnect attempt %d for %s failed: %s",
                    attempt + 1, address, e,
                )
                self._manager._broadcast_status(
                    f"Reconnect attempt {attempt + 1} for {address} failed"
                )

            attempt += 1

        # Loop condition went false (service stopped, or Force Reconnection off).
        self._abandon(address)
