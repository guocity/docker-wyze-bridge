import { execFile, spawn } from 'node:child_process';
import { EventEmitter } from 'node:events';
import { promisify } from 'node:util';
import { setTimeout as sleep } from 'node:timers/promises';

const exec = promisify(execFile);
const videoToolbox = [
  '-hwaccel', 'videotoolbox', '-hwaccel_output_format', 'videotoolbox_vld',
  ...(process.arch === 'arm64' ? ['-threads:v', '1'] : []),
];
const ffmpegFlags = ['-hide_banner', '-loglevel', 'error', '-nostdin'];
const previewWidth = 160;
const previewHeight = 90;
const previewSize = previewWidth * previewHeight;
const motionFps = 4;
const motionFilter = `fps=${motionFps},scale_vt=w=${previewWidth}:h=${previewHeight},hwdownload,format=nv12,format=gray`;
const motionOutput = ['-c:v', 'rawvideo', '-threads:v', '1', '-an', '-f', 'rawvideo'];

export async function verifyVideoTools(ffmpeg, ffprobe, signal) {
  const commands = [
    [ffmpeg, '-encoders', ['hevc_videotoolbox', 'libopus']],
    [ffmpeg, '-filters', ['scale_vt']],
    [ffmpeg, '-hwaccels', ['videotoolbox']],
    [ffprobe, '-version', ['ffprobe version']],
  ];
  await Promise.all(commands.map(async ([tool, arg, expected]) => {
    const { stdout } = await exec(tool, ['-hide_banner', arg], { timeout: 5000, signal });
    if (!expected.every(feature => stdout.includes(feature))) {
      throw new Error(`${tool} must support ${expected.join(' and ')}`);
    }
  }));
}

export function tiersFor(resolution, warmLive = false) {
  const high = resolution === '1440p';
  return [
    { id: 1, width: high ? 2560 : 1920, height: high ? 1440 : 1080, frameRate: 30,
      bitrate: high ? 2800 : 1700, peakBitrate: high ? 3000 : 1800, quality: 2, keepRunning: Boolean(warmLive) },
    { id: 2, width: high ? 1920 : 1280, height: high ? 1080 : 720, frameRate: 30,
      bitrate: high ? 1700 : 768, peakBitrate: high ? 1800 : 800, quality: 3 },
    { id: 3, width: 640, height: 360, frameRate: 15, bitrate: 180, peakBitrate: 190, quality: 4, keepRunning: warmLive === true },
  ];
}

const rtspInput = (source, audio = true) => [
  '-rtsp_transport', 'tcp', '-timeout', '12000000',
  '-allowed_media_types', audio ? 'video+audio' : 'video', '-i', source,
];

export async function probeVideo(ffprobe, source, tier, signal, onRetry) {
  const args = [
    '-v', 'error', ...rtspInput(source),
    '-show_entries', 'stream=codec_type,codec_name,width,height,avg_frame_rate', '-of', 'json',
  ];
  const options = { timeout: 16_000, signal };
  const { stdout } = await exec(ffprobe, args, options).catch(async (error) => {
    if (!onRetry || signal?.aborted || !(Number.isInteger(error.code) || error.killed)) throw error;
    onRetry();
    await sleep(1000, undefined, { signal });
    return exec(ffprobe, args, options);
  });

  const streams = JSON.parse(stdout).streams ?? [];
  const video = streams.find(stream => stream.codec_type === 'video');
  if (!video || !['h264', 'hevc'].includes(video.codec_name)) {
    throw new Error('The source must deliver H.264 or HEVC video');
  }
  if (video.width < tier.width || video.height < tier.height ||
      Math.abs(video.width / video.height - 16 / 9) > 0.03) {
    throw new Error(`Source delivers ${video.width}×${video.height}. The selected tier requires at least ${tier.width}×${tier.height} (16:9).`);
  }
  const [frames, seconds] = video.avg_frame_rate?.split('/').map(Number) ?? [];
  return { codec: video.codec_name, width: video.width, height: video.height,
    fps: seconds ? frames / seconds : 0, audio: streams.some(stream => stream.codec_type === 'audio') };
}

