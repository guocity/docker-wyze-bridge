import assert from 'node:assert/strict';
import { execFile, spawn } from 'node:child_process';
import { once } from 'node:events';
import { existsSync } from 'node:fs';
import { mkdtemp, rm } from 'node:fs/promises';
import { createServer } from 'node:net';
import { basename, join, resolve } from 'node:path';
import { cpus, tmpdir } from 'node:os';
import { performance } from 'node:perf_hooks';
import { setTimeout as sleep } from 'node:timers/promises';
import { promisify } from 'node:util';
import { createMotionDetector, createSharedPreview, motionArguments, readMotionFrames, streamTier, tiersFor, watchCamera } from './media.mjs';
import { startRelay } from './relay.mjs';

const exec = promisify(execFile);
const localRelay = join(import.meta.dirname, 'bin', 'go2rtc');
const executable = process.env.GO2RTC ?? (existsSync(localRelay) ? localRelay : 'go2rtc');
const [input, secondsArg = '20', roundsArg = '2'] = process.argv.slice(2);
const seconds = Number(secondsArg);
const rounds = Number(roundsArg);
if (process.platform !== 'darwin' || !Number.isInteger(seconds) || seconds < 5 || !Number.isInteger(rounds) || rounds < 1) {
  throw new Error('On macOS: npm run benchmark:motion -- [local-video.mp4|-] [seconds >= 5] [rounds >= 1]');
}
const synthetic = !input || input === '-';
const stopping = new AbortController();
const stopSignal = () => stopping.abort(new Error('Benchmark interrupted'));
process.once('SIGINT', stopSignal);
process.once('SIGTERM', stopSignal);

async function freePort() {
  const server = createServer().listen(0, '127.0.0.1');
  await once(server, 'listening');
  const { port } = server.address();
  await new Promise(resolve => server.close(resolve));
  return port;
}

async function until(check, label) {
  for (let i = 0; i < 200; i++) {
    stopping.signal.throwIfAborted();
    if (await check()) return;
    await sleep(100, undefined, { signal: stopping.signal });
  }
  throw new Error(`Timed out waiting for ${label}`);
}

function startFfmpeg(args) {
  const child = spawn('ffmpeg', args, { stdio: ['ignore', 'pipe', 'pipe'] });
  let detail = '';
  child.stderr.setEncoding('utf8').on('data', chunk => { detail = (detail + chunk).slice(-1000); });
  child.on('error', error => { detail = error.message; });
  const closed = new Promise(resolve => child.once('close', code => resolve({ code, detail })));
  return { child, closed, async stop() {
    if (child.pid && child.exitCode === null && child.signalCode === null) {
      child.kill();
      const force = setTimeout(() => child.kill('SIGKILL'), 2000);
      await closed;
      clearTimeout(force);
    }
  } };
}

async function sample(relayPid, producerPid) {
  const { stdout } = await exec('/bin/ps', ['-axo', 'pid=,ppid=,time=,comm=']);
  let relay;
  const ffmpeg = new Map();
  for (const line of stdout.trim().split('\n')) {
    const [, pid, ppid, amount, command] = line.trim().match(/^(\d+)\s+(\d+)\s+(\S+)\s+(.*)$/) ?? [];
    if (!amount) continue;
    const cpu = amount.split(':').reduce((sum, part) => sum * 60 + Number(part), 0);
    if (+pid === relayPid) relay = cpu;
    if (+ppid === process.pid && +pid !== producerPid && basename(command) === 'ffmpeg') ffmpeg.set(+pid, cpu);
  }
  assert.ok(Number.isFinite(relay), 'Benchmark relay disappeared');
  const { user, system } = process.cpuUsage();
  return { at: performance.now(), node: (user + system) / 1e6, relay, ffmpeg };
}

