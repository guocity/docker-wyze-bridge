import asyncio
import base64
import json
import shutil
import socket
import subprocess
import struct
import tempfile
import unittest
from pathlib import Path
from time import monotonic, time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from zeroconf import ServiceStateChange
from pyhap import tlv
from pyhap.hds_recording import fmp4_recording_packets
from pyhap.accessory_driver import AccessoryDriver
from pyhap.camera import SETUP_ADDR_INFO, SETUP_STATUS, SETUP_TYPES
from pyhap.hksv_recording import (
    AudioCodecConfiguration, MediaContainerConfiguration, SelectedRecordingConfiguration,
    SupportedRecordingConfiguration, VideoAttributes, VideoCodecConfiguration, VideoCodecType,
)

from wyzebridge.homekit import HomeKitServer, WyzeHomeKitCamera
from wyzebridge.homekit_hubs import HomeHubs, AIRPLAY
from wyzebridge.homekit_media import (
    live_command, recorded_video_format, recording_command, stop_process, supported_resolutions,
)

KEY = base64.b64encode(bytes(30)).decode()


def stream(audio=True, substream=False):
    return SimpleNamespace(
        uri="front#door", enabled=True, motion_ts=0,
        camera=SimpleNamespace(mac="test-device", nickname="Front door", product_model="Test"),
        options=SimpleNamespace(audio=audio, substream=substream),
    )


def recording_selection():
    return SelectedRecordingConfiguration(
        SupportedRecordingConfiguration(),
        VideoCodecConfiguration(VideoCodecType.H264, 1, 2, 700, 4000, [VideoAttributes(640, 360, 30)]),
        AudioCodecConfiguration(),
    )


