import asyncio
import logging
import os
import socket
import struct
from collections import deque
from contextlib import aclosing, suppress
from hashlib import sha256
from ipaddress import IPv4Address
from pathlib import Path
from subprocess import DEVNULL as SUBPROCESS_DEVNULL, PIPE as SUBPROCESS_PIPE, run
from threading import Lock, Thread
from time import monotonic, time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen
from uuid import UUID

from pyhap import tlv
from pyhap.accessory_driver import AccessoryDriver
from pyhap.camera import (
    SETUP_ADDR_INFO, SETUP_STATUS, SETUP_TYPES, Camera,
)
from pyhap.hds_recording import RecordingPacket, fmp4_recording_packets
from zeroconf import IPVersion
from zeroconf.asyncio import AsyncZeroconf

from wyzebridge.bridge_utils import env_bool
from wyzebridge.homekit_hubs import HomeHubs
from wyzebridge.homekit_media import (
    FRAGMENT_SECONDS, VIDEO_CODECS, clip_processes, live_command, mediamtx_rtsp_port, recording_command, rtsp_input,
    hevc_recording_packets, recorded_video_format, scale, stop_process, supported_resolutions,
)

logger = logging.getLogger("WyzeBridge")
PIPE = asyncio.subprocess.PIPE
DEVNULL = asyncio.subprocess.DEVNULL
MOTION_HOLD_SECONDS = 15
MOTION_MAX_AGE_SECONDS = 90
PREBUFFER_MAX_BYTES = 32 * 1024 * 1024
RECORDER_BACKOFF_INITIAL = 2.0
RECORDER_BACKOFF_MAX = 30.0
SNAPSHOT_TTL_SECONDS = 20.0
SNAPSHOT_TIMEOUT_SECONDS = 7
WARM_BACKOFF_INITIAL = 5.0
WARM_BACKOFF_MAX = 60.0