async function measure({ source, tiers, relay, producer, mode, optimized }) {
  const size = optimized ? '80x45' : '160x90';
  const preview = createSharedPreview(size);
  const abort = new AbortController();
  const signal = AbortSignal.any([abort.signal, stopping.signal]);
  const tier = mode === 'idle' ? undefined : tiers[mode === 'low' ? 2 : 0];
  const share = tier && (optimized || tier.id === 1);
  const expectedWorkers = !tier || share ? 1 : 2;
  let video, release, failure, shared = false, bytes = 0;
  const log = message => {
    if (message.includes('Motion preview now uses')) shared = true;
    if (message.includes(' stopped: ') || message.startsWith('Reconnecting:')) failure = message;
  };
  const watcher = watchCamera({ ffmpeg: 'ffmpeg', ffprobe: 'ffprobe', source, highTier: tiers[0], signal, preview, log,
    state: {
      online: metadata => { video = metadata; }, recovering() {}, offline() {}, motion() {},
    },
  });
  try {
    await until(() => video, 'the camera preview');
    if (tier) {
      streamTier('ffmpeg', source, {
        tier: { ...tier, sound: mode === 'recording' }, reason: mode,
        defer: fn => { release = fn; }, write: chunk => { bytes += chunk.length; },
        discontinuity: () => { failure ??= 'tier restarted'; }, fail: reason => { failure ??= reason; },
      }, () => video, log, share ? preview : undefined);
      await until(() => bytes && (!share || shared), 'the requested media tier and preview');
    }
    await sleep(2500, undefined, { signal });
    const before = await sample(relay.pid, producer.child.pid);
    const bytesBefore = bytes;
    assert.equal(before.ffmpeg.size, expectedWorkers, 'unexpected starting decoder count');
    await sleep(seconds * 1000, undefined, { signal });
    const after = await sample(relay.pid, producer.child.pid);
    assert.deepEqual([...after.ffmpeg.keys()].sort(), [...before.ffmpeg.keys()].sort(), 'decoder PID set changed');
    assert.equal(producer.child.exitCode, null, 'fixture publisher exited');
    assert.ok(!failure, failure);
    assert.ok(!tier || bytes > bytesBefore, 'tier did not deliver video');
    const scale = 100_000 / (after.at - before.at);
    const node = (after.node - before.node) * scale;
    const go2rtc = (after.relay - before.relay) * scale;
    const ffmpeg = [...after.ffmpeg].reduce((sum, [pid, cpu]) => sum + cpu - before.ffmpeg.get(pid), 0) * scale;
    return { node, ffmpeg, go2rtc, total: node + ffmpeg + go2rtc, decoders: expectedWorkers };
  } finally {
    abort.abort();
    await Promise.all([release?.(), watcher]);
  }
}

async function qualify(footage, size) {
  const ffmpeg = startFfmpeg(motionArguments(footage, size, { file: true })
    .flatMap(arg => arg === 'pipe:1' ? ['-t', '120', arg] : [arg]));
  const detect = createMotionDetector();
  const windows = synthetic ? [
    { fixture: 'Distant target', start: 2, end: 5 }, { fixture: 'Quick crossing', start: 6, end: 8 },
    { fixture: 'Night-mode cut', start: 10, end: 12 },
  ] : [];
  // Independent windows prevent the 12-second hold from hiding a later event.
  const detectors = windows.map(() => createMotionDetector());
  const triggers = [];
  let count = 0;
  let moving = false;
  readMotionFrames(ffmpeg.child.stdout, size, frame => {
    const at = count++ / 4;
    const detected = detect(frame, at * 1000);
    if (detected && !moving) triggers.push(at);
    moving = detected;
    windows.forEach((window, index) => {
      if (at >= window.start - 1 && at < window.end && detectors[index](frame, at * 1000)) {
        window.first ??= at;
      }
    });
  });
  try {
    const result = await Promise.race([ffmpeg.closed, sleep(30_000, null, { ref: false, signal: stopping.signal })]);
    assert.ok(result && result.code === 0 && (synthetic ? count === 88 : count > 0),
      result?.detail || 'Detectability replay did not finish');
    if (!synthetic) return { size, seconds: count / 4, triggers: triggers.map(at => at.toFixed(2)).join(', ') || 'none' };
    return { size, ...Object.fromEntries(windows.map(({ fixture, first, start }) =>
      [fixture, first === undefined ? 'no trigger' : `+${(first - start).toFixed(2)}s`])),
    quietTriggers: triggers.filter(at => at < 2).length };
  } finally {
    await ffmpeg.stop();
  }
}

