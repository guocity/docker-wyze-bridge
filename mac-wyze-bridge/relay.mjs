import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { request } from 'node:http';
import { connect } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { setTimeout as sleep } from 'node:timers/promises';

function relayRequest(socketPath, path, { form, signal } = {}) {
  return new Promise((resolve, reject) => {
    const body = form && new URLSearchParams(form).toString();
    const req = request({
      socketPath, path, signal,
      method: body ? 'POST' : 'GET',
      headers: body && {
        'content-type': 'application/x-www-form-urlencoded',
        'content-length': Buffer.byteLength(body),
      },
    }, (res) => {
      const chunks = [];
      let bytes = 0;
      res.on('data', (chunk) => {
        bytes += chunk.length;
        if (bytes > 4 * 1024 * 1024) {
          req.destroy(new Error('go2rtc response is too large'));
          return;
        }
        chunks.push(chunk);
      });
      res.on('error', reject);
      res.on('end', () => resolve({ status: res.statusCode, body: Buffer.concat(chunks) }));
    });
    req.on('error', reject);
    req.setTimeout(15_000, () => req.destroy(new Error('go2rtc API timed out')));
    req.end(body);
  });
}

function portIsOpen(port) {
  return new Promise((resolve, reject) => {
    const socket = connect({ port, host: '127.0.0.1' });
    socket.once('connect', () => { socket.destroy(); resolve(true); });
    socket.once('error', (error) => {
      if (error.code === 'ECONNREFUSED') resolve(false);
      else reject(error);
    });
    socket.setTimeout(1000, () => socket.destroy(new Error('RTSP port check timed out')));
  });
}

export async function startRelay({ executable, port, streams = {}, signal, log = console.error, onExit }) {
  if (port && await portIsOpen(port)) {
    throw new Error(`RTSP port ${port} is already in use on 127.0.0.1`);
  }

  // A short filesystem path fits macOS's Unix socket limit even with a long TMPDIR.
  const directory = await mkdtemp(join(process.platform === 'darwin' ? '/tmp' : tmpdir(), 'mac-wyze-'));
  const socketPath = join(directory, 'api.sock');
  const configPath = join(directory, 'go2rtc.yaml');
  let child;
  let closed;
  let stopping = false;

  async function stop() {
    if (stopping) return closed;
    stopping = true;
    if (child && child.exitCode === null && child.signalCode === null && child.pid) {
      child.kill('SIGTERM');
      const timeout = setTimeout(() => child.kill('SIGKILL'), 2500);
      await closed;
      clearTimeout(timeout);
    }
    await rm(directory, { recursive: true, force: true });
  }

  try {
    // JSON is valid YAML. Keep the generated URLs and go2rtc's temporary account file private.
    await writeFile(configPath, JSON.stringify({
      api: { listen: '', unix_listen: socketPath, allow_paths: ['/api', '/api/wyze'] },
      rtsp: { listen: port ? `127.0.0.1:${port}` : '' },
      webrtc: { listen: '' },
      log: { level: 'warn', output: 'stderr', format: 'json' },
      streams,
    }), { mode: 0o600 });
    signal?.throwIfAborted();
    child = spawn(executable, ['-config', configPath], { cwd: directory, stdio: ['ignore', 'ignore', 'pipe'] });
    const output = createInterface({ input: child.stderr });
    const lastError = new Map();
    output.on('line', (line) => {
      let entry;
      try { entry = JSON.parse(line); } catch { return; }
      if (typeof entry.error !== 'string' || entry.error === 'EOF') return;
      const stream = Object.hasOwn(streams, entry.stream) ? entry.stream : '';
      const detail = entry.error.replace(/\b(?:wyze|rtsps?|https?|wss?):\/\/[^\s'"]+/gi, '[URL]');
      if (lastError.get(stream) === detail) return;
      lastError.set(stream, detail);
      log(`go2rtc${stream ? ` [${stream}]` : ''}: ${detail}`);
    });
    closed = new Promise((resolve) => child.once('close', resolve));
    await once(child, 'spawn', { signal });
    child.on('error', () => log('go2rtc process error'));
    child.once('close', (code, signalName) => {
      if (!stopping) onExit?.(code ?? signalName);
    });

    for (let attempt = 0; attempt < 60; attempt++) {
      signal?.throwIfAborted();
      if (child.exitCode !== null || child.signalCode !== null) break;
      try {
        const response = await relayRequest(socketPath, '/api', { signal });
        if (response.status === 200 && (!port || await portIsOpen(port))) {
          return {
            pid: child.pid,
            discover: form => discover(socketPath, form, signal),
            stop,
          };
        }
      } catch (error) {
        if (!['ENOENT', 'ECONNREFUSED', 'ECONNRESET'].includes(error.code)) throw error;
      }
      await sleep(100, undefined, { signal });
    }
    throw new Error('go2rtc did not start its private API and RTSP listener');
  } catch (error) {
    await stop();
    throw error;
  }
}

async function discover(socketPath, form, signal) {
  const response = await relayRequest(socketPath, '/api/wyze', { form, signal });
  if (response.status === 401) {
    throw new Error('Wyze rejected the login or requested MFA. Use an account flow supported by go2rtc, or configure direct camera RTSP.');
  }
  if (response.status !== 200) {
    throw new Error(`go2rtc Wyze discovery failed (HTTP ${response.status}). Check the account credentials and API key.`);
  }
  const { sources } = JSON.parse(response.body);
  if (!Array.isArray(sources)) throw new Error('go2rtc returned an invalid Wyze camera list');

  return sources.flatMap(({ name, url }) => {
    if (typeof name !== 'string' || typeof url !== 'string') return [];
    try {
      const source = new URL(url);
      if (source.protocol !== 'wyze:') return [];
      return [{ name, url, model: source.searchParams.get('model') || 'unknown', dtls: source.searchParams.get('dtls') === 'true' }];
    } catch {
      return [];
    }
  });
}
