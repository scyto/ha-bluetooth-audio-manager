"""PulseAudio sink management for Bluetooth A2DP devices.

When BlueZ connects an A2DP device, PulseAudio's module-bluez5-discover
(running in hassio_audio) automatically creates a sink named like:
    bluez_sink.XX_XX_XX_XX_XX_XX.a2dp_sink
"""

import asyncio
import contextlib
import logging
import os
from collections.abc import Awaitable, Callable

import pulsectl
from pulsectl_asyncio import PulseAsync

from .keepalive import CLIENT_NAME as KEEPALIVE_CLIENT

logger = logging.getLogger(__name__)

PA_SINK_FLAT_VOLUME = 0x40  # pa_sink_flags_t; not in pulsectl

# Known PulseAudio server addresses in HAOS (tried in order).
# The Supervisor mounts the audio socket at /run/audio/ when audio: true.
_FALLBACK_SERVERS = [
    "unix:/run/audio/pulse.sock",
    "unix:/run/audio/native",
]

# Regex for parsing "pactl list sinks" sample spec line,
# e.g. "s16le 2ch 48000Hz"
_SPEC_SUFFIX_HZ = "Hz"
_SPEC_SUFFIX_CH = "ch"


@contextlib.contextmanager
def _capture_stderr():
    """Capture stderr from libpulse and re-emit at debug level.

    libpulse prints 'lock: Permission denied' to stderr during connect —
    harmless but noisy at the default log level.
    """
    r_fd, w_fd = os.pipe()
    old_stderr = os.dup(2)
    os.dup2(w_fd, 2)
    try:
        yield
    finally:
        os.dup2(old_stderr, 2)
        os.close(old_stderr)
        os.close(w_fd)
        captured = os.read(r_fd, 4096).decode(errors="replace").strip()
        os.close(r_fd)
        if captured:
            logger.debug("libpulse stderr: %s", captured)


PACTL_TIMEOUT = 10.0  # seconds one pactl call may take
CONNECT_TIMEOUT = 10.0  # seconds one attempt to connect to PulseAudio may take


async def run_pactl(*args: str) -> tuple[int | None, bytes, bytes]:
    """Run ``pactl``; returns ``(returncode, stdout, stderr)``.

    ``returncode`` is None if it was killed after PACTL_TIMEOUT: with a
    PulseAudio that accepts connections but never answers, it would
    otherwise block the caller for good.
    """
    proc = await asyncio.create_subprocess_exec(
        "pactl", *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), PACTL_TIMEOUT)
        return proc.returncode, stdout, stderr
    except asyncio.TimeoutError:
        logger.warning("pactl %s gave no answer in %d s", " ".join(args), PACTL_TIMEOUT)
        return None, b"", b""
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()


def sink_state_name(state) -> str:
    """Plain state name ("running", "idle", "suspended") of a pulsectl sink.

    pulsectl's EnumValue has no ``.name``: ``getattr(state, "name", str(state))``
    yields ``"<EnumValue sink/source-state=running>"``, which never equals
    ``"running"``.  That silently disabled every running/idle callback.
    """
    for attr in ("_value", "name"):
        value = getattr(state, attr, None)
        if isinstance(value, str) and value:
            return value
    raw = str(state)
    return raw.split("=")[-1].rstrip(">") if "=" in raw else raw