class WyzeHomeKitCamera(Camera):
    def __init__(
        self, driver, stream, address, recording,
        copy_recording=False, video_codec="libx264", ffmpeg_threads=2, max_fps=None, hubs=None,
    ):
        self.stream = stream
        self.copy_recording = copy_recording
        defer_audio = env_bool("HOMEKIT_DEFER_RECORDING_AUDIO")
        self.defer_recording_audio = defer_audio in {"true", "1"} or any(
            uri.strip() == stream.uri.lower() for uri in defer_audio.split(",")
        )
        warm_streams = env_bool("HOMEKIT_WARM_STREAMS")
        self.warm_stream = warm_streams in {"1", "all", "on", "true", "yes"} or any(
            uri.strip() == stream.uri.lower() for uri in warm_streams.split(",")
        )
        self.hubs = hubs
        self.video_codec = video_codec
        self.ffmpeg_threads = max(1, min(int(ffmpeg_threads), 8))
        self.monitor = None
        self.warmer = None
        self.recorder = None
        self.recording_generation = 0
        self.recording_changed = asyncio.Event()
        self.fragments = deque()
        self.fragment_bytes = 0
        self.initialization = b""
        self.sequence = 0
        self.motion = False
        self.last_motion = 0.0
        self.last_seen_motion_ts = 0.0
        self.motion_until = 0.0
        self.recorder_backoff = 0.0
        self.next_recorder_start = 0.0
        self.shutting_down = False
        self.live_lock = asyncio.Lock()
        self.snapshot_lock = Lock()
        self.snapshot = (0.0, None, b"")
        self.snapshot_refresh = None
        options = {
            "address": address,
            "srtp": True,
            "stream_count": 2,
            "video": {
                "codec": {"profiles": [b"\x00", b"\x01", b"\x02"], "levels": [b"\x02"]},
                "resolutions": supported_resolutions(max_fps),
            },
            "audio": {"codecs": [{"type": "OPUS", "samplerate": 24}]},
            "recording": recording,
            "recording_audio": stream.options.audio,
        }
        name = stream.camera.nickname or stream.uri
        super().__init__(options, driver, name[:48], aid=1)
        self.set_info_service(manufacturer="Wyze", model=stream.camera.product_model)

    def _default_recording_configs(self, options):
        general, video, audio = super()._default_recording_configs(options)
        video[0].level = [2]
        return general, video, audio

    def _homekit_camera_on(self):
        return self.homekit_camera_active

    def homekit_camera_active_changed(self, active):
        if not active:
            self.driver.add_job(self._stop_live_sessions)

    async def _stop_live_sessions(self):
        async with self.live_lock:
            for session in tuple(self.sessions.values()):
                await self._stop_live(session)
                self.set_streaming_available(session["stream_idx"])

    def setup_message(self):
        logger.info("[HomeKit] Pair %s in Apple Home using %s", self.display_name, self.driver.state.pincode.decode())

    def set_endpoints(self, value, stream_idx=0):
        # HAP-python 5.2 echoes the controller's ports for one-way streams.
        # Reserve local RTCP endpoints and return those to the controller instead.
        request = tlv.decode(value, from_base64=True)
        session_id = UUID(bytes=request[SETUP_TYPES["SESSION_ID"]])
        existing = next((s for s in self.sessions.values() if s["stream_idx"] == stream_idx), None)
        if existing and (existing.get("process") or existing.get("starting")):
            self._management[stream_idx].get_characteristic("SetupEndpoints").set_value(
                tlv.encode(SETUP_TYPES["SESSION_ID"], session_id.bytes,
                           SETUP_TYPES["STATUS"], SETUP_STATUS["BUSY"], to_base64=True)
            )
            return
        if existing:
            self.sessions.pop(existing["id"])
            self._release_ports(existing)
        super().set_endpoints(value, stream_idx)
        session = self.sessions.get(session_id)
        if session is None:
            return
        characteristic = self._management[stream_idx].get_characteristic("SetupEndpoints")
        response = tlv.decode(characteristic.value, from_base64=True)
        address = tlv.decode(response[SETUP_TYPES["ADDRESS"]])
        sockets = session["ports"] = []
        try:
            for media in ("video", "audio"):
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sockets.append(sock)
                sock.bind((self.stream_address, 0))
                port = session[f"local_{media}_port"] = sock.getsockname()[1]
                address[SETUP_ADDR_INFO[f"{media.upper()}_RTP_PORT"]] = struct.pack("<H", port)
        except OSError:
            self._release_ports(session)
            self.sessions.pop(session_id, None)
            response = {SETUP_TYPES["SESSION_ID"]: session_id.bytes, SETUP_TYPES["STATUS"]: SETUP_STATUS["ERROR"]}
        else:
            response[SETUP_TYPES["ADDRESS"]] = tlv.encode(*(item for pair in address.items() for item in pair))
            session["expires"] = self.driver.loop.call_later(30, self._expire_session, session)
        characteristic.set_value(tlv.encode(*(item for pair in response.items() for item in pair), to_base64=True))

    def _expire_session(self, session):
        self._release_ports(session)

    @staticmethod
    def _release_ports(session):
        if timer := session.pop("expires", None):
            timer.cancel()
        for sock in session.pop("ports", ()):
            sock.close()

    async def start_stream(self, session_info, stream_config):
        async with self.live_lock:
            if self.shutting_down or not self._homekit_camera_on() or not self.stream.enabled:
                await self._stop_live(session_info)
                return False
            if "ports" not in session_info and "config" not in session_info:
                return False
            config = {**session_info.get("config", {}), **stream_config}
            session_info["starting"] = True
            self._release_ports(session_info)
            try:
                command = live_command(
                    self.stream.uri, config, self.stream.options.audio,
                    video_codec=self.video_codec, threads=self.ffmpeg_threads,
                    source_video=recorded_video_format(self.initialization),
                    skip_fps_probe=self.warm_stream,
                )
                await self._stop_live(session_info)
                process = await asyncio.create_subprocess_exec(*command, stdout=DEVNULL, stderr=DEVNULL)
            except (OSError, ValueError, KeyError, IndexError) as exc:
                await self._stop_live(session_info)
                logger.warning("[HomeKit] %s: could not start live stream (%s)", self.display_name, type(exc).__name__)
                return False
            finally:
                session_info.pop("starting", None)
            session_info.update(process=process, config=config)
            session_info["watch"] = asyncio.create_task(self._watch_live(session_info, process))
            return True

    async def reconfigure_stream(self, session_info, stream_config):
        # Keep the RTP sequence and timestamp continuity for an existing session.
        return bool(session_info.get("process"))

    async def _watch_live(self, session, process):
        await process.wait()
        if session.get("process") is process and self.sessions.get(session["id"]) is session:
            session.pop("process", None)
            session.pop("watch", None)
            self.set_streaming_available(session["stream_idx"])
            logger.warning("[HomeKit] %s: live source ended (FFmpeg %s)", self.display_name, process.returncode)

    async def _stop_live(self, session):
        self._release_ports(session)
        if watch := session.pop("watch", None):
            watch.cancel()
            await asyncio.gather(watch, return_exceptions=True)
        if process := session.pop("process", None):
            await stop_process(process)

    async def stop_stream(self, session_info):
        async with self.live_lock:
            await self._stop_live(session_info)

    def recording_state_changed(self):
        logger.info(
            "[HomeKit] %s: HKSV state changed (active=%s, audio=%s, camera_on=%s, selected=%s)",
            self.display_name, self.recording_active, self.recording_audio_active,
            self.homekit_camera_active, bool(self.selected_recording_configuration),
        )

    def _fetch_snapshot(self, size):
        api = (os.getenv("HOMEKIT_GO2RTC_API") or "").strip().rstrip("/")
        timeout = SNAPSHOT_TIMEOUT_SECONDS if self.warm_stream else 12
        if api:
            url = f"{api}/api/frame.jpeg?{urlencode({'src': self.stream.uri, 'width': size[0], 'height': size[1]})}"
            with urlopen(url, timeout=timeout) as resp:
                data = resp.read()
            if data.startswith(b"\xff\xd8"):
                return data
            raise RuntimeError("go2rtc snapshot was not a JPEG")
        result = run(rtsp_input(self.stream.uri) + [
            "-map", "0:v:0", "-vf", scale(*size), "-frames:v", "1", "-an",
            "-c:v", "mjpeg", "-threads", "1", "-f", "image2pipe", "pipe:1",
        ], stdout=SUBPROCESS_PIPE, stderr=SUBPROCESS_DEVNULL, timeout=timeout, check=True)
        if not result.stdout.startswith(b"\xff\xd8"):
            raise RuntimeError("HomeKit snapshot was not a JPEG")
        return result.stdout

    @staticmethod
    def _snapshot_size(image_size):
        return tuple(max(2, min(int(image_size[key]), limit)) & ~1
                     for key, limit in (("image-width", 1920), ("image-height", 1080)))

    def get_snapshot(self, image_size):
        if not self._homekit_camera_on() or not self.stream.enabled:
            raise RuntimeError("HomeKit camera is off")
        size = self._snapshot_size(image_size)
        with self.snapshot_lock:
            timestamp, cached_size, jpeg = self.snapshot
            if jpeg and size == cached_size and monotonic() - timestamp < SNAPSHOT_TTL_SECONDS:
                return jpeg
            try:
                fresh = self._fetch_snapshot(size)
            except Exception as exc:
                if jpeg and size == cached_size and monotonic() - timestamp < 2 * SNAPSHOT_TTL_SECONDS:
                    logger.debug("[HomeKit] %s: serving cached snapshot after %s", self.display_name, type(exc).__name__)
                    return jpeg
                raise
            self.snapshot = (monotonic(), size, fresh)
            return fresh

    async def async_get_snapshot(self, image_size):
        if self.warm_stream and self._homekit_camera_on() and self.stream.enabled:
            timestamp, cached_size, jpeg = self.snapshot
            age = monotonic() - timestamp
            if jpeg and cached_size == self._snapshot_size(image_size) and age < 2 * SNAPSHOT_TTL_SECONDS:
                if age >= SNAPSHOT_TTL_SECONDS and (self.snapshot_refresh is None or self.snapshot_refresh.done()):
                    self.snapshot_refresh = asyncio.create_task(self._refresh_snapshot(image_size))
                return jpeg
        return await asyncio.to_thread(self.get_snapshot, image_size)

    async def _refresh_snapshot(self, image_size):
        try:
            await asyncio.to_thread(self.get_snapshot, image_size)
        except Exception as exc:
            logger.debug("[HomeKit] %s: snapshot refresh failed (%s)", self.display_name, type(exc).__name__)

    async def run(self):
        await super().run()
        if self.get_service("CameraRecordingManagement") is not None:
            self.monitor = asyncio.create_task(self._monitor_recording())
        api = (os.getenv("HOMEKIT_GO2RTC_API") or "").strip().rstrip("/")
        if api and self.warm_stream:
            self.warmer = asyncio.create_task(self._warm_go2rtc_stream(api))

    def _needs_warm_stream(self):
        return self._homekit_camera_on() and self.stream.enabled and not self.fragments

    async def _warm_go2rtc_stream(self, api):
        backoff = WARM_BACKOFF_INITIAL
        host_port = api.split("://", 1)[-1].split("/", 1)[0]
        host, _, port_str = host_port.partition(":")
        port = int(port_str) if port_str.isdigit() else 1984
        path = f"/api/stream.mp4?{urlencode({'src': self.stream.uri, 'video': 'all'})}"
        while not self.shutting_down:
            # Hand off to the recorder after it is receiving video, not while it is connecting.
            if not self._needs_warm_stream():
                await asyncio.sleep(2)
                continue
            writer = None
            failed = False
            try:
                reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 5)
                writer.write(f"GET {path} HTTP/1.1\r\nHost: {host_port}\r\nConnection: close\r\n\r\n".encode())
                await writer.drain()
                headers = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 15)
                if headers.split(b"\r\n", 1)[0].split()[1:2] != [b"200"]:
                    raise OSError("go2rtc warm stream rejected the request")
                while not self.shutting_down and self._needs_warm_stream():
                    chunk = await asyncio.wait_for(reader.read(65536), 30)
                    if not chunk:
                        raise EOFError("go2rtc warm stream ended")
                    backoff = WARM_BACKOFF_INITIAL
            except (OSError, EOFError, asyncio.LimitOverrunError):
                failed = True
            finally:
                if writer is not None:
                    writer.close()
                    with suppress(OSError):
                        await asyncio.wait_for(writer.wait_closed(), 2)
            if failed:
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, WARM_BACKOFF_MAX)

    async def _monitor_recording(self):
        previous = None
        try:
            while True:
                selection = self.selected_recording_configuration
                settings = None
                if self.recording_active and self.homekit_camera_active and self.stream.enabled and selection:
                    settings = (selection, self.recording_audio_active and self.stream.options.audio)
                now_mono = monotonic()
                if settings != previous:
                    await self._stop_recorder()
                    previous = settings
                    self.recorder_backoff = 0.0
                    self.next_recorder_start = 0.0
                    if settings:
                        self.recorder = asyncio.create_task(self._buffer_recording(*settings))
                elif settings:
                    if self.recorder and self.recorder.done():
                        await self._stop_recorder()
                        self.recorder_backoff = (
                            RECORDER_BACKOFF_INITIAL
                            if self.recorder_backoff <= 0
                            else min(self.recorder_backoff * 2, RECORDER_BACKOFF_MAX)
                        )
                        self.next_recorder_start = now_mono + self.recorder_backoff
                    if self.recorder is None and now_mono >= self.next_recorder_start:
                        self.recorder = asyncio.create_task(self._buffer_recording(*settings))
                now_wall = time()
                motion_ts = self.stream.motion_ts
                if settings and motion_ts > self.last_seen_motion_ts and now_wall - motion_ts < MOTION_MAX_AGE_SECONDS:
                    self.last_seen_motion_ts = motion_ts
                    self.last_motion = now_mono
                    self.motion_until = max(self.motion_until, now_mono + MOTION_HOLD_SECONDS)
                detected = bool(settings and now_mono < self.motion_until)
                if detected:
                    self.last_motion = now_mono
                if self.motion != detected:
                    self.motion = detected
                    self.set_motion_detected(detected)
                await asyncio.sleep(1)
        finally:
            await self._stop_recorder()

    async def _stop_recorder(self):
        if self.recorder:
            self.recorder.cancel()
            await asyncio.gather(self.recorder, return_exceptions=True)
            self.recorder = None
        self.recording_generation += 1
        self.fragments.clear()
        self.fragment_bytes = 0
        self.initialization = b""
        self.recording_changed.set()

    async def _buffer_recording(self, selection, audio):
        process = None
        try:
            command = recording_command(
                self.stream.uri, selection, audio,
                copy_video=True,
                video_codec=self.video_codec,
                threads=self.ffmpeg_threads,
                defer_audio=self.defer_recording_audio,
            )
            process = await asyncio.create_subprocess_exec(*command, stdout=PIPE, stderr=DEVNULL)
            packets = fmp4_recording_packets(process.stdout)
            while True:
                packet = await asyncio.wait_for(anext(packets), 40)
                if packet.is_last:
                    break
                if not self.initialization:
                    self.initialization = packet.data
                else:
                    self.recorder_backoff = 0.0
                    self.sequence += 1
                    now = time()
                    self.fragments.append((self.sequence, now, packet.data))
                    self.fragment_bytes += len(packet.data)
                    cutoff = now - MOTION_MAX_AGE_SECONDS - FRAGMENT_SECONDS
                    while self.fragments and (
                        self.fragments[0][1] < cutoff or self.fragment_bytes > PREBUFFER_MAX_BYTES
                    ):
                        self.fragment_bytes -= len(self.fragments.popleft()[2])
                self.recording_changed.set()
        except (OSError, ValueError, IndexError, asyncio.TimeoutError, StopAsyncIteration) as exc:
            logger.warning("[HomeKit] %s: recording source interrupted (%s)", self.display_name, type(exc).__name__)
        finally:
            if process:
                await stop_process(process)
            self.recording_changed.set()

    def _prebuffer_start_sequence(self):
        fragments = tuple(self.fragments)
        if not fragments:
            return None
        if self.last_seen_motion_ts:
            target_ts = self.last_seen_motion_ts - FRAGMENT_SECONDS
            chosen = next((num for num, ts, _ in fragments if ts >= target_ts), fragments[-1][0])
            fallback = fragments[-min(2, len(fragments))][0]
            return min(chosen, fallback) - 1
        return fragments[-min(2, len(fragments))][0] - 1

    def _recording_hub_version(self):
        # HAP-python 5.2 associates each accepted dataSend/open with its manager.
        # Match that authenticated socket, since several Home hubs may be online.
        connection = getattr(self._recording_stream, "_connection", None)
        transport = getattr(connection, "_transport", None)
        peer = transport.get_extra_info("peername") if transport else None
        return self.hubs.version_for(peer[0]) if self.hubs and peer else None

    def _recording_mode(self, version, video, selected):
        if not self.copy_recording or not video:
            return "transcode"
        codec, width, height = video
        if (width, height) in ((2560, 1440), (3840, 2160)):
            if (self.copy_recording == "native" and version and int(version.split(".")[0]) >= 27
                    and (selected.width, selected.height) == (1920, 1080)):
                return "copy" if codec == b"avc1" else "remux HEVC"
        elif (codec == b"avc1" and width <= selected.width and height <= selected.height
              and not getattr(self.stream.camera, "is_2k", False)):
            return "copy"
        return "transcode"

    async def handle_recording_stream(self, stream_id):
        version = self._recording_hub_version()
        selection = self.selected_recording_configuration
        if not selection:
            return
        selected = selection.video.attributes[0]
        async with aclosing(self._buffered_packets(stream_id)) as source:
            first = await anext(source, None)
            if first is None:
                return
            video = recorded_video_format(first.data)
            mode = self._recording_mode(version, video, selected)
            logger.info(
                "[HomeKit] %s: recording %s, hub OS %s, source %s, selected %sx%s, mode %s",
                self.display_name, stream_id, version or "unknown", video,
                selected.width, selected.height, mode,
            )
            # A QuickTime prebuffer carries source audio. Convert it to AAC only for the hub.
            defer_audio = first.data[4:12] == b"ftypqt  "
            if mode == "copy" and not defer_audio:
                yield first
                async for packet in source:
                    yield packet
                return
            async with aclosing(self._encode_clip(source, first, selection, mode, defer_audio)) as output:
                async for packet in output:
                    yield packet

    async def _encode_clip(self, source, first, selection, mode, defer_audio):
        audio = self.recording_audio_active and self.stream.options.audio
        parse_h264 = self.video_codec == "h264_v4l2m2m" and mode == "transcode"
        command = recording_command(
            None, selection, audio, copy_video=mode == "copy", remux_hevc=mode == "remux HEVC",
            video_codec=self.video_codec, threads=self.ffmpeg_threads,
            source_video=recorded_video_format(first.data), mpegts_output=parse_h264, defer_audio=defer_audio,
        )

        async def feed(process):
            try:
                process.stdin.write(first.data)
                await process.stdin.drain()
                async for packet in source:
                    process.stdin.write(packet.data)
                    await process.stdin.drain()
                    if packet.is_last:
                        break
            finally:
                process.stdin.close()

        async with clip_processes(command, parse_h264, selection) as (encoder, output):
            feeder = asyncio.create_task(feed(encoder))
            try:
                read_packets = hevc_recording_packets if mode == "remux HEVC" else fmp4_recording_packets
                async with aclosing(read_packets(output.stdout)) as packets:
                    async for packet in packets:
                        if packet.is_last:
                            await feeder
                            if await encoder.wait() or await output.wait():
                                raise RuntimeError("HomeKit clip processing failed")
                        yield packet
            finally:
                feeder.cancel()
                await asyncio.gather(feeder, return_exceptions=True)

    async def _buffered_packets(self, stream_id):
        generation = self.recording_generation
        deadline = monotonic() + 120
        sequence = None
        sent = 0
        try:
            while generation == self.recording_generation and monotonic() < deadline:
                self.recording_changed.clear()
                if self.initialization and self.fragments and sequence is None:
                    sequence = self._prebuffer_start_sequence()
                    yield RecordingPacket(self.initialization)
                if sequence is not None:
                    batch = tuple(self.fragments)
                    for number, _, data in batch:
                        if number <= sequence:
                            continue
                        if generation != self.recording_generation or number != sequence + 1:
                            yield RecordingPacket(b"", is_last=True)
                            return
                        sequence = number
                        sent += 1
                        last = monotonic() >= deadline or (
                            number == batch[-1][0] and not self.motion
                            and monotonic() - self.last_motion >= FRAGMENT_SECONDS * 2
                        )
                        yield RecordingPacket(data, is_last=last)
                        if last:
                            return
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.recording_changed.wait(), 1)
            if sequence is not None:
                yield RecordingPacket(b"", is_last=True)
        finally:
            logger.info("[HomeKit] %s: HKSV recording stream %s closed (sent=%d fragments)", self.display_name, stream_id, sent)

    async def stop(self):
        self.shutting_down = True
        for task in (self.warmer, self.monitor, self.snapshot_refresh):
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        await self.stop_recording_transport()
        await asyncio.gather(*(self.stop_stream(session) for session in tuple(self.sessions.values())))


