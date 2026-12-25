# Bluetooth Audio Manager (Dev)

> **WARNING:** This is a development build tracking the `dev` branch and may
> be unstable. For the stable release, use **Bluetooth Audio Manager** instead.

## How it works

This add-on uses BlueZ (the Linux Bluetooth stack) via D-Bus to discover,
pair, and connect Bluetooth audio devices. Once connected, the device appears
as a PulseAudio sink that Home Assistant's audio system can use for TTS,
media playback, and automations.

**Key features:**

- Discover nearby Bluetooth audio devices via the **Add Device** tile
- Pair and connect with one click from the web UI
- Auto-reconnect when devices disconnect or after reboots (exponential backoff)
- Four per-device idle modes: Default, Power Save, Stay Awake, Auto-Disconnect
- Per-device MPD instances for HA `media_player` integration and volume control
- Per-device AVRCP / Media Buttons toggle
- Bluetooth adapter selection (multiple USB dongles)
- Real-time Events view (MPRIS commands, AVRCP events, Transport volume)
- Live Logs view with level filtering and text search
- WebSocket-based real-time updates with connection status indicator
- Dark mode (automatic system theme detection)
- Custom AppArmor security profile (principle of least privilege)

## Coexistence with Home Assistant Bluetooth

This add-on is designed to coexist safely with Home Assistant's built-in
Bluetooth integration (used for BLE sensors, beacons, etc.):

- Discovery uses `Transport=bredr` (Classic Bluetooth only), while HA scans
  BLE (Low Energy) — completely separate transports
- All Bluetooth operations go through BlueZ D-Bus (no raw HCI access)
- Discovery start/stop is reference-counted per client — our operations
  never affect HA's scanning
- The adapter's power, discoverable, and pairable states are never modified

## The web UI

### Header

The header bar contains:

- **Build info pill** — shows the version string (e.g. `sha-4f99686` for dev
  builds, or a semver like `2.3.0` for stable)
- **Views** dropdown — switch between **Events** and **Logs** views
- **Settings** dropdown — open **App Settings** or **Bluetooth Adapters**
- **Connection status** badge — shows the WebSocket state: *Connected*,
  *Connecting*, *Reconnecting*, or *Disconnected*
- **Refresh** button — manually refresh the device list

### Devices view (default)

A responsive grid of device cards plus the **Add Device** tile.

**Add Device tile** — click to start a Bluetooth discovery scan. While
scanning, the tile shows a spinner and countdown (e.g. "Scanning... 15s").
Discovered devices appear incrementally as the scan progresses. Pressing
**Pair** ends the scan.

Scanning interrupts Bluetooth playback, so the add-on asks first if audio is
playing.

Paired speakers come first, in alphabetical order by the name on the card, and
stay in place when they connect or disconnect. Speakers found by a scan are
listed below them under *Nearby*. Only **Add Device** adds to that list. A
speaker leaves it when it hasn't been heard for a while.

**Device cards** show:

- **Device name** and **MAC address**
- **Status badge** — green *Connected*, gray *Discovered*, orange *Paired* for
  a speaker paired only on another adapter. A paired speaker that isn't
  connected has a dimmed card reading *Disconnected* or *Off / out of range*.
  It counts as off when it ends the connection itself, the connection times
  out, or it doesn't answer, until it connects or a scan hears it. After an
  add-on restart it reads *Disconnected* until the add-on knows more
- **Capability badges** (connected devices) — BR/EDR, A2DP, HFP, AVRCP
  with checkmarks (e.g. "A2DP ✓") for active profiles
- **Signal strength** (connected devices) — RSSI in dBm with a color-coded
  signal icon. Colors indicate live vs stale readings:
  - **Green** — excellent or good signal, actively updated
  - **Yellow** — fair signal, actively updated
  - **Red** — weak or very weak signal, actively updated (audio may stutter)
  - **Grey** — last known signal from discovery time. The device is BR/EDR-only
    (Classic Bluetooth) and cannot be measured while connected. Dual-mode
    devices (BLE + BR/EDR) refresh automatically every 60 seconds while
    no Bluetooth audio is playing (a refresh would interrupt playback).