class PulseAudioManager:
    """Manages PulseAudio sinks for Bluetooth audio devices."""

    def __init__(self):
        self._pulse: PulseAsync | None = None
        self._server: str | None = None  # resolved PA server address
        self._subscribe_task: asyncio.Task | None = None
        self._volume_callback = None
        self._state_callback = None
        self._idle_callback = None
        # stream index → monotonic times we moved it back to its own sink (#318)
        self._pin_history: dict[int, list[float]] = {}
        # stream indexes already bound to their speaker's sink (stream-restore)
        self._bound_streams: set[int] = set()
        self._stream_moved_callback: Callable[[str], None] | None = None
        # Optional fallback for _stream_owner(): proplist → speaker MAC
        self._stream_owner_resolver: Callable[[dict], str | None] | None = None
        # Cached `pactl list sinks` sample specs (see list_bt_sinks)
        self._spec_cache: dict[str, dict] = {}
        self._spec_sink_index: dict[str, int] = {}  # sink name → index its spec was read for
        self._spec_failed_at: float | None = None
        self._reconnect_lock = asyncio.Lock()
        self._suspended: set[str] = set()  # names of sinks suspend_sink() suspended

    @property
    def connected(self) -> bool:
        """False once PulseAudio has exited; only reconnect() changes that."""
        return self._pulse is not None and self._pulse.connected

    def drop_connection(self) -> None:
        """Close the main connection; calls waiting on it fail right away.

        This is how to end a call that gets no answer.  Cancelling it would
        free the callback that libpulse still runs if the answer comes late.
        """
        if self._pulse:
            with contextlib.suppress(Exception):
                self._pulse.close()
            self._pulse = None

    async def connect(self) -> None:
        """Connect to the PulseAudio server.

        Tries PULSE_SERVER env var first, then known HAOS socket paths.
        """
        # If PULSE_SERVER is set, try it directly
        if os.environ.get("PULSE_SERVER"):
            self._pulse = PulseAsync("bt-audio-manager")
            try:
                with _capture_stderr():
                    await self._pulse.connect(timeout=CONNECT_TIMEOUT)
            except Exception:
                self.drop_connection()
                raise
            self._server = os.environ["PULSE_SERVER"]
            logger.info(
                "Connected to PulseAudio via PULSE_SERVER=%s",
                self._server,
            )
            return

        # PULSE_SERVER not set — probe known HAOS audio socket paths
        for server in _FALLBACK_SERVERS:
            try:
                os.environ["PULSE_SERVER"] = server
                self._pulse = PulseAsync("bt-audio-manager")
                with _capture_stderr():
                    await self._pulse.connect(timeout=CONNECT_TIMEOUT)
                self._server = server
                logger.info("Connected to PulseAudio via %s", server)
                return
            except Exception:
                logger.debug("PulseAudio not available at %s", server)
                self.drop_connection()

        # None worked — clean up and raise
        os.environ.pop("PULSE_SERVER", None)
        raise ConnectionError(
            "PulseAudio not reachable at any known address. "
            "Check that 'audio: true' is set in config.yaml and "
            "the HA audio service is running."
        )

    async def disconnect(self) -> None:
        """Disconnect from PulseAudio."""
        await self.stop_event_monitor()
        if self._pulse:
            self._pulse.close()
            self._pulse = None

    async def reconnect(self, retries: int = 10, delay: float = 2.0) -> None:
        """Reconnect to PulseAudio after the audio service restarts.

        Closes the old connection and retries until PA is back.
        The event monitor is restarted automatically on success.
        """
        async with self._reconnect_lock:
            if self.connected:
                return  # another caller was faster
            self.drop_connection()
            # A restarted PulseAudio numbers sinks and streams from scratch
            self._spec_sink_index.clear()
            self._spec_failed_at = None
            self._pin_history.clear()
            self._bound_streams.clear()
            self._suspended.clear()

            for attempt in range(1, retries + 1):
                try:
                    # No _capture_stderr(): the event monitor reconnects at the
                    # same time, and two overlapping captures block each other.
                    self._pulse = PulseAsync("bt-audio-manager")
                    await self._pulse.connect(timeout=CONNECT_TIMEOUT)
                    logger.info("Reconnected to PulseAudio (attempt %d)", attempt)
                    await self.start_event_monitor()
                    return
                except Exception as e:
                    logger.debug("PulseAudio reconnect failed: %r", e)
                    self.drop_connection()
                    if attempt < retries:
                        await asyncio.sleep(delay)

            raise ConnectionError("PulseAudio not reachable")

    def on_volume_change(self, callback) -> None:
        """Register a callback for Bluetooth sink volume changes.

        Callback signature: ``callback(sink_name: str, volume: int, mute: bool)``
        """
        self._volume_callback = callback

    def on_sink_state_change(self, callback) -> None:
        """Register a callback for Bluetooth sink state transitions to 'running'.

        Fires when a BT sink transitions to 'running' (audio actively flowing).
        Callback signature: ``callback(sink_name: str)``
        """
        self._state_callback = callback

    def on_sink_idle(self, callback) -> None:
        """Register a callback for Bluetooth sink state transitions to 'idle'.

        Fires when a BT sink transitions from 'running' to 'idle' or 'suspended'
        (audio stopped flowing).
        Callback signature: ``callback(sink_name: str)``
        """
        self._idle_callback = callback

    async def start_event_monitor(self) -> None:
        """Subscribe to PulseAudio sink events via pulsectl_asyncio.

        Uses a dedicated second PulseAsync connection (the primary one
        can't be shared because ``subscribe_events`` blocks it).
        Detects AVRCP Absolute Volume changes on Bluetooth sinks.
        """
        if self._subscribe_task and not self._subscribe_task.done():
            return
        self._subscribe_task = asyncio.create_task(self._event_monitor_loop())

    async def stop_event_monitor(self) -> None:
        """Cancel the PulseAudio event subscription task."""
        if self._subscribe_task and not self._subscribe_task.done():
            self._subscribe_task.cancel()
            try:
                await self._subscribe_task
            except asyncio.CancelledError:
                pass
            self._subscribe_task = None

    async def _event_monitor_loop(self) -> None:
        """Subscribe to sink events and log Bluetooth volume changes.

        Auto-restarts with exponential backoff if the PA connection drops
        (e.g. after a module-bluez5-discover reload).
        """
        retry_delay = 2
        bt_sink_states: dict[str, str] = {}
        while True:
            try:
                _pe = PulseAsync("bt-audio-events")
                try:
                    with _capture_stderr():
                        await _pe.connect(timeout=CONNECT_TIMEOUT)
                    retry_delay = 2  # reset on successful connection
                    logger.info("PA event subscription started (sink and sink-input events)")
                    async for event in _pe.subscribe_events("sink", "sink_input", "server"):
                        if event.facility == "sink" and event.t == "change" and self._pulse:
                            try:
                                sink = await self._pulse.sink_info(event.index)
                                if "bluez" in sink.name.lower():
                                    vol = round(sink.volume.value_flat * 100)
                                    state_name = sink_state_name(sink.state)
                                    logger.info(
                                        "PA sink volume change: %s vol=%d%% mute=%s state=%s",
                                        sink.name, vol, sink.mute, state_name,
                                    )
                                    if self._volume_callback:
                                        self._volume_callback(sink.name, vol, sink.mute)
                                    # Detect state transitions
                                    prev_state = bt_sink_states.get(sink.name)
                                    bt_sink_states[sink.name] = state_name
                                    if state_name == "running" and prev_state != "running":
                                        logger.info("BT sink %s → running (was %s)", sink.name, prev_state)
                                        if self._state_callback:
                                            self._state_callback(sink.name)
                                    elif state_name != "running" and prev_state == "running":
                                        logger.info("BT sink %s → %s (was running)", sink.name, state_name)
                                        if self._idle_callback:
                                            self._idle_callback(sink.name)
                            except Exception as e:
                                logger.debug("PA event handler error: %s", e)
                        elif event.facility == "sink" and event.t in ("new", "remove"):
                            logger.info("PA sink %s: index=%d", event.t, event.index)
                            if event.t == "new":
                                # A speaker's sink (re)appeared: a stream that
                                # strayed while it was gone can go home now.
                                await self._pin_all_mpd_streams()
                        elif event.facility == "sink_input" and event.t in ("new", "change"):
                            if event.t == "new":
                                await self._normalize_new_mpd_stream(event.index)
                            await self._wake_sink_for_stream(event.index)
                            # Moves show up as "change" — catch streams that
                            # PulseAudio moved onto another speaker (#318).
                            await self._pin_mpd_stream(event.index)
                        elif event.facility == "sink_input" and event.t == "remove":
                            self._pin_history.pop(event.index, None)
                            self._bound_streams.discard(event.index)
                finally:
                    _pe.close()
            except asyncio.CancelledError:
                return  # clean shutdown
            except Exception as e:
                logger.warning(
                    "PA event subscription error: %s — restarting in %ds", e, retry_delay,
                )
                try:
                    await asyncio.sleep(retry_delay)
                except asyncio.CancelledError:
                    return
                retry_delay = min(retry_delay * 2, 30)

    SPEC_RETRY_AFTER_FAILURE = 300.0  # seconds

    async def _cached_sample_specs(self, bt_sinks: dict[str, int]) -> dict[str, dict]:
        """Sample specs, running ``pactl list sinks`` only when a sink is new.

        *bt_sinks* maps Bluetooth sink name to PulseAudio sink index.

        list_bt_sinks() runs every 5 s (sink poll) plus on every API/UI read,
        and running pactl while audio plays was reported to cause a short
        dropout (#319).  A sink's sample spec is fixed for its lifetime, and
        a recreated sink gets a new index, so there is no periodic re-read.
        If pactl fails, wait SPEC_RETRY_AFTER_FAILURE before trying again.
        """
        if all(
            name in self._spec_cache and self._spec_sink_index.get(name) == index
            for name, index in bt_sinks.items()
        ):
            return self._spec_cache
        now = asyncio.get_running_loop().time()
        if (
            self._spec_failed_at is not None
            and now - self._spec_failed_at < self.SPEC_RETRY_AFTER_FAILURE
        ):
            return self._spec_cache
        specs = await self._pactl_sample_specs()
        if not specs:
            self._spec_failed_at = now
            return self._spec_cache
        self._spec_failed_at = None
        self._spec_cache = specs
        # Only sinks pactl reported: one created after sink_list() ran is
        # picked up on the next call.
        self._spec_sink_index = {n: i for n, i in bt_sinks.items() if n in specs}
        return self._spec_cache

    async def _pactl_sample_specs(self) -> dict[str, dict]:
        """Parse sample specs from ``pactl list sinks``.

        pulsectl's ctypes wrapper returns garbage for the sample_spec
        struct on bluez sinks (struct alignment / wire-protocol mismatch),
        so we shell out to pactl which deserializes correctly.

        Returns a dict keyed by sink name, e.g.
        ``{"bluez_sink.XX.a2dp_sink": {"format": "s16le", "rate": 48000, "channels": 2}}``
        """
        try:
            returncode, stdout, _ = await run_pactl("list", "sinks")
            if returncode != 0:
                return {}
        except (FileNotFoundError, OSError) as exc:
            logger.debug("pactl not available: %s", exc)
            return {}

        specs: dict[str, dict] = {}
        current_name: str | None = None
        for line in stdout.decode(errors="replace").splitlines():
            stripped = line.strip()
            if stripped.startswith("Name:"):
                current_name = stripped.split(":", 1)[1].strip()
            elif stripped.startswith("Sample Specification:") and current_name:
                # e.g. "s16le 2ch 48000Hz"
                spec_str = stripped.split(":", 1)[1].strip()
                fmt = None
                rate = None
                channels = None
                for part in spec_str.split():
                    if part.endswith(_SPEC_SUFFIX_HZ):
                        try:
                            rate = int(part[: -len(_SPEC_SUFFIX_HZ)])
                        except ValueError:
                            pass
                    elif part.endswith(_SPEC_SUFFIX_CH):
                        try:
                            channels = int(part[: -len(_SPEC_SUFFIX_CH)])
                        except ValueError:
                            pass
                    else:
                        fmt = part
                specs[current_name] = {
                    "format": fmt,
                    "rate": rate,
                    "channels": channels,
                }
        return specs

    async def list_bt_sinks(self) -> list[dict]:
        """List all Bluetooth A2DP sinks currently available."""
        sinks = await self._pulse.sink_list()
        sample_specs = await self._cached_sample_specs(
            {s.name: s.index for s in sinks if "bluez" in s.name.lower()}
        )
        bt_sinks = []
        for sink in sinks:
            if "bluez" in sink.name.lower():
                state_name = sink_state_name(sink.state)

                # Sample spec from pactl (reliable) instead of pulsectl ctypes
                spec = sample_specs.get(sink.name, {})

                bt_sinks.append(
                    {
                        "name": sink.name,
                        "description": sink.description,
                        "state": state_name,
                        "volume": round(sink.volume.value_flat * 100),
                        "mute": sink.mute,
                        "sample_rate": spec.get("rate"),
                        "channels": spec.get("channels"),
                        "format": spec.get("format"),
                    }
                )
        return bt_sinks

    async def only_keepalive_plays(self, sink_name: str) -> bool:
        """Whether nothing but the app's inaudible keep-alive plays on a sink."""
        sink = await self._pulse.get_sink_by_name(sink_name)
        return all(
            stream.corked or stream.proplist.get("application.name") == KEEPALIVE_CLIENT
            for stream in await self._pulse.sink_input_list()
            if stream.sink == sink.index
        )

    async def wait_for_bt_sink(
        self,
        address: str,
        timeout: float = 15.0,
        connected_check: Callable[[], Awaitable[bool]] | None = None,
    ) -> str | None:
        """Wait for PulseAudio to register a Bluetooth sink for a given address.

        Matches both A2DP (``bluez_sink.XX.a2dp_sink``) and HFP
        (``bluez_sink.XX.headset_head_unit``) sinks.

        If *connected_check* is provided, it is awaited each iteration to
        bail out early when the device disconnects mid-wait.
        """
        addr_underscored = address.replace(":", "_")
        expected_pattern = f"bluez_sink.{addr_underscored}"

        deadline = asyncio.get_event_loop().time() + timeout
        while asyncio.get_event_loop().time() < deadline:
            sinks = await self._pulse.sink_list()
            for sink in sinks:
                if expected_pattern in sink.name:
                    logger.info("BT sink ready: %s", sink.name)
                    return sink.name
            if connected_check and not await connected_check():
                logger.warning(
                    "Device %s disconnected while waiting for BT sink", address
                )
                return None
            await asyncio.sleep(1.0)

        logger.warning(
            "BT sink for %s did not appear within %ss", address, timeout
        )
        return None

    async def set_default_sink(self, sink_name: str) -> None:
        """Set a specific sink as the PulseAudio default output."""
        await self._pulse.sink_default_set(sink_name)
        logger.info("Default audio output set to %s", sink_name)

    async def activate_bt_card_profile(self, address: str, profile: str = "a2dp") -> bool:
        """Activate a Bluetooth PA card profile for a specific device.

        Uses pulsectl's native PA protocol (same authenticated connection)
        instead of shelling out to ``pactl``.

        Args:
            address: Bluetooth MAC address.
            profile: ``"a2dp"`` for stereo music, ``"hfp"`` for mono + mic.

        Returns True if the profile was activated successfully.
        """
        card_name = "bluez_card." + address.replace(":", "_")

        if profile == "hfp":
            # PA native HFP backend (HAOS default) uses "handsfree_head_unit";
            # oFono backend uses "headset_head_unit"; PipeWire may use either
            # with hyphens or underscores.
            candidates = [
                "handsfree_head_unit", "handsfree-head-unit",
                "headset_head_unit", "headset-head-unit",
            ]
        else:
            # A2DP: PA uses "a2dp_sink", older may use "a2dp-sink"
            candidates = ["a2dp_sink", "a2dp-sink"]

        try:
            cards = await self._pulse.card_list()
            card = None
            for c in cards:
                if c.name == card_name:
                    card = c
                    break

            if card is None:
                logger.warning("PA card %s not found", card_name)
                return False

            # Build lookup of available profiles on this card
            profile_map = {p.name: p for p in card.profile_list}

            # Try each candidate profile name
            for pa_profile in candidates:
                if pa_profile not in profile_map:
                    continue

                p = profile_map[pa_profile]
                avail = getattr(p, "available", None)
                if avail is not None and avail == 0:
                    # available=0 means "no" in PA's enum
                    logger.warning(
                        "PA card %s profile %s exists but available=no — "
                        "HFP RFCOMM transport not connected",
                        card_name, pa_profile,
                    )
                    # Still try — PA may accept it anyway
                try:
                    await self._pulse.card_profile_set(card, p)
                    logger.info("PA card profile set: %s -> %s", card_name, pa_profile)
                    return True
                except Exception as exc:
                    logger.warning(
                        "card_profile_set %s %s failed: %s: %s",
                        card_name, pa_profile, type(exc).__name__, str(exc) or "(no detail)",
                    )
                    break  # correct profile found, activation failed

            # Log diagnostics on failure
            avail_info = [
                f"{p.name} (available: {'yes' if getattr(p, 'available', 1) else 'no'})"
                for p in card.profile_list
            ]
            if profile == "hfp":
                logger.warning(
                    "PA card %s HFP profile activation failed — profiles: %s",
                    card_name, avail_info,
                )
            else:
                # A2DP: try cycling off → target
                logger.info("Cycling PA card profile for %s (off -> %s)...", card_name, profile)
                off_profile = profile_map.get("off")
                if off_profile:
                    try:
                        await self._pulse.card_profile_set(card, off_profile)
                    except Exception:
                        pass
                    await asyncio.sleep(1)
                    # Re-fetch card (profile list may have changed)
                    cards = await self._pulse.card_list()
                    for c in cards:
                        if c.name == card_name:
                            card = c
                            break
                    profile_map = {p.name: p for p in card.profile_list}
                    for pa_profile in candidates:
                        if pa_profile in profile_map:
                            try:
                                await self._pulse.card_profile_set(card, profile_map[pa_profile])
                                logger.info("PA card profile cycled: %s -> %s", card_name, pa_profile)
                                return True
                            except Exception:
                                pass
                logger.warning("PA card %s profile activation failed", card_name)
            return False
        except Exception as exc:
            logger.warning("PA card profile operation failed: %s", exc)
            return False

    async def get_sink_for_address(self, address: str) -> str | None:
        """Get the current sink name for a Bluetooth address, if it exists."""
        addr_underscored = address.replace(":", "_")
        pattern = f"bluez_sink.{addr_underscored}"
        sinks = await self._pulse.sink_list()
        for sink in sinks:
            if pattern in sink.name:
                return sink.name
        return None

    async def get_sink_volume(self, sink_name: str) -> tuple[int, str] | None:
        """Get (volume_pct, state_name) for a specific sink.

        Returns None if the sink is not found.
        """
        try:
            sinks = await self._pulse.sink_list()
            for sink in sinks:
                if sink.name == sink_name:
                    vol = round(sink.volume.value_flat * 100)
                    return (vol, sink_state_name(sink.state))
        except Exception as e:
            logger.debug("get_sink_volume(%s) failed: %s", sink_name, e)
        return None

    async def suspend_sink(self, sink_name: str) -> bool:
        """Suspend a sink to release the A2DP transport.

        PulseAudio does not end this when something plays, unlike its own
        suspend-on-idle: see _wake_sink_for_stream().
        """
        if not self._pulse:
            return False
        try:
            sinks = await self._pulse.sink_list()
            for sink in sinks:
                if sink.name == sink_name:
                    self._suspended.add(sink_name)
                    await self._pulse.sink_suspend(sink.index, suspend=True)
                    # A stream that started just before sends no more events
                    if any(
                        i.sink == sink.index and not i.corked
                        for i in await self._pulse.sink_input_list()
                    ):
                        await self.resume_sink(sink_name)
                        return False
                    logger.info("Suspended PA sink: %s", sink_name)
                    return True
            logger.warning("Sink not found for suspend: %s", sink_name)
        except Exception as e:
            logger.warning("Failed to suspend sink %s: %s", sink_name, e)
        return False

    async def resume_sink(self, sink_name: str) -> bool:
        """Resume a previously suspended sink."""
        if not self._pulse:
            return False
        try:
            sinks = await self._pulse.sink_list()
            for sink in sinks:
                if sink.name == sink_name:
                    await self._pulse.sink_suspend(sink.index, suspend=False)
                    self._suspended.discard(sink_name)
                    logger.info("Resumed PA sink: %s", sink_name)
                    return True
            logger.warning("Sink not found for resume: %s", sink_name)
        except Exception as e:
            logger.warning("Failed to resume sink %s: %s", sink_name, e)
        return False

    async def _wake_sink_for_stream(self, stream_index: int) -> None:
        """Resume a sink we suspended once a stream wants to play on it."""
        if not self._suspended or not self._pulse:
            return
        try:
            stream = await self._pulse.sink_input_info(stream_index)
            if stream.corked:  # paused
                return
            sink = await self._pulse.sink_info(stream.sink)
        except Exception as e:
            logger.debug("Could not look up stream %d: %s", stream_index, e)
            return
        await self.wake_sink(sink.name)

    async def wake_sink(self, sink_name: str) -> bool:
        """Resume a sink if it was suspend_sink() that suspended it."""
        return sink_name in self._suspended and await self.resume_sink(sink_name)

    # -- Keep each MPD stream on its own speaker (#318) --------------------
    #
    # Every MPD instance is configured with its own speaker's sink, but
    # PulseAudio can still move a running stream elsewhere — typically when
    # another Bluetooth speaker (re)connects and the new sink is made the
    # default, which drags the running streams along.  The result is two
    # stations mixed on one speaker while HA shows both as playing
    # correctly.  Each of our MPD streams carries its owner's MAC in
    # module-stream-restore.id (see MPDManager._daemon_env), so a stream on
    # the wrong sink can be recognised and moved straight back.
    #
    # Moving back is only the safety net.  A sink that a client names when it
    # opens a stream does not become the stream's *preferred* sink, so a
    # stream on the default sink follows every default change.  Writing the
    # stream's module-stream-restore entry with its own sink as device, and
    # applying it immediately, sets the preferred sink, and the stream then
    # stays put (see _bind_stream).

    MPD_STREAM_ID_PREFIX = "bt-audio-manager:"
    PIN_MAX_MOVES = 3  # moves per stream within PIN_WINDOW before giving up
    PIN_WINDOW = 60.0

    def on_stream_moved_back(self, callback: Callable[[str], None]) -> None:
        """``callback(address)`` after that speaker's MPD stream was moved back."""
        self._stream_moved_callback = callback

    def set_stream_owner_resolver(self, resolver: Callable[[dict], str | None]) -> None:
        """Fallback used when a stream carries no module-stream-restore.id."""
        self._stream_owner_resolver = resolver

    def _stream_owner(self, proplist) -> str | None:
        """MAC of the speaker an MPD stream belongs to, or None if not ours."""
        if not proplist:
            return None
        try:
            stream_id = proplist.get("module-stream-restore.id", "")
        except AttributeError:
            return None
        if isinstance(stream_id, str) and stream_id.startswith(self.MPD_STREAM_ID_PREFIX):
            return stream_id[len(self.MPD_STREAM_ID_PREFIX):].upper() or None
        if self._stream_owner_resolver:
            try:
                owner = self._stream_owner_resolver(proplist)
            except Exception:
                return None
            return owner.upper() if owner else None
        return None

    async def _pin_mpd_stream(self, stream_index: int) -> bool:
        """Move one MPD stream back to its own speaker's sink if it strayed."""
        if not self._pulse:
            return False
        try:
            stream = await self._pulse.sink_input_info(stream_index)
            return await self._pin_stream(stream)
        except Exception as e:
            logger.debug("MPD stream pin check failed for %d: %s", stream_index, e)
            return False

    async def _pin_all_mpd_streams(self) -> int:
        """Check every stream; returns how many were moved back."""
        if not self._pulse:
            return 0
        moved = 0
        try:
            for stream in await self._pulse.sink_input_list():
                try:
                    if await self._pin_stream(stream):
                        moved += 1
                except Exception as e:
                    logger.debug("MPD stream pin check failed: %s", e)
        except Exception as e:
            logger.debug("Listing sink inputs failed: %s", e)
        return moved

    async def _pin_stream(self, stream) -> bool:
        address = self._stream_owner(getattr(stream, "proplist", None))
        if not address:
            return False
        own_prefix = f"bluez_sink.{address.replace(':', '_')}."
        current = await self._pulse.sink_info(stream.sink)
        if current.name.upper().startswith(own_prefix.upper()):
            await self._bind_stream(stream, address, current.name)
            return False
        target = next(
            (s for s in await self._pulse.sink_list()
             if s.name.upper().startswith(own_prefix.upper())),
            None,
        )
        if target is None:
            # Our speaker is gone; nothing to move to.  When its sink comes
            # back the "new sink" event re-checks every stream.
            logger.info(
                "MPD stream for %s is on %s while its own speaker has no sink",
                address, current.name,
            )
            return False

        now = asyncio.get_running_loop().time()
        history = [t for t in self._pin_history.get(stream.index, []) if now - t < self.PIN_WINDOW]
        if len(history) >= self.PIN_MAX_MOVES:
            if len(history) == self.PIN_MAX_MOVES:
                logger.error(
                    "MPD stream for %s keeps being moved to %s — giving up after "
                    "%d corrections in %ds (something else is moving it)",
                    address, current.name, self.PIN_MAX_MOVES, int(self.PIN_WINDOW),
                )
                history.append(now)  # log once per window
                self._pin_history[stream.index] = history
            return False
        history.append(now)
        self._pin_history[stream.index] = history

        await self._pulse.sink_input_move(stream.index, target.index)
        logger.warning(
            "MPD stream for %s was playing on %s — moved back to %s",
            address, current.name, target.name,
        )
        await self._bind_stream(stream, address, target.name)
        if self._stream_moved_callback:
            try:
                self._stream_moved_callback(address)
            except Exception as e:
                logger.debug("Stream-moved callback failed for %s: %s", address, e)
        return True

    async def _bind_stream(self, stream, address: str, sink_name: str) -> bool:
        """Make *sink_name* the MPD stream's preferred sink (once per stream)."""
        if stream.index in self._bound_streams:
            return False
        # Marked first: a failure is not retried on every "change" event.
        self._bound_streams.add(stream.index)
        name = stream.proplist.get("module-stream-restore.id")
        if not name:
            return False  # recognised by PID only; it has no entry of its own
        try:
            entry = next(
                (e for e in await self._pulse.stream_restore_read() if e.name == name),
                None,
            )
            if entry is None:
                entry = pulsectl.PulseExtStreamRestoreInfo(
                    name, volume=list(stream.volume.values),
                    channel_list=stream.channel_list, mute=bool(stream.mute),
                    device=sink_name,
                )
            else:
                entry.device = sink_name
            # "replace": "merge" leaves an existing entry untouched
            await self._pulse.stream_restore_write(
                entry, mode="replace", apply_immediately=True,
            )
        except Exception as e:
            logger.info("Could not bind the MPD stream for %s to %s: %s", address, sink_name, e)
            return False
        logger.info("MPD stream for %s bound to %s", address, sink_name)
        return True

    async def _normalize_new_mpd_stream(self, stream_index: int) -> bool:
        """Set a newly-created MPD stream to full volume on a Bluetooth sink.

        MPD uses a software mixer, so its PulseAudio stream must stay at full
        volume. PulseAudio's ``module-stream-restore`` can otherwise restore
        a stale per-role volume for ``media.role=music`` when the stream is
        created, causing attenuation that MPD and Home Assistant cannot see.
        """
        if not self._pulse:
            return False
        try:
            stream = await self._pulse.sink_input_info(stream_index)
            props = getattr(stream, "proplist", {})
            if (
                props.get("application.name") != "Music Player Daemon"
                or props.get("application.process.binary") != "mpd"
            ):
                return False
            sink = await self._pulse.sink_info(stream.sink)
            if not sink.name.lower().startswith("bluez_sink."):
                return False
            # Where PulseAudio uses "flat volumes" (HAOS does, for speakers
            # without their own volume control), a stream louder than the sink
            # raises the sink to its level.  Full volume is then the sink's.
            flat = sink.flags & PA_SINK_FLAT_VOLUME
            volume = sink.volume.value_flat if flat else 1.0
            await self._pulse.volume_set_all_chans(stream, volume)
            logger.info("MPD stream volume set to %d%% on %s", round(volume * 100), sink.name)
            return True
        except Exception as e:
            logger.debug("Failed to normalize new MPD stream %d: %s", stream_index, e)
        return False

    async def set_sink_volume(self, sink_name: str, volume_pct: int) -> bool:
        """Set PulseAudio sink volume (0-100%).

        Uses ``pactl set-sink-volume`` which propagates to AVRCP Absolute
        Volume on Bluetooth sinks — changing the speaker's hardware level.

        Returns True if the command succeeded.
        """
        vol_str = f"{max(0, min(100, volume_pct))}%"
        try:
            returncode, _, stderr = await run_pactl("set-sink-volume", sink_name, vol_str)
            if returncode == 0:
                logger.info("PA sink volume set: %s → %s", sink_name, vol_str)
                return True
            logger.warning(
                "pactl set-sink-volume %s %s failed: %s",
                sink_name, vol_str, stderr.decode(errors="replace").strip(),
            )
            return False
        except (FileNotFoundError, OSError) as exc:
            logger.warning("pactl not available: %s", exc)
            return False
