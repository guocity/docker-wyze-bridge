import asyncio
import base64
import ipaddress
import os
import struct
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from urllib.parse import quote

from pyhap.hds_recording import RecordingPacket, _read_mp4_box

RESOLUTIONS = ((1920, 1080, 30), (1280, 720, 30), (640, 360, 30), (320, 240, 15))
RESOLUTION_SIZES = frozenset((w, h) for w, h, _ in RESOLUTIONS)
PROFILES = ("baseline", "main", "high")
LEVELS = ("3.1", "3.2", "4.0")
VIDEO_CODECS = ("libx264", "h264_v4l2m2m")
FRAGMENT_SECONDS = 4


def _boxes(data):
    """Walk immediate children of a bounded ISO BMFF box."""
    offset = 0
    while len(data) - offset >= 8:
        size, kind = struct.unpack_from(">I4s", data, offset)
        header = 8
        if size == 1:
            if len(data) - offset < 16:
                return
            size = struct.unpack_from(">Q", data, offset + 8)[0]
            header = 16
        elif size == 0:
            size = len(data) - offset
        if size < header or size > len(data) - offset:
            return
        yield kind, data[offset + header:offset + size]
        offset += size


def recorded_video_format(initialization):
    """Read the video sample entry in FFmpeg's init segment without opening another RTSP reader."""
    children = [memoryview(initialization)]
    for tag in (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"stsd"):
        children = [body for parent in children for kind, body in _boxes(parent) if kind == tag]
    for stsd in children:
        for codec, entry in _boxes(stsd[8:]):  # full-box header and entry count
            if codec in (b"avc1", b"hvc1", b"hev1") and len(entry) >= 28:
                width, height = struct.unpack_from(">HH", entry, 24)
                if width and height:
                    return codec, width, height
    return None


async def hevc_recording_packets(reader):
    """Keep FFmpeg's producer reference time box together with the media it timestamps."""
    data = bytearray()
    initialized = False
    while True:
        limit = 64 * 1024 * 1024 if initialized else 4 * 1024 * 1024
        box = await _read_mp4_box(reader, limit - len(data))
        if box is None:
            break
        kind = box[4:8]
        if not initialized or kind in (b"prft", b"moof", b"mdat"):
            data.extend(box)
        if kind == b"moov" or (initialized and kind == b"mdat"):
            initialized = True
            yield RecordingPacket(bytes(data))
            data.clear()
    if initialized:
        yield RecordingPacket(b"", is_last=True)


def supported_resolutions(max_fps=None):
    if max_fps is None:
        return RESOLUTIONS
    cap = max(5, min(int(max_fps), 30))
    return tuple((w, h, min(fps, cap)) for w, h, fps in RESOLUTIONS)


def mediamtx_rtsp_port():
    address = (os.getenv("MTX_RTSPADDRESS") or ":8554").strip()
    port_str = address.rsplit(":", 1)[-1]
    if port_str.isdigit():
        port = int(port_str)
        if 1 <= port <= 65535:
            return port
    return 8554


def decoder_options(source_video):
    mode = os.getenv("HOMEKIT_H264_HW_DECODE", "0").lower()
    if mode not in ("auto", "1"):
        return []
    if source_video is None:
        eligible = mode == "1"
    else:
        codec, width, height = source_video
        eligible = codec == b"avc1" and 0 < width <= 1920 and 0 < height <= 1080
    return ["-c:v", "h264_v4l2m2m"] if eligible else []


def rtsp_input(uri, decoder=(), *, fast_probe=False, skip_fps_probe=False, threads=None):
    override = (os.getenv("HOMEKIT_RTSP_PORT") or "").strip()
    port = int(override) if override.isdigit() and 1 <= int(override) <= 65535 else mediamtx_rtsp_port()
    probe = ["-analyzeduration", "500000", "-probesize", "131072"] if fast_probe else []
    if skip_fps_probe:
        probe += ["-fpsprobesize", "0"]
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-flags", "+low_delay",
        "-rtsp_transport", "tcp", "-timeout", "35000000",
        *probe, *(("-threads", str(threads)) if threads is not None else ()),
        *decoder, "-i", f"rtsp://127.0.0.1:{port}/{quote(uri, safe='')}",
    ]


def scale(width, height):
    return (
        f"scale={width}:{height}:flags=fast_bilinear:force_original_aspect_ratio=decrease:force_divisible_by=2,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1"
    )


