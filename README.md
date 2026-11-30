# setia
Setia is a browser-based broadcast automation and live playout system built around a
Python backend. It combines a REST control API, a real-time WebSocket bus, a master
audio engine, WebRTC monitor/microphone paths, background media analysis, and
broadcast encoders for Icecast/RSAS and Shoutcast v1.

The documented stack is Python 3.11+, FastAPI, SQLite, FFmpeg/ffprobe, and aiortc.
The frontend is delivered using the file at `static/index.html`, with its
original in-memory/demo state replaced by live server-backed state.

---

## 1. What Setia does

Setia is designed to operate like a small radio broadcast playout/control system that can be accessed via web.

Core functions include:

- **Media management** — libraries, tracks, file types, import/upload, metadata,
  waveform generation, and silence analysis.
- **Playlist automation** — multiple playlist tabs, drag-and-drop ordering,
  transport control, queue editing, auto-advance, and crossfade automation.
- **Dual-deck playback** — Deck A and Deck B overlap during transitions.
- **Cart Wall** — 25 cart pads, trigger/stop behavior, assignment, and playlist
  ducking.
- **Master audio bus** — 48 kHz stereo `s16le`, 20 ms frames, per-type gain,
  crossfade curves, microphone talk-over, RMS metering, and idle silence output.
- **Microphone/WebRTC** — live mic injection into the master bus and browser audio
  monitoring through WHIP/WHEP-style SDP exchanges.
- **Broadcast streaming** — MP3, AAC, AAC+, OGG, Opus, and FLAC encoder workers.
- **Server compatibility** — Icecast/RSAS plus Shoutcast v1 using a butt-compatible
  source-client protocol.
- **Realtime control** — WebSocket telemetry and state updates keep open browser
  sessions synchronized.
- **Access control** — onboarding, sessions, role-based permissions, enrollment
  codes, password management, and System-only duress mode.

---

## 2. System architecture

At a high level, Setia follows this data path:

```text
Browser UI
   │
   ├── REST /api/v1/* ──────────────┐
   ├── WebSocket /ws ───────────────┤
   └── WebRTC WHIP/WHEP ────────────┤
                                    ▼
                           FastAPI Control Layer
                                    │
                  ┌─────────────────┼─────────────────┐
                  │                 │                 │
                  ▼                 ▼                 ▼
             SQLite DB       Master Audio Engine   WebRTC Service
                  │                 │                 │
                  │                 │                 ├── WHEP monitor
                  │                 │                 └── WHIP microphone
                  │                 │
                  │                 ├── Deck A / Deck B FFmpeg decoders
                  │                 ├── Crossfade + mix automation
                  │                 ├── File-type gain
                  │                 ├── Cart Wall + ducking
                  │                 ├── Mic talk-over
                  │                 ├── RMS/VU
                  │                 └── 20 ms PCM frames
                  │
                  └─────────────────┐
                                    ▼
                           Encoder Streaming Service
                                    │
              ┌─────────────────────┼──────────────────────┐
              ▼                     ▼                      ▼
           Icecast                 RSAS              Shoutcast v1
       PUT → SOURCE             Icecast path          DSP protocol
                                    │
                                    ▼
                              Station listeners
```

The frontend is intentionally server-authoritative. It no longer edits playlist or
library data as a purely local operation. User actions call an API endpoint, and the
server broadcasts the resulting state so multiple open tabs stay synchronized.

The master engine operates on a **48 kHz, stereo, signed 16-bit little-endian
(`s16le`) bus with 20 ms frames**. The implementation notes describe each frame as
3,840 bytes, with monotonic 20 ms pacing.

---

## 3. Technology stack

| Layer | Technology |
|---|---|
| Runtime | Python 3.11+ |
| HTTP/API | FastAPI |
| Database | SQLite, WAL mode |
| Audio decode/analysis | FFmpeg + ffprobe |
| WebRTC | aiortc |
| Browser realtime | WebSocket |
| Frontend | HTML/JavaScript + Tailwind-based markup |
| Mic DSP | AudioWorklet, optional RNNoise WASM |
| Streaming protocols | Icecast/RSAS and Shoutcast v1 |
| Encoder transport | Raw TCP/TLS source sockets |
| Authentication | scrypt password hashing + opaque session tokens |

The Python stack replaces the earlier blueprint's Fastify-based stack, while aiortc
replaces the earlier external/WebRTC components described by the blueprint.

---

# 4. Installation and startup

## 4.1 Requirements

Install Python 3.11 or newer and the project's Python dependencies.

The documented quick start is:

```bash
pip install -r requirements.txt
python run.py
```

The API binds to:

```text
http://0.0.0.0:8000
```

Interactive FastAPI documentation is available at:

```text
http://localhost:8000/docs
```

The UI is served by the backend:

```text
http://localhost:8000/      -> redirects to /ui/
http://localhost:8000/ui/   -> Setia playout suite
```

## 4.2 Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `BROADCAST_PORT` | `8000` | HTTP/WebSocket listen port |
| `BROADCAST_HOST` | `0.0.0.0` | Bind address |
| `BROADCAST_DATA_DIR` | `./data` | SQLite DB and default media root |
| `BROADCAST_MEDIA_ROOT` | `./data/media` | Only browsable/importable media folder |
| `BROADCAST_FFMPEG` | `ffmpeg` | FFmpeg executable |
| `BROADCAST_FFPROBE` | `ffprobe` | ffprobe executable |
| `BROADCAST_STUN` | `stun:stun.l.google.com:19302` | WebRTC ICE server |
| `BROADCAST_AUTH_REQUIRED` | off | Enables legacy machine-token auth hook |
| `BROADCAST_AUTH_TOKEN` | unset | Legacy machine/API token |
| `BROADCAST_TLS_VERIFY` | off | Enables TLS certificate verification for encoder source sockets |

### FFmpeg behavior

FFmpeg is needed for real audio decode, encoding, waveform generation, and silence
analysis.

When FFmpeg is unavailable, the engine does **not** simply become unusable. Setia
falls back to **simulation mode**: timers, playhead state, VU envelope behavior,
transport state, and UI activity continue to work, but the audio output itself is
silent and silence analysis is unavailable.

The bootstrap capabilities object exposes this with:

```json
{
  "ffmpeg": true,
  "ffprobe": true,
  "webrtc": true,
  "simulation": false
}
```

---

# 5. First-run setup

The database starts empty except for the base schema, 25 cart pads, and default
settings.

From the Media Library UI, **Load Starter Setup** creates the classic starter
configuration:

