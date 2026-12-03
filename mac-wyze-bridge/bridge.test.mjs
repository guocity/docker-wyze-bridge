import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PassThrough } from 'node:stream';
import test from 'node:test';
import { setTimeout as sleep } from 'node:timers/promises';
import { Service } from '@homebridge/hap-nodejs';
import { makeCamera, relaySources, validateConfig } from './bridge.mjs';
import { createMotionDetector, createSharedPreview, createSnapshotSource, probeVideo, snapshot, streamTier, tierArguments, tiersFor, watchCamera } from './media.mjs';

const rtsp = 'rtsp://127.0.0.1:8554/camera';
const camera = { id: 'yard', name: 'Yard Camera', rtsp };

test('rejects ambiguous camera sources, duplicate IDs and overlapping ports', () => {
  assert.throws(() => validateConfig({ cameras: [{ ...camera, wyze: 'Yard' }] }), /either wyze or rtsp/);
  assert.throws(() => validateConfig({ cameras: [camera, camera] }), /unique/);
  assert.throws(() => validateConfig({ cameras: [camera], hapPort: 18554 }), /overlaps/);
  assert.throws(() => validateConfig({ cameras: [{ ...camera, rtsp: 'exec:script' }] }), /valid RTSP URL/);
  assert.throws(() => validateConfig({ cameras: [{ ...camera, warmLive: 'true' }] }), /warmLive must be/);
  assert.throws(() => validateConfig({ cameras: [{ ...camera, frameRate: 12 }] }), /frameRate must be/);
  assert.throws(() => validateConfig({ cameras: [{ ...camera, motionPreviewSize: '320x180' }] }), /motionPreviewSize/);
  const { cameras: [configured] } = validateConfig({ cameras: [{ ...camera, motionPreviewSize: '160x90' }] });
  assert.equal(makeCamera({ camera: configured, identity: { username: '02:00:00:00:00:02' },
    source: rtsp, ffmpeg: 'ffmpeg', log: () => {} }).preview.size, '160x90');
});

test('keeps a snapshot and live-view keyframe available without requiring a second warm tier', () => {
  for (const [warmLive, ids] of [[undefined, []], [false, []], ['high', [1]], [true, [1, 3]]]) {
    const { cameras: [configured] } = validateConfig({ cameras: [{ ...camera, warmLive }] });
    const tiers = tiersFor(configured.resolution, configured.warmLive);
    assert.deepEqual(tiers.filter(tier => tier.keepRunning).map(tier => tier.id), ids);
  }
});

test('uses discovered DTLS Wyze sources and supports native camera RTSP', () => {
  const wyze = { id: 'front', name: 'Front Camera', wyze: 'Front' };
  const source = { name: 'Front', dtls: true, url: 'wyze://192.168.1.8?uid=test&dtls=true' };
  assert.deepEqual(relaySources([camera, wyze], [source]), { yard: rtsp, front: source.url });
  assert.throws(() => relaySources([wyze], []), /found 0/);
  assert.throws(() => relaySources([wyze], [source, source]), /found 2/);
  assert.throws(() => relaySources([wyze], [{ ...source, dtls: false }]), /DTLS/);
  const web = { ...wyze, transport: 'webrtc' };
  assert.deepEqual(relaySources([web], [{ ...source, dtls: false, url: `${source.url}&mac=aabbccddeeff` }]),
    { front: 'aabbccddeeff' });
});

