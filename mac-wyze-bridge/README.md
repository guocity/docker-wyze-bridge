# Mac Wyze Bridge

Run Wyze cameras as standalone Apple Home accessories from the macOS terminal. go2rtc supplies the compressed camera stream. FFmpeg uses VideoToolbox to decode, scale, and encode the HomeKit video, and HAP-NodeJS handles HomeKit pairing, multi-tier live streaming, and HKSV recording from a five-second prebuffer. Console logs show camera availability, motion, live views, and recording activity.

## Install

Use Node.js 24 or 26, a recent FFmpeg with VideoToolbox, `scale_vt`, and libopus, and go2rtc 1.10.0. The go2rtc [release page](https://github.com/AlexxIT/go2rtc/releases/tag/v1.10.0) has native `darwin_arm64` and `darwin_amd64` archives. Place the extracted binary in `bin/go2rtc` or on your PATH as `go2rtc`. For a different location, set `GO2RTC` or set `"go2rtc"` in the config to the binary's absolute path. Homebrew's FFmpeg includes the required codecs and filters.

From this directory:

```sh
brew install ffmpeg
npm ci
cp config.example.json config.json
```

## Configure and run

Set `bind` to the Mac's LAN interface or IP address. List cameras in `config.json`, using a unique `id` for each. Choose one source per camera.

| Source | Camera settings | Camera requirements |
| --- | --- | --- |
| Wyze local P2P | `"wyze": "Exact Wyze nickname"` | Compatible DTLS firmware and a local route to the camera |
| Wyze WebRTC | `"wyze": "Exact Wyze nickname", "transport": "webrtc"` | WebRTC support on the camera and access to Wyze signaling while the bridge runs |
| Camera RTSP | `"rtsp": "rtsp://user:password@camera/stream"` | A working RTSP stream from the camera |

For either Wyze transport, set `WYZE_EMAIL`, `WYZE_PASSWORD`, `WYZE_API_ID`, and `WYZE_API_KEY` in a private environment file. The existing bridge's `API_ID` and `API_KEY` names also work. Discovery prints camera nicknames and saves stream details in the private state directory. If you are using the parent checkout's `.env`:

```sh
node --env-file=../.env bridge.mjs discover
node --env-file=../.env bridge.mjs check
node --env-file=../.env bridge.mjs run
```

For a direct RTSP source, skip discovery. After discovery, a local P2P camera also works without loading the Wyze login environment. For either case, use `node bridge.mjs check` and `npm start`.

### Start the M2 launch agent

Sign in to the M2 as `server-m2` and run the startup command over SSH if the launch agent is unloaded.

```sh
ssh server-m2@192.168.18.2 \
  'launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/local.mac-wyze-bridge.plist"'
```

To stop it for the current login session, run:

```sh
ssh server-m2@192.168.18.2 \
  'launchctl bootout "gui/$(id -u)/local.mac-wyze-bridge"'
```

The launch agent runs at sign-in. Its logs are `bridge.log` and `bridge-error.log` in the state directory.

A camera's requested `resolution` defaults to `1440p`. Use `1080p` if `check` reports a 1080p source. The bridge verifies source dimensions before it brings a camera online. Set `frameRate` to match the camera's usual source rate, for example `15` or `20`, to avoid upsampling video to 30 fps. The top two HomeKit tiers use this rate (`15`, `20`, `24`, `25`, or `30`; default `30`); the 360p tier stays at 15 fps. Resolution is unchanged. Motion compares 80×45 grayscale frames four times per second. A pixel counts as changed when its brightness differs by at least 25. Motion starts after two consecutive qualifying comparisons and stays active for 12 seconds after the last qualifying motion. Set `motionThreshold` to a fraction between 0 and 1 (default `0.04`, or 144 changed pixels at 80×45). Set `"motionPreviewSize": "160x90"` per camera if 80×45 misses distant motion. Decoder sharing still applies at either size.

Video decoding, scaling, and HEVC encoding use macOS VideoToolbox. On Apple silicon, FFmpeg uses one input decoder thread. The Opus encoder uses the camera’s native audio sample rate when supported, so an 8 kHz microphone can skip resampling to 48 kHz. Motion reuses a steady HomeKit decoder: it prefers the high tier for recording or high-tier live view and otherwise sticks with the current healthy medium or low tier. With no steady HomeKit preview, a standalone VideoToolbox worker decodes the configured camera stream. Switching sources seeds the next comparison from the new feed without clearing an active motion hold. A stalled shared worker is restarted, and the source dimensions and audio are rechecked if no steady replacement is available. The bridge first retries a failed worker within the current HomeKit stream. After a probe failure it uses full stream analysis and increases the retry delay from three seconds to a maximum of 30 seconds. Receiving motion-preview frames resets the delay.

Snapshots prefer a recent HomeKit keyframe and fall back to RTSP if it cannot be decoded. Concurrent requests for the same size share one JPEG capture.

For slow Apple Home tiles or live views on a stream-only camera, set `"warmLive": "high"`. While streaming is allowed, the high tier keeps a recent keyframe ready for snapshots and live view even when HomeKit recording is off. Motion shares that worker, so the steady-state cost is one FFmpeg process per camera, including the cost of encoding the high tier. The lower tiers start on demand. Set `"warmLive": true` to keep both the high and low tiers ready. The default `false` leaves live tiers on demand and lets HomeKit recording maintain its own prebuffer when enabled.

## Pair and record

Open Apple Home, choose **Add Accessory → More Options**, and use the setup code printed in the terminal. Use an updated iPhone and Home hub for the modern camera protocol. Enable **Stream & Allow Recording** and trigger motion to verify a clip in Apple Home.

If the setting falls back to **Stream**, retry while the camera is online and check `bridge.log` for that camera. `HomeKit recording setting on (write)` means the bridge received the recording toggle. The `HomeKit recording provisioning` messages show which setup writes arrived from the hub and whether the bridge accepted or refused them. A working live view does not verify recording setup. If no setup writes arrive, check the active Home hub and its connection to the Mac before removing or re-pairing the camera.

A short interruption of an online video feed is treated as a reconnect so HomeKit can hold active views and recordings. If the feed does not return during the grace period, the bridge marks it offline and continues retrying.

The RTSP relay binds to loopback on port 18554 by default. HomeKit listens on the selected interface, starting at port 51950 and adding one port per camera. The bridge uses local mDNS discovery and dynamic media ports. Press Ctrl-C to stop it.

State lives in `~/Library/Application Support/Mac Wyze Bridge` by default. Keep this directory and each camera's `id` across restarts to preserve its pairing. The state includes setup codes, Wyze stream credentials, and HomeKit pairing keys. Set `stateDir` to an absolute path if running independent instances. Give each instance its own RTSP and HomeKit ports.

## Test

```sh
npm test
npm run test:media
```

The media test starts temporary native go2rtc and HomeKit processes, uses a generated 1440p RTSP camera, and checks motion, a JPEG snapshot, all three HEVC resolutions and frame rates, Opus audio, and shutdown. Set `GO2RTC` to an absolute binary path when it is outside PATH. Home hub negotiation, remote live view, and iCloud delivery require a real Apple Home test.

### Benchmark motion CPU on macOS

```sh
npm run benchmark:motion -- - 15 2
npm run benchmark:motion -- /path/to/camera-clip.mp4 20 2
```

Use `-` for generated 1440p footage with synthetic motion cases, or provide a local 16:9 H.264/HEVC camera clip (at least 1080p). The last two arguments set the steady-state sampling time in seconds and the number of A/B rounds. The benchmark replays the same file through loopback RTSP for each run. It compares the old 160×90, high-tier-only sharing policy with the new 80×45 policy while idle, producing low-tier live video, and producing a high-tier prebuffer with audio. It checks the decoder count and reports combined Node, FFmpeg, and bridge go2rtc process CPU as a percentage of one core. It excludes the fixture publisher, Apple Home clients, iCloud, and CPU billed to macOS VideoToolbox services. With a local clip, it also prints detection timestamps for each preview size (first two minutes); compare them with the actual event times. Use real camera footage and Apple Home to validate sensitivity and recording behavior before relying on synthetic results.

The `check` command retries a failed initial stream probe once. If local P2P reports a discovery timeout, check that the Mac can reach the camera's LAN address. Wyze discovery can still list a camera when its firmware or network prevents direct streaming. Where the model supports it, try the WebRTC or firmware RTSP option.