def video_options(size, profile, level, bitrate, keyframes, codec="libx264", threads=2):
    if codec not in VIDEO_CODECS:
        raise ValueError(f"Unsupported HomeKit video codec: {codec}")
    width, height, fps = size
    threads = max(1, min(int(threads), 8))
    filters = f"fps={fps},{scale(width, height)}"
    if codec == "h264_v4l2m2m":
        return [
            "-map", "0:v:0", "-c:v", "h264_v4l2m2m",
            "-pix_fmt", "yuv420p", "-vf", filters,
            "-b:v", f"{bitrate}k", "-maxrate", f"{bitrate}k",
            "-bufsize", f"{bitrate * 2}k", "-g", str(keyframes),
        ]
    x264 = {"baseline": "cabac=0:8x8dct=0", "main": "cabac=1:8x8dct=0", "high": "cabac=1:8x8dct=1"}
    return [
        "-map", "0:v:0", "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
        "-threads", str(threads), "-pix_fmt", "yuv420p", "-profile:v", profile, "-level:v", level,
        "-x264-params", x264[profile], "-vf", filters, "-b:v", f"{bitrate}k",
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


def live_command(uri, config, audio, video_codec="libx264", threads=2, source_video=None, *, skip_fps_probe=False):
    size = tuple(config[key] for key in ("width", "height", "fps"))
    if (size[0], size[1]) not in RESOLUTION_SIZES or not 1 <= size[2] <= 30:
        raise ValueError("Unsupported HomeKit resolution")
    profile = PROFILES[config["v_profile_id"][0]]
    level = LEVELS[config["v_level"][0]]
    bitrate = max(64, min(config["v_max_bitrate"], 6000))
    mtu = max(256, min(int.from_bytes(config.get("v_max_mtu") or b"", "little") or 1200, 1378))
    fast_probe = any(name.strip() == uri for name in os.getenv("HOMEKIT_FAST_PROBE_CAMERAS", "").split(","))
    command = rtsp_input(
        uri, decoder_options(source_video), fast_probe=fast_probe, skip_fps_probe=skip_fps_probe, threads=threads,
    )
    command += ["-filter_threads", str(threads)]
    send_audio = audio and config.get("a_codec") == b"\x03"
    command += video_options(size, profile, level, bitrate, size[2] * 2, codec=video_codec, threads=threads)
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


def fragment_length_ms(config):
    containers = config.recording.media_containers
    return containers[0].fragment_length_ms if containers else FRAGMENT_SECONDS * 1000


def fragmented_mp4_output(config, container="mp4"):
    return [
        "-movflags", "+empty_moov+delay_moov+default_base_moof+frag_keyframe+skip_trailer",
        "-min_frag_duration", str(fragment_length_ms(config) * 1000), "-flush_packets", "1", "-f", container, "pipe:1",
    ]


def recording_command(uri, config, audio, copy_video=False, video_codec="libx264", threads=2,
                      remux_hevc=False, source_video=None, mpegts_output=False, defer_audio=False):
    """Read RTSP for buffering, or the buffered fMP4 on stdin when uri is None."""
    video = config.video
    attributes = video.attributes[0]
    size = (attributes.width, attributes.height, attributes.frame_rate)
    if (size[0], size[1]) not in RESOLUTION_SIZES or not 1 <= size[2] <= 30 or video.codec_type != 0:
        raise ValueError("Unsupported HomeKit recording video configuration")
    if not isinstance(video.profile, int) or not isinstance(video.level, int):
        raise ValueError("Expected a single HomeKit recording profile and level")
    fragment_seconds = max(1, min(round(fragment_length_ms(config) / 1000), 10))
    decoder = [] if copy_video or remux_hevc else decoder_options(source_video)
    if uri is None:
        command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
            "-threads", str(threads), "-f", "mp4", *decoder, "-i", "pipe:0",
        ]
    else:
        command = rtsp_input(uri, decoder)
    if copy_video or remux_hevc:
        command += ["-map", "0:v:0", "-c:v", "copy"]
        if remux_hevc:
            command += ["-tag:v", "hvc1", "-write_prft", "wallclock"]
    else:
        command += ["-filter_threads", str(threads)] + video_options(
            size, PROFILES[video.profile], LEVELS[video.level],
            max(64, min(video.bitrate_kbps, 6000)), size[2] * fragment_seconds,
            codec=video_codec, threads=threads,
        )
    prebuffer = uri is not None
    copy_audio = defer_audio if prebuffer else not defer_audio
    if audio and copy_audio:
        # Reuse AAC from the MP4 prebuffer, or store the original audio in the MOV prebuffer.
        command += ["-map", "0:a:0?", "-c:a", "copy"]
    elif audio:
        if config.audio.codec_type != 0 or config.audio.sample_rate != 3:
            raise ValueError("Unsupported HomeKit recording audio configuration")
        audio_bitrate = max(16, min(config.audio.max_audio_bitrate_kbps or 64, 128))
        encoder = "libfdk_aac" if os.getenv("HOMEKIT_AAC_ENCODER") == "libfdk_aac" else "aac"
        command += ["-map", "0:a:0?", "-c:a", encoder, "-ac", "1", "-ar", "32000", "-b:a", f"{audio_bitrate}k"]
    else:
        command += ["-an"]
    command += ["-sn", "-dn"]
    if mpegts_output:
        return command + ["-muxdelay", "0", "-flush_packets", "1", "-f", "mpegts", "pipe:1"]
    return command + fragmented_mp4_output(config, "mov" if prebuffer and audio and defer_audio else "mp4")


@asynccontextmanager
async def clip_processes(command, parse_h264, config):
    """Yield the input and output processes, reaping them even on partial startup."""
    pipe = asyncio.subprocess.PIPE
    quiet = asyncio.subprocess.DEVNULL
    async with AsyncExitStack() as children:
        if parse_h264:
            # bcm2835 can emit SPS/PPS as a separate packet before the first picture.
            # The MPEG-TS demuxer joins it to the IDR before MP4 sample boundaries are set.
            remux = [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-f", "mpegts",
                "-probesize", "262144", "-analyzeduration", "250000", "-i", "pipe:0",
                "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-bsf:a", "aac_adtstoasc",
            ] + fragmented_mp4_output(config)
            read_fd, write_fd = os.pipe()
            with os.fdopen(read_fd, "rb") as reader, os.fdopen(write_fd, "wb") as writer:
                output = await asyncio.create_subprocess_exec(*remux, stdin=reader, stdout=pipe, stderr=quiet)
                children.push_async_callback(stop_process, output)
                encoder = await asyncio.create_subprocess_exec(*command, stdin=pipe, stdout=writer, stderr=quiet)
        else:
            output = encoder = await asyncio.create_subprocess_exec(*command, stdin=pipe, stdout=pipe, stderr=quiet)
        children.push_async_callback(stop_process, encoder)
        yield encoder, output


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
