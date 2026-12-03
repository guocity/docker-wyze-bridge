import { randomBytes, randomInt, randomUUID } from 'node:crypto';
import { channel } from 'node:diagnostics_channel';
import { once } from 'node:events';
import { existsSync } from 'node:fs';
import { link, mkdir, readFile, rename, rm, writeFile } from 'node:fs/promises';
import { homedir } from 'node:os';
import { join, resolve } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { Accessory, CameraController, CameraSensorIntent, Categories, Characteristic, HAPStorage, Service, uuid } from '@homebridge/hap-nodejs';
import { createSharedPreview, createSnapshotSource, probeVideo, snapshot, streamTier, tiersFor, verifyVideoTools, watchCamera } from './media.mjs';
import { startRelay } from './relay.mjs';
import { startWyzeSignaling } from './wyze-webrtc.mjs';

const defaultState = join(homedir(), 'Library', 'Application Support', 'Mac Wyze Bridge');
const localGo2rtc = fileURLToPath(new URL('./bin/go2rtc', import.meta.url));
const recordingDiagnostics = channel('HAP-NodeJS:Camera:CMAFRecording');
const provisioningWrites = new Set(['Camera Client CSR', 'Camera Client Certificate', 'Camera Key', 'Camera Recording Publishing Point']);
const safe = (text) => String(text).replace(/(?:rtsps?|wyze):\/\/[^\s'"]+/gi, '[camera URL]').replace(/[\x00-\x09\x0B-\x1F\x7F]/g, ' ');
const log = (message) => console.log(`${new Date().toISOString()} ${safe(message)}`);

function validPort(value, label) {
  if (!Number.isInteger(value) || value < 1024 || value > 65535) throw new Error(`Invalid ${label}`);
  return value;
}

function specified(value) {
  return typeof value === 'string' && value.trim().length > 0;
}

export function validateConfig(input) {
  const config = {
    bind: input.bind,
    stateDir: resolve(input.stateDir ?? defaultState),
    go2rtc: input.go2rtc ?? process.env.GO2RTC ?? (existsSync(localGo2rtc) ? localGo2rtc : 'go2rtc'),
    ffmpeg: input.ffmpeg ?? 'ffmpeg', ffprobe: input.ffprobe ?? 'ffprobe',
    hapPort: validPort(input.hapPort ?? 51950, 'hapPort'),
    rtspPort: validPort(input.rtspPort ?? 18554, 'rtspPort'),
    cameras: input.cameras,
  };
  if (config.bind !== undefined && !specified(config.bind)) throw new Error('bind must be one network interface or IP address');
  if (!Array.isArray(config.cameras) || config.cameras.length === 0) throw new Error('Configure at least one camera');
  if (config.hapPort + config.cameras.length - 1 > 65535) throw new Error('Camera HAP ports exceed 65535');
  if (config.rtspPort >= config.hapPort && config.rtspPort < config.hapPort + config.cameras.length) {
    throw new Error('rtspPort overlaps a camera HAP port');
  }

  const ids = new Set();
  config.cameras = config.cameras.map((camera) => {
    if (!specified(camera.id) || !/^[a-z0-9][a-z0-9-]{0,62}$/.test(camera.id) || ids.has(camera.id)) {
      throw new Error('Camera IDs must be unique and contain lowercase letters, digits, and hyphens');
    }
    ids.add(camera.id);
    if (!specified(camera.name)) throw new Error(`Camera ${camera.id} needs a name`);
    if (specified(camera.wyze) === specified(camera.rtsp)) throw new Error(`Camera ${camera.id} needs either wyze or rtsp`);
    if (camera.rtsp) {
      let source;
      try { source = new URL(camera.rtsp); } catch {}
      if (!source || !['rtsp:', 'rtsps:'].includes(source.protocol) || !source.hostname || source.hash) {
        throw new Error(`Camera ${camera.id} needs a valid RTSP URL without a fragment`);
      }
    }

    const resolution = camera.resolution ?? '1440p';
    if (!['1440p', '1080p'].includes(resolution)) throw new Error(`Invalid resolution for ${camera.id}`);
    if (camera.frameRate !== undefined && ![15, 20, 24, 25, 30].includes(camera.frameRate)) {
      throw new Error(`Camera ${camera.id}: frameRate must be 15, 20, 24, 25, or 30`);
    }
    if (camera.warmLive !== undefined && ![false, true, 'high'].includes(camera.warmLive)) {
      throw new Error(`Camera ${camera.id}: warmLive must be true, false, or "high"`);
    }
    if (camera.transport !== undefined && (!camera.wyze || !['p2p', 'webrtc'].includes(camera.transport))) {
      throw new Error(`Camera ${camera.id}: transport can be p2p or webrtc for Wyze sources`);
    }
    const threshold = camera.motionThreshold ?? 0.04;
    if (typeof threshold !== 'number' || !Number.isFinite(threshold) || threshold <= 0 || threshold > 1) {
      throw new Error(`Camera ${camera.id} motionThreshold must be greater than 0 and at most 1`);
    }
    const previewSize = camera.motionPreviewSize ?? '80x45';
    if (!['80x45', '160x90'].includes(previewSize)) {
      throw new Error(`Camera ${camera.id} motionPreviewSize must be "80x45" or "160x90"`);
    }
    return { ...camera, resolution, motion: { threshold, previewSize } };
  });
  return config;
}

async function readJson(path) {
  return JSON.parse(await readFile(path, 'utf8'));
}

async function saveJson(path, data) {
  const staging = `${path}.${randomUUID()}`;
  try {
    await writeFile(staging, JSON.stringify(data, null, 2) + '\n', { mode: 0o600, flag: 'wx' });
    await rename(staging, path);
  } finally {
    await rm(staging, { force: true });
  }
}

function wyzeCredentials() {
  const form = {
    email: process.env.WYZE_EMAIL,
    password: process.env.WYZE_PASSWORD,
    api_id: process.env.WYZE_API_ID ?? process.env.API_ID,
    api_key: process.env.WYZE_API_KEY ?? process.env.API_KEY,
  };
  if (!Object.values(form).every(specified)) throw new Error('Set WYZE_EMAIL, WYZE_PASSWORD, WYZE_API_ID, and WYZE_API_KEY before discovering cameras');
  return form;
}

async function discover(config, signal) {
  const form = wyzeCredentials();
  const relay = await startRelay({ executable: config.go2rtc, signal });
  try {
    const cameras = await relay.discover(form);
    await saveJson(join(config.stateDir, 'wyze-sources.json'), cameras);
    log(`Found ${cameras.length} Wyze camera(s)`);
    for (const { name, model, dtls } of cameras) {
      log(`  ${name} (${model}) — ${dtls ? 'DTLS available' : 'DTLS unavailable'}`);
    }
  } finally {
    await relay.stop();
  }
}

export function relaySources(cameras, discovered) {
  return Object.fromEntries(cameras.map(camera => {
    if (camera.rtsp) return [camera.id, camera.rtsp];
    const matches = discovered.filter(source => source.name === camera.wyze);
    if (matches.length !== 1) throw new Error(`Camera ${camera.id}: expected one Wyze camera named "${camera.wyze}", found ${matches.length}`);
    const [found] = matches;
    const url = new URL(found.url);
    if (camera.transport === 'webrtc') {
      const mac = url.searchParams.get('mac')?.replaceAll(':', '');
      if (url.protocol !== 'wyze:' || !mac || !/^[a-f0-9]{12}$/i.test(mac)) {
        throw new Error(`Camera ${camera.id}: Wyze source has no valid device ID; run discover again`);
      }
      return [camera.id, mac];
    }
    if (!found.dtls) throw new Error(`Camera ${camera.id}: go2rtc needs DTLS-enabled firmware; a direct RTSP URL is also supported`);
    if (url.protocol !== 'wyze:' || !url.hostname || !url.searchParams.get('uid') || url.searchParams.get('dtls') !== 'true') {
      throw new Error(`Camera ${camera.id}: Wyze source is incomplete; run discover again`);
    }
    return [camera.id, url.href];
  }));
}

async function sourcesFor(config) {
  let discovered = [];
  if (config.cameras.some(camera => camera.wyze)) {
    try {
      discovered = await readJson(join(config.stateDir, 'wyze-sources.json'));
    } catch (error) {
      if (error.code === 'ENOENT') throw new Error('Run discover first to save your Wyze camera sources');
      throw error;
    }
  }
  return relaySources(config.cameras, discovered);
}

async function startCameraRelay(config, signal, onExit) {
  const streams = await sourcesFor(config);
  const webCameras = Object.fromEntries(config.cameras.filter(camera => camera.transport === 'webrtc')
    .map(camera => [camera.id, streams[camera.id]]));
  let signaling;
  if (Object.keys(webCameras).length) {
    const credentials = wyzeCredentials();
    const path = join(config.stateDir, 'wyze-webrtc-session.json');
    const cached = await readJson(path).catch(error => {
      if (error.code !== 'ENOENT') throw error;
    });
    const session = {
      token: cached?.email === credentials.email ? cached.token : undefined,
      save: token => saveJson(path, { email: credentials.email, token }),
    };
    signaling = await startWyzeSignaling(webCameras, credentials, session, signal, log);
  }
  try {
    const relay = await startRelay({ executable: config.go2rtc, port: config.rtspPort,
      streams: { ...streams, ...signaling?.sources }, signal, log, onExit });
    return { async stop() {
      try { await relay.stop(); } finally { await signaling?.stop(); }
    } };
  } catch (error) {
    await signaling?.stop();
    throw error;
  }
}

async function cameraIdentity(stateDir, id) {
  const path = join(stateDir, `${id}-identity.json`);
  try {
    return await readJson(path);
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
  }
  const mac = ['02', ...randomBytes(5).toString('hex').match(/../g)];
  let pin;
  do {
    pin = String(randomInt(100_000_000)).padStart(8, '0');
  } while (/^(\d)\1{7}$|^12345678$|^87654321$/.test(pin));
  const identity = { username: mac.join(':').toUpperCase(),
    pincode: `${pin.slice(0, 3)}-${pin.slice(3, 5)}-${pin.slice(5)}` };
  const staging = `${path}.${randomUUID()}`;
  try {
    await writeFile(staging, JSON.stringify(identity) + '\n', { flag: 'wx', mode: 0o600 });
    await link(staging, path);
    return identity;
  } catch (error) {
    if (error.code === 'EEXIST') return readJson(path);
    throw error;
  } finally {
    await rm(staging, { force: true });
  }
}

function localStream(config, camera) {
  return `rtsp://127.0.0.1:${config.rtspPort}/${camera.id}`;
}

function logVideo(video) {
  return `${video.codec.toUpperCase()} ${video.width}×${video.height}${video.fps ? ` at ${video.fps.toFixed(1)} fps` : ''}, ${video.audio ? 'camera audio' : 'silent audio'}`;
}

export function makeCamera({ camera, identity, source, ffmpeg, log }) {
  const identifier = uuid.generate(`mac-wyze-bridge:${identity.username}`);
  const sensor = uuid.generate(`${identifier}:main`);
  const tiers = tiersFor(camera.resolution, camera.warmLive, camera.frameRate);
  const preview = createSharedPreview(camera.motion?.previewSize);
  const snapshots = createSnapshotSource((request, signal) => snapshot(ffmpeg, source, request, signal));
  let sourceVideo;
  const controller = new CameraController({
    sensors: { motion: true },
    cameraCapabilities: {
      strict: true,
      videoSensors: [{
        uuid: sensor, intent: CameraSensorIntent.MAIN,
        dimensions: { width: tiers[0].width, height: tiers[0].height },
        audio: { bitrate: 24, channels: 1, packetTime: 20, source: 'shared' },
        tiers,
      }],
      streaming: { delegate: { tierDemandStarted: stream => streamTier(ffmpeg, source, stream, () => sourceVideo, log, preview) } },
      snapshot: (request, signal) => snapshots.get(request, signal),
      recording: { tierId: 1, mode: 'prebuffered', prebuffer: 5000 },
    },
  });
  controller.updateSourceState('away');
  controller.on('operating-mode-change', () => { if (!controller.streamingAllowed) snapshots.reset(); });
  controller.on('live-view-started', () => log('HomeKit live view started'));
  controller.on('live-view-ended', () => log('HomeKit live view ended'));
  controller.on('recording-started', () => log('HomeKit recording started'));
  controller.on('recording-ended', ({ outcome, segments }) => log(`HomeKit recording ${outcome}, ${segments} media segments`));
  controller.on('operating-mode-change', ({ field, value, reason }) => {
    if (field === 'recordingActive') log(`HomeKit recording setting ${value ? 'on' : 'off'} (${reason})`);
  });

  const accessory = new Accessory(camera.name, identifier);
  accessory.getService(Service.AccessoryInformation)
    .setCharacteristic(Characteristic.Manufacturer, 'Mac Wyze Bridge')
    .setCharacteristic(Characteristic.Model, 'Wyze camera')
    .setCharacteristic(Characteristic.SerialNumber, identity.username);
  accessory.configureController(controller);
  accessory.on('identify', (_paired, finish) => { log('HomeKit identify requested'); finish(); });
  accessory.on('paired', () => log('Paired with Apple Home'));
  return {
    accessory, controller, highTier: tiers[0], preview,
    online(video) {
      sourceVideo = video;
      log(`Online: ${logVideo(video)}`);
      controller.updateSourceState('available');
    },
    recovering() {
      log('Video interrupted; waiting for the stream to recover');
      controller.updateSourceState('recovering');
    },
    offline() {
      snapshots.reset();
      controller.updateMotionDetected(false);
      controller.updateSourceState('away');
    },
    motion(detected) {
      if (detected && !controller.streamingAllowed) return;
      controller.updateMotionDetected(detected, [sensor]);
      log(detected ? 'Motion detected' : 'Motion cleared');
    },
  };
}

async function check(config, signal) {
  const relay = await startCameraRelay(config, signal);
  let failed = false;
  try {
    for (const camera of config.cameras) {
      signal.throwIfAborted();
      try {
        const video = await probeVideo(config.ffprobe, localStream(config, camera), tiersFor(camera.resolution)[0], signal,
          () => log(`[${camera.name}] Initial stream probe failed, retrying`));
        log(`[${camera.name}] ${logVideo(video)}`);
      } catch (error) {
        failed = true;
        log(`[${camera.name}] ${error.stderr?.toString().trim() || error.message}`);
      }
    }
  } finally {
    await relay.stop();
  }
  if (failed) throw new Error('One or more camera sources failed');
}

async function run(config, stopping) {
  const signal = stopping.signal;
  const relay = await startCameraRelay(config, signal, (reason) => {
    stopping.abort(new Error(`go2rtc exited unexpectedly (${reason})`));
  });
  const accessories = [];
  const watchers = [];
  const cameraLogs = new Map();
  const recordingEvent = ({ accessoryUUID, characteristic, kind }) => {
    const cameraLog = cameraLogs.get(accessoryUUID);
    if (!cameraLog || typeof kind !== 'string') return;
    if (kind === 'write-answered' && provisioningWrites.has(characteristic)) {
      cameraLog(`HomeKit recording provisioning accepted: ${characteristic}`);
    } else if ((kind.startsWith('write-refused') && provisioningWrites.has(characteristic)) ||
        ['nonce-refused', 'certificate-refused', 'point-refused', 'point-refused-no-server-ca'].includes(kind)) {
      cameraLog(`HomeKit recording provisioning refused (${kind}${characteristic ? `, ${characteristic}` : ''})`);
    }
  };
  recordingDiagnostics.subscribe(recordingEvent);
  try {
    const hapPath = join(config.stateDir, 'homekit');
    await mkdir(hapPath, { mode: 0o700, recursive: true });
    HAPStorage.setCustomStoragePath(hapPath);
    log(`go2rtc ready at 127.0.0.1:${config.rtspPort}`);
    for (const [i, camera] of config.cameras.entries()) {
      signal.throwIfAborted();
      const identity = await cameraIdentity(config.stateDir, camera.id);
      const source = localStream(config, camera);
      const cameraLog = (message) => log(`[${camera.name}] ${message}`);
      const state = makeCamera({ camera, identity, source, ffmpeg: config.ffmpeg, log: cameraLog });
      const { accessory, highTier } = state;
      cameraLogs.set(accessory.UUID, cameraLog);
      accessories.push(accessory);
      const port = config.hapPort + i;
      await accessory.publish({ ...identity, bind: config.bind, port, category: Categories.IP_CAMERA, addIdentifyingMaterial: false });
      cameraLog(`HomeKit listening on port ${port}`);
      if (!accessory.accessoryInfo?.paired()) cameraLog(`Apple Home setup code ${identity.pincode}`);
      watchers.push(watchCamera({ ffmpeg: config.ffmpeg, ffprobe: config.ffprobe, source, highTier,
        motion: camera.motion, state, log: cameraLog, signal, preview: state.preview }).catch(error => stopping.abort(error)));
    }
    if (!signal.aborted) await once(signal, 'abort');
    signal.throwIfAborted();
  } finally {
    stopping.abort();
    await Promise.allSettled(accessories.map(accessory => accessory.unpublish()));
    recordingDiagnostics.unsubscribe(recordingEvent);
    await Promise.allSettled(watchers);
    await relay.stop();
    log('Stopped');
  }
}

async function main() {
  const [command = 'run', path = 'config.json', ...extra] = process.argv.slice(2);
  const usage = 'Usage: node bridge.mjs [run|discover|check] [config.json]';
  if (command === '--help' || command === '-h') {
    console.log(usage);
    return;
  }
  if (extra.length || !['run', 'discover', 'check'].includes(command)) throw new Error(usage);
  if (process.platform !== 'darwin') throw new Error('Run this bridge directly on macOS to use VideoToolbox');
  const config = validateConfig(await readJson(resolve(path)));
  await mkdir(config.stateDir, { recursive: true, mode: 0o700 });
  const stopping = new AbortController();
  let requestedStop = false;
  const stop = () => { requestedStop = true; stopping.abort(); };
  process.once('SIGINT', stop);
  process.once('SIGTERM', stop);
  try {
    if (command !== 'discover') await verifyVideoTools(config.ffmpeg, config.ffprobe, stopping.signal);
    if (command === 'discover') await discover(config, stopping.signal);
    else if (command === 'check') await check(config, stopping.signal);
    else await run(config, stopping);
  } catch (error) {
    if (!requestedStop) throw error;
  } finally {
    process.removeListener('SIGINT', stop);
    process.removeListener('SIGTERM', stop);
  }
}

if (process.argv[1] && pathToFileURL(process.argv[1]).href === import.meta.url) {
  main().catch(error => {
    console.error(`mac-wyze-bridge: ${safe(error.message)}`);
    process.exitCode = 1;
  });
}
