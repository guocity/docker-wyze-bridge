import { execFile, spawn } from 'node:child_process';
import { EventEmitter } from 'node:events';
import { promisify } from 'node:util';
import { setTimeout as sleep } from 'node:timers/promises';

const exec = promisify(execFile);
const videoToolbox = [
  '-hwaccel', 'videotoolbox', '-hwaccel_output_format', 'videotoolbox_vld',
  ...(process.arch === 'arm64' ? ['-threads:v', '1'] : []),
];
const ffmpegFlags = ['-hide_banner', '-loglevel', 'error', '-nostdin', '-filter_threads', '1', '-filter_complex_threads', '1'];
const fastProbe = ['-fpsprobesize', '0', '-analyzeduration', '1500000'];
const defaultPreviewSize = '80x45';
const motionFps = 4;
const motionPeriod = 1000 / motionFps;
const motionDimensions = size => size.split('x').map(Number);
const motionFilter = size => {
  const [width, height] = motionDimensions(size);
  return `fps=${motionFps},scale_vt=w=${width}:h=${height},hwdownload,format=nv12,format=gray`;
};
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

export function tiersFor(resolution, warmLive = false, frameRate = 30) {
  const high = resolution === '1440p';
  return [
    { id: 1, width: high ? 2560 : 1920, height: high ? 1440 : 1080, frameRate,
      bitrate: high ? 2800 : 1700, peakBitrate: high ? 3000 : 1800, quality: 2, keepRunning: Boolean(warmLive) },
    { id: 2, width: high ? 1920 : 1280, height: high ? 1080 : 720, frameRate,
      bitrate: high ? 1700 : 768, peakBitrate: high ? 1800 : 800, quality: 3 },
    { id: 3, width: 640, height: 360, frameRate: 15, bitrate: 180, peakBitrate: 190, quality: 4, keepRunning: warmLive === true },
  ];
}

const rtspInput = (source, audio = true, fast = true) => [
  ...(fast ? fastProbe : []), '-fflags', '+discardcorrupt',
  '-rtsp_transport', 'tcp', '-timeout', '12000000',
  '-allowed_media_types', audio ? 'video+audio' : 'video', '-i', source,
];

export async function probeVideo(ffprobe, source, tier, signal, onRetry, fast = true) {
  const options = { timeout: 16_000, signal };
  async function readStreams(fast) {
    const { stdout } = await exec(ffprobe, [
      '-v', 'error', ...rtspInput(source, true, fast),
      '-show_entries', 'stream=codec_type,codec_name,width,height,avg_frame_rate,sample_rate', '-of', 'json',
    ], options);
    const streams = JSON.parse(stdout).streams ?? [];
    return { fast, streams, video: streams.find(stream => stream.codec_type === 'video') };
  }

  let result;
  try {
    result = await readStreams(fast);
  } catch (error) {
    if (!onRetry || signal?.aborted || !(Number.isInteger(error.code) || error.killed)) throw error;
    onRetry();
    await sleep(1000, undefined, { signal });
    result = await readStreams(false);
  }
  if (result.fast && !(result.video?.width >= tier.width && result.video.height >= tier.height)) {
    onRetry?.();
    result = await readStreams(false);
  }
  const { streams, video } = result;
  if (!video || !['h264', 'hevc'].includes(video.codec_name)) {
    throw new Error('The source must deliver H.264 or HEVC video');
  }
  if (!(video.width > 0 && video.height > 0)) throw new Error('Waiting for a camera keyframe with valid dimensions');
  if (video.width < tier.width || video.height < tier.height ||
      Math.abs(video.width / video.height - 16 / 9) > 0.03) {
    throw new Error(`Source delivers ${video.width}×${video.height}. The selected tier requires at least ${tier.width}×${tier.height} (16:9).`);
  }
  const [frames, seconds] = video.avg_frame_rate?.split('/').map(Number) ?? [];
  const audio = streams.find(stream => stream.codec_type === 'audio');
  return { codec: video.codec_name, width: video.width, height: video.height,
    fps: seconds ? frames / seconds : 0, audio: Boolean(audio), audioRate: Number(audio?.sample_rate) || undefined };
}