class MediaTests(unittest.TestCase):
    @patch.dict("os.environ", {"HOMEKIT_FAST_PROBE_CAMERAS": "garage, front#door "})
    def test_command_targets_negotiated_srtp_and_escaped_local_source(self):
        config = dict(address="192.0.2.1", width=640, height=360, fps=30,
                      v_profile_id=b"\x01", v_level=b"\x02", v_max_bitrate=650,
                      v_payload_type=b"\x63", v_ssrc=0xFFFFFFFF, v_port=6000,
                      v_srtp_key=KEY, local_video_port=6200, v_max_mtu=b"\x00\x04",
                      a_codec=b"\x03", a_max_bitrate=24, a_packet_time=20,
                      a_payload_type=b"\x6e", a_ssrc=10, a_port=6001, a_srtp_key=KEY,
                      local_audio_port=6201)
        command = live_command("front#door", config, True, threads=1)
        self.assertIn("rtsp://127.0.0.1:8554/front%23door", command)
        self.assertIn("srtp://192.0.2.1:6000?rtcpport=6000&localrtcpport=6200&pkt_size=1024", command)
        self.assertIn("srtp://192.0.2.1:6001?rtcpport=6001&localrtcpport=6201&pkt_size=1200", command)
        probe = command.index("-analyzeduration")
        self.assertLess(probe, command.index("-i"))
        self.assertEqual(command[probe + 1:probe + 4], ["500000", "-probesize", "131072"])
        self.assertEqual(command[command.index("-i") - 2:command.index("-i")], ["-threads", "1"])
        other_camera = live_command("front", config, False)
        self.assertNotIn("libopus", other_camera)
        self.assertNotIn("-analyzeduration", other_camera)
        self.assertNotIn("-fpsprobesize", other_camera)
        warmed = live_command("front", config, False, skip_fps_probe=True)
        fps_probe = warmed.index("-fpsprobesize")
        self.assertLess(fps_probe, warmed.index("-i"))
        self.assertEqual(warmed[fps_probe + 1], "0")
        self.assertNotIn("-analyzeduration", warmed)
        self.assertNotIn("-analyzeduration", recording_command("front#door", recording_selection(), False))
        config["address"] = "192.0.2.1?localport=22"
        with self.assertRaises(ValueError):
            live_command("front", config, True)

    def test_recording_fragment_interval_and_audio_selection(self):
        command = recording_command("front", recording_selection(), False)
        self.assertEqual(command[command.index("-g") + 1], "120")
        self.assertTrue(command[-1].endswith("pipe:1"))
        self.assertNotIn("aac", command)
        with patch.dict("os.environ", {"HOMEKIT_AAC_ENCODER": "aac"}):
            self.assertIn("aac", recording_command("front", recording_selection(), True))
        with patch.dict("os.environ", {"HOMEKIT_AAC_ENCODER": "libfdk_aac"}):
            self.assertIn("libfdk_aac", recording_command("front", recording_selection(), True, copy_video=True))
            self.assertNotIn("libfdk_aac", recording_command(None, recording_selection(), True))

    @patch.dict("os.environ", {"HOMEKIT_H264_HW_DECODE": "auto"})
    def test_pi4_decoder_uses_source_format_and_skips_passthrough(self):
        h264 = (b"avc1", 1920, 1080)
        for source, options, expected in (
            (h264, {}, True), ((b"avc1", 2560, 1440), {}, False),
            ((b"hvc1", 1280, 720), {}, False), (None, {}, False),
            (h264, {"copy_video": True}, False), (h264, {"remux_hevc": True}, False),
        ):
            with self.subTest(source=source, options=options):
                cmd = recording_command(None, recording_selection(), False, source_video=source, **options)
                self.assertEqual("h264_v4l2m2m" in cmd[:cmd.index("-i")], expected)

    def test_pi4_copy_codec_fps_and_rtsp_port_options(self):
        copy_cmd = recording_command("front", recording_selection(), False, copy_video=True)
        self.assertEqual(copy_cmd[copy_cmd.index("-c:v") + 1], "copy")
        self.assertNotIn("libx264", copy_cmd)

        v4l2_cmd = recording_command(
            "front", recording_selection(), False, copy_video=False, video_codec="h264_v4l2m2m",
        )
        self.assertEqual(v4l2_cmd[v4l2_cmd.index("-c:v") + 1], "h264_v4l2m2m")
        self.assertNotIn("-x264-params", v4l2_cmd)

        custom = SelectedRecordingConfiguration(
            SupportedRecordingConfiguration(media_containers=[MediaContainerConfiguration(fragment_length_ms=2000)]),
            VideoCodecConfiguration(VideoCodecType.H264, 1, 2, 700, 2000, [VideoAttributes(640, 360, 20)]),
            AudioCodecConfiguration(max_audio_bitrate_kbps=32),
        )
        with patch.dict("os.environ", {"MTX_RTSPADDRESS": "0.0.0.0:9554"}):
            custom_cmd = recording_command("front", custom, True, threads=1)
        self.assertIn("rtsp://127.0.0.1:9554/front", custom_cmd)
        self.assertEqual(custom_cmd[custom_cmd.index("-g") + 1], "40")
        self.assertEqual(custom_cmd[custom_cmd.index("-b:a") + 1], "32k")
        self.assertEqual(custom_cmd[custom_cmd.index("-threads") + 1], "1")
        self.assertEqual(supported_resolutions(20), ((1920, 1080, 20), (1280, 720, 20), (640, 360, 20), (320, 240, 15)))

    def test_auxiliary_and_disabled_paths_are_not_exposed(self):
        with tempfile.TemporaryDirectory() as tmp:
            server = HomeKitServer("192.0.2.1", Path(tmp) / "homekit", 51826, False)
            disabled = stream()
            disabled.enabled = False
            server.start([disabled, stream(substream=True)])
            self.assertIsNone(server.thread)


