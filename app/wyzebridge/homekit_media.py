import asyncio
import base64
import ipaddress
from contextlib import suppress
from urllib.parse import quote

RESOLUTIONS = ((1920, 1080, 30), (1280, 720, 30), (640, 360, 30), (320, 240, 15))
PROFILES = ("baseline", "main", "high")
LEVELS = ("3.1", "3.2", "4.0")
FRAGMENT_SECONDS = 4


def rtsp_input(uri):
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-rtsp_transport", "tcp", "-timeout", "35000000",
        "-i", f"rtsp://127.0.0.1:8554/{quote(uri, safe='')}",
    ]


def scale(width, height):
    return (
        f"scale={width}:{height}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1"
    )


def video_options(size, profile, level, bitrate, keyframes):
    width, height, fps = size
    x264 = {"baseline": "cabac=0:8x8dct=0", "main": "cabac=1:8x8dct=0", "high": "cabac=1:8x8dct=1"}
    return [
        "-map", "0:v:0", "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
        "-threads", "2", "-pix_fmt", "yuv420p", "-profile:v", profile, "-level:v", level,
        "-x264-params", x264[profile], "-vf", scale(width, height), "-r", str(fps), "-b:v", f"{bitrate}k",
        "-maxrate", f"{bitrate}k", "-bufsize", f"{bitrate * 2}k", "-g", str(keyframes),
        "-sc_threshold", "0",
    ]


def rtp_output(config, media, mtu, local_port):
    address = ipaddress.ip_address(config["address"])
    host = f"[{address}]" if address.version == 6 else str(address)
    port = config[f"{media}_port"]
    key = config[f"{media}_srtp_key"]
    payload = config[f"{media}_payload_type"][0]
    ssrc = config[f"{media}_ssrc"]
    if len(base64.b64decode(key, validate=True)) != 30 or not 0 < port < 65536:
        raise ValueError("Invalid HomeKit SRTP endpoint")
    if not 96 <= payload <= 127 or not 0 < ssrc <= 0xFFFFFFFF:
        raise ValueError("Invalid HomeKit RTP parameters")
    return [
        "-payload_type", str(payload), "-ssrc", str(ssrc if ssrc < 2**31 else ssrc - 2**32),
        "-f", "rtp", "-srtp_out_suite", "AES_CM_128_HMAC_SHA1_80", "-srtp_out_params", key,
        f"srtp://{host}:{port}?rtcpport={port}&localrtcpport={local_port}&pkt_size={mtu}",
    ]


def live_command(uri, config, audio):
    size = tuple(config[key] for key in ("width", "height", "fps"))
    if size not in RESOLUTIONS:
        raise ValueError("Unsupported HomeKit resolution")
    profile = PROFILES[config["v_profile_id"][0]]
    level = LEVELS[config["v_level"][0]]
    bitrate = max(64, min(config["v_max_bitrate"], 6000))
    mtu = max(256, min(int.from_bytes(config.get("v_max_mtu") or b"", "little") or 1200, 1378))
    command = rtsp_input(uri)
    send_audio = audio and config.get("a_codec") == b"\x03"
    command += video_options(size, profile, level, bitrate, size[2] * 2)
    command += ["-an", "-sn", "-dn"] + rtp_output(config, "v", mtu, config["local_video_port"])
    if send_audio:
        bitrate = max(16, min(config["a_max_bitrate"], 128))
        frame = config["a_packet_time"]
        if frame not in (10, 20, 40, 60):
            raise ValueError("Unsupported HomeKit audio packet time")
        command += [
            "-map", "0:a:0?", "-vn", "-sn", "-dn", "-c:a", "libopus", "-application", "lowdelay",
            "-ac", "1", "-ar", "24000", "-b:a", f"{bitrate}k", "-frame_duration", str(frame),
        ] + rtp_output(config, "a", 1200, config["local_audio_port"])
    return command


def recording_command(uri, config, audio):
    video = config.video
    attributes = video.attributes[0]
    size = (attributes.width, attributes.height, attributes.frame_rate)
    if size not in RESOLUTIONS or video.codec_type != 0:
        raise ValueError("Unsupported HomeKit recording video configuration")
    if not isinstance(video.profile, int) or not isinstance(video.level, int):
        raise ValueError("Expected a single HomeKit recording profile and level")
    command = rtsp_input(uri) + video_options(
        size, PROFILES[video.profile], LEVELS[video.level],
        max(64, min(video.bitrate_kbps, 6000)), size[2] * FRAGMENT_SECONDS,
    )
    if audio:
        if config.audio.codec_type != 0 or config.audio.sample_rate != 3:
            raise ValueError("Unsupported HomeKit recording audio configuration")
        command += ["-map", "0:a:0?", "-c:a", "aac", "-ac", "1", "-ar", "32000", "-b:a", "64k"]
    else:
        command += ["-an"]
    return command + [
        "-sn", "-dn", "-movflags", "+empty_moov+default_base_moof+frag_keyframe+skip_trailer",
        "-flush_packets", "1", "-f", "mp4", "pipe:1",
    ]


async def stop_process(process):
    if process.returncode is None:
        with suppress(ProcessLookupError):
            process.terminate()
    # Drain stdout while waiting: subprocess.wait() can block on a full pipe.
    drain = asyncio.create_task(process.communicate())
    try:
        await asyncio.wait_for(asyncio.shield(drain), 2)
    except asyncio.TimeoutError:
        with suppress(ProcessLookupError):
            process.kill()
        await drain