- five file-type tags
- three libraries

Audio can then be imported using **Add File** or **Add Folder**.

Import processing:

1. The file is located within the configured media root.
2. ffprobe extracts tags and duration.
3. Waveform peaks are generated.
4. The track is inserted into the database.
5. Silence analysis is queued in the background.
6. The UI is refreshed and the server broadcasts the resulting state.

The integration notes describe waveform data as approximately **220 normalized
buckets**.

---

# 6. Media storage and browser security

The Server Browser is sandboxed to `BROADCAST_MEDIA_ROOT`.

Relative paths are resolved under that directory and traversal attempts such as:

```text
../../etc
```

are rejected with HTTP 400.

The browser supports:

- navigating into subfolders
- listing files
- importing folders
- importing selected files
- uploading files from the operator's computer
- uploading folders while preserving relative subdirectories

Uploads are stored beneath:

```text
<media root>/uploads/
```

The resulting files go through the same ffprobe/waveform import path.

---

# 7. Media Library

## 7.1 Libraries

Main operations:

```text
POST   /api/v1/libraries
DELETE /api/v1/libraries/{id}
```

Example library creation:

```json
{
  "name": "Music"
}
```

---

## 7.2 Server browser

```text
GET /api/v1/fs/browse?path=<relative-path>&mode=files|folders
```

Browser entries expose values such as:

```json
{
  "name": "track.mp3",
  "path": "Music/track.mp3",
  "isDir": false,
  "ext": ".mp3",
  "size": 12345678
}
```

---

## 7.3 Importing

Selected server-side files:

```text
POST /api/v1/libraries/{libraryId}/import
```

Payload:

```json
{
  "paths": [
    "Music/artist/track.mp3"
  ],
  "fileTypeId": 1
}
```

The response is shaped like:

```json
{
  "imported": [/* track objects */],
  "skipped": []
}
```

---

## 7.4 Uploading from the browser

```text
POST /api/v1/libraries/{libraryId}/upload
```

Uses `multipart/form-data` with repeated `files` fields.

Folder uploads can also supply relative-path information so subfolders are preserved.

---

## 7.5 Track editing

```text
PATCH  /api/v1/tracks/{uid}
DELETE /api/v1/tracks/{uid}
```

Track objects use the following frontend vocabulary:

| Field | Meaning |
|---|---|
| `uid` | Unique track identifier such as `trk_101` |
| `duration` | Human-readable `MM:SS` |
| `durationSec` | Duration in seconds |
| `fileType` | File-type tag name |
| `fileTypeId` | File-type record ID |
| `enabled` | Whether the track may be played |
| `cueIntroRatio` | Intro marker ratio |
| `cueHookRatio` | Hook marker ratio |
| `cueOutroRatio` | Outro marker ratio |

The documented default cue ratios are approximately:

```text
INTRO  0.08
HOOK   0.38
OUTRO  0.86
```

---

# 8. Track Tool

The Track Tool uses real server audio instead of the original demo's oscillator/RNG
implementation.

Waveform endpoint:

```text
GET /api/v1/tracks/{uid}/waveform
```

Audio endpoint:

```text
GET /api/v1/automation/stream/{uid}
```

The streaming endpoint supports HTTP range requests (`206 Partial Content`) and
`Accept-Ranges: bytes`, allowing browser scrubbing.

The Track Tool uses:

```javascript
const audio = new Audio('/api/v1/automation/stream/' + uid);
audio.play();
```

Saving metadata uses:

```text
PATCH /api/v1/tracks/{uid}
```

The documented editable fields include:

```text
enabled
artist
title
album
year
fileType
comment
```

---

# 9. Playlist and transport

Playlist items are server-owned.

Add an item:

```text
POST /api/v1/playlists/{tabId}/items
```

```json
{
  "uid": "trk_101",
  "insertAtIndex": 0
}
```

Remove one:

```text
DELETE /api/v1/playlists/{tabId}/items/{index}
```

Remove all:

```text
DELETE /api/v1/playlists/{tabId}/items
```

Create a playlist tab:

```text
POST /api/v1/playlists
```

Transport endpoints:

```text
POST /api/v1/transport/play
POST /api/v1/transport/pause
POST /api/v1/transport/stop
POST /api/v1/transport/next
POST /api/v1/transport/prev
POST /api/v1/transport/volume
GET  /api/v1/transport/state
```

Example play request for a specific row:

```json
{
  "index": 2
}
```

Volume uses a normalized value:

```json
{
  "volume": 0.0
}
```

through:

```text
1.0
```

for full volume.

Disabled tracks cannot be added to a playlist and are rejected with HTTP 409.

## Important frontend rule

Do not mutate `playlistTracks` locally and assume it is authoritative.

Instead:

1. send the API request
2. wait for the server result
3. render the resulting `playlist:updated` and `playout:state` messages

This is what keeps multiple open tabs synchronized.

---

# 10. Crossfade and mix automation

Setia's transition model is based on the **outgoing track's time remaining**.

A track may define:

| Field | Meaning |
|---|---|
| `fadeInSec` | Fade-in time for the incoming track |
| `fadeOutSec` | Fade-out time for the outgoing track |
| `mixPointSec` | Seconds from the end when the next track should start |
| `triggerMixAtDb` | dB gate that may trigger the mix |
| `startFadeOutOnMix` | Whether the outgoing track begins fading immediately |
| `overridePrevMixPoint` | Incoming track may replace the previous track's mix point |

A `null` value means the track inherits from its file-type profile.

### Basic transition

When the playhead reaches the resolved mix point:

1. the next track starts on the other deck
2. the incoming deck fades in
3. the outgoing deck fades out
4. both run during the overlap
5. the configured crossfade curve controls the envelope

Supported curve shapes:

```text
Linear
Parabola Down
Parabola Up
```

### Global legacy/default behavior

When no explicit mix point is configured, the engine uses:

```text
fadeOutOnNextSec
```

from the global playback fading settings.

### Trigger Mix At

`triggerMixAtDb` is a dBFS gate.

The documented behavior is:

> the deck must remain under the threshold for approximately 0.5 seconds before
> the mix fires.

### Start Fading Out on Mix

When disabled, the outgoing track can remain at full volume until its natural
end even though the incoming track has begun.

### Override Previous Track Mix Point

The incoming track can optionally replace the outgoing track's mix point with the
incoming track's own configuration.

---

# 11. Silence detection and automatic transitions

Silence analysis is deliberately off the realtime playback path.

When tracks are imported or manually re-analyzed, Setia queues:

```text
ffmpeg -af silencedetect
```