test('uses the required tiers, VideoToolbox and shared Opus audio', () => {
  const tiers = tiersFor('1440p');
  assert.deepEqual(tiers.map(tier => [tier.width, tier.height, tier.frameRate]), [
    [2560, 1440, 30], [1920, 1080, 30], [640, 360, 15],
  ]);
  assert.equal(tiersFor('1080p')[1].height, 720);
  assert.deepEqual(tiersFor('1440p', 'high', 20).map(tier => tier.frameRate), [20, 20, 15]);
  const args = tierArguments(rtsp, { ...tiers[0], sound: true }, true);
  assert.ok(args.includes('videotoolbox_vld'));
  assert.ok(args.includes('hevc_videotoolbox'));
  assert.equal(args[args.indexOf('-allow_sw') + 1], '0');
  assert.ok(args.includes('libopus'));
  for (const [audioRate, expected] of [[8000, '8000'], [24000, '24000'], [44100, '48000'], [undefined, '48000']]) {
    const audioArgs = tierArguments(rtsp, { ...tiers[0], sound: true }, true, { audioRate });
    assert.equal(audioArgs[audioArgs.indexOf('-ar') + 1], expected);
  }
  assert.ok(tierArguments(rtsp, { ...tiers[0], sound: true }, false).includes('anullsrc=r=48000:cl=mono'));
  assert.ok(!tierArguments(rtsp, tiers[1], true).includes('libopus'));
});

test('skips matching-size scaling and requests source audio only for tiers that use it', () => {
  const [high, , low] = tiersFor('1440p');
  const source = { width: 2560, height: 1440 };
  const options = (args) => Object.fromEntries(['-vf', '-allowed_media_types'].map(flag => [flag, args[args.indexOf(flag) + 1]]));
  assert.deepEqual(options(tierArguments(rtsp, { ...high, sound: true }, true, source)), {
    '-vf': 'fps=30', '-allowed_media_types': 'video+audio',
  });
  assert.deepEqual(options(tierArguments(rtsp, low, true, source)), {
    '-vf': 'fps=15,scale_vt=w=640:h=360', '-allowed_media_types': 'video',
  });
});

test('retries a failed initial stream probe when requested', async (t) => {
  const directory = await mkdtemp(join(tmpdir(), 'mac-wyze-probe-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const ffprobe = join(directory, 'ffprobe');
  const marker = JSON.stringify(join(directory, 'started'));
  await writeFile(ffprobe, `#!/usr/bin/env node
const { existsSync, writeFileSync } = require('node:fs');
if (!existsSync(${marker})) {
  writeFileSync(${marker}, '');
  process.exit(1);
}
console.log(JSON.stringify({ streams: [{ codec_type: 'video', codec_name: 'h264', width: 2560, height: 1440 }] }));
`, { mode: 0o700 });
  let retries = 0;
  const video = await probeVideo(ffprobe, rtsp, tiersFor('1440p')[0], undefined, () => retries++);
  assert.equal(retries, 1);
  assert.deepEqual([video.width, video.height], [2560, 1440]);
});

test('waits for a full-resolution camera keyframe when the fast probe sees a substream', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'mac-wyze-probe-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const ffprobe = join(directory, 'ffprobe');
  await writeFile(ffprobe, `#!/usr/bin/env node
const fast = process.argv.includes('-analyzeduration');
console.log(JSON.stringify({ streams: [{ codec_type: 'video', codec_name: 'h264',
  width: fast ? 640 : 1920, height: fast ? 360 : 1080 }] }));
`, { mode: 0o700 });
  const video = await probeVideo(ffprobe, rtsp, tiersFor('1080p')[0]);
  assert.deepEqual([video.width, video.height], [1920, 1080]);
});

test('restarts a failed video worker inside the same HomeKit demand', { timeout: 5000 }, async t => {
  const directory = await mkdtemp(join(tmpdir(), 'mac-wyze-tier-'));
  const ffmpeg = join(directory, 'ffmpeg');
  const marker = JSON.stringify(join(directory, 'started'));
  await writeFile(ffmpeg, `#!/usr/bin/env node
const { existsSync, writeFileSync } = require('node:fs');
if (!existsSync(${marker})) {
  writeFileSync(${marker}, '');
  process.stdout.write('first', () => process.exit(1));
} else {
  process.stdout.write('replacement');
  setInterval(() => {}, 1000);
}
`, { mode: 0o700 });
  const events = [];
  let release;
  t.after(async () => { await release?.(); await rm(directory, { recursive: true, force: true }); });
  await new Promise((resolve, reject) => {
    t.signal.addEventListener('abort', () => reject(t.signal.reason), { once: true });
    streamTier(ffmpeg, rtsp, {
      tier: tiersFor('1080p')[0], reason: 'live', defer: fn => { release = fn; },
      discontinuity: () => events.push('gap'), fail: reason => reject(new Error(reason)),
      write(chunk) {
        events.push(chunk.toString());
        if (events.includes('replacement')) resolve();
      },
    }, () => ({ width: 1920, height: 1080, audio: true }), () => {});
  });
  assert.deepEqual(events, ['first', 'gap', 'replacement']);
});

test('falls back to camera RTSP if the HomeKit keyframe cannot be decoded', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'mac-wyze-snapshot-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const ffmpeg = join(directory, 'ffmpeg');
  await writeFile(ffmpeg, `#!/usr/bin/env node
if (process.argv.includes('pipe:0')) process.exit(1);
process.stdout.write(Buffer.from([255, 216, 255, 217]));
`, { mode: 0o700 });
  const image = await snapshot(ffmpeg, rtsp, { width: 640, height: 360, keyframe: { movie: Buffer.alloc(16) } }, t.signal);
  assert.deepEqual(image, Buffer.from([255, 216, 255, 217]));
});

