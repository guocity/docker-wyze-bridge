"""Bounded, synthetic FFmpeg benchmark. Run inside the bridge image on the Pi."""

import argparse
import json
import os
import platform
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def run_case(args, frames, timeout):
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    start = time.monotonic()
    try:
        run = subprocess.run(
            ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-nostats",
             "-progress", "pipe:1", *args, "-f", "null", "-"],
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return {"error": "timeout"}
    elapsed = time.monotonic() - start
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    progress = dict(line.split("=", 1) for line in run.stdout.splitlines() if "=" in line)
    # V4L2 encoders can count a separate codec-header packet as one extra frame.
    if run.returncode or progress.get("progress") != "end" or (frames and int(progress.get("frame", 0)) < frames):
        return {"error": run.stderr.strip()[-240:] or "incomplete output"}
    cpu = after.ru_utime - before.ru_utime + after.ru_stime - before.ru_stime
    return {"cpu_s": cpu, "wall_s": elapsed}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", choices=("640x360", "1280x720", "1920x1080"), default="1280x720")
    parser.add_argument("--seconds", type=int, choices=range(1, 31), default=6)
    parser.add_argument("--runs", type=int, choices=range(1, 8), default=3)
    opt = parser.parse_args()
    if not shutil.which("ffmpeg"):
        parser.error("ffmpeg not on PATH")
    frames = 15 * opt.seconds
    version = subprocess.check_output(["ffmpeg", "-version"], text=True).splitlines()[0]
    model = Path("/proc/device-tree/model")
    print(json.dumps({"model": model.read_bytes().rstrip(b'\0').decode() if model.exists() else platform.machine(),
                      "ffmpeg": version, **vars(opt)}), flush=True)
    with tempfile.TemporaryDirectory() as tmp:
        clip = os.path.join(tmp, "input.h264")
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={opt.size}:rate=15",
                        "-frames:v", str(frames), "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast",
                        "-pix_fmt", "yuv420p", "-f", "h264", clip], check=True, timeout=90)
        video = ["-r", "15", "-i", clip, "-frames:v", str(frames)]
        cases = {"video_copy": video + ["-c:v", "copy"]}
        for decoder, encoder in (("h264", "libx264"), ("h264", "h264_v4l2m2m"), ("h264_v4l2m2m", "h264_v4l2m2m")):
            if encoder == "h264_v4l2m2m" and not Path("/dev/video11").exists():
                continue
            if decoder == "h264_v4l2m2m" and not Path("/dev/video10").exists():
                continue
            cases[f"{decoder}_to_{encoder}"] = ["-threads", "2", "-c:v", decoder, *video, "-filter_threads", "2",
                "-vf", "scale=640:360", "-c:v", encoder, "-b:v", "600k", *(
                    ["-preset", "ultrafast", "-threads", "2"] if encoder == "libx264" else [])]
        for encoder in ("aac", "libfdk_aac"):
            cases[f"audio_{encoder}"] = ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=8000",
                "-t", str(opt.seconds * 5), "-ar", "32000", "-ac", "1", "-c:a", encoder, "-b:a", "64k"]
        failed = False
        for name, args in cases.items():
            audio = name.startswith("audio_")
            samples = []
            for _ in range(opt.runs):
                result = run_case(args, None if audio else frames, 45)
                if "error" in result:
                    print(json.dumps({"case": name, **result}), flush=True)
                    failed = True
                    break
                samples.append(result)
            else:
                wall = statistics.median(s["wall_s"] for s in samples)
                print(json.dumps({"case": name, "median_cpu_s": round(statistics.median(s["cpu_s"] for s in samples), 3),
                                  "median_wall_s": round(wall, 3), "realtime_x": round(opt.seconds * (5 if audio else 1) / wall, 2)}), flush=True)
        return int(failed)


if __name__ == "__main__":
    sys.exit(main())