in a background worker.

The source files are not modified.

Stored silence points look like:

```json
[
  {
    "start": 12.34,
    "end": 14.20,
    "duration": 1.86
  }
]
```

Analysis status:

```text
pending
done
failed
unavailable
```

Each completed analysis emits:

```text
analysis:updated
```

over the WebSocket.

During playback, a qualifying silence section triggers an advance at approximately:

```text
start + tolerance
```

There is also a **live RMS silence detector** for tracks without useful precomputed
analysis.

Effective silence settings resolve from:

```text
file-type silence profile
        ↓
global playback silence settings
```

---

# 12. File-type profiles

Each file type can provide defaults for:

```text
mixProfile
silenceProfile
```

Mix profile fields:

```text
fadeInSec
fadeOutSec
mixPointSec
triggerMixAtDb
startFadeOutOnMix
overridePrevMixPoint
```

Silence profile fields:

```text
enabled
toleranceSec
thresholdDb
```

Tracks with their own explicit values override the type profile.

A `null` track field means:

```text
inherit the file-type default
```

The engine caches resolved type profiles and invalidates them when a file type
changes.

---

# 13. Batch editing

Release 1.0.0 adds a Media Library batch checklist.

Endpoint:

```text
POST /api/v1/tracks/batch
```

Example:

```json
{
  "uids": [
    "trk_101",
    "trk_102"
  ],
  "patch": {
    "enabled": false,
    "album": "Archive",
    "fileType": "Jingle"
  },
  "excludeInFlight": true
}
```

Batch operations include:

- Enable
- Disable
- Change file type
- Set album
- Analyze silence
- Clear

`artist`, `title`, and `year` are deliberately rejected for batch editing. Those
remain solo edits through the Track Tool.

Tracks currently on-air or otherwise in-flight may be protected by:

```text
excludeInFlight = true
```

The response provides:

```text
updated
skipped
inFlight
```

---

# 14. Cart Wall

Setia initializes 25 cart pads.

Assign a track:

```text
PATCH /api/v1/carts/{padKey}
```

```json
{
  "trackUid": "trk_101"
}
```

Trigger:

```text
POST /api/v1/carts/{padKey}/trigger
```

Stop:

```text
POST /api/v1/carts/{padKey}/stop
```

Stop all:

```text
POST /api/v1/carts/stop-all
```

The UI also supports:

- clicking a pad to trigger
- clicking again to stop
- dragging a Media Library item onto a pad
- right-clicking to clear a pad

While a cart is active, the playlist can be ducked using:

```text
settings.cartwall.duckPercent
```

The engine reports active carts in realtime state so the UI can light the correct
pads.

---

# 15. Master audio engine

The engine combines:

- Deck A
- Deck B
- Cart Wall
- microphone
- per-type amplification
- crossfade envelopes
- VU/RMS metering
- silence output behavior

The audio bus is:

```text
48,000 Hz
2 channels
s16le
20 ms frames
```

Per-type `amp` is represented in dB.

The corresponding linear gain is:

```text
gain = 10^(amp / 20)
```

and is applied to deck samples at playback time.

The engine also supports a configurable silent-output mode when idle.

---

# 16. Microphone and WebRTC

Setia uses aiortc for two browser-facing audio paths.

## 16.1 Browser audio monitoring

The browser creates a receive-only audio transceiver and posts its SDP offer to:

```text
POST /api/v1/webrtc/master-monitor/whep
```

The server responds with an SDP answer.

The monitor track receives the master mix, packetized in a realtime WebRTC path.

---

## 16.2 Live microphone talk-over

The browser requests microphone access with settings equivalent to:

```javascript
{
  echoCancellation: true,
  noiseSuppression: true,
  autoGainControl: false
}
```

The stream is published to:

```text
POST /api/v1/webrtc/studio-mic/whip
```

The server:

1. receives the audio
2. decodes it
3. resamples it to 48 kHz stereo `s16le`
4. applies mic gain/talk-over behavior
5. sums it into the master bus

Deck A/B and Cart Wall are not routed through the browser noise-suppression node.

---

# 17. Browser-side microphone noise cancellation

Setia includes:

```text
static/audio-worklet/noise-processor.js
```

registered as:

```text
noise-suppressor
```

Processing path:

```text
Microphone
   ↓
AudioWorklet
   ↓
MediaStreamDestination
   ↓
WHIP
   ↓
engine.push_mic
```

The built-in DSP is described as using:

- 512-point STFT spectral gating
- decision-directed Wiener gain
- frame-VAD noise-floor estimation

When available, Setia can upgrade to:

```text
static/wasm/rnnoise.wasm
```

The browser reports either:

```text
builtin-spectral
```

or:

```text
rnnoise-wasm
```

Settings are persisted in local storage:

```text
mic_nc_enabled
mic_nc_bypass
```

---

# 18. Realtime WebSocket

Connect to:

```text
ws://host:8000/ws
```

Messages follow:

```json
{
  "type": "event-type",
  "data": {}
}
```

## 18.1 `telemetry:meter`

Approximately **20 Hz**.

Used for:

- elapsed time
- remaining time
- playhead
- VU meter
- buffer percentage
- active cart state

Example:

```json
{
  "vuLeftDb": -18.4,
  "vuRightDb": -19.0,
  "elapsedSec": 12.34,
  "playheadPct": 0.0684,
  "bufferPct": 100.0,
  "status": "playing"
}
```

---

## 18.2 `playout:state`

Emitted on major playback state changes and also periodically reconciled.

Documented triggers include:

- track start
- manual transport changes
- scheduled crossfade
- pause
- stop
- resume
- fade completion
- playlist edits
- periodic one-second reconciliation

A state snapshot includes fields such as:

```json
{
  "status": "playing",
  "deck": "A",
  "activeIndex": 0,
  "crossfading": false,
  "current": {},
  "next": {},
  "nextIndex": 1,
  "elapsedSec": 1.2,
  "durationSec": 268.0,
  "remainingSec": 266.8,
  "playingTimeLeftSec": 298.6,
  "activeCarts": ["5"],
  "masterVolume": 1.0,
  "simulation": false
}
```

Release 1.0.0 also enriches transport state with:

```text
currentMix
nextMix
```

so the frontend can render mix and silence markers.

---

## 18.3 `playlist:updated`

Used to rerender:

```text
playlist body
playlist statistics
```

---

## 18.4 `eventlog:append`

Provides live server events such as:

```json
{
  "message": "ON AIR: Fergie - Big Girls Don't Cry",
  "level": "info"
}
```