test('shares concurrent snapshots without cancelling the remaining caller', async t => {
  let captures = 0;
  const source = createSnapshotSource(async (_request, signal) => {
    captures++;
    await sleep(10, undefined, { signal });
    return Buffer.from('image');
  });
  const request = { width: 640, height: 360 };
  const controller = new AbortController();
  const abandoned = source.get(request, controller.signal);
  const received = source.get(request, t.signal);
  controller.abort();
  await assert.rejects(abandoned, { name: 'AbortError' });
  assert.equal((await received).toString(), 'image');
  assert.equal((await source.get(request, t.signal)).toString(), 'image');
  assert.equal(captures, 1);
  source.reset();
  await source.get(request, t.signal);
  assert.equal(captures, 2);
});

test('keeps an online camera available through a transient preview failure', { timeout: 10_000 }, async (t) => {
  const directory = await mkdtemp(join(tmpdir(), 'mac-wyze-recovery-'));
  const stopping = new AbortController();
  t.after(async () => { stopping.abort(); await rm(directory, { recursive: true, force: true }); });
  const ffprobe = join(directory, 'ffprobe');
  const ffmpeg = join(directory, 'ffmpeg');
  await writeFile(ffprobe, `#!/usr/bin/env node
console.log(JSON.stringify({ streams: [{ codec_type: 'video', codec_name: 'h264', width: 2560, height: 1440 }] }));
`, { mode: 0o700 });
  await writeFile(ffmpeg, `#!/usr/bin/env node
process.stdout.write(Buffer.alloc(80 * 45), () => process.exit(1));
`, { mode: 0o700 });

  const events = [];
  await watchCamera({ ffmpeg, ffprobe, source: rtsp, highTier: tiersFor('1440p')[0], log: () => {},
    signal: stopping.signal, state: {
      online() {
        events.push('online');
        if (events.filter(event => event === 'online').length === 2) stopping.abort();
      },
      recovering: () => events.push('recovering'),
      offline: () => events.push('offline'),
      motion: () => {},
    },
  });
  assert.deepEqual(events, ['online', 'recovering', 'online']);
});

