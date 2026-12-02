[![Docker](https://github.com/mrlt8/docker-wyze-bridge/actions/workflows/docker-image.yml/badge.svg)](https://github.com/mrlt8/docker-wyze-bridge/actions/workflows/docker-image.yml)
[![GitHub release (latest by date)](https://img.shields.io/github/v/release/mrlt8/docker-wyze-bridge?logo=github)](https://github.com/mrlt8/docker-wyze-bridge/releases/latest)
[![Docker Image Size (latest semver)](https://img.shields.io/docker/image-size/mrlt8/wyze-bridge?sort=semver&logo=docker&logoColor=white)](https://hub.docker.com/r/mrlt8/wyze-bridge)
[![Docker Pulls](https://img.shields.io/docker/pulls/mrlt8/wyze-bridge?logo=docker&logoColor=white)](https://hub.docker.com/r/mrlt8/wyze-bridge)

# WebRTC/RTSP/RTMP/HLS Bridge for Wyze Cam

![479shots_so](https://user-images.githubusercontent.com/67088095/224595527-05242f98-c4ab-4295-b9f5-07051ced1008.png)


Create a local WebRTC, RTSP, RTMP, or HLS/Low-Latency HLS stream for most of your Wyze cameras including the outdoor, doorbell, and 2K cams. 

No modifications, third-party, or special firmware required.

It just works!

Streams direct from camera without additional bandwidth or subscriptions.

Please consider ⭐️ starring or [☕️ sponsoring](https://ko-fi.com/mrlt8) this project if you found it useful, or use the [affiliate link](https://amzn.to/3NLnbvt) when shopping on amazon!


> [!IMPORTANT]
> As of May 2024, you will need an API Key and API ID from: https://support.wyze.com/hc/en-us/articles/16129834216731.

> [!WARNING]
> Please double check your router/firewall and do NOT forward ports or enable DMZ access to the bridge unless you know what you are doing!


![Wyze Cam V1](https://img.shields.io/badge/wyze_v1-yes-success.svg)
![Wyze Cam V2](https://img.shields.io/badge/wyze_v2-yes-success.svg)
![Wyze Cam V3](https://img.shields.io/badge/wyze_v3-yes-success.svg)
![Wyze Cam V3 Pro](https://img.shields.io/badge/wyze_v3_pro-yes-success.svg)
![Wyze Cam V4](https://img.shields.io/badge/wyze_v4-yes-success.svg)
![Wyze Cam Floodlight](https://img.shields.io/badge/wyze_floodlight-yes-success.svg)
![Wyze Cam Floodlight V2](https://img.shields.io/badge/wyze_floodlight_v2-yes-success.svg)
![Wyze Cam Pan](https://img.shields.io/badge/wyze_pan-yes-success.svg)
![Wyze Cam Pan V2](https://img.shields.io/badge/wyze_pan_v2-yes-success.svg)
![Wyze Cam Pan V3](https://img.shields.io/badge/wyze_pan_v3-yes-success.svg)
![Wyze Cam Pan Pro](https://img.shields.io/badge/wyze_pan_pro-yes-success.svg)
![Wyze Cam Outdoor](https://img.shields.io/badge/wyze_outdoor-yes-success.svg)
![Wyze Cam Outdoor V2](https://img.shields.io/badge/wyze_outdoor_v2-yes-success.svg)
![Wyze Cam Doorbell](https://img.shields.io/badge/wyze_doorbell-yes-success.svg)
![Wyze Cam Doorbell V2](https://img.shields.io/badge/wyze_doorbell_v2-yes-success.svg)

See the [supported cameras](#supported-cameras) section for additional information.


## Quick Start

Install [docker](https://docs.docker.com/get-docker/) and run:

```bash
docker run -p 8554:8554 -p 8888:8888 -p 5050:5000 -e WB_AUTH=false mrlt8/wyze-bridge
```

You can then use the web interface at `http://localhost:5050` where `localhost` is the hostname or ip of the machine running the bridge.

See [basic usage](#basic-usage) for additional information or visit the [wiki page](https://github.com/mrlt8/docker-wyze-bridge/wiki/Home-Assistant) for additional information on using the bridge as a Home Assistant Add-on.

## Apple Home cameras (without Scrypted)

The bridge can publish each enabled Wyze camera as a standalone Apple Home camera. Pair each camera once; the iPhone handles setup and the HomePod mini acts as the home hub. Auxiliary RTSP URLs (substreams and firmware proxies) are not paired separately.

1. Use a **Linux Docker host** on the same LAN as your iPhone and HomePod mini. Native HomeKit requires multicast DNS and dynamically allocated media ports. Docker Desktop on macOS is not supported by this setup; use a Linux host or a Linux VM with a bridged LAN interface.
2. Export `HOMEKIT_IP` with the Linux host’s LAN IPv4 address (for example, `export HOMEKIT_IP=192.168.1.50`). Start with `docker compose -f docker-compose.homekit.yml up -d --build`. Use this file instead of the standard sample, not alongside it. To adapt an existing Linux Compose service, build this checkout, use `network_mode: host`, remove `ports:`, set `HOMEKIT=true` and `HOMEKIT_IP`, and retain its `/tokens` volume and Wyze credentials.
3. Run `docker compose -f docker-compose.homekit.yml logs --tail=200 wyze-bridge` locally for the individual pairing codes. In Apple Home, choose **Add Accessory → More Options**, pick each camera, and enter its code. If Apple Home shows a Scrypted copy, remove the old copy after validating the new one; pairing and recording history do not migrate. Keep the codes and `/tokens/homekit` private; deleting the state requires re-pairing.
4. Open each camera in Apple Home and check its snapshot, live video, and audio (if `ENABLE_AUDIO=true`). Restart the container and verify the paired cameras reconnect. In **Home Settings → Home Hubs & Bridges**, check that the HomePod mini is connected.

Set `HOMEKIT_WARM_STREAMS=home-garage` in the Compose `.env` to keep that camera's go2rtc video connection open between Apple Home requests. Use comma-separated stream names to warm several cameras, or `true` to warm all of them. Recreate the bridge after changing the setting. A selected camera can return a recent cached snapshot while refreshing it in the background.

`HOMEKIT_FAST_PROBE_CAMERAS` accepts a comma-separated list of cameras for shorter FFmpeg live input analysis. Verify live video and audio after enabling it. Some cameras need the full probe to provide the information FFmpeg needs to start playback.

### HomeKit Secure Video (optional)

Set `HOMEKIT_RECORDING=true` and `MOTION_API=true` before starting the container. In Apple Home, choose **Stream & Allow Recording** for the camera. The HomePod mini and an eligible iCloud+ plan are required for recording. Trigger motion in front of each camera and verify that a clip appears and plays in the Home app. Enable Wyze event detection on each camera. While Apple Home has recording armed, the bridge keeps one RTSP reader open per camera. It buffers compressed video and optional AAC audio in RAM for about 94 seconds, subject to a 32 MiB limit per camera. A delayed Wyze event can rewind to the motion while its fragments are still buffered. An armed battery camera must keep streaming.

The HomeKit Compose file defaults to `HOMEKIT_RECORDING_COPY=true`, `HOMEKIT_MAX_FPS=15`, and `HOMEKIT_FFMPEG_THREADS=2`. Eligible H.264 recordings use the compressed source directly. Set `HOMEKIT_RECORDING_COPY=false` to transcode all recordings to the hub's selected format. Transcoding starts when the hub requests a clip and reads the same prebuffer. The FPS setting limits advertised rates and transcoded output.

**Experimental native-resolution test over classic HDS.** `HOMEKIT_RECORDING_COPY=native` lets a HomePod or Apple TV reporting version 27 or later try an original 2560×1440 or 3840×2160 clip when it selects 1080p. A HomePod mini on 27.2.1 rejected a 1440p H.264 test clip, and accepted the 1080p control. For normal classic HomeKit recording, use `HOMEKIT_RECORDING_COPY=true`. The HKSV3 service below advertises native 2K through the new camera protocol.

### Native 2K with HomeKit Secure Video 3

The optional `homekit-2k` service uses HAP-NodeJS 2.4's modern camera controller. It advertises 1440p, 1080p, and 360p live tiers and uses Apple's CMAF recording path. Pair its separate camera accessory with an Apple Home on iOS 27 or later and an updated home hub. The standard bridge can continue to serve the original camera during setup. The two accessories have independent Apple Home camera and recording settings.

Select one camera that delivers 2560×1440 RTSP video with audio. A 24 or 30 fps HEVC source can pass through at 1440p. An H.264 source needs a host that can encode 1440p HEVC in real time. The Raspberry Pi 4 has no supported HEVC encoder, and the tested Pi 4 could not perform that conversion in software fast enough. Lower tiers are encoded on demand even when the 1440p tier uses passthrough. Some clients may request those tiers, so the host also needs enough capacity to encode them. Motion is read from the existing bridge API, so enable `MOTION_API` on the bridge for recordings.

For a Linux host with a suitable source or encoder, add `HOMEKIT_2K_CAMERA=office-front` to the existing Compose `.env`. `HOMEKIT_2K_IP` defaults to `HOMEKIT_IP`. For a transcoded source, specify `HOMEKIT_2K_HEVC_ENCODER` as `hevc_nvenc` on a host that grants the container GPU access, or `libx265` on a sufficiently fast CPU. If the bridge requires authentication, set `HOMEKIT_2K_WB_API_KEY` to its bridge API key. Then add the override to your existing Compose files. For example:

```sh
docker compose -f docker-compose.homekit.yml -f docker-compose.homekit-pi4.yml \
  -f docker-compose.homekit-2k.yml up -d --build --no-deps homekit-2k
```

Read the new camera's pairing code from `tokens/homekit-2k/office-front/pairing.json` and keep that directory private. Enable recording for the new camera in Apple Home. Keep the pairing directory across restarts. Tier `1` in the service logs identifies the 1440p live stream and recording. On-demand recording starts when the home hub requests a clip, so the clip does not include the time before the request.

For Pi-hosted H.264 cameras, the service can run on a Mac on the HomePod's LAN and encode with VideoToolbox. Use Node.js 24 and FFmpeg/ffprobe. In one terminal forward the bridge's existing loopback services over SSH:

```sh
ssh -N -o ExitOnForwardFailure=yes \
  -L 127.0.0.1:18556:127.0.0.1:8556 \
  -L 127.0.0.1:11984:127.0.0.1:1984 \
  -L 127.0.0.1:15000:127.0.0.1:5000 user@raspberry-pi
```

In another terminal from the checkout, set the Mac's LAN IP and start the sidecar:

```sh
npm --prefix homekit-2k ci --ignore-scripts
HOMEKIT_2K_CAMERA=office-front HOMEKIT_2K_IP=192.168.1.51 \
  HOMEKIT_2K_RTSP_PORT=18556 HOMEKIT_2K_GO2RTC_PORT=11984 HOMEKIT_2K_BRIDGE_PORT=15000 \
  HOMEKIT_2K_STATE="$PWD/tokens/homekit-2k" node homekit-2k/index.mjs
```

Both processes need to run while the Mac serves the 2K accessory. The SSH forwards bind to loopback.

### Raspberry Pi 4 hardware acceleration

On a Pi 4 with the `bcm2835-codec` decoder (`/dev/video10`) and encoder (`/dev/video11`), set the following in the project `.env` so subsequent deployments keep using the Pi override:

```dotenv
COMPOSE_FILE=docker-compose.homekit.yml:docker-compose.homekit-pi4.yml
```

Run `docker compose up -d --build` from this checkout. The Pi override uses software decoding and hardware H.264 encoding by default. This combination used less CPU in the Pi 4 benchmark below. To opt into hardware decoding, set `HOMEKIT_H264_HW_DECODE=auto`. For HomeKit live and recording transcodes, this uses hardware decoding only when the recording prebuffer identifies an H.264 source no larger than 1920×1080. The **source** size matters, not the requested output size. Unknown inputs (including live streams without an active prebuffer), HEVC, and larger inputs use software decoding. Video copy and HEVC remux never decode.

With recording audio enabled, the Pi override uses `libfdk_aac` for the continuous prebuffer. Video passthrough does not eliminate this audio work. If using a custom FFmpeg build without `libfdk_aac`, set `HOMEKIT_AAC_ENCODER=aac`.

For cameras that deliver G.711 (PCMU or PCMA), set `HOMEKIT_DEFER_RECORDING_AUDIO` to a comma-separated list of their stream names. Use `true` if all cameras are compatible. The bridge buffers the source audio and encodes AAC when the Home hub requests a clip, reducing background CPU while keeping audio in recordings. Use the default setting for sources that deliver Opus.

If **all** cameras supply compatible H.264 at 1080p or below, set `HOMEKIT_H264_HW_DECODE=1` to also accelerate unknown inputs. Set it to `0` to keep hardware encoding but disable hardware decoding. After changing the setting, run `docker compose up -d` and verify live viewing and recorded playback in Apple Home. The base Compose file alone requires no video devices.

On Linux, allow LAN mDNS (UDP 5353), HAP TCP (one port per camera, starting at `51826`, configurable via `HOMEKIT_PORT`), and dynamically allocated SRTP UDP and recording TCP ports between the bridge and Apple devices. Do not forward these ports to the internet. The Compose stack reads go2rtc on loopback port `8556`. With bridge authentication enabled, go2rtc reads the local MediaMTX stream. With authentication disabled, it uses Wyze WebRTC signaling. Without the sidecar, leave `HOMEKIT_GO2RTC_API` and `HOMEKIT_RTSP_PORT` unset to read MediaMTX directly.

## Testing and Raspberry Pi benchmarks

From the repository root, with Python 3.12+, the packages from `app/requirements.txt`, and FFmpeg/ffprobe on `PATH`, run the offline suite:

```bash
PYTHONPATH=app python -m unittest discover -s test -v
```

The suite uses simulated camera/cloud/broker responses and local media fixtures; it does not require Wyze credentials. Media integration cases need FFmpeg with the H.264 and HEVC encoders. CI runs this suite separately from image publishing.

To benchmark the installed bridge image on a **Pi 4**, run this during a quiet period. The disposable container has no network, credentials, camera footage, or writable host mounts. It shares the codec devices with live streams, so it can briefly compete for resources.

```bash
docker run --rm -i --network none --cpus 2 \
  --device /dev/video10 --device /dev/video11 \
  --entrypoint python wyze-bridge-homekit:local - \
  --size 1280x720 --seconds 6 --runs 3 < test/benchmark_pi.py
```

Example: Raspberry Pi 4 Model B Rev 1.5, arm64, Homebridge FFmpeg 8.0. Median of three runs; CPU seconds are user + system time consumed by FFmpeg, **not** whole-host utilization. Video input was six seconds of synthetic 720p H.264 at 15 fps; transcodes scaled to 640×360. Audio input was 30 seconds of synthetic 8 kHz mono converted to 32 kHz AAC.

| Pipeline | CPU seconds | Speed vs. real time |
| --- | ---: | ---: |
| Copy compressed video | 0.074 | 82.77× |
| Software decode + software encode | 1.699 | 6.79× |
| Software decode + Pi encode | 1.405 | 8.14× |
| Pi decode + Pi encode | 3.943 | 2.85× |
| Native AAC | 0.751 | 45.30× |
| `libfdk_aac` | 0.407 | 92.38× |

For this workload, prefer passthrough; when transcoding is required, software decode plus Pi encode used less CPU than forcing both hardware devices. `libfdk_aac` used about 46% less CPU than native AAC. Repeat on your own image and verify real camera playback: synthetic throughput does not establish RTSP compatibility, motion-event latency, or idle CPU savings.

## What's Changed in v2.10.3

- FIX: Increased `MTX_WRITEQUEUESIZE` to prevent issues with higher bitrates.
- FIX: Restart RTMP livestream on fail (#1333)
- FIX: Restore user data on bridge restart (#1334)
- NEW: `SNAPSHOT_KEEP` Option to delete old snapshots when saving snapshots with a timelapse-like custom format with `SNAPSHOT_FORMAT`. (#1330)
  - Example for 3 min: `SNAPSHOT_KEEP=180`, `SNAPSHOT_KEEP=180s`, `SNAPSHOT_KEEP=3m`
  - Example for 3 days: `SNAPSHOT_KEEP=72h`, `SNAPSHOT_KEEP=3d`
  - Example for 3 weeks: `SNAPSHOT_KEEP=21d`, `SNAPSHOT_KEEP=3w`
- NEW: `RESTREAMIO` option for livestreaming via [restream.io](https://restream.io). (#1333)
  - Example `RESTREAMIO_FRONT_DOOR=re_My_Custom_Key123`

## What's Changed in v2.10.2

- FIX: day/night FPS slowdown for V4 cameras (#1287) Thanks @cdoolin and @Answer-1!
- NEW: Update battery level in WebUI

## What's Changed in v2.10.0/v2.10.1

FIXED: Could not disable `WB_AUTH` if `WB_API` is set. (#1304)

### WebUI Authentication

Simplify default credentials for the WebUI:

  - This will not affect users who are setting their own `WB_PASSWORD` and `WB_API`.
  - Default `WB_PASSWORD` will now be derived from the username part of the Wyze email address instead of using a randomly generated password.
    - Example: For the email address `john123@doe.com`, the `WB_PASSWORD` will be `john123`.
  - Default `WB_API` will be based on the wyze account for persistance.

### Stream Authentication

NEW: `STREAM_AUTH` option to specify multiple users and paths:

  - Username and password should be separated by a `:` 
  - An additional `:` can be used to specify the allowed IP address for the user. 
    - **This does NOT work with docker desktop**
    - Specify multiple IPs using a comma
  - Use the `@` to specify paths accessible to the user. 
    - Paths are optional for each user.  
    - Multiple paths can be specified by using a comma. If none are provided, the user will have access to all paths/streams 
  - Multiple users can be specified by using  `|` as a separator 

  **EXAMPLE**:

  ```
  STREAM_AUTH=user:pass@cam-1,other-cam|second-user:password@just-one-cam|user3:pass
  ```

  - `user:pass`  has access to `cam-1` and `other-cam`
  - `second-user:password` has access to `just-one-cam`
  - `user3:pass` has access to **all** paths/cameras

  See [Wiki](https://github.com/mrlt8/docker-wyze-bridge/wiki/Authentication#custom-stream-auth) for more information and examples.

### Recording via MediaMTX

Recoding streams has been updated to use MediaMTX with the option to delete older clips. 

Use `RECORD_ALL` or `RECORD_CAM_NAME` to enable recording.

- `RECORD_PATH` Available variables are `%path` or `{cam_name}`, `%Y` `%m` `%d` `%H` `%M` `%S` `%f` `%s` (time in strftime format).
- `RECORD_LENGTH` Length of each clip. Use `s` for seconds , `h` for hours. Defaults to `60s`
- `RECORD_KEEP` Delete older clips. Use `s` for seconds , `h` for hours. Set to 0s to disable automatic deletion. Defaults to `0s`

[View previous changes](https://github.com/mrlt8/docker-wyze-bridge/releases)

## FAQ

* How does this work?
  * It uses the same SDK as the app to communicate directly with the cameras. See [kroo/wyzecam](https://github.com/kroo/wyzecam) for details.
* Does it use internet bandwidth when streaming?
  * Not in most cases. The bridge will attempt to stream locally if possible but will fallback to streaming over the internet if you're trying to stream from a different location or from a shared camera. See the [wiki](https://github.com/mrlt8/docker-wyze-bridge/wiki/Network-Connection-Modes) for more details.
* Can this work offline/can I block all wyze services?
  * No. Streaming should continue to work without an active internet connection, but will probably stop working after some time as the cameras were not designed to be used without the cloud. Some camera commands also depend on the cloud and may not function without an active connection. See [wz_mini_hacks](https://github.com/gtxaspec/wz_mini_hacks/wiki/Configuration-File#self-hosted--isolated-mode) for firmware level modification to run the camera offline.
* Why aren't all wyze cams supported yet (OG/Doorbell Pro)?
  * These cameras are using a different SDK and will require a different method to connect and stream. See the awesome [cryze](https://github.com/carTloyal123/cryze) project by @carTloyal123.

## Compatibility

![Supports arm32v7 Architecture](https://img.shields.io/badge/arm32v7-yes-success.svg)
![Supports arm64v8 Architecture](https://img.shields.io/badge/arm64v8-yes-success.svg)
![Supports amd64 Architecture](https://img.shields.io/badge/amd64-yes-success.svg)
![Supports Apple Silicon Architecture](https://img.shields.io/badge/apple_silicon-yes-success.svg)

[![Home Assistant Add-on](https://img.shields.io/badge/home_assistant-add--on-blue.svg?logo=homeassistant&logoColor=white)](https://github.com/mrlt8/docker-wyze-bridge/wiki/Home-Assistant)
[![Homebridge](https://img.shields.io/badge/homebridge-camera--ffmpeg-blue.svg?logo=homebridge&logoColor=white)](https://sunoo.github.io/homebridge-camera-ffmpeg/configs/WyzeCam.html)
[![Portainer stack](https://img.shields.io/badge/portainer-stack-blue.svg?logo=portainer&logoColor=white)](https://github.com/mrlt8/docker-wyze-bridge/wiki/Portainer)
[![Unraid Community App](https://img.shields.io/badge/unraid-community--app-blue.svg?logo=unraid&logoColor=white)](https://github.com/mrlt8/docker-wyze-bridge/issues/236)

Should work on most x64 systems as well as on most modern arm-based systems like the Raspberry Pi 3/4/5 or Apple Silicon M1/M2/M3.

The container can be run on its own, in [Portainer](https://github.com/mrlt8/docker-wyze-bridge/wiki/Portainer), [Unraid](https://github.com/mrlt8/docker-wyze-bridge/issues/236), as a [Home Assistant Add-on](https://github.com/mrlt8/docker-wyze-bridge/wiki/Home-Assistant), locally or remotely in the cloud.



### Ubiquiti Unifi 

> [!NOTE]  
> Some network adjustments may be needed - see [this discussion](https://github.com/mrlt8/docker-wyze-bridge/discussions/891) for more information.

## Supported Cameras

> [!IMPORTANT]
> Some newer camera firmware versions may cause issues with remote access via P2P. Local "LAN" access seems unaffected at this time. A temporary solution is to use a VPN. See the [OpenVPN example](https://github.com/mrlt8/docker-wyze-bridge/blob/main/docker-compose.ovpn.yml).

| Camera                        | Model          | Tutk Support                                                 | Latest FW |
| ----------------------------- | -------------- | ------------------------------------------------------------ | --------- |
| Wyze Cam v1 [HD only]         | WYZEC1         | ✅                                                            | 3.9.4.x   |
| Wyze Cam V2                   | WYZEC1-JZ      | ✅                                                            | 4.9.9.x   |
| Wyze Cam V3                   | WYZE_CAKP2JFUS | ✅                                                            | 4.36.11.x |
| Wyze Cam V4 [2K]              | HL_CAM4        | ✅                                                            | 4.52.3.x  |
| Wyze Cam Floodlight           | WYZE_CAKP2JFUS | ✅                                                            | 4.36.11.x |
| Wyze Cam Floodlight V2 [2k]   | HL_CFL2        | ✅                                                            | 4.53.2.x  |
| Wyze Cam V3 Pro [2K]          | HL_CAM3P       | ✅                                                            | 4.58.11.x |
| Wyze Cam Pan                  | WYZECP1_JEF    | ✅                                                            | 4.10.9.x  |
| Wyze Cam Pan v2               | HL_PAN2        | ✅                                                            | 4.49.11.x |
| Wyze Cam Pan v3               | HL_PAN3        | ✅                                                            | 4.50.4.x  |
| Wyze Cam Pan Pro [2K]         | HL_PANP        | ✅                                                            | -         |
| Wyze Cam Outdoor              | WVOD1          | ✅                                                            | 4.17.4.x  |
| Wyze Cam Outdoor v2           | HL_WCO2        | ✅                                                            | 4.48.4.x  |
| Wyze Cam Doorbell             | WYZEDB3        | ✅                                                            | 4.25.1.x  |
| Wyze Cam Doorbell v2 [2K]     | HL_DB2         | ✅                                                            | 4.51.1.x  |
| Wyze Cam Doorbell Pro 2       | AN_RDB1        | ❓                                                            | -         |
| Wyze Battery Cam Pro          | AN_RSCW        | [⚠️](https://github.com/mrlt8/docker-wyze-bridge/issues/1011) | -         |
| Wyze Cam Flood Light Pro [2K] | LD_CFP         | [⚠️](https://github.com/mrlt8/docker-wyze-bridge/issues/822)  | -         |
| Wyze Cam Doorbell Pro         | GW_BE1         | [⚠️](https://github.com/mrlt8/docker-wyze-bridge/issues/276)  | -         |
| Wyze Cam OG                   | GW_GC1         | [⚠️](https://github.com/mrlt8/docker-wyze-bridge/issues/677)  | -         |
| Wyze Cam OG Telephoto 3x      | GW_GC2         | [⚠️](https://github.com/mrlt8/docker-wyze-bridge/issues/677)  | -         |

## Basic Usage

### docker-compose (recommended)

This is similar to the docker run command, but will save all your options in a yaml file.

1. Install [Docker Compose](https://docs.docker.com/compose/install/).
2. Use the [sample](https://raw.githubusercontent.com/mrlt8/docker-wyze-bridge/main/docker-compose.sample.yml) as a guide to create a `docker-compose.yml` file with your wyze credentials.
3. Run `docker-compose up`.

Once you're happy with your config you can use `docker-compose up -d` to run it in detached mode.

> [!CAUTION]
> If your credentials contain a `$` character, you need to escape it with another `$` sign (e.g., `pa$$word` > `pa$$$$word`) or leave your credentials blank and use the webUI to login.

> [!NOTE] 
> You may need to [update the WebUI links](https://github.com/mrlt8/docker-wyze-bridge/wiki/WebUI#custom-ports) if you're changing the ports or using a reverse proxy.


#### Updating your container

To update your container, `cd` into the directory where your `docker-compose.yml` is located and run:

```bash
docker-compose pull # Pull new image
docker-compose up -d # Restart container in detached mode
docker image prune # Remove old images
```

### 🏠 Home Assistant

Visit the [wiki page](https://github.com/mrlt8/docker-wyze-bridge/wiki/Home-Assistant) for additional information on Home Assistant.

[![Open your Home Assistant instance and show the add add-on repository dialog with a specific repository URL pre-filled.](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fmrlt8%2Fdocker-wyze-bridge)


## Additional Info

* [Camera Commands (MQTT/REST API)](https://github.com/mrlt8/docker-wyze-bridge/wiki/Camera-Commands)
* [Two-Factor Authentication (2FA/MFA)](https://github.com/mrlt8/docker-wyze-bridge/wiki/Two-Factor-Authentication)
* [ARM/Apple Silicon/Raspberry Pi](https://github.com/mrlt8/docker-wyze-bridge/wiki/Raspberry-Pi-and-Apple-Silicon-(arm-arm64-m1-m2-m3))
* [Network Connection Modes](https://github.com/mrlt8/docker-wyze-bridge/wiki/Network-Connection-Modes)
* [Portainer](https://github.com/mrlt8/docker-wyze-bridge/wiki/Portainer)
* [Unraid](https://github.com/mrlt8/docker-wyze-bridge/issues/236)
* [Home Assistant](https://github.com/mrlt8/docker-wyze-bridge/wiki/Home-Assistant)
* [Homebridge Camera FFmpeg](https://sunoo.github.io/homebridge-camera-ffmpeg/configs/WyzeCam.html)
* [HomeKit Secure Video](https://github.com/mrlt8/docker-wyze-bridge/wiki/HomeKit-Secure-Video)
* [WebUI API](https://github.com/mrlt8/docker-wyze-bridge/wiki/WebUI-API)


## Web-UI

The bridge features a basic Web-UI which can display a preview of all your cameras as well as direct links to all the video streams.

The web-ui can be accessed on the default port `5000`:

```text
http://localhost:5000/
```

See also: 
* [WebUI page](https://github.com/mrlt8/docker-wyze-bridge/wiki/WebUI)
* [WebUI API page](https://github.com/mrlt8/docker-wyze-bridge/wiki/WebUI-API)


## WebRTC

WebRTC should work automatically in Home Assistant mode, however, some additional configuration is required to get WebRTC working in the standard docker mode.

- WebRTC requires two additional ports to be configured in docker:
  ```yaml
    ports:
      ...
      - 8889:8889 #WebRTC
      - 8189:8189/udp # WebRTC/ICE
    ```

- In addition, the `WB_IP` env needs to be set with the IP address of the server running the bridge.
  ```yaml
    environment:
      - WB_IP=192.168.1.116
  ```
- See [documentation](https://github.com/aler9/rtsp-simple-server#usage-inside-a-container-or-behind-a-nat) for additional information/options.

## Advanced Options

All environment variables are optional.

* [Audio](https://github.com/mrlt8/docker-wyze-bridge/wiki/Camera-Audio)
* [Bitrate and Resolution](https://github.com/mrlt8/docker-wyze-bridge/wiki/Camera-Bitrate-and-Resolution)
* [Camera Substreams](https://github.com/mrlt8/docker-wyze-bridge/wiki/Camera-Substreams)
* [MQTT Configuration](https://github.com/mrlt8/docker-wyze-bridge/wiki/Advanced-Option#mqtt-config)
* [Filtering Cameras](https://github.com/mrlt8/docker-wyze-bridge/wiki/Camera-Filtering)
* [Doorbell/Camera Rotation](https://github.com/mrlt8/docker-wyze-bridge/wiki/Doorbell-and-Camera-Rotation)
* [Custom FFmpeg Commands](https://github.com/mrlt8/docker-wyze-bridge/wiki/Advanced-Option#custom-ffmpeg-commands)
* [Interval Snapshots](https://github.com/mrlt8/docker-wyze-bridge/wiki/Advanced-Option#snapshotstill-images)
* [Stream Recording and Livestreaming](https://github.com/mrlt8/docker-wyze-bridge/wiki/Stream-Recording-and-Livestreaming)
* [rtsp-simple-server/MediaMTX Config](https://github.com/mrlt8/docker-wyze-bridge/wiki/Advanced-Option#mediamtx)
* [Offline/IFTTT Webhook](https://github.com/mrlt8/docker-wyze-bridge/wiki/Advanced-Option#offline-camera-ifttt-webhook)
* [Proxy Stream from RTSP Firmware](https://github.com/mrlt8/docker-wyze-bridge/wiki/Advanced-Option#proxy-stream-from-rtsp-firmware)
* [BOA HTTP Server/Motion Alerts](https://github.com/mrlt8/docker-wyze-bridge/wiki/Boa-HTTP-Server)
* [Debugging Options](https://github.com/mrlt8/docker-wyze-bridge/wiki/Advanced-Option#debugging-options)

## Other Wyze Projects

Honorable Mentions:

* [@noelhibbard's script](https://gist.github.com/noelhibbard/03703f551298c6460f2fd0bfdbc328bd#file-readme-md) - Original script that the bridge is bassd on.
* [kroo/wyzecam](https://github.com/kroo/wyzecam) - Original library that the bridge is based on.

Video Streaming:

* [gtxaspec/wz_mini_hacks](https://github.com/gtxaspec/wz_mini_hacks) - Firmware level modification for Ingenic based cameras with an RTSP server and [self-hosted mode](https://github.com/gtxaspec/wz_mini_hacks/wiki/Configuration-File#self-hosted--isolated-mode) to use the cameras without the wyze services.
* [thingino](https://github.com/themactep/thingino-firmware) - Advanced custom firmware for some Ingenic-based wyze cameras.
* [carTloyal123/cryze](https://github.com/carTloyal123/cryze) - Stream video from wyze cameras (Gwell cameras) that use the Iotvideo SDK from Tencent Cloud. 
* [xerootg/cryze_v2](https://github.com/xerootg/cryze_v2) - Stream video from wyze cameras (Gwell cameras) that use the Iotvideo SDK from Tencent Cloud. 
* [mnakada/atomcam_tools](https://github.com/mnakada/atomcam_tools) - Video streaming for Wyze v3.

General Wyze:

* [shauntarves/wyze-sdk](https://github.com/shauntarves/wyze-sdk) - python library to interact with wyze devices over the cloud.
