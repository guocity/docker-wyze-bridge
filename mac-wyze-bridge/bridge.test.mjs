import assert from 'node:assert/strict';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PassThrough } from 'node:stream';
import test from 'node:test';
import { setTimeout as sleep } from 'node:timers/promises';
import { Service } from '@homebridge/hap-nodejs';
import { makeCamera, relaySources, validateConfig } from './bridge.mjs';
import { createMotionDetector, createSharedPreview, probeVideo, tierArguments, tiersFor, watchCamera } from './media.mjs';

const rtsp = 'rtsp://127.0.0.1:8554/camera';
const camera = { id: 'yard', name: 'Yard Camera', rtsp };

test('rejects ambiguous camera sources, duplicate IDs and overlapping ports', () => {
  assert.throws(() => validateConfig({ cameras: [{ ...camera, wyze: 'Yard' }] }), /either wyze or rtsp/);
  assert.throws(() => validateConfig({ cameras: [camera, camera] }), /unique/);
  assert.throws(() => validateConfig({ cameras: [camera], hapPort: 18554 }), /overlaps/);
  assert.throws(() => validateConfig({ cameras: [{ ...camera, rtsp: 'exec:script' }] }), /valid RTSP URL/);
  assert.throws(() => validateConfig({ cameras: [{ ...camera, warmLive: 'true' }] }), /warmLive must be true or false/);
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
  const args = tierArguments(rtsp, { ...tiers[0], sound: true }, true);
  assert.ok(args.includes('videotoolbox_vld'));
  assert.ok(args.includes('hevc_videotoolbox'));
  assert.equal(args[args.indexOf('-allow_sw') + 1], '0');
  assert.ok(args.includes('libopus'));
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
process.stdout.write(Buffer.alloc(160 * 90), () => process.exit(1));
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

test('takes motion from the high tier only after a complete frame and restores standalone motion on release',
  { timeout: 8000 }, async (t) => {
    const directory = await mkdtemp(join(tmpdir(), 'mac-wyze-preview-'));
    const stopping = new AbortController();
    t.after(async () => { stopping.abort(); await rm(directory, { recursive: true, force: true }); });
    const ffprobe = join(directory, 'ffprobe');
    const ffmpeg = join(directory, 'ffmpeg');
    const marker = JSON.stringify(join(directory, 'stopped'));
    await writeFile(ffprobe, `#!/usr/bin/env node
console.log(JSON.stringify({ streams: [{ codec_type: 'video', codec_name: 'h264', width: 2560, height: 1440 }] }));
`, { mode: 0o700 });
    await writeFile(ffmpeg, `#!/usr/bin/env node
const { existsSync, writeFileSync } = require('node:fs');
const marker = ${marker};
const frame = Buffer.alloc(160 * 90);
process.on('SIGTERM', () => { writeFileSync(marker, ''); process.exit(0); });
process.stdout.write(frame);
if (existsSync(marker)) {
  process.stdout.write(Buffer.alloc(frame.length, 255));
  process.stdout.write(frame);
}
setInterval(() => process.stdout.write(frame), 100);
`, { mode: 0o700 });

    const events = [];
    const logs = [];
    const preview = createSharedPreview();
    const pipe = new PassThrough();
    const detach = preview.attach(pipe);
    const task = watchCamera({ ffmpeg, ffprobe, source: rtsp, highTier: tiersFor('1440p')[0], preview,
      log: message => logs.push(message), signal: stopping.signal, state: {
        online: () => events.push('online'), recovering: () => events.push('recovering'),
        offline: () => events.push('offline'), motion: detected => events.push(detected),
      },
    });
    const waitFor = async (predicate) => {
      for (let i = 0; i < 200 && !predicate(); i++) await sleep(20, undefined, { signal: t.signal });
      assert.ok(predicate());
    };
    try {
      await waitFor(() => events.includes('online'));
      pipe.write(Buffer.alloc(160 * 90 - 1));
      assert.equal(logs.length, 0);
      pipe.write(Buffer.alloc(1));
      await waitFor(() => logs.some(message => message.includes('high-tier decoder')));
      detach();
      await waitFor(() => events.includes(true));
      assert.deepEqual(events, ['online', true]);
    } finally {
      stopping.abort();
      pipe.destroy();
      await task;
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

test('advertises modern RTP, WebRTC, motion and CMAF provisioning', () => {
  const { cameras: [configured] } = validateConfig({ cameras: [camera] });
  const { accessory } = makeCamera({ camera: configured, identity: { username: '02:00:00:00:00:01' },
    source: rtsp, ffmpeg: 'ffmpeg', log: () => {} });
  for (const service of [Service.CameraMultiTierRTPStreamManagement, Service.CameraWebRTCStreamManagement,
    Service.MotionSensor, Service.CameraBufferManagement, Service.CameraClientCertificateManagement]) {
    assert.ok(accessory.getService(service), service.name);
  }
});
