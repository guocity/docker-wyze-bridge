import os
import unittest
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import yaml

# Container configuration normally creates /tokens and /img during import.
with patch.dict(os.environ, {}, clear=True), patch("dotenv.load_dotenv"), patch("os.makedirs"):
    from wyzebridge import ffmpeg, mtx_server, stream, wyze_stream


class MediaCommandTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_video_only_passthrough(self):
        cmd = ffmpeg.get_ffmpeg_cmd("porch", "hevc", {})
        self.assertEqual(cmd[0], "ffmpeg")
        start = cmd.index("-i")
        self.assertEqual(cmd[start-2:start+7], ["-f", "hevc", "-i", "pipe:0", "-map", "0:v", "-c:v", "copy", "-fps_mode"])
        self.assertNotIn("-c:a", cmd)
        self.assertEqual(cmd[-3:-1], ["-f", "tee"])
        self.assertIn("rtsp_transport=tcp]", cmd[-1])
        self.assertTrue(cmd[-1].endswith("rtsp://0.0.0.0:8554/porch"))
        self.assertNotIn("|", cmd[-1])

    def test_pcm_audio_routes_to_main_and_audio_only_rtsp(self):
        os.environ.update(MTX_PROTOCOLS="tcp,udp", AUDIO_STREAM_PORCH="yes")
        audio = dict(codec="s16le", rate=16000, codec_out="libopus")
        cmd = ffmpeg.get_ffmpeg_cmd("porch", "h264", audio)
        i = cmd.index("s16le")
        self.assertEqual(cmd[i+1:i+7], ["-ar", "16000", "-ac", "1", "-i", "/tmp/porch_audio.pipe"])
        i = cmd.index("1:a")
        self.assertEqual(cmd[i-1:i+3], ["-map", "1:a", "-c:a", "libopus"])
        main, audio_only = cmd[-1].split("|")
        self.assertTrue(main.endswith("rtsp_transport=udp]rtsp://0.0.0.0:8554/porch"))
        self.assertNotIn("select=a", main)
        self.assertTrue(audio_only.endswith("select=a:f=rtsp:rtsp_transport=udp]rtsp://0.0.0.0:8554/porch_audio"))

    def test_livestream_synthesizes_missing_audio(self):
        os.environ["LIVESTREAM_PORCH"] = "rtmp://example.invalid/live/MixedCase"
        cmd = ffmpeg.get_ffmpeg_cmd("porch", "h264", {})
        i = cmd.index("lavfi")
        self.assertEqual(cmd[i:i+3], ["lavfi", "-i", "anullsrc=cl=mono"])
        self.assertEqual(cmd[cmd.index("-c:a")+1], "aac")
        rtsp, flv = cmd[-1].split("|")
        self.assertTrue(rtsp.endswith("/porch"))
        self.assertIn("f=flv:", flv)
        self.assertTrue(flv.endswith(os.environ["LIVESTREAM_PORCH"]))

    def test_door_rotation_reencodes_only_vertical_stream(self):
        os.environ["ROTATE_DOOR"] = "yes"
        for vertical, codec in ((False, "copy"), (True, "libx264")):
            with self.subTest(vertical=vertical):
                cmd = ffmpeg.get_ffmpeg_cmd("door", "h264", {}, vertical)
                self.assertEqual(cmd[cmd.index("-c:v")+1], codec)
                self.assertEqual("transpose=clock" in cmd, vertical)

    def test_interval_snapshot_format_rotation_and_retention(self):
        with TemporaryDirectory(dir=".") as root, patch.object(ffmpeg, "IMG_PATH", root + "/"), patch.object(ffmpeg, "SNAPSHOT_FORMAT", "{CAM_NAME}/%Y/frame.png"):
            os.environ.update(SNAPSHOT_KEEP="1d", ROTATE_IMG_DOOR="2")
            old = Path(root, "old.png")
            other = Path(root, "old.jpg")
            recent = Path(root, "new.png")
            for path in (old, other, recent):
                path.touch()
            for path in (old, other):
                os.utime(path, (1, 1))
            cmd = ffmpeg.rtsp_snap_cmd("door", interval=True)
            self.assertEqual(cmd[cmd.index("-i")+1], "rtsp://0.0.0.0:8554/door")
            self.assertIn(cmd[cmd.index("-filter:v")+1], ("transpose=2", "transpose='2'"))
            self.assertEqual(cmd[cmd.index("-frames:v")+1], "1")
            dest = Path(cmd[-1])
            self.assertEqual(dest.parent.parent, Path(root, "DOOR"))
            self.assertTrue(dest.parent.is_dir())
            self.assertEqual(dest.name, "frame.png")
            self.assertFalse(old.exists())
            self.assertTrue(other.exists())
            self.assertTrue(recent.exists())
            self.assertEqual(Path(ffmpeg.rtsp_snap_cmd("door")[-1]), Path(root, "door.jpg"))