export function tierArguments(source, tier, audio, video, preview = false) {
  const includeAudio = Boolean(tier.sound);
  const silence = includeAudio && !audio;
  const tierFilter = video?.width === tier.width && video?.height === tier.height
    ? `fps=${tier.frameRate}` : `fps=${tier.frameRate},scale_vt=w=${tier.width}:h=${tier.height}`;
  return [
    ...ffmpegFlags, ...videoToolbox, ...(!includeAudio && video ? ['-fpsprobesize', '0'] : []),
    ...rtspInput(source, includeAudio && audio),
    ...(silence ? ['-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=mono'] : []),
    ...(preview ? [
      '-filter_complex', `[0:v:0]split[home][preview];[home]${tierFilter}[tier];[preview]${motionFilter}[motion]`,
      '-map', '[tier]',
    ] : ['-map', '0:v:0', '-vf', tierFilter]),
    '-c:v', 'hevc_videotoolbox', '-allow_sw', '0', '-realtime', '1', '-bf', '0',
    '-tag:v', 'hvc1', '-g', String(tier.frameRate * 2),
    '-b:v', `${tier.bitrate}k`, '-maxrate', `${tier.peakBitrate}k`, '-bufsize', `${tier.peakBitrate}k`,
    ...(includeAudio ? [
      '-map', silence ? '1:a:0' : '0:a:0', '-c:a', 'libopus', '-ar', '48000', '-ac', '1',
      '-b:a', '24k', '-frame_duration', '20', '-application', 'voip', ...(silence ? ['-shortest'] : []),
    ] : []),
    '-write_prft', 'wallclock', '-movflags', '+empty_moov+default_base_moof',
    '-frag_duration', '100000', '-flush_packets', '1', '-f', 'mp4', 'pipe:1',
    ...(preview ? ['-map', '[motion]', ...motionOutput, 'pipe:3'] : []),
  ];
}

function spawnVideo(ffmpeg, args, preview = false) {
  const child = spawn(ffmpeg, args, { stdio: ['ignore', 'pipe', 'pipe', ...(preview ? ['pipe'] : [])] });
  let details = '';
  child.stderr.setEncoding('utf8');
  child.stderr.on('data', text => { details = (details + text).slice(-1000); });
  let spawnError;
  child.on('error', error => { spawnError = error; });
  const closed = new Promise(resolve => child.once('close', (code, killedBy) => {
    resolve({ error: spawnError, code, killedBy, details: details.trim() });
  }));
  function stop() {
    if (child.exitCode !== null || child.signalCode !== null || !child.pid || child.killed) return;
    child.kill();
    const timer = setTimeout(() => child.kill('SIGKILL'), 2000);
    timer.unref();
    void closed.then(() => clearTimeout(timer));
  }
  return { stdout: child.stdout, preview: child.stdio[3], closed, stop };
}

function readMotionFrames(stream, onFrame) {
  const frame = Buffer.alloc(previewSize);
  let filled = 0;
  stream.on('data', chunk => {
    let offset = 0;
    while (offset < chunk.length) {
      const copied = chunk.copy(frame, filled, offset, offset + previewSize - filled);
      filled += copied;
      offset += copied;
      if (filled === previewSize) {
        filled = 0;
        onFrame(frame);
      }
    }
  });
}

export function streamTier(ffmpeg, source, tierStream, video, log, preview) {
  const tier = tierStream.tier;
  const process = spawnVideo(ffmpeg, tierArguments(source, tier, video?.audio, video, Boolean(preview)), Boolean(preview));
  const detachPreview = preview?.attach(process.preview);
  let released = false;
  log(`Started ${tier.width}×${tier.height} at ${tier.frameRate} fps for ${tierStream.reason}`);
  tierStream.defer(() => {
    released = true;
    detachPreview?.();
    process.stop();
  });
  process.stdout.on('data', chunk => tierStream.write(chunk));
  void process.closed.then(result => {
    detachPreview?.(true);
    if (!released) {
      const message = result.error?.message || result.details || `FFmpeg ended (${result.code ?? result.killedBy})`;
      log(`Tier ${tier.id} stopped: ${message}`);
      tierStream.fail('FFmpeg stopped delivering video');
    }
  });
}