---

## 18.5 `broadcast:stats`

Emitted every five seconds.

Includes the overall broadcast state and encoder states.

Example shape:

```json
{
  "onAir": true,
  "masterEnabled": true,
  "listeners": 1428,
  "peakListeners": 1890,
  "stream": "128kbps MP3",
  "encoders": [
    {
      "idx": 1,
      "status": "enabled",
      "error": "",
      "listeners": 1428,
      "codec": "MP3",
      "bitrate": 128,
      "host": "21.20.32.12",
      "mount": "/live.aac"
    }
  ]
}
```

Encoder status values include:

```text
disabled
standby
connecting
enabled
error
```

---

## 18.6 Other realtime events

The aligned frontend also handles:

```text
library:updated
settings:updated
analysis:updated
```

The UI immediately refreshes local stores after import/upload instead of waiting
only for a WebSocket notification.

---

# 19. Bootstrap data model

Initial page load uses:

```text
GET /api/v1/bootstrap
```

The frontend rebuilds its stores from the response.

| Frontend store | Bootstrap source |
|---|---|
| `mediaLibraries` | `libraries` + `tracks` |
| `fileTypeTags` | `fileTypeTags` |
| `playlistTracks` | `playlists[0].items` |
| `carts` | `carts` |
| `encodersList` | `encoders` |
| settings panels | `settings` |
| event log | `eventLog` |

The backend also exposes capabilities:

```text
ffmpeg
ffprobe
webrtc
simulation
```

---

# 20. Encoder subsystem

Setia creates one encoder worker per enabled encoder row.

Supported formats include:

```text
MP3
AAC
AAC+
OGG
OPUS
FLAC
```

Encoder configuration includes fields such as:

```text
server
host
port
mount
password
tls
is_public
reconnect_sec
sample_rate
codec
bitrate_kbps
channels
disable_metadata
server_type
enabled
```

The server field can be expressed in forms such as:

```text
host
host:port
host:port/mount
host/mount
```

The backend parses this into explicit host/port/mount values.

---

# 21. Icecast and RSAS protocol behavior

The Icecast path is intentionally modeled after the `butt` source client.

Connection order:

```text
1. PUT <mount> HTTP/1.1
2. If unsupported/rejected with the documented fallback codes,
   try SOURCE <mount> HTTP/1.0
```

The fallback covers PUT responses such as:

```text
404
400
405
501
```

or an absent response.

Authentication and mount failures are surfaced distinctly:

```text
401 -> invalid source credentials
403/409 -> mount already in use
other responses -> server response is shown
```

The handshake is read **before any audio bytes are streamed**.

### Headers

The Icecast request follows the butt-style header set, including:

- `Authorization`
- `Host`
- `User-Agent`
- `Content-Type`
- `ice-name`
- `ice-public`
- optional `ice-url`
- optional `ice-genre`
- optional `ice-description`
- `ice-audio-info`

`ice-audio-info` follows the Icecast/butt format:

```text
ice-bitrate=...;ice-channels=...;ice-samplerate=...
```

The body is streamed raw.

Setia does **not** use chunked source transfer encoding for this stream.

For port 80, the Host header behavior follows the documented butt compatibility
rule and omits the port.

---

# 22. Shoutcast v1 protocol behavior

Shoutcast v1 uses a different source protocol.

Setia:

1. Treats the configured server port as the admin port.
2. Connects the source socket to **port + 1**.
3. Sends a bare password line:
   ```text
   <password>\r\n
   ```
4. Sends the Shoutcast `icy-*` source headers.
5. Waits for a response beginning with:
   ```text
   OK
   ```
6. Starts audio streaming only after the handshake succeeds.

Common source headers include:

```text
Host
icy-name
icy-pub
icy-genre
icy-url
icy-br
content-type
```

Default stream name is:

```text
No Name
```

Shoutcast content types follow the butt mapping:

```text
mp3 -> audio/mpeg
aac -> audio/aac
other -> audio/ogg
```

The mount field is ignored for Shoutcast v1 because the server carries a single
stream.

---

# 23. Encoder metadata

Metadata behavior depends on server type.

## Icecast / RSAS

Metadata is pushed using:

```text
GET /admin/metadata?mode=updinfo&mount=...&song=...
```

with Basic authentication.

## Shoutcast v1

Metadata uses:

```text
GET /admin.cgi?pass=...&mode=updinfo&song=...
```

on the admin port and uses the documented butt-compatible:

```text
ShoutcastDSP (Mozilla Compatible)
```

user agent.

Titles are percent-encoded.

Frontend metadata behavior also respects:

```text
dontSendMetadata
substituteTitle
btitleMode
titleFormat
updateEverySec
updateMode
```

---

# 24. Listener statistics

Icecast and RSAS:

```text
/status-json.xsl
```

Shoutcast v1:

```text
/7.html
```

The Shoutcast response is a CSV-like record containing fields such as:

```text
current
status
peak
max
unique
bitrate
...
```

A Shoutcast status value of:

```text
1
```

is treated as stream-up.

---

# 25. OPUS behavior

OPUS is a special case.

The UI can expose a 44.1 kHz sample-rate choice, but FFmpeg's libopus encoder
accepts only the supported Opus rates.

Setia therefore forces OPUS to:

```text
48,000 Hz
```

regardless of the configured row sample rate.

Other codecs retain their configured sample rate.

This prevents the previous failure:

```text
Specified sample rate 44100 is not supported by the libopus encoder
```

which previously caused repeated encoder pipe-error cycles.

---

# 26. TLS encoder streams

TLS-capable encoder rows wrap their raw source socket in Python TLS before
performing the protocol handshake.

Certificate verification behavior is controlled by:

```text
BROADCAST_TLS_VERIFY
```

The documented default is:

```text
0
```

for self-signed/station-tooling compatibility.

For stricter certificate verification:

```text
BROADCAST_TLS_VERIFY=1
```

---

# 27. Encoder 409 recovery

## 27.1 What HTTP 409 means

For Icecast, HTTP 409 indicates:

```text
Mountpoint in use
```

This can happen even when the server-side source connection is already dead but
the server has not yet released the mount.

A network interruption can therefore produce:

```text
encoder dies
   ↓
server still considers mount occupied
   ↓
reconnect
   ↓
409
   ↓
retry
   ↓
409 again
```

---

## 27.2 Previous root causes

The encoder previously had three related problems:

1. Source sockets had no effective lifetime timeouts, allowing stalled `sendall()`
   or handshake reads to block.
2. There was no TCP keepalive and aborting used an ordinary close, allowing
   stale connections to linger on the server.