export function tierArguments(source, tier, audio, video, preview = false, fast = true, previewSize = defaultPreviewSize) {
  const includeAudio = Boolean(tier.sound);
  const opusRate = [8000, 12000, 16000, 24000].includes(video?.audioRate) ? video.audioRate : 48000;
  const silence = includeAudio && !audio;
  const tierFilter = video?.width === tier.width && video?.height === tier.height
    ? `fps=${tier.frameRate}` : `fps=${tier.frameRate},scale_vt=w=${tier.width}:h=${tier.height}`;
  return [
    ...ffmpegFlags, ...videoToolbox,
    ...rtspInput(source, includeAudio && audio, fast),
    ...(silence ? ['-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=mono'] : []),
    ...(preview ? [
      '-filter_complex', `[0:v:0]split[home][preview];[home]${tierFilter}[tier];[preview]${motionFilter(previewSize)}[motion]`,
      '-map', '[tier]',
    ] : ['-map', '0:v:0', '-vf', tierFilter]),
    '-c:v', 'hevc_videotoolbox', '-allow_sw', '0', '-realtime', '1', '-bf', '0',
    '-tag:v', 'hvc1', '-g', String(tier.frameRate),
    '-b:v', `${tier.bitrate}k`, '-maxrate', `${tier.peakBitrate}k`, '-bufsize', `${tier.peakBitrate}k`,
    ...(includeAudio ? [
      '-map', silence ? '1:a:0' : '0:a:0', '-c:a', 'libopus', '-ar', String(opusRate), '-ac', '1',
      '-b:a', '24k', '-frame_duration', '20', '-application', 'voip', '-compression_level', '3',
      ...(silence ? ['-shortest'] : []),
    ] : []),
    // A missing microphone packet must not hold queued pictures past HomeKit's silence limit.
    '-max_interleave_delta', '250000', '-write_prft', 'wallclock', '-movflags', '+empty_moov+default_base_moof',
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

export function motionArguments(source, previewSize = defaultPreviewSize, { fast = true, file = false } = {}) {
  return [
    ...ffmpegFlags, ...videoToolbox, ...(file ? ['-i', source] : rtspInput(source, false, fast)),
    '-map', '0:v:0', '-vf', motionFilter(previewSize), ...motionOutput, 'pipe:1',
  ];
}

export function readMotionFrames(stream, size, onFrame) {
  const [width, height] = motionDimensions(size);
  const previewSize = width * height;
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

export function streamTier(ffmpeg, source, tierStream, sourceVideo, log, preview) {
  const tier = tierStream.tier;
  let released = false;
  let worker;
  let detachPreview;
  let retryTimer;
  let retries = 0;
  let readySince;
  tierStream.defer(async () => {
    released = true;
    clearTimeout(retryTimer);
    detachPreview?.();
    worker?.stop();
    await worker?.closed;
  });

  function start() {
    if (released) return;
    const video = sourceVideo();
    const child = spawnVideo(ffmpeg,
      tierArguments(source, tier, video?.audio, video, Boolean(preview), retries === 0, preview?.size), Boolean(preview));
    worker = child;
    readySince = undefined;
    const detach = preview?.attach(child.preview, tier.id, () => child.stop());
    detachPreview = detach;
    log(`Started ${tier.width}×${tier.height} at ${tier.frameRate} fps for ${tierStream.reason}`);
    child.stdout.on('data', chunk => {
      if (released) return;
      readySince ??= Date.now();
      tierStream.write(chunk);
    });
    void child.closed.then(result => {
      if (released) return;
      worker = undefined;
      detachPreview = undefined;
      detach?.(true);
      const message = result.error?.message || result.details || `FFmpeg ended (${result.code ?? result.killedBy})`;
      log(`Tier ${tier.id} stopped: ${message}`);
      if (readySince !== undefined && Date.now() - readySince >= 10_000) retries = 0;
      if (result.error || retries >= 2) {
        tierStream.fail('FFmpeg stopped delivering video');
        return;
      }
      // Keep HomeKit's demand alive; discard the old worker's partial MP4 fragment.
      tierStream.discontinuity();
      retries++;
      retryTimer = setTimeout(start, 500 * retries);
    });
  }

  start();
}

export function createMotionDetector({ threshold = 0.04, holdMs = 12_000 } = {}) {
  let previous;
  let consecutive = 0;
  let until = 0;

  return (frame, now, reseed = false) => {
    if (!frame) return now < until;
    if (reseed || previous?.length !== frame.length) {
      consecutive = 0;
    } else {
      let different = 0;
      for (let i = 0; i < frame.length; i++) {
        if (Math.abs(frame[i] - previous[i]) >= 25) different++;
      }
      consecutive = different / frame.length >= threshold ? consecutive + 1 : 0;
      if (consecutive >= 2) until = now + holdMs;
    }
    if (previous?.length !== frame.length) previous = Buffer.allocUnsafe(frame.length);
    previous.set(frame);
    return now < until;
  };
}

export function createSharedPreview(size = defaultPreviewSize) {
  const events = new EventEmitter();
  return {
    events, size,
    attach(pipe, tierId, restart) {
      const feed = { tierId, restart };
      let active = true;
      readMotionFrames(pipe, size, frame => {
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
  let standaloneFrame = 0;
  let fastStandalone = true;
  let probeFailures = 0;
  let retiringStandalone;
  const previewSize = preview?.size ?? motion?.previewSize ?? defaultPreviewSize;
  const feeds = new Map();
  const stalledFeeds = new WeakSet();
  let sharedFeed;
  let lastSource;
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

  function onFrame(source, frame, now) {
    lastFrame = now;
    probeFailures = 0;
    if (!available || recoveryTimer) {
      available = true;
      clearTimeout(recoveryTimer);
      recoveryTimer = undefined;
      lastFailure = '';
      publishedVideo = video;
      state.online(video);
    }
    const detected = detect(frame, now, source !== lastSource);
    lastSource = source;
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

  function useShared(feed) {
    const tier = ['high', 'medium', 'low'][feed.tierId - 1] ?? feed.tierId;
    log(`Motion preview now uses the ${tier}-tier decoder`);
    sharedFeed = feed;
    clearTimeout(retryTimer);
    removeStandalone();
  }

  function readyFeed(now) {
    let next = sharedFeed;
    for (const [feed, { steady, last }] of feeds) {
      if (!steady || now - last > 2 * motionPeriod) continue;
      if (feed.tierId === highTier.id) return feed;
      if (!sharedFeed && (!next || feed.tierId < next.tierId)) next = feed;
    }
    return next;
  }

  function sharedFrame(feed, frame) {
    if (signal.aborted || !video || stalledFeeds.has(feed)) return;
    const now = Date.now();
    const previous = feeds.get(feed);
    const gap = now - previous?.last;
    // Require per-worker cadence; a burst buffered in the pipe doesn't qualify.
    const cadence = gap >= motionPeriod / 2 && gap <= 2 * motionPeriod
      ? { first: previous.first, last: now, frames: previous.frames + 1, steady: previous.steady }
      : { first: now, last: now, frames: 1, steady: false };
    cadence.steady ||= cadence.frames >= motionFps && now - cadence.first >= (motionFps - 1) * motionPeriod * 0.85;
    feeds.set(feed, cadence);
    if (feed !== sharedFeed && readyFeed(now) === feed) useShared(feed);
    if (feed === sharedFeed) onFrame(feed, frame, now);
  }

  function detachShared(feed, failed) {
    feeds.delete(feed);
    if (sharedFeed !== feed) return;
    sharedFeed = undefined;
    const replacement = readyFeed(Date.now());
    if (replacement) {
      useShared(replacement);
    } else if (failed) {
      recovering();
      probeAndStart();
    } else {
      startStandalone();
    }
  }

  function startStandalone() {
    if (signal.aborted || !video || standalone || retiringStandalone || sharedFeed) return;
    const process = spawnVideo(ffmpeg, motionArguments(source, previewSize, { fast: fastStandalone }));
    standalone = process;
    standaloneStarted = Date.now();
    standaloneFrame = 0;
    readMotionFrames(process.stdout, previewSize, frame => {
      if (signal.aborted || !video || standalone !== process) return;
      standaloneFrame = Date.now();
      onFrame(process, frame, standaloneFrame);
    });
    void process.closed.then(result => {
      if (standalone !== process) return;
      standalone = undefined;
      if (signal.aborted) return;
      fastStandalone = Boolean(standaloneFrame);
      recoverFrom(result.error?.message || result.details || 'Video feed stopped sending frames');
      scheduleRetry(available ? 750 : 3000);
    });
  }

  function recoverFrom(message) {
    recovering();
    if (message !== lastFailure) {
      log(`${available ? 'Reconnecting' : 'Offline'}: ${message}`);
      lastFailure = message;
    }
  }

  function probeAndStart() {
    if (signal.aborted || probe) return;
    video = undefined;
    feeds.clear();
    clearTimeout(retryTimer);
    probe = probeVideo(ffprobe, source, highTier, signal, undefined, probeFailures === 0).then(fresh => {
      if (signal.aborted) return;
      if (available && publishedVideo && ['width', 'height', 'codec', 'audio', 'audioRate'].some(key => fresh[key] !== publishedVideo[key])) {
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
      const details = error.stderr?.toString().trim() || error.message;
      recoverFrom(details);
      const maxDelay = /\b404\b/.test(details) ? 1_800_000 : 120_000;
      const delay = Math.min(maxDelay, 3000 * 2 ** Math.min(probeFailures++, 10));
      scheduleRetry(delay);
    }).finally(() => { probe = undefined; });
  }

  function scheduleRetry(delay = 3000) {
    clearTimeout(retryTimer);
    retryTimer = setTimeout(probeAndStart, delay);
  }

  preview?.events.on('frame', sharedFrame);
  preview?.events.on('detach', detachShared);
  const watchdog = setInterval(() => {
    const now = Date.now();
    if (moving && !detect(undefined, now)) {
      moving = false;
      state.motion(false);
    }
    // Give HomeKit a chance to hold running tiers before its 10-second silence limit.
    if (now - Math.max(lastFrame, feeds.get(sharedFeed)?.last ?? 0) > 4500) {
      if (sharedFeed) {
        const stalled = sharedFeed;
        stalledFeeds.add(stalled);
        stalled.restart?.();
        detachShared(stalled, true);
      } else {
        recovering();
      }
    }
    if (standalone && (standaloneFrame ? now - standaloneFrame > 4500 : now - standaloneStarted > 12_000)) {
      standalone.stop();
    }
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

const snapshotDimensions = ({ width, height }) => [
  Math.max(2, Math.floor(Math.min(1920, width) / 2) * 2),
  Math.max(2, Math.floor(Math.min(1080, height) / 2) * 2),
];

export async function snapshot(ffmpeg, source, request, signal) {
  const deadline = Date.now() + 7500;
  const dimensions = snapshotDimensions(request);
  if (request.keyframe && (request.keyframe.age ?? 0) < 3000) {
    try {
      return await captureSnapshot(ffmpeg, ['-i', 'pipe:0'], request.keyframe.movie, dimensions, signal, 1800);
    } catch {
      signal?.throwIfAborted();
    }
  }
  try {
    return await captureSnapshot(ffmpeg, rtspInput(source, false), undefined, dimensions, signal, 3800);
  } catch {
    signal?.throwIfAborted();
    return captureSnapshot(ffmpeg, rtspInput(source, false, false), undefined, dimensions, signal,
      Math.max(1, deadline - Date.now()));
  }
}

export function createSnapshotSource(capture) {
  const pending = new Map();
  let cached;
  return {
    async get(request, signal) {
      signal.throwIfAborted();
      const size = snapshotDimensions(request).join('x');
      if (cached?.size === size && Date.now() - cached.at < 1000) return cached.image;
      let job = pending.get(size);
      if (!job) {
        const abort = new AbortController();
        job = { abort, consumers: 0 };
        pending.set(size, job);
        job.result = Promise.resolve().then(() => capture(request, abort.signal)).then(image => {
          if (!abort.signal.aborted) cached = { size, at: Date.now(), image };
          return image;
        }).finally(() => {
          if (pending.get(size) === job) pending.delete(size);
        });
      }
      job.consumers++;
      let abandon;
      try {
        return await Promise.race([job.result, new Promise((_, reject) => {
          abandon = () => reject(signal.reason);
          signal.addEventListener('abort', abandon, { once: true });
        })]);
      } finally {
        signal.removeEventListener('abort', abandon);
        if (--job.consumers === 0 && pending.get(size) === job) {
          pending.delete(size);
          job.abort.abort();
        }
      }
    },
    reset() {
      cached = undefined;
      for (const { abort } of pending.values()) abort.abort();
      pending.clear();
    },
  };
}

async function captureSnapshot(ffmpeg, input, movie, [width, height], signal, timeout) {
  signal?.throwIfAborted();
  const child = spawn(ffmpeg, [
    ...ffmpegFlags, '-max_error_rate', '1', ...videoToolbox, '-skip_frame', 'nokey', ...input,
    '-map', '0:v:0', '-frames:v', '1',
    '-vf', `scale_vt=w=${width}:h=${height},hwdownload,format=nv12,format=yuvj420p`,
    '-c:v', 'mjpeg', '-threads:v', '1', '-f', 'image2pipe', 'pipe:1',
  ], { stdio: ['pipe', 'pipe', 'pipe'], signal, timeout, killSignal: 'SIGKILL' });
  child.stdin.on('error', () => {});
  child.stdin.end(movie);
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