- **Audio sink info** (connected devices) — sample rate, channels, codec,
  volume percentage, and streaming state (Streaming / Idle / Suspended)
- **Feature badges** — enabled per-device features: Power Save, Stay Awake,
  Auto-Disconnect, MPD (with port number)
- **Action buttons** — contextual: *Connect* / *Disconnect* / *Pair* /
  *Dismiss*
- **Device menu** (**⋮**) — for paired/stored devices, contains:
  **Settings**, **Force Reconnect** (if connected), and **Forget Device**

A speaker that is also paired with another adapter gets a second card reading
"Paired on hci1, not the adapter in use". **Forget** on that card removes only
that pairing; the speaker keeps working on the adapter in use.

### Events view

A real-time feed of media and volume events. Each entry shows a timestamp,
a color-coded type label, the event content, and the device name.

Event types:

- **MPRIS** — media player commands received from the speaker (Play, Pause,
  Next, Previous, etc.)
- **AVRCP** — property changes from speakers with AVRCP support (volume,
  playback status)
- **Transport** — A2DP transport volume events from speakers without AVRCP
  (e.g. initial volume on connect)

The newest event is at the top. The view keeps the most recent 100 events and
has a **Clear** button.

### Logs view

A live-streaming log viewer, newest entry at the top, with:

- **Level filter** dropdown — All Levels, Debug, Info, Warning, Error
- **Search** input — filters by message text or logger name
- **Auto-scroll** toggle — jumps back to the top for each new entry; switch it
  off to read older entries without the list moving
- **Live** toggle — pause or resume log streaming
- **Log count** badge

Each log entry shows a timestamp (with millisecond precision), level, logger
module name, and message.

## Configuration

### Add-on configuration (HA Settings page)

These options are set on the add-on's **Configuration** tab in Home Assistant
and require an add-on restart to take effect.

| Option | Default | Description |
| ------ | ------- | ----------- |
| `log_level` | `info` | Logging verbosity: `debug`, `info`, `warning`, `error` |
| `mpd_password` | *(empty)* | Optional password for all MPD instances. Leave empty for no auth. |

### App Settings (in-app)

Accessed via **Settings > App Settings** in the header. These take effect
immediately, without restarting the add-on.

| Setting | Default | Range |
| ------- | ------- | ----- |
| Force Reconnection | On | toggle |
| Reconnect Interval | 30 s | 5–600 s |
| Max Reconnect Backoff | 300 s | 60–3600 s |
| Scan Duration | 30 s | 5–120 s |
| Scan while audio plays | Off | toggle |
| Link diagnostics | Off | toggle |

- **Force Reconnection** — keep calling paired speakers that lost their
  connection, and call them when the add-on starts. Well-behaved speakers don't
  need this: they connect by themselves when switched on, whether this is on or
  off. It helps with speakers that don't, and with speakers that stayed on while
  Home Assistant restarted. While a speaker is playing, the app makes one quick
  attempt for a speaker that dropped, then waits until nothing has played for a
  minute, because calling a missing speaker can make the playing one drop out.
  Not to be confused with **Force Reconnect** in a device's menu, which
  disconnects and reconnects that speaker once.
- **Reconnect Interval** — initial delay between reconnection attempts.
  Doubles on each failure up to the max backoff.
- **Max Reconnect Backoff** — ceiling for the exponential backoff.
- **Scan Duration** — how long the Add Device scan runs before stopping.
- **Scan while audio plays** — signal strength is read with a 5-second scan once
  a minute. By default it pauses while a Bluetooth speaker plays, because it can
  cause short dropouts. Turn this on to keep scanning during playback. Many
  speakers don't answer the scan while connected, so they may still show no
  signal strength.