3. Restart could create a second worker while the first stuck worker was still
   alive, causing two source connections to compete for one mount.

---

## 27.3 Current defenses

The encoder service includes:

| Defense | Purpose |
|---|---|
| 15 s source stall timeout | Bound a dead/stalled connection |
| 10 s connect/handshake timeout | Prevent a silent server from hanging a worker |
| `SO_SNDBUF` cap at 256 KB | Make stalls surface sooner |
| TCP keepalive | Detect silent dead paths |
| `SO_LINGER(1,0)` + shutdown + close | Force hard teardown |
| reason-phrase error reporting | Show `Mountpoint in use` instead of only `409` |
| serialized lifecycle lock | Prevent concurrent lifecycle races |
| restart wait/duplicate guard | Prevent two workers fighting over one mount |
| cycle-generation guard | Prevent stale FFmpeg callbacks corrupting current state |

The documented keepalive values are approximately:

```text
idle:     10 s
interval:  5 s
probes:   3
```

---

# 28. How to troubleshoot persistent 409s

If a 409 appears immediately and continuously while the network is healthy, the
encoder-fix notes identify these operational causes before assuming a code defect:

### 1. Two Setia encoder rows use the same server + mount

Only one source client should own the mount.

### 2. Two backend instances are running

Check whether another Setia process is active.

### 3. Another source client owns the mount

Examples listed in the source notes:

```text
butt
liquidsoap
FFmpeg
```

Stop the competing client or use another mount.

---

# 29. Release 1.0.0 access control

Release 1.0.0 adds a full account system.

## 29.1 First visit

The browser calls:

```text
GET /api/v1/auth/state
```

The server selects among:

```text
onboarding
login
panel
```

When the user table is empty, the onboarding form creates the first account as:

```text
System
```

Once an account exists, onboarding is no longer available.

---

# 30. Passwords and sessions

Passwords use the Python standard-library scrypt implementation with the documented
parameters:

```text
N = 2^14
r = 8
p = 1
key = 32 bytes
```

Each user gets a random salt.

The API avoids distinguishing whether an attempted username exists when credentials
are wrong.

Sessions are:

- opaque
- 32-byte URL-safe tokens
- stored in the `sessions` table
- valid for a seven-day sliding lifetime
- `last_seen` writes throttled to once per minute

The session is sent as:

```text
HttpOnly bcast_session cookie
```

and duplicated in JSON so scripts and `file://` use can send:

```text
Authorization: Bearer <token>
```

---

# 31. Authentication endpoints

All are under:

```text
/api/v1
```

| Endpoint | Purpose |
|---|---|
| `GET /auth/state` | Determine onboarding/login/panel state |
| `POST /auth/onboard` | Create initial System account |
| `POST /auth/login` | Sign in |
| `POST /auth/set-password` | Redeem enrollment code and set password |
| `POST /auth/logout` | Revoke current session |
| `POST /auth/change-password` | Change own password |
| `GET /duress` | Read duress status |
| `POST /duress` | Arm/disarm duress |

User management:

```text
GET    /users
POST   /users
PATCH  /users/{id}
DELETE /users/{id}
POST   /users/{id}/enroll
```

---

# 32. Roles and capabilities

Role order from least to most:

```text
No Access
Auditor
DJ
Program Director
Broadcast Engineer
System
```

Capability matrix:

| Capability | System | Engineer | Director | DJ | Auditor | No Access |
|---|:---:|:---:|:---:|:---:|:---:|:---:|
| Read | ✓ | ✓ | ✓ | ✓ | ✓ | — |
| Automation | ✓ | ✓ | ✓ | ✓ | — | — |
| Library | ✓ | ✓ | ✓ | ✓ | — | — |
| Encoders | ✓ | ✓ | — | — | — | — |
| Automation settings | ✓ | ✓ | ✓ | — | — | — |
| System settings | ✓ | — | — | — | — | — |
| User view/manage | ✓ | ✓ (within ceiling) | ✓ (within ceiling) | — | — | — |
| Duress | ✓ | — | — | — | — | — |

The backend enforces this matrix even when the frontend hides or disables controls.

---

# 33. User-management guardrails

Managers have escalation ceilings.

A manager:

- may only assign roles at or below their ceiling
- cannot edit accounts at or above their own ceiling
- cannot demote themselves through the protected role path
- cannot remove the last System account
- causes target sessions to be revoked when changing role

At least one System account must always survive.

---

# 34. CLI provisioning

Run the backend:

```bash
python run.py
```

Create users:

```bash
python run.py create user role=system alice
python run.py create user role=pd sam
python run.py create user role=dj kim email=kim@station.example
```

Role aliases include:

```text
system
engineer
be
pd
dj
auditor
none
```

List users:

```bash
python run.py user list
```

Reset a password:

```bash
python run.py password reset kim
```

Manage duress:

```bash
python run.py duress on
python run.py duress off
python run.py duress status
```

`create user` creates an account without a password and prints a one-time
enrollment code.

The new user then goes to:

```text
Set a password
```

and supplies:

```text
username
enrollment code
new password
```

Codes are hashed, single-use, and can be reissued.

---

# 35. Duress mode

Duress is a System-only emergency control.

It can be armed through:

```text
Access Control -> Duress Switch
```

or:

```bash
python run.py duress on
```

While active:

1. all non-System sessions are revoked
2. accounts below System effectively become No Access
3. affected login attempts return HTTP 503
4. non-System API calls return:
   ```json
   {
     "error": "Under Duress mode"
   }
   ```

System accounts continue to operate.

Only System can disarm:

```text
POST /api/v1/duress
```

with:

```json
{
  "enabled": false
}
```

After disarming, users whose sessions were revoked must log in again.

The UI exposes:

```text
Duress Active
```

and an explanatory login banner.

---

# 36. Legacy machine-token authentication

The project retains its pre-1.0 machine-token hook.

Enable it through:

```text
PUT /api/v1/settings
```

with:

```json
{
  "auth": {
    "required": true,
    "token": "long-random-string"
  }
}
```

Or pre-arm it with:

```bash
BROADCAST_AUTH_REQUIRED=1
BROADCAST_AUTH_TOKEN=...
```

REST clients then send:

```text
Authorization: Bearer <token>
```

WebSockets use:

```text
ws://host:8000/ws?token=<token>
```

For public deployments, the source notes recommend placing the server behind HTTPS.

---

# 37. Broadcast control

Master broadcast state is available through:

```text
POST /api/v1/broadcast/onair
GET  /api/v1/broadcast/stats
```