class HomeKitServer:
    def __init__(
        self, address, state_dir, base_port, recording,
        copy_recording=False, video_codec="libx264", ffmpeg_threads=2, max_fps=None,
    ):
        ip = IPv4Address(address)
        if ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_link_local:
            raise ValueError("HOMEKIT_IP must be the host's LAN IPv4 address")
        if not 1024 <= base_port <= 65535:
            raise ValueError("HOMEKIT_PORT must be between 1024 and 65535")
        if video_codec not in VIDEO_CODECS:
            raise ValueError(f"HOMEKIT_VIDEO_CODEC must be one of {', '.join(VIDEO_CODECS)}")
        self.address = str(ip)
        self.state_dir = Path(state_dir)
        self.base_port = base_port
        self.recording = recording
        self.copy_recording = copy_recording
        self.video_codec = video_codec
        self.ffmpeg_threads = max(1, min(int(ffmpeg_threads), 8))
        self.max_fps = max_fps
        self.thread = None
        self.loop = None
        self.shutdown = None

    def start(self, streams):
        if self.thread and self.thread.is_alive():
            return
        sources = sorted({s.camera.mac: s for s in streams if s.enabled and not s.options.substream}.items())
        if not sources:
            return
        if self.base_port + len(sources) - 1 > 65535:
            raise ValueError("Not enough HomeKit TCP ports for the configured cameras")
        self.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.loop = asyncio.new_event_loop()
        self.shutdown = asyncio.Event()
        self.thread = Thread(target=self._run, args=(sources,), name="HomeKit", daemon=True)
        self.thread.start()

    def _run(self, sources):
        with asyncio.Runner(loop_factory=lambda: self.loop) as runner:
            runner.run(self._serve(sources))

    async def _register_go2rtc(self, sources):
        api = (os.getenv("HOMEKIT_GO2RTC_API") or "").strip().rstrip("/")
        if not api:
            return
        from wyzebridge.auth import WbAuth

        wb_port = (os.getenv("FLASK_RUN_PORT") or "5000").strip()
        for _, stream in sources:
            uri = quote(stream.uri, safe="")
            if WbAuth.enabled:
                src = f"rtsp://127.0.0.1:{mediamtx_rtsp_port()}/{uri}"
            else:
                src = f"webrtc:http://127.0.0.1:{wb_port}/signaling/{uri}?kvs#format=wyze"
            url = f"{api}/api/streams?{urlencode({'name': stream.uri, 'src': src})}"
            for attempt in range(5):
                try:
                    await asyncio.to_thread(lambda u=url: urlopen(Request(u, method="PUT"), timeout=5).close())
                    break
                except HTTPError as exc:
                    if exc.code == 400:
                        break
                    if attempt == 4:
                        logger.warning("[HomeKit] Could not register %s in go2rtc (%s)", stream.uri, exc)
                    else:
                        await asyncio.sleep(1)
                except Exception as exc:
                    if attempt == 4:
                        logger.warning("[HomeKit] Could not register %s in go2rtc (%s)", stream.uri, exc)
                    else:
                        await asyncio.sleep(1)

    async def _serve(self, sources):
        drivers = []
        hubs = HomeHubs()
        try:
            await self._register_go2rtc(sources)
            for port, (mac, stream) in enumerate(sources, self.base_port):
                if self.shutdown.is_set():
                    break
                driver = None
                try:
                    state = self.state_dir / f"{sha256(mac.encode()).hexdigest()}.state"
                    driver = AccessoryDriver(
                        loop=asyncio.get_running_loop(), address=self.address,
                        listen_address=self.address, port=port, persist_file=str(state),
                        async_zeroconf_instance=AsyncZeroconf(interfaces=[self.address], ip_version=IPVersion.V4Only),
                    )
                    accessory = WyzeHomeKitCamera(
                        driver, stream, self.address, self.recording,
                        copy_recording=self.copy_recording,
                        video_codec=self.video_codec,
                        ffmpeg_threads=self.ffmpeg_threads,
                        max_fps=self.max_fps, hubs=hubs,
                    )
                    driver.add_accessory(accessory)
                    await driver.async_start()
                    drivers.append(driver)
                    logger.info("[HomeKit] %s listening on TCP %s", accessory.display_name, port)
                except Exception:
                    logger.exception("[HomeKit] Could not publish %s on TCP %s", stream.uri, port)
                    if driver:
                        if driver.http_server.server is not None:
                            driver.http_server.async_stop()
                        if driver.mdns_service_info is not None:
                            with suppress(Exception):
                                await driver.advertiser.async_unregister_service(driver.mdns_service_info)
                        await driver.advertiser.async_close()
            if drivers and self.recording:
                hubs.start(drivers[0].advertiser.zeroconf)
            await self.shutdown.wait()
        finally:
            await hubs.stop()
            await asyncio.gather(*(driver.async_stop() for driver in drivers), return_exceptions=True)

    def stop(self):
        if self.thread and self.thread.is_alive():
            with suppress(RuntimeError):
                self.loop.call_soon_threadsafe(self.shutdown.set)
            self.thread.join(timeout=12)
            if self.thread.is_alive():
                logger.warning("[HomeKit] Shutdown is still in progress")
