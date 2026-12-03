import assert from 'node:assert/strict';
import { execFile, spawn } from 'node:child_process';
import { once } from 'node:events';
import { existsSync } from 'node:fs';
import { mkdtemp, rm, stat, writeFile } from 'node:fs/promises';
import { createServer } from 'node:net';
import { networkInterfaces, tmpdir } from 'node:os';
import { join } from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { promisify } from 'node:util';
import { probeVideo, snapshot, tierArguments, tiersFor } from './media.mjs';
import { startRelay } from './relay.mjs';

const exec = promisify(execFile);
const localGo2rtc = join(import.meta.dirname, 'bin', 'go2rtc');
const go2rtc = process.env.GO2RTC ?? (existsSync(localGo2rtc) ? localGo2rtc : 'go2rtc');
const dir = await mkdtemp(join(tmpdir(), 'mac-wyze-test-'));
const timeout = AbortSignal.timeout(60_000);
let upstream;
let producer;
let bridge;
let bridgeLog = '';

async function freePort() {
  const server = createServer();
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const { port } = server.address();
  await new Promise(resolve => server.close(resolve));
  return port;
}

async function stop(child) {
  if (!child || child.exitCode !== null || child.signalCode !== null || !child.pid) return;
  const closed = once(child, 'close');
  child.kill();
  const kill = setTimeout(() => child.kill('SIGKILL'), 4000);
  try { await closed; } finally { clearTimeout(kill); }
}

async function until(check, description) {
  for (let n = 0; n < 100; n++) {
    if (await check()) return;
    await sleep(200, undefined, { signal: timeout });
  }
  throw new Error(`Timed out waiting for ${description}`);
}

try {
  const upstreamPort = await freePort();
  const bridgePort = await freePort();
  const hapPort = await freePort();
  const bind = Object.values(networkInterfaces()).flat().find(address => address.family === 'IPv4' && !address.internal)?.address;
  assert.ok(bind, 'An active interface is required for HomeKit advertisement');

  upstream = await startRelay({ executable: go2rtc, port: upstreamPort, streams: { testsource: [] }, signal: timeout });
  const source = `rtsp://127.0.0.1:${upstreamPort}/testsource`;
  producer = spawn('ffmpeg', [
    '-nostdin', '-hide_banner', '-loglevel', 'error', '-re', '-f', 'lavfi', '-i', 'testsrc2=size=2560x1440:rate=20',
    '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=24000', '-c:v', 'libx264', '-pix_fmt', 'yuv420p',
    '-preset', 'ultrafast', '-tune', 'zerolatency', '-g', '20', '-c:a', 'aac', '-f', 'rtsp', '-rtsp_transport', 'tcp', source,
  ], { stdio: ['ignore', 'ignore', 'inherit'] });
  await once(producer, 'spawn');

  const config = join(dir, 'config.json');
  await writeFile(config, JSON.stringify({
    bind, hapPort, rtspPort: bridgePort, stateDir: dir, go2rtc,
    cameras: [{ id: 'synthetic', name: 'Synthetic test camera', rtsp: source, motionThreshold: 0.002, frameRate: 20, warmLive: 'high' }],
  }), { mode: 0o600 });
  bridge = spawn(process.execPath, [join(import.meta.dirname, 'bridge.mjs'), 'run', config], {
    stdio: ['ignore', 'pipe', 'pipe'],
  });
  for (const stream of [bridge.stdout, bridge.stderr]) {
    stream.setEncoding('utf8');
    stream.on('data', chunk => { bridgeLog = (bridgeLog + chunk).slice(-16_000); });
  }
  await once(bridge, 'spawn');
  await until(() => {
    assert.equal(bridge.exitCode, null, bridgeLog);
    return bridgeLog.includes('Online:') && bridgeLog.includes('Motion detected') &&
      bridgeLog.includes('Motion preview now uses the high-tier decoder') &&
      bridgeLog.includes('Started 2560×1440 at 20 fps for keepRunning');
  }, 'HomeKit startup, online status, synthetic motion and the source-matched warm tier');

  const response = await fetch(`http://${bind}:${hapPort}/identify`, { method: 'POST', signal: timeout });
  assert.equal(response.status, 204);
  assert.match(bridgeLog, /HomeKit identify requested/);
  console.log('HomeKit advertised, answered identify and reported motion from native video');

  const rtsp = `rtsp://127.0.0.1:${bridgePort}/synthetic`;
  const tiers = tiersFor('1440p', 'high', 20);
  const video = await probeVideo('ffprobe', rtsp, tiers[0], timeout);
  assert.deepEqual([video.codec, video.width, video.height, video.audio], ['h264', 2560, 1440, true]);

  const image = await snapshot('ffmpeg', rtsp, { width: 640, height: 360 }, timeout);
  assert.ok(image.length > 1000);
  console.log('Native RTSP ingest and JPEG snapshot verified');

  await Promise.all(tiers.map(async (tier) => {
    const file = join(dir, `tier-${tier.id}.mp4`);
    const preview = join(dir, `preview-${tier.id}.raw`);
    const args = tierArguments(rtsp, { ...tier, sound: tier.id === 1 }, video.audio, video, true)
      .flatMap(arg => arg === 'pipe:1' ? ['-t', '2', file] : arg === 'pipe:3' ? ['-frames:v', '8', preview] : [arg]);
    await exec('ffmpeg', args, { timeout: 12000 });
    assert.equal((await stat(preview)).size, 8 * 80 * 45);
    const { stdout } = await exec('ffprobe', ['-v', 'error', '-show_streams', '-of', 'json', file]);
    const tracks = JSON.parse(stdout).streams;
    const [picture] = tracks;
    assert.deepEqual([picture.codec_name, picture.width, picture.height, picture.r_frame_rate],
      ['hevc', tier.width, tier.height, `${tier.frameRate}/1`]);
    if (tier.id === 1) assert.equal(tracks[1].codec_name, 'opus');
    console.log(`VideoToolbox tier ${tier.width}×${tier.height}/${tier.frameRate} verified`);
  }));

  await stop(bridge);
  assert.equal(bridge.exitCode, 0);
  console.log('Bridge handled SIGTERM and stopped cleanly');
} catch (error) {
  console.error(bridgeLog.replace(/setup code \d{3}-\d{2}-\d{3}/g, 'setup code [hidden]'));
  throw error;
} finally {
  await stop(bridge);
  await stop(producer);
  await upstream?.stop();
  await rm(dir, { recursive: true, force: true });
}