The Settings panel also exposes the master broadcast toggle.

Frontend status indicators use `broadcast:stats` to drive:

- ON AIR pill
- listener count
- stream information
- per-encoder state

---

# 38. Frontend architecture

The source notes describe the visual markup as remaining byte-for-byte the same
Tailwind markup, with the application script rewritten and roughly 63 additive
IDs/handlers added.

The important change is behavioral:

```text
Original demo:
browser -> in-memory arrays

Setia:
browser -> REST/WebSocket/WebRTC -> backend -> persistent state
```

---

# 39. Frontend-to-API map

| UI action | Setia backend |
|---|---|
| Page load | `GET /bootstrap` |
| Add track to playlist | `POST /playlists/{tabId}/items` |
| Play/pause | `POST /transport/play` / `pause` |
| Stop | `POST /transport/stop` |
| Previous/next | `POST /transport/prev` / `next` |
| Volume | `POST /transport/volume` |
| Delete playlist item | `DELETE /playlists/{tabId}/items/{index}` |
| Clear playlist | `DELETE /playlists/{tabId}/items` |
| Library create | `POST /libraries` |
| Library delete | `DELETE /libraries/{id}` |
| File browser | `GET /fs/browse` |
| Import | `POST /libraries/{id}/import` |
| Upload | `POST /libraries/{id}/upload` |
| Track edit | `PATCH /tracks/{uid}` |
| Track waveform | `GET /tracks/{uid}/waveform` |
| Track audio | `GET /automation/stream/{uid}` |
| Cart trigger | `POST /carts/{key}/trigger` |
| Cart stop | `POST /carts/{key}/stop` |
| Cart assign | `PATCH /carts/{key}` |
| File type create | `POST /file-types` |
| File type edit | `PATCH /file-types/{id}` |
| File type delete | `DELETE /file-types/{id}` |
| Save settings | `PUT /settings` |
| Add encoder | `POST /encoders` |
| Edit encoder | `PATCH /encoders/{idx}` |
| Delete encoder | `DELETE /encoders/{idx}` |
| Restart encoder | `POST /encoders/{idx}/restart` |
| Connect encoder | `POST /encoders/{idx}/connect` |
| Disconnect encoder | `POST /encoders/{idx}/disconnect` |
| Broadcast on-air | `POST /broadcast/onair` |
| Mic | `POST /webrtc/studio-mic/whip` |
| Monitor | `POST /webrtc/master-monitor/whep` |

---

# 40. Encoder lifecycle controls

Release 1.0.0 changes encoder behavior so live connections can be explicitly
controlled.

### Connect

```text
POST /api/v1/encoders/{idx}/connect
```

The encoder is enabled and starts streaming.

### Disconnect

```text
POST /api/v1/encoders/{idx}/disconnect
```

The encoder is disabled and immediately torn down.

Teardown includes:

- socket abort
- FFmpeg termination
- immediate status transition

### Disable while live

The normal `enabled` setting now follows the same teardown path.

A connected encoder that becomes disabled is stopped within the documented engine
cycle instead of remaining falsely "enabled" until a later reconnect attempt.

Intentional disconnects are not reported as red encoder errors.

---

# 41. Settings

The settings API is:

```text
PUT /api/v1/settings
```

The backend deep-merges sections.

Major sections are:

```text
general
playback
cartwall
mic
broadcast
auth
```

Examples of settings include:

### General

```text
studioIdentifier
operatorRole
timezone
confirmStopOnAir
autoArchiveLogDaily
```

### Playback

```text
fading.fadeOutOnStopSec
fading.fadeOutOnNextSec
fading.fadeOutOnPauseSec
fading.crossfadeCurveShape
silentOutputWhenIdle
autoAdvance
browserMonitor
```

### Cart Wall

```text
cartFadeInSec
cartFadeOutSec
enableDucking
duckPercent
```

### Mic

```text
gainDb
duckPercent
```

### Broadcast

```text
masterEnabled
stationInfo
telemetry
```

The implementation specifically preserves explicit zero values instead of replacing
them with defaults through expressions such as `value or default`.

---

# 42. REST API quick reference

```text
GET    /api/v1/health
GET    /api/v1/bootstrap

POST   /api/v1/libraries
DELETE /api/v1/libraries/{id}
GET    /api/v1/fs/browse
POST   /api/v1/libraries/{id}/import
POST   /api/v1/libraries/{id}/upload

PATCH  /api/v1/tracks/{uid}
DELETE /api/v1/tracks/{uid}
POST   /api/v1/tracks/batch
POST   /api/v1/tracks/analyze
POST   /api/v1/tracks/{uid}/analyze
GET    /api/v1/tracks/{uid}/waveform
GET    /api/v1/automation/stream/{uid}

POST   /api/v1/libraries/{id}/tracks
DELETE /api/v1/libraries/{id}/tracks

POST   /api/v1/playlists
POST   /api/v1/playlists/{tabId}/items
PATCH  /api/v1/playlists/{tabId}/items/{index}
DELETE /api/v1/playlists/{tabId}/items/{index}
DELETE /api/v1/playlists/{tabId}/items

POST   /api/v1/transport/play
POST   /api/v1/transport/pause
POST   /api/v1/transport/stop
POST   /api/v1/transport/next
POST   /api/v1/transport/prev
POST   /api/v1/transport/volume
GET    /api/v1/transport/state

PATCH  /api/v1/carts/{key}
POST   /api/v1/carts/{key}/trigger
POST   /api/v1/carts/{key}/stop
POST   /api/v1/carts/stop-all

POST   /api/v1/file-types
PATCH  /api/v1/file-types/{id}
DELETE /api/v1/file-types/{id}
GET    /api/v1/file-types

PUT    /api/v1/settings

POST   /api/v1/encoders
PATCH  /api/v1/encoders/{idx}
DELETE /api/v1/encoders/{idx}
POST   /api/v1/encoders/{idx}/restart
POST   /api/v1/encoders/{idx}/connect
POST   /api/v1/encoders/{idx}/disconnect

POST   /api/v1/broadcast/onair
GET    /api/v1/broadcast/stats

POST   /api/v1/webrtc/master-monitor/whep
POST   /api/v1/webrtc/studio-mic/whip
GET    /api/v1/webrtc/status

GET    /api/v1/auth/state
POST   /api/v1/auth/onboard
POST   /api/v1/auth/login
POST   /api/v1/auth/set-password
POST   /api/v1/auth/logout
POST   /api/v1/auth/change-password

GET    /api/v1/users
POST   /api/v1/users
PATCH  /api/v1/users/{id}
DELETE /api/v1/users/{id}
POST   /api/v1/users/{id}/enroll

GET    /api/v1/duress
POST   /api/v1/duress

WS     /ws
```