export function createMotionDetector({ threshold = 0.04, holdMs = 12_000 } = {}) {
  let previous;
  let consecutive = 0;
  let until = 0;

  return (frame, now) => {
    let different = 0;
    if (previous) {
      for (let i = 0; i < frame.length; i++) {
        if (Math.abs(frame[i] - previous[i]) >= 25) different++;
      }
      consecutive = different / frame.length >= threshold ? consecutive + 1 : 0;
      if (consecutive >= 2) until = now + holdMs;
    }
    previous = Buffer.from(frame);
    return now < until;
  };
}

export function createSharedPreview() {
  const events = new EventEmitter();
  return {
    events,
    attach(pipe) {
      const feed = {};
      let active = true;
      readMotionFrames(pipe, frame => {
        if (active) events.emit('frame', feed, frame);
      });
      return (failed = false) => {
        if (!active) return;
        active = false;
        events.emit('detach', feed, failed);
      };
    },
  };
}

export async function watchCamera({ ffmpeg, ffprobe, source, highTier, motion, state, log, signal, preview }) {
  let lastFailure = '';
  let available = false;
  let recoveryTimer;
  let retryTimer;
  let standalone;
  let standaloneStarted = 0;
  let retiringStandalone;
  let sharedFeed;
  let candidate;
  let probe;
  let lastFrame = 0;
  let video;
  let publishedVideo;
  let moving = false;
  let detect = createMotionDetector(motion);

  function recovering() {
    if (!available || recoveryTimer) return;
    state.recovering();
    recoveryTimer = setTimeout(() => {
      recoveryTimer = undefined;
      available = false;
      log('Offline: Video did not return during reconnect');
      if (moving) state.motion(false);
      moving = false;
      detect = createMotionDetector(motion);
      state.offline();
    }, 25_000);
  }

  function onFrame(frame) {
    lastFrame = Date.now();
    if (!available || recoveryTimer) {
      available = true;
      clearTimeout(recoveryTimer);
      recoveryTimer = undefined;
      lastFailure = '';
      publishedVideo = video;
      state.online(video);
    }
    const detected = detect(frame, lastFrame);
    if (moving !== detected) {
      moving = detected;
      state.motion(moving);
    }
  }

  function removeStandalone() {
    if (!standalone) return;
    const ended = standalone;
    standalone = undefined;
    retiringStandalone = ended.closed;
    ended.stop();
    void ended.closed.then(() => {
      retiringStandalone = undefined;
      startStandalone();
    });
  }

  function sharedFrame(feed, frame) {
    if (signal.aborted || !video) return;
    if (sharedFeed !== feed) {
      const now = Date.now();
      const period = 1000 / motionFps;
      if (candidate?.feed !== feed || now - candidate.last > 2 * period) {
        candidate = { feed, first: now, last: now, frames: 0 };
      }
      candidate.last = now;
      candidate.frames++;
      // A delayed frame or a burst buffered in the pipe is not a recovered stream.
      if (candidate.frames < motionFps || now - candidate.first < (motionFps - 1) * period) return;
      candidate = undefined;
      log('Motion preview now uses the high-tier decoder');
      sharedFeed = feed;
      clearTimeout(retryTimer);
      removeStandalone();
    }
    onFrame(frame);
  }

  function detachShared(feed, failed) {
    if (candidate?.feed === feed) candidate = undefined;
    if (sharedFeed !== feed) return;
    sharedFeed = undefined;
    if (failed) {
      recovering();
      probeAndStart();
    } else {
      startStandalone();
    }
  }

  function startStandalone() {
    if (signal.aborted || !video || standalone || retiringStandalone || sharedFeed) return;
    const process = spawnVideo(ffmpeg, [
      ...ffmpegFlags, ...videoToolbox, ...rtspInput(source, false),
      '-map', '0:v:0', '-vf', motionFilter, ...motionOutput, 'pipe:1',
    ]);
    standalone = process;
    standaloneStarted = Date.now();
    readMotionFrames(process.stdout, frame => {
      if (signal.aborted || !video || standalone !== process) return;
      onFrame(frame);
    });
    void process.closed.then(result => {
      if (standalone !== process) return;
      standalone = undefined;
      if (signal.aborted) return;
      video = undefined;
      candidate = undefined;
      recoverFrom(result.error?.message || result.details || 'Video feed stopped sending frames');
      scheduleRetry();
    });
  }

  function recoverFrom(message) {
    if (moving) state.motion(false);
    moving = false;
    detect = createMotionDetector(motion);
    recovering();
    if (message !== lastFailure) {
      log(`${available ? 'Reconnecting' : 'Offline'}: ${message}`);
      lastFailure = message;
    }
  }

  function probeAndStart() {
    if (signal.aborted || probe) return;
    video = undefined;
    candidate = undefined;
    clearTimeout(retryTimer);
    probe = probeVideo(ffprobe, source, highTier, signal).then(fresh => {
      if (signal.aborted) return;
      if (available && publishedVideo && ['width', 'height', 'codec', 'audio'].some(key => fresh[key] !== publishedVideo[key])) {
        // Existing tiers may have skipped scaling or selected a now-missing audio track.
        available = false;
        moving = false;
        detect = createMotionDetector(motion);
        state.offline();
      }
      video = fresh;
      startStandalone();
    }).catch(error => {
      if (signal.aborted) return;
      recoverFrom(error.stderr?.toString().trim() || error.message);
      scheduleRetry();
    }).finally(() => { probe = undefined; });
  }

  function scheduleRetry() {
    clearTimeout(retryTimer);
    retryTimer = setTimeout(probeAndStart, 3000);
  }

  preview?.events.on('frame', sharedFrame);
  preview?.events.on('detach', detachShared);
  const watchdog = setInterval(() => {
    const gap = Date.now() - lastFrame;
    // Give HomeKit a chance to hold running tiers before its 10-second silence limit.
    if (gap > 3000) {
      if (standalone && lastFrame >= standaloneStarted && available && !recoveryTimer) probeAndStart();
      recovering();
      if (sharedFeed) detachShared(sharedFeed, true);
    }
    if (standalone && Date.now() - Math.max(lastFrame, standaloneStarted) > 15_000) standalone.stop();
  }, 1000);
  const stopped = new Promise(resolve => {
    if (signal.aborted) resolve();
    else signal.addEventListener('abort', resolve, { once: true });
  });
  probeAndStart();
  try {
    await stopped;
  } finally {
    preview?.events.off('frame', sharedFrame);
    preview?.events.off('detach', detachShared);
    clearInterval(watchdog);
    clearTimeout(recoveryTimer);
    clearTimeout(retryTimer);
    removeStandalone();
    await Promise.all([probe, retiringStandalone]);
  }
}