- **Link diagnostics** — shows on each speaker's card how well the Bluetooth
  link keeps up, for tracking down dropouts. **Switching it on or off restarts
  Home Assistant's audio service, which interrupts all playback.** It works by
  setting the Supervisor's log level to *debug*, so the Supervisor logs more
  while it is on. Switching it off restores the previous level. See
  [Troubleshooting](#troubleshooting) for what the numbers mean.

## Device settings

Open a device's menu (**⋮**) and select **Settings** to configure per-device
options. Settings are stored in `/config/paired_devices.json` (addon_config) and
persist across restarts, HA backups, and add-on reinstalls.

### Name

Your own name for the speaker, for example *Kitchen*. The app shows it instead
of the Bluetooth name, which stays visible on the card in smaller text. This
helps when you have several identical speakers. Leave it empty to use the
Bluetooth name.

The name stays if you forget the speaker and pair it again, or switch to another
adapter. It is also used as the name of the MPD output, from the next time MPD
starts. Players in Home Assistant keep their names; rename those in Home
Assistant.

### When Idle

Controls what happens when audio playback stops on a connected device.

| Mode | Description |
| ---- | ----------- |
| **Default** (do nothing) | No action taken. The speaker's own hardware idle timer determines when it sleeps. |
| **Power Save** (let speaker sleep) | Suspends the A2DP audio transport after a configurable delay: *Immediately*, *30 s*, *1 min*, or *5 min*. This releases the audio stream so the speaker's internal timer can power it down. |
| **Stay Awake** | Streams inaudible audio to prevent the speaker from auto-shutting down. Two methods: **Infrasound** (2 Hz sine wave — recommended; fools silence detection) or **Silence** (PCM zeros — lower CPU, but some speakers still detect this as silence). |
| **Auto-Disconnect** | Fully disconnects the Bluetooth device after a configurable idle timeout: *5*, *15*, *30*, or *60 minutes*. The device will reconnect automatically if Force Reconnection is enabled. |

With **Power Save**, the sound can crackle or be of lower quality for a few
seconds when playback wakes a suspended speaker, while the Bluetooth link gets
back up to speed. If this bothers you, use **Default** or **Stay Awake**, which
keep the link open.

### MPD Media Player

Each connected speaker can optionally run its own MPD (Music Player Daemon)
instance, exposing it as a `media_player` entity in Home Assistant. This lets
you use HA automations (TTS, media playback, `media_player.volume_set`, etc.)
to control the speaker.

Enable MPD in the device's settings modal and toggle **MPD Media Player**.
A TCP port from the 6600–6609 pool is assigned automatically, or you can pick
one manually.

**Starting Volume** (1–100%, default 100%) is the volume the speaker is set to
when MPD starts. The app's card shows it. MPD's own volume, the slider in Home
Assistant, starts at 100% and works below it: at 100% you hear the full Starting
Volume. Moving the slider doesn't change the percentage on the card.

On speakers that don't share their volume over Bluetooth, Starting Volume lowers
the signal sent to the speaker, and the speaker's own volume stays as it is.

| Scenario | Behavior |
| -------- | -------- |
| **MPD starts, no audio playing** | Speaker set to Starting Volume, MPD at 100% |
| **MPD starts, audio already playing** | Speaker left alone, MPD at 100% |
| **Speaker button press** | Hardware volume change is synced to MPD → HA entity updates |
| **HA automation** `media_player.volume_set` | MPD volume changes, below the speaker's volume |
| **TTS with volume preset** | Automation sets volume then speaks → plays at that level |

To add the speaker to HA: install the **MPD** integration and point it at
the hostname and port shown under **MPD Media Player** in the device's settings
modal (e.g. port 6600). Use the copy button next to the hostname: a space in front
of it makes HA report "Failed to connect".

### Media Buttons (AVRCP)

Toggle to enable or disable AVRCP media button tracking per device.

- **Enabled** (default): Tracks PlaybackStatus and accepts media-button
  commands from the speaker (play, pause, next, previous, volume). Events
  appear in the Events view.
- **Disabled**: Always reports PlaybackStatus as "Stopped". Useful if AVRCP
  registration prevents the speaker from entering power-save mode.

This toggle is greyed out for devices that do not advertise AVRCP UUIDs.

## Bluetooth Adapters

Accessed via **Settings > Bluetooth Adapters** in the header.

Lists all Bluetooth adapters detected on the system. Each adapter shows:

- Friendly name (resolved from USB hardware model when available)
- HCI name and modalias
- MAC address
- Status badges: *Powered* / *Off*, *In Use* (*Also In Use* for a second
  adapter that speakers were moved to), *HA Bluetooth* (if managed by
  HA's Bluetooth integration), *HA BLE Scanning* (if active BLE scanning)

**Recommendation:** Use a dedicated USB Bluetooth adapter that is **not**
configured in Home Assistant's Bluetooth integration.

**Switching adapters:** Click **Select** on a different adapter. A confirmation
dialog warns that all current device pairings will be cleared. The add-on
restarts with the new adapter. The adapter selection is stored by MAC address
so it survives reboots.

**Always use this:** if you never selected an adapter, the add-on picks one at
each start, and adding another adapter can change its choice. Click **Always use
this** on the adapter in use to lock it in. Your pairings are kept.

**Using a second adapter:** several speakers playing at once can be more than
one adapter handles. To move a speaker to another adapter:

1. Open **⋮ > Settings** on its card
2. Put the speaker in pairing mode
3. Select the adapter under **Bluetooth Adapter** and click **Move**

The speaker is paired again on that adapter and keeps its settings. If it isn't
found within 40 seconds, it stays where it was. Move it back the same way.

The adapter you selected stays the main one: **Add Device** scans with it, and
new speakers are paired with it. If it had been picked automatically, it is
locked in when the first speaker moves away from it. If the second adapter is
unplugged, only its speakers stop, and they reconnect when it is back.

**If the adapter is unplugged or replaced:** a red error stays on the main page
until it is resolved, and automatic reconnection to your speakers pauses. Plug
the original adapter back in and the add-on restarts by itself, or use the
error's **Bluetooth Adapters** button to select another one. Pairings belong to
an adapter, so speakers must be paired again after changing it.

If the selected adapter is missing but your speakers are already paired with
another one, they keep working. Click **Always use this** on that adapter to
keep it and clear the error; nothing is unpaired. Speakers you moved to a second
adapter don't depend on the main one.

## Usage

1. Open the add-on from the Home Assistant sidebar (**BT Audio Dev**)
2. If you have multiple Bluetooth adapters, go to **Settings > Bluetooth
   Adapters** and select the one to use
3. Put your Bluetooth speaker in pairing mode
4. Click the **Add Device** tile — a scan runs for the configured duration,
   showing a countdown
5. Discovered devices appear as cards. Click **Pair** on your device
6. Once paired, click **Connect** — the device appears as a PulseAudio
   audio sink
7. (Optional) Open the device menu (**⋮**) > **Settings** to configure idle
   mode, MPD, or AVRCP
8. Go to **Settings > System > Audio** in HA to see/select the Bluetooth
   speaker as the default output
9. Use TTS, media player, or automations to play audio through it

## Automating with the REST API

Everything this add-on's UI does is a REST call, and Home Assistant can make
those calls itself — so you can connect a speaker from an automation, script,
schedule, or dashboard button. This is the usual way to keep **Force Reconnection**
turned off (so the add-on stops competing with a phone for the speaker) while
still connecting on demand.

No port forwarding and no API token are needed; HA reaches the add-on over its
internal network.

**Settings > API Reference** opens an interactive Swagger UI built into the
add-on. It documents every endpoint, lets you try calls against your real
hardware, and generates a ready-to-paste `rest_command` block with your own
hostname and device address already filled in:

```yaml
rest_command:
  bt_audio_connect:
    url: "http://YOUR-ADDON-HOSTNAME:8099/api/connect"
    method: post
    content_type: "application/json"
    payload: '{"address": "AA:BB:CC:DD:EE:FF"}'
```

Note that the dev add-on's hostname ends in `-dev`, so it differs from the
stable add-on's. **Try it out** in the API Reference is not a sandbox — it acts
on your real devices.

Full guide with automation examples and troubleshooting:
<https://github.com/scyto/ha-bluetooth-audio-manager/blob/main/docs/api.md>

## Requirements

- A Bluetooth adapter (built-in or USB dongle) accessible to HAOS
- The Bluetooth adapter must be powered on (managed by HAOS, not this add-on)
- The target device must support A2DP (Advanced Audio Distribution Profile)

## Troubleshooting

**"No Bluetooth adapter found"**: Home Assistant cannot see a Bluetooth adapter.
Check **Settings > System > Hardware**. If Home Assistant runs in a virtual
machine, pass the adapter through to it. The add-on keeps running and restarts by
itself when an adapter is found.

**"Bluetooth adapter is off"**: The adapter is recognized but not powered on. The
add-on does not switch adapters on. Unplug it and plug it back in, or restart the
Home Assistant host.

**Device not appearing in scan**: Make sure the speaker is in pairing mode.
Some devices exit pairing mode after 30–60 seconds. When a scan ends, the add-on
names some speakers that are in range but not in pairing mode. Not every
speaker can be recognised this way.

**Connected but no audio**: Check Settings > System > Audio to verify the
Bluetooth sink is listed. Try setting it as the default output.

**Dropouts, stutter, or crackling**: Switch on **Link diagnostics** in **App
Settings** and play something. The speaker's card then shows, for example,
*Quality 28/53 · 6 skips in the last minute (1.20 s lost)*:

- **Skips** — audio thrown away because the Bluetooth link was too slow. Many
  skips point to the radio link: distance, interference, the adapter, or
  something else using it. If you hear dropouts without skips, look at the
  player or the network instead.
- **Quality** — the SBC bitpool in use and its maximum. It drops with every skip
  and climbs back while there are none. It appears once it has changed, and only
  with one active speaker.

With several active speakers the numbers cover all of them together, because
PulseAudio doesn't say which one a skip belongs to. The Logs view gets a summary
line whenever audio was skipped.

**Speaker keeps disconnecting**: Open the device menu (**⋮**) > **Settings**
and configure the **When Idle** mode. Try **Stay Awake** with the *Infrasound*
method if *Silence* doesn't work.

**Zombie connection (connected but no audio or controls)**: Open the device
menu (**⋮**) and select **Force Reconnect**. This performs a full
disconnect/reconnect cycle to re-establish the audio link.

**Speaker won't enter power-save with AVRCP enabled**: Some speakers refuse to
sleep while an AVRCP media player is registered. Open the device menu (**⋮**) >
**Settings** and disable **Media Buttons (AVRCP)**, or set the idle mode to
**Power Save**.

**Device paired but "no audio profiles resolved" warning**: Some budget
Bluetooth speakers only advertise their audio capabilities via Class of Device
(CoD) and do not expose A2DP UUIDs until after pairing completes. Try
connecting the device — audio profiles typically resolve after the first
successful connection. If they don't, the device may not support A2DP.

**Multiple devices disconnected at once**: If several devices drop
simultaneously, the add-on detects this as a Bluetooth adapter disruption and
temporarily suppresses auto-reconnect to avoid hammering a potentially
unstable adapter. Reconnection resumes automatically after the suppression
window. Check the Logs view for "adapter disruption" messages.

**Devices reappeared after reinstall with default settings**: After a fresh
install or data wipe, the add-on automatically imports any devices that are
still paired in BlueZ. These devices are restored with default settings
(keep-alive off, MPD disabled). A toast notification confirms how many devices
were restored. Reconfigure per-device settings as needed.

**`br-connection-key-missing` error when connecting**: The pairing keys stored
by BlueZ are out of sync with the speaker. Open the device menu (**⋮**) and
select **Forget Device**, then clear the pairing on the speaker itself (usually
hold the Bluetooth button for ~10 seconds until the speaker announces "ready to
pair" or the LED enters pairing mode). Then scan and pair again.

**`Authentication Rejected` when pairing**: The speaker still has old pairing
keys for your system's Bluetooth address and is refusing the new pairing
attempt. Clear the speaker's paired-device list (hold the Bluetooth button for
~10 seconds) so both sides start fresh, then re-pair from the add-on.

**WebSocket disconnected / Reconnecting banner**: The UI shows a
"Reconnecting..." banner with elapsed time when the server connection is lost.
This is expected during add-on restarts or network interruptions. The
connection restores automatically with exponential backoff.

**Existing BLE integrations stopped working**: This should not happen by
design. Check the add-on logs for errors and file an issue on GitHub.