---

# 43. Project layout

```text
app/
├── main.py
├── auth.py
├── api.py
├── engine.py
├── analysis.py
├── encoders.py
├── webrtc_service.py
├── media.py
├── db.py
└── config.py

static/
├── index.html
├── audio-worklet/
│   └── noise-processor.js
└── wasm/
    └── rnnoise.wasm            # optional

tools/
├── fake_icecast.py
└── debug/
    ├── strict_icecast.py
    ├── legacy_icecast.py
    ├── shoutcast_v1.py
    ├── repro_409.py
    ├── repro_stall.py
    ├── stall_icecast.py
    └── repro_recovery.py

scripts/
├── e2e_test.py
├── test_auth_rbac.py
└── test_butt_encoder.py

run.py
requirements.txt
```

Additional project documentation:

```text
INTEGRATION_GUIDE.md
ALIGNED_FRONTEND.md
RELEASE_1.0.0.md
ENCODER_BUTT_FIX.md
ENCODER_409_FIX.md
```

---

# 44. Database model

The documented SQLite schema includes core entities for:

```text
libraries
file_type_tags
tracks
playlist_items
cart_pads
encoders
settings
event_log
```

Release 1.0.0 adds:

```text
users
sessions
```

and a duress setting.

SQLite runs in WAL mode.

Existing encoder databases are migrated to include:

```text
server_type
```

with:

```text
icecast
```

as the default.

---

# 45. Diagnostics and test environment

## Fake Icecast

Run:

```bash
python tools/fake_icecast.py --port 9320
```

This provides a local Icecast stand-in that can accept source connections, log
metadata pushes, and fake listener statistics.

## End-to-end tests

Run:

```bash
python scripts/e2e_test.py
```

The test suite exercises combinations of:

- playout
- WebSocket telemetry
- auto-advance
- scheduled crossfades
- cart ducking
- mix automation
- silence analysis
- playlist reordering
- HTTP 206 scrubbing
- uploads
- encoder streaming
- encoder lifecycle
- auth token behavior
- WebRTC

## Access-control tests

```bash
python scripts/test_auth_rbac.py
```

Covers:

- onboarding
- roles
- permissions
- user enrollment
- role ceilings
- duress
- session handling

## Butt compatibility tests

```bash
python scripts/test_butt_encoder.py
```

Covers:

- legacy Icecast PUT→SOURCE fallback
- Shoutcast v1 DSP handshake
- metadata
- listener statistics
- invalid-password behavior
- OPUS behavior
- server-type API plumbing

---

# 46. Validation-history note

The source notes come from multiple implementation stages, so their reported test
counts are not all the same snapshot.

Documented figures include:

- `INTEGRATION_GUIDE.md`: **73 checks** for the earlier integration baseline.
- `ALIGNED_FRONTEND.md`: **122/122** for an aligned-frontend/e2e snapshot.
- `ENCODER_BUTT_FIX.md`: **36/36** butt-compatibility checks and **122/122**
  e2e with optional WebRTC dependencies present; **115/117** when the optional
  WebRTC modules were absent.
- `RELEASE_1.0.0.md` / release README: **131/131** e2e, **65/65** access-control,
  and **36/36** butt-compatibility checks.

These numbers should be treated as revision-specific validation results, not as
a single combined test total.

---

# 47. Operational workflows

## Start Setia

```bash
pip install -r requirements.txt
python run.py
```

Open:

```text
http://localhost:8000/
```

---

## First-time operator setup

1. Open the panel.
2. Complete onboarding and create the first System account.
3. Open Media Library.
4. Load Starter Setup.
5. Create/import/upload media.
6. Verify file types.
7. Build the playlist.
8. Configure playback/crossfade settings.
9. Configure Cart Wall pads.
10. Configure one or more encoders.
11. Connect the encoder and enable the master broadcast switch.
12. Verify ON AIR and listener statistics.

---

## Add a track from a file

```text
Media Library
   ↓
Add File / Add Folder
   ↓
Server Browser
   ↓
Select files
   ↓
Import
   ↓
ffprobe + waveform
   ↓
background silence analysis
   ↓
library + playlist state update
```

---

## Broadcast a station

```text
Playlist
   ↓
Transport play
   ↓
Deck A/B engine
   ↓
master 48 kHz PCM bus
   ↓
encoder worker
   ↓
Icecast / RSAS / Shoutcast v1
   ↓
listeners
```

---

# 48. Troubleshooting guide

## UI says Simulation Mode

Check:

```text
BROADCAST_FFMPEG
BROADCAST_FFPROBE
```

and verify FFmpeg is installed and executable.

Simulation is intentionally expected when FFmpeg is unavailable.

---

## Media imports do not work

Check:

1. `BROADCAST_MEDIA_ROOT`
2. the file is under the configured media root
3. FFmpeg/ffprobe are available
4. the server browser did not reject the path as traversal
5. the toast stack for the import response
6. `library:updated` / bootstrap refresh

The frontend intentionally refreshes immediately after imports/uploads so a
WebSocket delay does not make a successful import look like a no-op.

---

## Playlist changes do not appear in another tab

Verify:

```text
/ws
```

is connected.

The status bar displays:

```text
API • Live
```

or:

```text
Reconnecting…
```

The server, rather than the local browser store, owns playlist state.

---

## Encoder shows 409

Interpret the reason as:

```text
Mountpoint in use
```

Then check:

- another encoder row using the same mount
- another Setia process
- butt/liquidsoap/FFmpeg connected to the same mount
- a recently interrupted source connection still held by Icecast

The encoder's bounded timeout/keepalive/RST logic is designed to recover from
server-side stale connections, but a genuinely active competing source must still
be removed.

---

## Encoder shows `invalid source user/password`

Check the configured source credentials.

For Icecast, this is associated with HTTP 401.

For Shoutcast v1, the DSP handshake can return:

```text
invalid password
```

---

## Shoutcast v1 does not connect

Verify:

- the row type is `Shoutcast v1`
- the configured port is the **admin port**
- Setia is connecting to that port + 1 for the source socket
- the password is correct
- the server is actually Shoutcast v1/DSP-compatible

Do not rely on the mount field for Shoutcast v1; it is ignored by this protocol
path.

---

## OPUS encoder keeps dying

Make sure the row is using OPUS.

Setia forces OPUS to:

