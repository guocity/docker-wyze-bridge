import { createHash, randomUUID } from 'node:crypto';
import { once } from 'node:events';
import { createServer } from 'node:http';

const wyzeHeaders = {
  'user-agent': 'Wyze/3.1.6.1 (iPhone; iOS 17.1.1; Scale/3.00)',
  appversion: '3.1.6.1',
  env: 'prod',
};

function passwordDigest(value) {
  let digest = value.trim();
  if (/^(hashed|md5):/i.test(digest)) return digest.slice(digest.indexOf(':') + 1);
  for (let i = 0; i < 3; i++) digest = createHash('md5').update(digest).digest('hex');
  return digest;
}

export async function startWyzeSignaling(cameras, credentials, session, signal, log) {
  const clientId = randomUUID();
  const prefix = `/${randomUUID()}/`;
  let accessToken = session.token;
  let login;
  let nextLogin = 0;

  async function cloud(url, options) {
    const response = await fetch(url, {
      ...options, redirect: 'error',
      signal: AbortSignal.any([signal, AbortSignal.timeout(6000)]),
    });
    const json = await response.json().catch(() => ({}));
    const retry = response.headers.get('retry-after');
    const retryAt = retry && (/^\d+$/.test(retry) ? Date.now() + Number(retry) * 1000 : Date.parse(retry));
    return { status: response.status, code: String(json.code ?? json.errorCode ?? 0), data: json.data ?? json, retryAt };
  }

  async function token() {
    if (accessToken) return accessToken;
    if (!login) {
      if (Date.now() < nextLogin) throw new Error('Waiting to retry Wyze authentication');
      login = cloud('https://auth-prod.api.wyze.com/api/user/login', {
        method: 'POST',
        headers: {
          'content-type': 'application/json', 'user-agent': 'mac-wyze-bridge',
          apikey: credentials.api_key, keyid: credentials.api_id,
        },
        body: JSON.stringify({ email: credentials.email.trim(), password: passwordDigest(credentials.password) }),
      }).then(async ({ status, data, retryAt }) => {
        if (status === 429 && Number.isFinite(retryAt)) nextLogin = retryAt;
        if (status !== 200 || !data.access_token) throw new Error(`Wyze WebRTC login failed (HTTP ${status})`);
        accessToken = data.access_token;
        await session.save(accessToken);
        return accessToken;
      }).catch(error => {
        nextLogin = Math.max(nextLogin, Date.now() + 60_000);
        throw error;
      }).finally(() => { login = undefined; });
    }
    return login;
  }

  async function signaling(mac) {
    const url = `https://webrtc.api.wyze.com/signaling/device/${mac}?use_trickle=true`;
    const getOffer = (value) => cloud(url, { headers: { ...wyzeHeaders, authorization: `Bearer ${value}` } });
    const value = await token();
    let result = await getOffer(value);
    if (result.status === 401 || result.code === '2001') {
      if (accessToken === value) accessToken = undefined;
      result = await getOffer(await token());
    }
    const details = result.data.results;
    if (result.status !== 200 || !details?.signalingUrl || !Array.isArray(details.servers)) {
      throw new Error(`Wyze WebRTC signaling unavailable for this camera (HTTP ${result.status})`);
    }

    const signalingUrl = decodeURIComponent(details.signalingUrl);
    if (new URL(signalingUrl).protocol !== 'wss:') throw new Error('Wyze returned an invalid signaling endpoint');
    const servers = details.servers.map(({ url, urls, ...other }) => ({ ...other, urls: urls ?? url }));
    return { result: 'ok', ClientId: clientId, signalingUrl, servers };
  }

  const server = createServer(async (request, response) => {
    const id = request.url?.startsWith(prefix) && request.url.slice(prefix.length);
    if (request.method !== 'GET' || !Object.hasOwn(cameras, id)) {
      response.writeHead(404).end();
      return;
    }
    try {
      const body = await signaling(cameras[id]);
      response.writeHead(200, { 'content-type': 'application/json', 'cache-control': 'no-store' }).end(JSON.stringify(body));
    } catch (error) {
      if (!signal.aborted) log(`[${id}] ${error.message}`);
      response.writeHead(502, { 'content-type': 'application/json' }).end(JSON.stringify({ result: 'Wyze signaling failed' }));
    }
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const { port } = server.address();
  return {
    sources: Object.fromEntries(Object.keys(cameras).map(id => [id, `webrtc:http://127.0.0.1:${port}${prefix}${id}#format=wyze`])),
    stop: () => new Promise(resolve => server.close(resolve)),
  };
}