test('reuses a steady low tier, gives high priority, then falls back without another decoder',
  { timeout: 8000 }, async (t) => {
    const directory = await mkdtemp(join(tmpdir(), 'mac-wyze-preview-'));
    const stopping = new AbortController();
    t.after(async () => { stopping.abort(); await rm(directory, { recursive: true, force: true }); });
    const ffprobe = join(directory, 'ffprobe');
    const ffmpeg = join(directory, 'ffmpeg');
    const marker = join(directory, 'stopped');
    const starts = join(directory, 'starts');
    await writeFile(ffprobe, `#!/usr/bin/env node
console.log(JSON.stringify({ streams: [{ codec_type: 'video', codec_name: 'h264', width: 2560, height: 1440 }] }));
`, { mode: 0o700 });
    await writeFile(ffmpeg, `#!/usr/bin/env node
const { appendFileSync, writeFileSync } = require('node:fs');
const marker = ${JSON.stringify(marker)};
const frame = Buffer.alloc(80 * 45);
process.on('SIGTERM', () => { writeFileSync(marker, ''); process.exit(0); });
appendFileSync(${JSON.stringify(starts)}, 'start\\n');
process.stdout.write(frame);
setInterval(() => process.stdout.write(frame), 100);
`, { mode: 0o700 });

    const events = [];
    const logs = [];
    const preview = createSharedPreview();
    const pipe = new PassThrough();
    const high = new PassThrough();
    const medium = new PassThrough();
    const detach = preview.attach(pipe, 3);
    const detachHigh = preview.attach(high, 1);
    const detachMedium = preview.attach(medium, 2);
    const task = watchCamera({ ffmpeg, ffprobe, source: rtsp, highTier: tiersFor('1440p')[0], preview,
      log: message => logs.push(message), signal: stopping.signal, state: {
        online: () => events.push('online'), recovering: () => events.push('recovering'),
        offline: () => events.push('offline'), motion: detected => events.push(detected),
      },
    });
    const waitFor = async predicate => {
      for (let i = 0; i < 200; i++) {
        if (await predicate()) return;
        await sleep(20, undefined, { signal: t.signal });
      }
      assert.fail('Timed out waiting for preview handoff');
    };
    try {
      await waitFor(() => events.includes('online'));
      pipe.write(Buffer.alloc(80 * 45 - 1));
      assert.equal(logs.length, 0);
      pipe.write(Buffer.alloc(1));
      pipe.write(Buffer.alloc(80 * 45 * 4));
      assert.equal(logs.length, 0);
      for (let i = 0; i < 3; i++) {
        await sleep(260);
        pipe.write(Buffer.alloc(80 * 45));
      }
      await waitFor(() => logs.some(message => message.includes('low-tier decoder')));
      await waitFor(() => readFile(marker).then(() => true, () => false));
      for (let i = 0; i < 4; i++) {
        pipe.write(Buffer.alloc(80 * 45));
        medium.write(Buffer.alloc(80 * 45));
        high.write(Buffer.alloc(80 * 45, 255));
        await sleep(250);
      }
      assert.deepEqual(logs.map(message => message.match(/(\w+)-tier decoder/)?.[1]), ['low', 'high']);
      assert.deepEqual(events, ['online']);
      high.write(Buffer.alloc(80 * 45));
      high.write(Buffer.alloc(80 * 45, 255));
      assert.deepEqual(events, ['online', true]);
      detachHigh();
      assert.match(logs.at(-1), /medium-tier decoder/);
      medium.write(Buffer.alloc(80 * 45));
      detachMedium();
      assert.match(logs.at(-1), /low-tier decoder/);
      assert.equal(await readFile(starts, 'utf8'), 'start\n');
      detach();
      await waitFor(async () => (await readFile(starts, 'utf8')) === 'start\nstart\n');
      assert.deepEqual(events, ['online', true]);
    } finally {
      stopping.abort();
      for (const stream of [pipe, high, medium]) stream.destroy();
      await task;
    }
  });

