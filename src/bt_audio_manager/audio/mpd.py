"""MPD (Music Player Daemon) management for Bluetooth audio playback.

Embeds one MPD instance per Bluetooth speaker, each on a unique port
(6600-6609).  Provides a bridge from AVRCP/MPRIS speaker button
commands to MPD playback control via python-mpd2.

HA's built-in MPD integration connects to each port to create a
media_player entity per speaker.
"""

import asyncio
import logging
import os
import textwrap
from collections.abc import Awaitable, Callable

from mpd.asyncio import MPDClient

logger = logging.getLogger(__name__)

MPD_HOST = "127.0.0.1"


class MPDManager:
    """Manages an embedded MPD daemon and bridges AVRCP commands to it."""

    _version_logged = False

    def __init__(
        self,
        address: str,
        port: int,
        speaker_name: str,
        password: str | None = None,
        log_level: str = "info",
        wake_sink: Callable[[str], Awaitable[bool]] | None = None,
    ) -> None:
        self._address = address
        self._port = port
        self._speaker_name = speaker_name
        self._password = password
        # Map app log level to MPD log level:
        # debug → "verbose" (full client/command chatter)
        # anything else → "default" (errors/warnings only)
        self._mpd_log_level = "verbose" if log_level == "debug" else "default"

        # Ephemeral per-instance dir for config, pid, and state.
        self._tmp_dir = f"/tmp/mpd_{port}"
        self._conf_path = f"{self._tmp_dir}/mpd.conf"
        self._pid_file = f"{self._tmp_dir}/pid"

        self._process: asyncio.subprocess.Process | None = None
        self._client: MPDClient | None = None
        self._running = False
        self._connect_lock = asyncio.Lock()
        self._sink_name: str | None = None
        self._stderr_task: asyncio.Task | None = None
        self._wake_sink = wake_sink  # ends a Power Save suspend of the given sink
        self._wake_task: asyncio.Task | None = None

    # -- Lifecycle --

    async def start(self, sink_name: str) -> None:
        """Generate config, start MPD daemon, connect client.

        Args:
            sink_name: PulseAudio sink to target (e.g. bluez_sink.XX_XX.a2dp_sink).
        """
        if self._running:
            return

        self._sink_name = sink_name
        os.makedirs(f"{self._tmp_dir}/playlists", exist_ok=True)
        self._generate_config()
        await self._start_daemon()
        await self._connect_client()
        self._running = True
        logger.info("MPD started for %s on port %d", self._address, self._port)

    async def stop(self) -> None:
        """Disconnect client and terminate MPD daemon."""
        self._running = False

        if self._stderr_task:
            self._stderr_task.cancel()
            self._stderr_task = None

        self._disconnect_client()

        if self._process and self._process.returncode is None:
            self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), timeout=5)
            except asyncio.TimeoutError:
                self._process.kill()
                await self._process.wait()
            logger.info("MPD daemon stopped (port %d)", self._port)
        self._process = None

    @property
    def is_running(self) -> bool:
        """Whether the daemon is up *right now*.

        The ``returncode`` check matters: MPD can exit on its own (its PA
        sink disappearing during a Bluetooth drop is the common case).  A
        holder that only asked "do I have an instance?" would then treat a
        dead daemon as live and never restart it, leaving the media_player
        entity permanently unavailable with nothing in the log.
        """
        return (
            self._running
            and self._process is not None
            and self._process.returncode is None
        )

    @property
    def pid(self) -> int | None:
        """PID of the running daemon (None when not running)."""
        return self._process.pid if self.is_running else None

    @property
    def port(self) -> int:
        return self._port

    @property
    def address(self) -> str:
        return self._address

    # -- Config generation --

    def _generate_config(self) -> None:
        """Write a minimal mpd.conf targeting a specific PulseAudio sink."""
        password_line = ""
        if self._password:
            password_line = f'password "{self._password}@read,add,control,admin"'

        config = textwrap.dedent("""\
            playlist_directory  "{tmp_dir}/playlists"
            pid_file            "{pid_file}"
            bind_to_address     "0.0.0.0"
            port                "{port}"
            log_level           "{mpd_log_level}"
            {password_line}

            audio_output {{
                type    "pulse"
                name    "{speaker_name}"
                sink    "{sink}"
                # software mixer is always "online", so MPD always reports a
                # "volume" field — even when stopped. The pulse mixer (MPD's
                # default for this plugin) only reports volume while a
                # sink-input exists (i.e. during playback), so HA's MPD
                # integration would hide the volume slider whenever idle. (#274)
                mixer_type    "software"
            }}

            input {{
                plugin  "curl"
            }}
        """).format(
            tmp_dir=self._tmp_dir,
            pid_file=self._pid_file,
            port=self._port,
            password_line=password_line,
            speaker_name=self._speaker_name.replace("\\", "\\\\").replace('"', '\\"'),
            sink=self._sink_name.replace("\\", "\\\\").replace('"', '\\"'),
            mpd_log_level=self._mpd_log_level,
        )

        with open(self._conf_path, "w") as f:
            f.write(config)
        logger.debug("MPD config written to %s", self._conf_path)

    # -- Daemon management --

    async def _log_mpd_version(self) -> None:
        """Log the installed MPD version on first use."""
        if MPDManager._version_logged:
            return
        MPDManager._version_logged = True
        try:
            proc = await asyncio.create_subprocess_exec(
                "mpd", "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            stdout, _ = await proc.communicate()
            first_line = stdout.decode().split("\n", 1)[0].strip()
            if first_line:
                logger.info("MPD version: %s", first_line)
        except Exception as e:
            logger.debug("Could not determine MPD version: %s", e)

    def _daemon_env(self) -> dict[str, str]:
        """Build the environment for the MPD subprocess.

        Gives each MPD instance a private PulseAudio stream-restore entry.

        MPD's pulse output plugin sets ``media.role=music`` on its stream
        (it does its own ``setenv("PULSE_PROP_media.role", "music")``).
        PulseAudio's ``module-stream-restore`` derives the key for its
        saved per-stream volume from the proplist in a fixed order —
        ``module-stream-restore.id``, then ``media.role``, then
        application id/name (``pa_proplist_get_stream_group()``).  Role
        wins, so every MPD instance would share the single
        ``sink-input-by-media-role:music`` entry with every other
        ``media.role=music`` client on HAOS's shared PulseAudio server:
        HA's own players, Music Assistant, other add-ons.  Whatever
        volume one of them last saved is then applied to our sink-input
        at creation — invisible to both MPD and HA, because MPD's
        software mixer is a separate layer from the PA stream volume.

        Setting ``module-stream-restore.id`` per speaker takes precedence
        over the role and isolates us from that shared entry.  libpulse
        reads ``PULSE_PROP_<key>`` verbatim at context creation (key up
        to the first '=', value is the rest, no unescaping), so the
        hyphens in the key and the colons in the MAC are both safe.
        (#285)
        """
        env = dict(os.environ)
        env["PULSE_PROP_module-stream-restore.id"] = f"bt-audio-manager:{self._address}"
        return env

    async def _start_daemon(self) -> None:
        """Start MPD in foreground mode as a subprocess."""
        await self._log_mpd_version()
        self._process = await asyncio.create_subprocess_exec(
            "mpd", "--no-daemon", "--stderr", self._conf_path,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
            env=self._daemon_env(),
        )
        # Give MPD a moment to initialize
        await asyncio.sleep(0.5)
        if self._process.returncode is not None:
            stderr = await self._process.stderr.read()
            raise RuntimeError(f"MPD failed to start: {stderr.decode(errors='replace').strip()}")
        logger.info("MPD daemon started (pid=%d, port=%d)", self._process.pid, self._port)
        # Stream MPD's stderr to our logger so errors are visible
        self._stderr_task = asyncio.create_task(self._stream_stderr())

    async def _stream_stderr(self) -> None:
        """Read MPD stderr line by line and forward to our logger.

        Must not stop while MPD runs: once nobody empties the pipe it fills
        up, and MPD hangs on its next log line.
        """
        stderr = self._process.stderr
        while True:
            try:
                line = await stderr.readline()
            except ValueError:
                continue  # line over the size limit; asyncio has dropped it
            if not line:
                break
            # Stream titles and URLs are logged as received, not always UTF-8
            text = line.decode(errors="replace").rstrip()
            if text:
                logger.info("[mpd:%d] %s", self._port, text)
            if text.endswith("(pulse): suspended") and (
                self._wake_task is None or self._wake_task.done()
            ):
                self._wake_task = asyncio.create_task(self._wake_and_play())

    async def _wake_and_play(self) -> None:
        """Wake a speaker suspended by Power Save and play what MPD could not.

        MPD refuses to play on a suspended sink: it pauses with an error and
        does not try again.  A pause or stop by the user has no error, and is
        left alone.

        Not cancelled by stop(), which could interrupt a PulseAudio call.
        """
        if self._wake_sink and self._sink_name:
            await self._wake_sink(self._sink_name)
        retries = 5  # the Bluetooth link can take a moment to come back
        for attempt in range(retries + 1):
            await asyncio.sleep(1 if attempt else 0.2)
            if not self._running:
                return
            status = await self.get_status()
            if attempt == 0 and status.get("state") == "play":
                continue  # logged, but not paused yet
            if status.get("state") != "pause" or "error" not in status:
                return
            if attempt < retries:
                await self.handle_command("Play", "")
        logger.warning("MPD could not play on the suspended speaker (port %d)", self._port)

    # -- Client connection --

    def _disconnect_client(self) -> None:
        """Disconnect and clean up the python-mpd2 client.

        Must be called before dropping the reference to avoid orphaning
        the internal ``__run_task`` (causes 'Task was destroyed but it
        is pending!' errors).
        """
        if self._client:
            try:
                self._client.disconnect()
            except Exception:
                pass
            self._client = None

    @staticmethod
    def _is_connection_error(exc: Exception) -> bool:
        """Return True if the exception indicates a broken connection."""
        return isinstance(exc, (ConnectionError, BrokenPipeError, OSError, EOFError))

    async def _connect_client(self) -> None:
        """Connect the python-mpd2 async client."""
        self._client = MPDClient()
        for attempt in range(5):
            try:
                await self._client.connect(MPD_HOST, self._port)
                if self._password:
                    await self._client.password(self._password)
                logger.debug("MPD client connected (port %d)", self._port)
                return
            except (ConnectionRefusedError, OSError):
                if attempt < 4:
                    await asyncio.sleep(0.5)
        logger.warning("Could not connect MPD client after retries (port %d)", self._port)
        self._client = None

    async def _ensure_connected(self) -> None:
        """Reconnect client if the connection was lost."""
        if self._client:
            try:
                await self._client.ping()
                return
            except Exception:
                self._disconnect_client()

        async with self._connect_lock:
            if self._client:
                return
            await self._connect_client()

    # -- AVRCP command bridge --

    async def handle_command(self, command: str, detail: str) -> None:
        """Forward an AVRCP/MPRIS command to MPD."""
        await self._ensure_connected()
        if not self._client:
            return

        try:
            if command == "Play":
                await self._client.play()
            elif command == "Pause":
                await self._client.pause(1)
            elif command == "PlayPause":
                status = await self._client.status()
                if status.get("state") == "play":
                    await self._client.pause(1)
                else:
                    await self._client.play()
            elif command == "Stop":
                await self._client.stop()
            elif command == "Next":
                await self._client.next()
            elif command == "Previous":
                await self._client.previous()
            elif command == "Volume":
                vol_str = detail.rstrip("%").split(".")[0]
                try:
                    await self._client.setvol(int(vol_str))
                except ValueError:
                    pass
        except Exception as e:
            logger.warning("MPD command %s failed (port %d): %s", command, self._port, e)
            if self._is_connection_error(e):
                self._disconnect_client()

    async def restart_playback(self) -> bool:
        """Stop and start playback, re-opening the stream and the audio output.

        Used after a Bluetooth discovery scan, which can stall the A2DP link
        long enough that MPD's output never recovers on its own (#319).

        Only acts while MPD is playing *now*, so a stream the user paused or
        stopped in the meantime stays that way.  Media with a known length
        continues where it was; live streams have no position to return to.
        """
        await self._ensure_connected()
        if not self._client:
            return False
        try:
            status = await self._client.status()
            if status.get("state") != "play":
                return False
            song = status.get("song")
            seekable = song is not None and float(status.get("duration") or 0) > 0
            # No pause between stop and play: a stop or track change by the
            # user in that gap would be overridden, and MPD cannot tell their
            # stop from ours.  stop alone already closes the output.
            await self._client.stop()
            if seekable:
                try:
                    # seek also starts playback from the stopped state
                    await self._client.seek(song, status.get("elapsed", "0"))
                    return True
                except Exception as e:
                    if self._is_connection_error(e):
                        raise
                    logger.debug("MPD seek after restart failed (port %d): %s", self._port, e)
            await self._client.play()
            return True
        except Exception as e:
            logger.warning("MPD restart failed (port %d): %s", self._port, e)
            if self._is_connection_error(e):
                self._disconnect_client()
            return False

    async def playing_now(self) -> dict | None:
        """The queue, the song and the volume while MPD plays, else None."""
        await self._ensure_connected()
        if not self._client:
            return None
        try:
            status = await self._client.status()
            if status.get("state") != "play":
                return None
            queue = [song["file"] for song in await self._client.playlistinfo()]
            return {"queue": queue, "song": status.get("song", "0"), "volume": status.get("volume")}
        except Exception as e:
            logger.debug("MPD queue not readable (port %d): %s", self._port, e)
            if self._is_connection_error(e):
                self._disconnect_client()
            return None

    async def resume(self, saved: dict) -> bool:
        """Play on a new daemon what playing_now() returned from the last one.

        Does nothing if the new daemon has been given something already.
        """
        await self._ensure_connected()
        if not self._client:
            return False
        try:
            if int((await self._client.status()).get("playlistlength", 0)):
                return False
            # Before playing: a new daemon starts at 100 %
            if saved["volume"] is not None:
                await self._client.setvol(int(saved["volume"]))
            for uri in saved["queue"]:
                await self._client.add(uri)
            await self._client.play(saved["song"])
            return True
        except Exception as e:
            logger.warning("MPD could not resume playback (port %d): %s", self._port, e)
            if self._is_connection_error(e):
                self._disconnect_client()
            return False

    async def set_volume(self, vol_pct: int) -> None:
        """Set MPD volume (0-100)."""
        await self._ensure_connected()
        if not self._client:
            return
        try:
            await self._client.setvol(max(0, min(100, vol_pct)))
        except Exception as e:
            logger.debug("MPD set_volume failed (port %d): %s", self._port, e)
            if self._is_connection_error(e):
                self._disconnect_client()

    async def get_status(self) -> dict:
        """Return MPD status dict."""
        await self._ensure_connected()
        if not self._client:
            return {"state": "unknown"}
        try:
            return await self._client.status()
        except Exception as e:
            if self._is_connection_error(e):
                self._disconnect_client()
            return {"state": "unknown"}