export async function snapshot(ffmpeg, source, request, signal) {
  const width = Math.max(2, Math.floor(Math.min(1920, request.width) / 2) * 2);
  const height = Math.max(2, Math.floor(Math.min(1080, request.height) / 2) * 2);
  const child = spawn(ffmpeg, [
    ...ffmpegFlags, '-max_error_rate', '1', ...videoToolbox, '-skip_frame', 'nokey',
    ...(request.keyframe ? ['-i', 'pipe:0'] : ['-fpsprobesize', '0', ...rtspInput(source, false)]),
    '-map', '0:v:0', '-frames:v', '1',
    '-vf', `scale_vt=w=${width}:h=${height},hwdownload,format=nv12,format=yuvj420p`,
    '-c:v', 'mjpeg', '-f', 'image2pipe', 'pipe:1',
  ], { stdio: ['pipe', 'pipe', 'pipe'], signal, timeout: 8000, killSignal: 'SIGKILL' });
  child.stdin.on('error', () => {});
  child.stdin.end(request.keyframe?.movie);
  const exited = new Promise((resolve, reject) => {
    child.once('error', reject);
    child.once('close', resolve);
  });
  const chunks = [];
  let details = '';
  child.stderr.setEncoding('utf8').on('data', chunk => { details = (details + chunk).slice(-1000); });
  child.stdout.on('data', chunk => chunks.push(chunk));
  const code = await exited;
  const image = Buffer.concat(chunks);
  if (code !== 0 || image[0] !== 0xff || image[1] !== 0xd8) {
    throw new Error(details.trim() || 'FFmpeg did not return a JPEG snapshot');
  }
  return image;
}