test('revalidates a stalled or failed shared tier and keeps fallback through sporadic frames', { timeout: 15000 }, async t => {
  const directory = await mkdtemp(join(tmpdir(), 'mac-wyze-stall-'));
  const stopping = new AbortController();
  const ffprobe = join(directory, 'probe');
  const ffmpeg = join(directory, 'decoder');
  const metadata = join(directory, 'video.json');
  const starts = join(directory, 'starts');
  const setVideo = (width, height, audio) => writeFile(metadata, JSON.stringify({ streams: [
    { codec_type: 'video', codec_name: 'h264', width, height }, ...(audio ? [{ codec_type: 'audio' }] : []),
  ] }));
  t.after(() => rm(directory, { recursive: true, force: true }));
  await setVideo(2560, 1440, false);
  await writeFile(ffprobe, `#!/usr/bin/env node
process.stdout.write(require('node:fs').readFileSync(${JSON.stringify(metadata)}));
`, { mode: 0o700 });
  await writeFile(ffmpeg, `#!/usr/bin/env node
require('node:fs').appendFileSync(${JSON.stringify(starts)}, 'start\\n');
setInterval(() => process.stdout.write(Buffer.alloc(80 * 45)), 100);
`, { mode: 0o700 });
  t.mock.timers.enable({ apis: ['Date'], now: 10000 });
  const preview = createSharedPreview();
  const original = new PassThrough();
  const pipe = new PassThrough();
  let restarts = 0;
  preview.attach(original, 1, () => restarts++);
  const detach = preview.attach(pipe, 1);
  const online = [], logs = [];
  const watcher = watchCamera({ ffmpeg, ffprobe, source: rtsp, highTier: tiersFor('1440p')[0], preview,
    signal: stopping.signal, log: message => logs.push(message), state: {
      online: video => online.push(video), recovering() {}, offline() {}, motion() {},
    },
  });
  const waitFor = async predicate => {
    for (let i = 0; i < 250 && !predicate(); i++) await sleep(20);
    assert.ok(predicate());
  };
  const frame = (delta, stream = pipe) => { t.mock.timers.tick(delta); stream.write(Buffer.alloc(80 * 45)); };
  const steady = stream => { for (let i = 0; i < 4; i++) frame(250, stream); };
  const takeovers = () => logs.filter(message => message.includes('high-tier decoder')).length;
  try {
    await waitFor(() => online.length === 1);
    steady(original);
    assert.equal(takeovers(), 1);
    await setVideo(2560, 1440, true);
    t.mock.timers.tick(5100);
    await waitFor(() => online.length === 2);
    assert.equal(online[1].audio, true);
    assert.equal(restarts, 1);
    steady(original);
    assert.equal(takeovers(), 1);
    frame(0);
    frame(2000);
    frame(2000);
    assert.equal(takeovers(), 1);
    assert.equal(await readFile(starts, 'utf8'), 'start\nstart\n');
    steady();
    assert.equal(takeovers(), 2);
    await setVideo(1280, 720, true);
    detach(true);
    await waitFor(() => logs.some(message => message.includes('1280×720')));
    assert.equal(online.length, 2);
    assert.equal(await readFile(starts, 'utf8'), 'start\nstart\n');
  } finally {
    stopping.abort();
    original.destroy();
    pipe.destroy();
    await watcher;
  }
});

test('ignores a single changed frame and holds motion across quiet frames', () => {
  const motion = createMotionDetector({ threshold: 0.25, holdMs: 2000 });
  const black = Buffer.alloc(8);
  const white = Buffer.alloc(8, 255);
  assert.equal(motion(black, 10), false);
  assert.equal(motion(white, 250), false);
  assert.equal(motion(black, 500), true);
  assert.equal(motion(black, 2499), true);
  assert.equal(motion(black, 2500), false);
});

test('reseeds on handoff without carrying a qualifying comparison or extending the hold', () => {
  const motion = createMotionDetector();
  const black = Buffer.alloc(3600);
  const changed = Buffer.alloc(3600);
  changed.fill(25, 0, 144);
  assert.equal(motion(black, 0), false);
  assert.equal(motion(changed, 250), false);
  assert.equal(motion(black, 500, true), false);
  assert.equal(motion(changed, 750), false);
  assert.equal(motion(black, 1000), true);
  assert.equal(motion(changed, 12_750, true), true);
  assert.equal(motion(undefined, 12_999), true);
  assert.equal(motion(undefined, 13_000), false);
  assert.equal(motion(changed, 13_000), false);
});

test('advertises modern RTP, WebRTC, motion and CMAF provisioning', () => {
  const { cameras: [configured] } = validateConfig({ cameras: [camera] });
  const { accessory } = makeCamera({ camera: configured, identity: { username: '02:00:00:00:00:01' },
    source: rtsp, ffmpeg: 'ffmpeg', log: () => {} });
  for (const service of [Service.CameraMultiTierRTPStreamManagement, Service.CameraWebRTCStreamManagement,
    Service.MotionSensor, Service.CameraBufferManagement, Service.CameraClientCertificateManagement]) {
    assert.ok(accessory.getService(service), service.name);
  }
});