const directory = await mkdtemp(join(tmpdir(), 'wyze-motion-bench-'));
let upstream, relay, producer;
try {
  const footage = synthetic ? join(directory, 'fixture.mp4') : resolve(input);
  if (synthetic) {
    await exec('ffmpeg', ['-v', 'error', '-f', 'lavfi', '-i', 'color=c=0x606060:s=2560x1440:r=20',
      '-f', 'lavfi', '-i', 'color=white:s=220x260:r=20', '-f', 'lavfi', '-i', 'color=white:s=390x670:r=20',
      '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=24000',
      '-filter_complex', "[0:v][1:v]overlay=x='160+(t-2)*300':y=640:enable='between(t,2,5)'[d];[d][2:v]overlay=x='(t-6)*1600-200':y=450:enable='between(t,6,8)',eq=brightness=.25:enable='gte(t,10)'[v]",
      '-map', '[v]', '-map', '3:a', '-t', '22', '-c:v', 'h264_videotoolbox', '-b:v', '2800k', '-g', '20', '-bf', '0', '-c:a', 'aac', footage],
    { timeout: 60_000, signal: stopping.signal });
  }
  const { stdout } = await exec('ffprobe', ['-v', 'error', '-select_streams', 'v:0', '-show_entries',
    'stream=width,height,r_frame_rate,codec_name', '-of', 'json', footage]);
  const [metadata] = JSON.parse(stdout).streams;
  assert.ok(metadata?.width >= 1920 && metadata.height >= 1080 && ['h264', 'hevc'].includes(metadata.codec_name),
    'Use 1080p or 1440p 16:9 H.264/HEVC footage');
  const [numerator, denominator] = metadata.r_frame_rate.split('/').map(Number);
  const sourceRate = numerator / denominator;
  const frameRate = [15, 20, 24, 25, 30].reduce((closest, value) =>
    Math.abs(value - sourceRate) < Math.abs(closest - sourceRate) ? value : closest);
  const tiers = tiersFor(metadata.width >= 2560 && metadata.height >= 1440 ? '1440p' : '1080p', false, frameRate);
  const upstreamPort = await freePort();
  const upstreamSource = `rtsp://127.0.0.1:${upstreamPort}/camera`;
  upstream = await startRelay({ executable, port: upstreamPort, streams: { camera: [] }, signal: stopping.signal });
  const relayPort = await freePort();
  const source = `rtsp://127.0.0.1:${relayPort}/camera`;
  relay = await startRelay({ executable, port: relayPort, streams: { camera: upstreamSource }, signal: stopping.signal });
  console.log(`${cpus()[0].model}; ${metadata.width}x${metadata.height}/${sourceRate} ${metadata.codec_name}; ${seconds}s x ${rounds} per variant/state`);
  const results = [];
  async function startReplay() {
    await producer?.stop();
    producer = startFfmpeg(['-nostdin', '-hide_banner', '-loglevel', 'error', '-re', '-stream_loop', '-1',
      '-i', footage, '-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy', '-f', 'rtsp', '-rtsp_transport', 'tcp', upstreamSource]);
    await once(producer.child, 'spawn');
  }
  for (let round = 0; round < rounds; round++) {
    for (const mode of ['idle', 'low', 'recording']) {
      for (const optimized of round % 2 ? [true, false] : [false, true]) {
        await startReplay();
        const result = await measure({ source, tiers, relay, producer, mode, optimized });
        results.push({ mode, optimized, ...result });
        console.log(`${mode} ${optimized ? 'optimized' : 'baseline'}: ${result.total.toFixed(2)}% of one core (${result.decoders} decoder(s))`);
      }
    }
  }
  const modes = ['idle', 'low', 'recording'];
  const averages = modes.flatMap(mode => [false, true].map(optimized => {
    const values = results.filter(row => row.mode === mode && row.optimized === optimized);
    const mean = key => values.reduce((sum, value) => sum + value[key], 0) / rounds;
    return { mode, version: optimized ? 'optimized' : 'baseline', decoders: values[0].decoders,
      Node: mean('node'), FFmpeg: mean('ffmpeg'), go2rtc: mean('go2rtc'), total: mean('total') };
  }));
  console.table(averages.map(({ Node, FFmpeg, go2rtc, total, ...rest }) => ({ ...rest,
    Node: +Node.toFixed(2), FFmpeg: +FFmpeg.toFixed(2), go2rtc: +go2rtc.toFixed(2), total: +total.toFixed(2) })));
  for (const [index, mode] of modes.entries()) {
    const [before, after] = averages.slice(index * 2, index * 2 + 2).map(row => row.total);
    const saved = before - after;
    console.log(`${mode}: ${saved.toFixed(2)} percentage points saved (${(100 * saved / before).toFixed(1)}% relative)`);
  }
  await producer.stop();
  console.table([await qualify(footage, '160x90'), await qualify(footage, '80x45')]);
} finally {
  await producer?.stop();
  await relay?.stop();
  await upstream?.stop();
  await rm(directory, { force: true, recursive: true });
  process.removeListener('SIGINT', stopSignal);
  process.removeListener('SIGTERM', stopSignal);
}
