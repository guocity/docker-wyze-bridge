import asyncio
import base64
import socket
import struct
import tempfile
import unittest
from pathlib import Path
from time import monotonic, time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from pyhap import tlv
from pyhap.accessory_driver import AccessoryDriver
from pyhap.camera import SETUP_ADDR_INFO, SETUP_STATUS, SETUP_TYPES
from pyhap.hksv_recording import (
    AudioCodecConfiguration, MediaContainerConfiguration, SelectedRecordingConfiguration,
    SupportedRecordingConfiguration, VideoAttributes, VideoCodecConfiguration, VideoCodecType,
)

from wyzebridge.homekit import HomeKitServer, WyzeHomeKitCamera
from wyzebridge.homekit_media import (
    live_command, recording_command, stop_process, supported_resolutions,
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
    def test_command_targets_negotiated_srtp_and_escaped_local_source(self):
        config = dict(address="192.0.2.1", width=640, height=360, fps=30,
                      v_profile_id=b"\x01", v_level=b"\x02", v_max_bitrate=650,
                      v_payload_type=b"\x63", v_ssrc=0xFFFFFFFF, v_port=6000,
                      v_srtp_key=KEY, local_video_port=6200, v_max_mtu=b"\x00\x04",
                      a_codec=b"\x03", a_max_bitrate=24, a_packet_time=20,
                      a_payload_type=b"\x6e", a_ssrc=10, a_port=6001, a_srtp_key=KEY,
                      local_audio_port=6201)
        command = live_command("front#door", config, True)
        self.assertIn("rtsp://127.0.0.1:8554/front%23door", command)
        self.assertIn("srtp://192.0.2.1:6000?rtcpport=6000&localrtcpport=6200&pkt_size=1024", command)
        self.assertIn("srtp://192.0.2.1:6001?rtcpport=6001&localrtcpport=6201&pkt_size=1200", command)
        self.assertNotIn("libopus", live_command("front", config, False))
        config["address"] = "192.0.2.1?localport=22"
        with self.assertRaises(ValueError):
            live_command("front", config, True)

    def test_recording_fragment_interval_and_audio_selection(self):
        command = recording_command("front", recording_selection(), False)
        self.assertEqual(command[command.index("-g") + 1], "120")
        self.assertTrue(command[-1].endswith("pipe:1"))
        self.assertNotIn("aac", command)
        self.assertIn("aac", recording_command("front", recording_selection(), True))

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
    def make_accessory(self, path, recording=False):
        driver = AccessoryDriver(loop=asyncio.get_running_loop(), address="127.0.0.1",
                                 persist_file=str(path), advertise=False, port=0)
        camera = WyzeHomeKitCamera(driver, stream(), "127.0.0.1", recording)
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
                clip = camera.handle_recording_stream(1)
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
            clip = camera.handle_recording_stream(2)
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
            camera.copy_recording = True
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

    async def test_stop_drains_and_reaps_output_process(self):
        process = await asyncio.create_subprocess_exec(
            "/bin/sleep", "20", stdout=asyncio.subprocess.PIPE,
        )
        await stop_process(process)
        self.assertIsNotNone(process.returncode)