class PipelineTests(unittest.TestCase):
    def test_recording_and_source_routing_persist_per_path(self):
        with TemporaryDirectory(dir=".") as root:
            config = Path(root, "mediamtx.yml")
            config.write_text("{}")
            with patch.multiple(mtx_server, MTX_CONFIG=config, RECORD_PATH="/media/%path/{CAM_NAME}/%Y", RECORD_LENGTH="2m", RECORD_KEEP="3d"):
                server = mtx_server.MtxServer()
                server.add_path("porch")
                server.record("porch")
                server.add_path("side", on_demand=False)
                server.add_source("side", "rtsp://camera.invalid/live")
            data = yaml.safe_load(config.read_text())
            defaults = data["pathDefaults"]
            self.assertEqual(defaults["recordSegmentDuration"], "2m")
            self.assertEqual(defaults["recordDeleteAfter"], "3d")
            porch = data["paths"]["porch"]
            self.assertTrue(porch["record"])
            self.assertEqual(porch["recordPath"], "/media/porch/PORCH/%Y")
            self.assertIn("$MTX_PATH,start!", porch["runOnDemand"])
            self.assertIn("$MTX_PATH,stop!", porch["runOnUnDemand"])
            self.assertEqual(data["paths"]["side"], {"source": "rtsp://camera.invalid/live"})

    def test_snapshot_reuses_running_process_and_reaps_timeout(self):
        manager = stream.StreamManager()
        cam = Mock(uri="porch")
        cam.health_check.return_value = 1
        manager.add(cam)
        with patch.object(stream, "rtsp_snap_cmd", return_value=["ffmpeg"]) as cmd, patch.object(stream, "Popen") as spawn:
            proc = spawn.return_value
            proc.poll.return_value = None
            proc.wait.side_effect = [0, TimeoutExpired("ffmpeg", 15)]
            self.assertTrue(manager.get_rtsp_snap("porch"))
            self.assertFalse(manager.get_rtsp_snap("porch"))
            spawn.assert_called_once_with(["ffmpeg"])
            cmd.assert_called_once_with("porch", False)
            proc.kill.assert_called_once_with()
            proc.communicate.assert_called_once_with()

    def test_camera_frames_reach_ffmpeg_and_workers_join_on_exit(self):
        state = SimpleNamespace(value=wyze_stream.StreamStatus.STOPPED)
        camera = SimpleNamespace(is_vertical=True)
        options = wyze_stream.WyzeStreamOptions(substream=True)
        source = wyze_stream.StreamTuple(None, camera, options)
        queue = wyze_stream.QueueTuple(Mock(), Mock())
        audio = {"codec": "aac", "codec_out": "copy"}
        with (
            patch.object(wyze_stream, "WyzeIOTC") as iotc,
            patch.object(wyze_stream, "get_cam_params", return_value=("h264", audio)),
            patch.object(wyze_stream, "setup_control") as control,
            patch.object(wyze_stream, "setup_audio") as sound,
            patch.object(wyze_stream, "get_ffmpeg_cmd", return_value=["ffmpeg"]) as cmd,
            patch.object(wyze_stream, "Popen") as spawn,
        ):
            connection = iotc.return_value.__enter__.return_value
            sess = connection.session.return_value.__enter__.return_value

            def frames():
                self.assertEqual(state.value, wyze_stream.StreamStatus.CONNECTED)
                yield b"frame-one"
                yield b"frame-two"
            sess.recv_bridge_data.side_effect = frames
            wyze_stream.start_tutk_stream("porch-sub", source, queue, state)
            cmd.assert_called_once_with("porch-sub", "h264", audio, True)
            spawn.assert_called_once_with(["ffmpeg"], stdin=wyze_stream.PIPE)
            sink = spawn.return_value.__enter__.return_value.stdin
            self.assertEqual(sink.write.call_args_list, [call(b"frame-one"), call(b"frame-two")])
            self.assertEqual(state.value, wyze_stream.StreamStatus.STOPPING)
            control.return_value.join.assert_called_once_with()
            sound.return_value.join.assert_called_once_with()