```text
48 kHz
```

This avoids the unsupported 44.1 kHz libopus configuration described in the
encoder notes.

---

## WebRTC is unavailable

Check:

```text
aiortc
av
BROADCAST_STUN
```

The rest of the engine can still operate without WebRTC; the frontend exposes
capability state.

---

# 49. Frontend visual design

Release 1.0.0 applies a flat rebrand.

Design characteristics:

- no gradients
- no glass effects
- minimal/no drop shadows
- consistent hairline borders
- CSS-variable-driven surfaces and text
- System / Light / Dark theme modes
- responsive OS theme behavior in System mode

Typography:

```text
Mona Sans
Geist Mono
```

with native platform fallbacks such as:

```text
San Francisco
SF Mono
Menlo
```

The theme preference is stored in:

```text
localStorage.broadcast_theme
```

and cycles:

```text
System -> Light -> Dark
```

The auth UI adds:

- onboarding
- login
- set-password
- duress banner

The Access Control UI adds:

- user table
- create-user dialog
- enrollment-code dialog
- role legend
- duress switch

---

# 50. Frontend realtime UX details

The aligned frontend adds a global toast stack.

Toasts report:

```text
imports
uploads
saves
errors
```

and are visible regardless of the current tab.

The navigation also exposes:

```text
API • Live
API • Reconnecting…
Simulation Mode
```

The Now Playing UI can display:

- real waveform peaks
- active deck
- current/next track
- elapsed/remaining time
- crossfade status
- mix-point marker
- silence markers
- ON AIR state

The waveform deliberately renders empty when no actual track exists; fake random
waveforms were removed.

---

# 51. API + UI security model

Setia uses layered access control.

Conceptually:

```text
request
  ↓
public/exempt checks
  ↓
duress handling
  ↓
legacy machine token
  ↓
session authentication
  ↓
capability authorization
  ↓
endpoint-level safety checks
```

The frontend's `can(...)` logic only improves usability. The backend remains the
authoritative security boundary.

For production deployments:

- use HTTPS/TLS
- use a strong auth token where legacy machine authentication is needed
- keep the media root restricted to the intended ingest directory
- do not expose the station control plane directly to an untrusted network

---

# 52. Design principles reflected by the implementation

Setia's documented implementation consistently follows a few important principles.

### Server-authoritative state

The browser is a control surface, not the source of truth.

### Graceful degradation

Missing FFmpeg should reduce audio capability rather than make the UI entirely
dead.

### Bounded realtime operations

Network operations are given timeouts and failure paths so workers do not become
permanently stuck.

### Explicit lifecycle control

Encoder start/stop/restart operations are serialized and generation-guarded.

### Background analysis

Silence detection never blocks normal playback.

### Compatibility-first streaming

The encoder source client intentionally follows the behavior expected by established
broadcast tooling such as butt.

### Persistent configuration

Libraries, playlists, settings, encoders, users, and sessions are represented on
the server rather than being ephemeral browser state.

---

# 53. Reference implementation files

The most important implementation files are:

| File | Responsibility |
|---|---|
| `app/main.py` | FastAPI application, lifespan, middleware, WebSocket, WHIP/WHEP |
| `app/auth.py` | authentication, sessions, capabilities, duress |
| `app/api.py` | REST endpoint implementation |
| `app/engine.py` | master audio engine and playback automation |
| `app/analysis.py` | asynchronous silence-analysis worker |
| `app/encoders.py` | streaming encoder workers, source protocol, metadata, stats |
| `app/webrtc_service.py` | aiortc monitor and microphone paths |
| `app/media.py` | import, ffprobe, waveform, silence support, range streaming, file browsing |
| `app/db.py` | SQLite schema and migration |
| `app/config.py` | environment-driven configuration |
| `run.py` | server and administrative CLI |
| `static/index.html` | aligned Setia control panel |
| `static/audio-worklet/noise-processor.js` | browser microphone noise processing |

---

# 54. Summary

Setia is a complete browser-operated broadcast playout stack.

Its core runtime is:

```text
Media Library
   ↓
Playlist / Automation
   ↓
Deck A + Deck B
   ↓
Crossfade / Silence / Mix Automation
   ↓
Master 48 kHz PCM Bus
   ├── Cart Wall
   ├── Microphone
   ├── WebRTC monitor
   └── Encoder workers
            ├── Icecast / RSAS
            └── Shoutcast v1
```

The control layer is:

```text
FastAPI
   ├── REST API
   ├── WebSocket realtime bus
   ├── WebRTC endpoints
   ├── authentication/RBAC
   └── SQLite persistence
```

The current documented implementation also includes the Release 1.0.0 hardening
around account access, duress handling, live encoder lifecycle control, flat
theming, robust source-client behavior, OPUS compatibility, and 409 recovery.

For day-to-day operation, the most important rules are:

1. Let the server own playlist and library state.
2. Keep the media browser rooted inside `BROADCAST_MEDIA_ROOT`.
3. Treat crossfade values as track/type-resolved automation settings.
4. Remember that Shoutcast v1 connects on **admin port + 1** and ignores mounts.
5. Remember that OPUS is always encoded at **48 kHz**.
6. Investigate persistent Icecast 409s for duplicate/competing source clients.
7. Use the release 1.0.0 access-control model for operator accounts.
8. Keep HTTPS and restricted network exposure in mind for production use.

---

## Appendix A — Source documentation coverage

This guide consolidates the following source material:

- **`README.md`** — system purpose, feature set, startup, architecture, tests,
  component layout, and configuration.
- **`INTEGRATION_GUIDE.md`** — REST contracts, WebSocket contracts, frontend
  integration, WebRTC, crossfade/mix automation, silence analysis, and API maps.
- **`ALIGNED_FRONTEND.md`** — frontend synchronization model, UI-to-endpoint mapping,
  realtime behavior, uploads, track tool behavior, and Release 1.0.0 UI additions.
- **`RELEASE_1.0.0.md`** — authentication, roles/capabilities, duress, CLI
  provisioning, encoder lifecycle changes, and visual rebrand.
- **`ENCODER_BUTT_FIX.md`** — butt-compatible Icecast/Shoutcast source protocol,
  metadata, statistics, OPUS handling, server type support, and compatibility tests.
- **`ENCODER_409_FIX.md`** — Icecast 409 root cause, socket lifecycle hardening,
  duplicate-worker prevention, recovery behavior, and diagnostics.

When these documents describe different implementation snapshots, this guide keeps
the distinction instead of silently treating historical test numbers or behavior
as one undifferentiated release.