class AccessoryTests(unittest.IsolatedAsyncioTestCase):
    def make_accessory(self, path, recording=False, copy_recording=True):
        driver = AccessoryDriver(loop=asyncio.get_running_loop(), address="127.0.0.1",
                                 persist_file=str(path), advertise=False, port=0)
        camera = WyzeHomeKitCamera(driver, stream(), "127.0.0.1", recording, copy_recording=copy_recording)
        driver.add_accessory(camera)
        return driver, camera

    async def test_hap_listener_and_state_survive_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "camera.state"
            driver, camera = self.make_accessory(path)
            with patch.object(camera, "setup_message"):
                await driver.async_start()
            try:
                port = driver.http_server.server.sockets[0].getsockname()[1]
                _, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
                await writer.wait_closed()
                self.assertTrue(camera._homekit_camera_on())
                self.assertIsNone(camera.get_service("CameraRecordingManagement"))
            finally:
                await driver.async_stop()
            client_id = uuid4()
            driver.state.add_paired_client(str(client_id).encode(), bytes(32), b"\x01")
            await asyncio.get_running_loop().shutdown_default_executor()
            driver.persist()
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            replacement, _ = self.make_accessory(path)
            self.assertEqual(driver.state.mac, replacement.state.mac)
            self.assertIn(client_id, replacement.state.paired_clients)

    async def test_srtp_endpoints_advertise_local_ports_and_reap_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, camera = self.make_accessory(Path(tmp) / "state")
            session_id = uuid4()
            addr = tlv.encode(b"\x01", b"\x00", b"\x02", b"127.0.0.1",
                              b"\x03", struct.pack("<H", 6000), b"\x04", struct.pack("<H", 6001))
            crypto = tlv.encode(b"\x01", b"\x00", b"\x02", bytes(16), b"\x03", bytes(14))
            request = tlv.encode(b"\x01", session_id.bytes, b"\x03", addr, b"\x04", crypto,
                                 b"\x05", crypto, to_base64=True)
            camera.set_endpoints(request)
            session = camera.sessions[session_id]
            char = camera._management[0].get_characteristic("SetupEndpoints")
            response = tlv.decode(char.value, from_base64=True)
            self.assertEqual(response[SETUP_TYPES["STATUS"]], SETUP_STATUS["SUCCESS"])
            actual = tlv.decode(response[SETUP_TYPES["ADDRESS"]])
            self.assertEqual(struct.unpack("<H", actual[SETUP_ADDR_INFO["VIDEO_RTP_PORT"]])[0], session["local_video_port"])
            for port, sock in zip((session["local_video_port"], session["local_audio_port"]), session["ports"]):
                self.assertEqual(sock.getsockname(), ("127.0.0.1", port))
            config = dict(session, width=640, height=360, fps=30,
                          v_profile_id=b"\x01", v_level=b"\x02", v_max_bitrate=650, v_payload_type=b"\x63")
            fake = AsyncMock()
            fake.wait.side_effect = asyncio.CancelledError
            with patch("wyzebridge.homekit.asyncio.create_subprocess_exec", return_value=fake) as spawn, \
                 patch("wyzebridge.homekit.stop_process") as stop:
                self.assertTrue(await camera.start_stream(session, config))
                spawn.assert_awaited_once()
                await camera.stop_stream(session)
                stop.assert_awaited_once_with(fake)
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.bind(("127.0.0.1", session["local_video_port"]))

    async def test_hksv_listener_prebuffer_and_recording_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, camera = self.make_accessory(Path(tmp) / "state", True)
            await camera.start_recording_transport()
            try:
                self.assertGreater(camera.recording_transport_port, 0)
                self.assertIsNotNone(camera.get_service("CameraRecordingManagement"))
                now = time()
                camera.initialization = b"initialization"
                camera.fragments.extend([
                    (1, now - 12, b"older"),
                    (2, now - 8, b"prebuffer"),
                    (3, now - 4, b"latest"),
                ])
                camera.motion = True
                camera.last_motion = monotonic()
                clip = camera._buffered_packets(1)
                self.assertEqual((await anext(clip)).data, b"initialization")
                self.assertEqual((await anext(clip)).data, b"prebuffer")
                camera.motion = False
                camera.last_motion -= 10
                packet = await anext(clip)
                self.assertEqual(packet.data, b"latest")
                self.assertTrue(packet.is_last)
                await clip.aclose()
            finally:
                await camera.stop()
            self.assertIsNone(camera.recording_transport_port)

    async def test_delayed_cloud_motion_rewinds_prebuffer_and_generation_rollover_ends_clip(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, camera = self.make_accessory(Path(tmp) / "state", True)
            now = time()
            camera.initialization = b"init"
            camera.fragments.extend([
                (1, now - 28, b"frag1"),
                (2, now - 24, b"frag2"),
                (3, now - 20, b"frag3"),
                (4, now - 16, b"frag4"),
                (5, now - 12, b"frag5"),
            ])
            # Cloud event started 24s ago (would have been dropped by old 20s cutoff)
            camera.last_seen_motion_ts = now - 24
            camera.motion = True
            camera.last_motion = monotonic()
            clip = camera._buffered_packets(2)
            self.assertEqual((await anext(clip)).data, b"init")
            # Rewinds to >= target_ts (now - 28) -> frag1
            self.assertEqual((await anext(clip)).data, b"frag1")
            camera.recording_generation += 1
            end = await anext(clip)
            self.assertEqual(end.data, b"")
            self.assertTrue(end.is_last)
            await clip.aclose()

    async def test_monitor_recording_triggers_delayed_motion_and_backs_off_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, camera = self.make_accessory(Path(tmp) / "state", True)
            camera.copy_recording = False
            camera.get_service("CameraRecordingManagement").get_characteristic("Active").set_value(
                1, should_notify=False,
            )
            camera._selected_recording_config = recording_selection()
            camera.stream.motion_ts = time() - 25

            starts = 0

            async def failing_buffer(*_args):
                nonlocal starts
                starts += 1

            real_sleep = asyncio.sleep

            async def fast_sleep(_delay):
                await real_sleep(0)

            with patch.object(camera, "_buffer_recording", side_effect=failing_buffer), \
                 patch("wyzebridge.homekit.asyncio.sleep", side_effect=fast_sleep):
                task = asyncio.create_task(camera._monitor_recording())
                for _ in range(5):
                    await real_sleep(0)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

            self.assertTrue(camera.motion)
            self.assertEqual(starts, 1)
            self.assertGreaterEqual(camera.recorder_backoff, 2.0)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg required")
    async def test_transcode_includes_prebuffer_and_reaps_encoder_on_close(self):
        selection = recording_selection()
        # Generate a longer stream and open the clip in the middle of its timeline.
        cmd = recording_command("front", selection, True, copy_video=True)
        cmd = [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x120:r=15",
            "-f", "lavfi", "-i", "sine=sample_rate=32000", "-t", "16",
        ] + cmd[cmd.index("-map"):]
        cmd[cmd.index("copy"):cmd.index("copy") + 1] = ["libx264", "-threads", "1", "-g", "60"]
        reader = asyncio.StreamReader()
        reader.feed_data(subprocess.check_output(cmd))
        reader.feed_eof()
        packets = [p.data async for p in fmp4_recording_packets(reader) if not p.is_last]
        self.assertGreaterEqual(len(packets), 5)
        with tempfile.TemporaryDirectory() as tmp:
            _, camera = self.make_accessory(Path(tmp) / "state", True)
            camera.copy_recording = False
            camera._selected_recording_config = selection
            camera.initialization = packets[0]
            now = time()
            for i, data in enumerate(packets[1:], 1):
                camera.fragments.append((i, now - (len(packets) - 1 - i) * 4, data))
            clip = camera.handle_recording_stream(1)
            result = [p async for p in clip]
            self.assertTrue(result[-1].is_last)
            self.assertGreaterEqual(len(result), 4)  # init, two pre-event fragments, EOF
            output = b"".join(p.data for p in result)
            decoded = subprocess.run(
                ["ffmpeg", "-v", "error", "-xerror", "-i", "pipe:0", "-f", "null", "-"],
                input=output, capture_output=True,
            )
            self.assertEqual(decoded.returncode, 0, decoded.stderr)

            # Exercise both Pi subprocesses with a portable encoder on CI.
            camera.video_codec = "h264_v4l2m2m"
            # Simulate an HDS controller closing immediately after initialization.
            camera.motion = True
            spawn = asyncio.create_subprocess_exec
            processes = []

            async def capture(*args, **kwargs):
                if "h264_v4l2m2m" in args:
                    args = list(args)
                    codec = args.index("h264_v4l2m2m")
                    args[codec:codec + 1] = ["libx264", "-preset", "ultrafast", "-threads", "1"]
                process = await spawn(*args, **kwargs)
                processes.append(process)
                return process

            with patch("wyzebridge.homekit.asyncio.create_subprocess_exec", side_effect=capture):
                clip = camera.handle_recording_stream(2)
                await asyncio.wait_for(anext(clip), 10)
                await asyncio.wait_for(clip.aclose(), 5)
            self.assertEqual(len(processes), 2)
            self.assertTrue(all(process.returncode is not None for process in processes))

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools required")
    @patch.dict("os.environ", {"HOMEKIT_DEFER_RECORDING_AUDIO": "garage, front#door "})
    async def test_deferred_recording_audio_is_aac_even_with_video_copy(self):
        selection = recording_selection()
        cmd = recording_command("front", selection, True, copy_video=True, defer_audio=True)
        cmd = [
            "ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=160x120:r=15",
            "-f", "lavfi", "-i", "sine=sample_rate=8000", "-t", "8",
        ] + cmd[cmd.index("-map"):]
        codec = cmd.index("-c:v")
        cmd[codec + 1:codec + 2] = ["libx264", "-threads", "1", "-g", "60"]
        cmd[cmd.index("0:a:0?")] = "1:a:0"
        cmd[cmd.index("-c:a") + 1] = "pcm_mulaw"
        reader = asyncio.StreamReader()
        reader.feed_data(await asyncio.to_thread(subprocess.check_output, cmd))
        reader.feed_eof()
        init, *fragments = [p.data async for p in fmp4_recording_packets(reader) if not p.is_last]
        self.assertEqual(init[4:12], b"ftypqt  ")
        with tempfile.TemporaryDirectory() as tmp:
            _, camera = self.make_accessory(Path(tmp) / "state", True)
            self.assertTrue(camera.defer_recording_audio)
            camera._selected_recording_config = selection
            camera.initialization = init
            camera.fragments.extend((i, time(), data) for i, data in enumerate(fragments, 1))
            result = [p async for p in camera.handle_recording_stream(1)]
        self.assertTrue(result[-1].is_last)
        probe = await asyncio.to_thread(
            subprocess.run, ["ffprobe", "-v", "error", "-count_frames", "-show_entries",
                             "stream=codec_name,width,height,sample_rate,nb_read_frames", "-of", "json", "pipe:0"],
            input=b"".join(p.data for p in result), capture_output=True, check=True,
        )
        video, audio = json.loads(probe.stdout)["streams"]
        self.assertEqual((video["codec_name"], video["width"], video["height"]), ("h264", 160, 120))
        self.assertEqual(int(video["nb_read_frames"]), 120)
        self.assertEqual((audio["codec_name"], audio["sample_rate"]), ("aac", "32000"))

    async def test_homepod_discovery_updates_and_removal(self):
        hubs = HomeHubs()
        info = Mock()
        info.async_request = AsyncMock(return_value=True)
        info.decoded_properties = {"model": "AudioAccessory5,1", "osvers": "18.5"}
        info.parsed_addresses.return_value = ["192.0.2.50"]
        with patch("wyzebridge.homekit_hubs.AsyncServiceInfo", return_value=info):
            for version in ("18.5", "27.2"):
                info.decoded_properties["osvers"] = version
                hubs._changed(None, AIRPLAY, "Pod", ServiceStateChange.Updated)
                await hubs.pending["Pod"]
                self.assertEqual(hubs.version_for("192.0.2.50"), version)
            self.assertIsNone(hubs.version_for("192.0.2.51"))
            hubs._changed(None, AIRPLAY, "Pod", ServiceStateChange.Removed)
            self.assertIsNone(hubs.version_for("192.0.2.50"))
            for model, version in (("Mac14,2", "27.2"), ("AudioAccessory5,1", "invalid")):
                info.decoded_properties = {"model": model, "osvers": version}
                hubs._changed(None, AIRPLAY, "Device", ServiceStateChange.Added)
                await hubs.pending["Device"]
                self.assertIsNone(hubs.version_for("192.0.2.50"))
        await hubs.stop()

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "FFmpeg tools required")
    async def test_native_recordings_and_hub_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, camera = self.make_accessory(Path(tmp) / "state", True, copy_recording="native")
            camera._selected_recording_config = recording_selection()
            attr = camera.selected_recording_configuration.video.attributes[0]
            attr.width, attr.height, attr.frame_rate = 1920, 1080, 15
            camera.hubs = HomeHubs()
            peer = Mock()
            peer.get_extra_info.return_value = ("192.0.2.50", 12345)
            camera._recording_stream = SimpleNamespace(_connection=SimpleNamespace(_transport=peer))

            for codec, width, height in (("libx264", 1920, 1080), ("libx264", 2560, 1440), ("libx265", 3840, 2160)):
                with self.subTest(codec=codec):
                    cmd = ["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                           f"color=s={width}x{height}:r=15",
                           "-f", "lavfi", "-i", "sine=sample_rate=32000", "-t", "0.266667", "-c:a", "aac",
                           "-c:v", codec, "-preset", "ultrafast", "-threads", "1", "-g", "2"]
                    if codec == "libx265":
                        cmd += ["-x265-params", "pools=1:frame-threads=1:log-level=error"]
                    cmd += ["-movflags", "+empty_moov+frag_keyframe+default_base_moof+skip_trailer",
                            "-f", "mp4", "pipe:1"]
                    original = await asyncio.to_thread(subprocess.check_output, cmd)
                    reader = asyncio.StreamReader()
                    reader.feed_data(original)
                    reader.feed_eof()
                    buffered = [p.data async for p in fmp4_recording_packets(reader) if not p.is_last]
                    self.assertEqual(recorded_video_format(buffered[0])[1:], (width, height))
                    camera.initialization = buffered[0]
                    camera.fragments.clear()
                    camera.fragments.extend((i, time(), data) for i, data in enumerate(buffered[1:], 1))

                    for copy_mode, version, selected_width, expected in (
                        ("native", "27.2", 1920, (width, height)), ("native", "18.5", 1920, (1920, 1080)),
                        ("native", None, 1920, (1920, 1080)), ("native", "27.2", 640, (640, 360)),
                        ("native", "26.6.1", 1920, (1920, 1080)),
                        ("true", "27.2", 1920, (1920, 1080)), (False, "27.2", 1920, (1920, 1080)),
                    ):
                        camera.copy_recording = copy_mode
                        attr.width, attr.height = selected_width, (1080 if selected_width == 1920 else 360)
                        camera.hubs.services = {"other": ({"192.0.2.51"}, "27.2")}
                        if version:
                            camera.hubs.services["requester"] = ({"192.0.2.50"}, version)
                        clip = [p async for p in camera.handle_recording_stream(1)]
                        self.assertTrue(clip[-1].is_last)
                        data = b"".join(p.data for p in clip)
                        probe = await asyncio.to_thread(
                            subprocess.run, ["ffprobe", "-v", "error", "-count_frames", "-show_entries",
                            "stream=codec_name,codec_tag_string,width,height,nb_read_frames", "-of", "json", "pipe:0"],
                            input=data, capture_output=True, check=True,
                        )
                        self.assertEqual(probe.stderr, b"")
                        video, audio = json.loads(probe.stdout)["streams"]
                        self.assertEqual(audio["codec_name"], "aac")
                        self.assertGreater(int(audio["nb_read_frames"]), 0)
                        self.assertEqual(int(video["nb_read_frames"]), 4)
                        self.assertEqual((video["width"], video["height"]), expected)
                        if expected == (width, height) and codec == "libx265":
                            self.assertEqual(video["codec_tag_string"], "hvc1")
                            self.assertIn(b"prft", clip[1].data)
                        else:
                            self.assertEqual(video["codec_name"], "h264")

    async def test_snapshot_is_cached_and_camera_off_disables_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, camera = self.make_accessory(Path(tmp) / "state", True)
            size = {"image-width": 640, "image-height": 360}
            with patch("wyzebridge.homekit.run", return_value=SimpleNamespace(stdout=b"\xff\xd8jpeg")) as ffmpeg:
                self.assertEqual(camera.get_snapshot(size), b"\xff\xd8jpeg")
                self.assertEqual(camera.get_snapshot(size), b"\xff\xd8jpeg")
                ffmpeg.assert_called_once()
                camera.get_service("CameraOperatingMode").get_characteristic("HomeKitCameraActive").set_value(
                    False, should_notify=False,
                )
                with self.assertRaises(RuntimeError):
                    camera.get_snapshot(size)

    @patch.dict("os.environ", {"HOMEKIT_WARM_STREAMS": "garage, front#door "})
    async def test_warm_camera_coalesces_snapshot_refreshes(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, camera = self.make_accessory(Path(tmp) / "state", True)
            size = {"image-width": 640, "image-height": 360}
            cached, fresh = b"\xff\xd8cached", b"\xff\xd8fresh"
            camera.snapshot = (monotonic() - 21, (640, 360), cached)
            with patch.object(camera, "_fetch_snapshot", return_value=fresh) as fetch:
                self.assertEqual(await camera.async_get_snapshot(size), cached)
                self.assertEqual(await camera.async_get_snapshot(size), cached)
                await camera.snapshot_refresh
                self.assertEqual(await camera.async_get_snapshot(size), fresh)
                fetch.assert_called_once_with((640, 360))

    @patch.dict("os.environ", {"HOMEKIT_WARM_STREAMS": "garage"})
    async def test_warming_skips_unselected_cameras(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, camera = self.make_accessory(Path(tmp) / "state")
            self.assertFalse(camera.warm_stream)

    @patch.dict("os.environ", {"HOMEKIT_WARM_STREAMS": "front#door"})
    async def test_warmer_hands_off_after_first_recording_fragment(self):
        with tempfile.TemporaryDirectory() as tmp:
            _, camera = self.make_accessory(Path(tmp) / "state", True)
            camera.recorder = Mock()
            closed = asyncio.Event()

            async def media(_size):
                camera.fragments.append((1, time(), b"fragment"))
                return b"data"

            reader = SimpleNamespace(
                readuntil=AsyncMock(return_value=b"HTTP/1.1 200 OK\r\n\r\n"),
                read=AsyncMock(side_effect=media),
            )
            writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock(side_effect=closed.set))
            with patch("wyzebridge.homekit.asyncio.open_connection", return_value=(reader, writer)):
                warmer = asyncio.create_task(camera._warm_go2rtc_stream("http://127.0.0.1:1984"))
                try:
                    await asyncio.wait_for(closed.wait(), 1)
                finally:
                    warmer.cancel()
                    await asyncio.gather(warmer, return_exceptions=True)
            self.assertTrue(camera.warm_stream)
            self.assertIn(b"src=front%23door&video=all", writer.write.call_args.args[0])
            reader.read.assert_awaited_once()
            writer.close.assert_called_once()

    async def test_stop_drains_and_reaps_output_process(self):
        process = await asyncio.create_subprocess_exec(
            "/bin/sleep", "20", stdout=asyncio.subprocess.PIPE,
        )
        await stop_process(process)
        self.assertIsNotNone(process.returncode)
