import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { test } from 'node:test';
process.env.LABFLOW_BACKEND_URL = 'https://backend.example';
const { default: proxy } = await import('../api/proxy.mjs');

test('Vercel proxy preserves cookie authentication, CSRF, query strings and response bytes', async t => {
  const received = [];
  const server = createServer(async (request, response) => {
    const chunks = [];
    for await (const chunk of request) chunks.push(chunk);
    received.push({ url: request.url, headers: request.headers, body: Buffer.concat(chunks).toString() });
    response.writeHead(200, {
      'content-type': 'application/json',
      'set-cookie': ['access_token=example-access; Path=/; Secure; HttpOnly; SameSite=Lax',
        'refresh_token=example-refresh; Path=/api/v1/auth; Secure; HttpOnly; SameSite=Lax'],
      'cache-control': 'public, max-age=3600',
    });
    response.end('{"projectId":913789848436664352}');
  });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => { server.closeAllConnections(); server.close(); });
  const nativeFetch = globalThis.fetch;
  t.mock.method(globalThis, 'fetch', async (target, options) => {
    assert.equal(target.origin, 'https://backend.example');
    assert.equal(options.redirect, 'manual');
    return nativeFetch(`http://127.0.0.1:${server.address().port}${target.pathname}${target.search}`, options);
  });
  const request = new Request('https://labflow.example/api/v1/projects?size=20&cursor=913789848436664352', {
    method: 'POST',
    headers: {
      origin: 'https://labflow.example', 'content-type': 'application/json',
      cookie: 'access_token=example-access; XSRF-TOKEN=example-csrf',
      'x-xsrf-token': 'example-csrf', 'x-forwarded-for': '192.0.2.10',
      connection: 'x-hop-only', 'x-hop-only': 'remove-me',
    },
    body: '{"name":"시연 프로젝트"}',
  });
  const response = await proxy.fetch(request);
  assert.equal(response.status, 200);
  assert.equal(await response.text(), '{"projectId":913789848436664352}');
  assert.equal(response.headers.getSetCookie().length, 2);
  assert.match(response.headers.getSetCookie()[0], /HttpOnly/);
  assert.equal(response.headers.get('cache-control'), 'private, no-store');
  assert.equal(received[0].url, '/api/v1/projects?size=20&cursor=913789848436664352');
  assert.equal(received[0].body, '{"name":"시연 프로젝트"}');
  assert.equal(received[0].headers.cookie, 'access_token=example-access; XSRF-TOKEN=example-csrf');
  assert.equal(received[0].headers['x-xsrf-token'], 'example-csrf');
  assert.equal(received[0].headers.origin, undefined);
  assert.equal(received[0].headers['x-forwarded-for'], undefined);
  assert.equal(received[0].headers['x-hop-only'], undefined);
  const rewritten = await proxy.fetch(new Request('https://labflow.example/api/proxy?__labflow_path=projects%2F913789848436664352&size=20'));
  assert.equal(rewritten.status, 200);
  await rewritten.text();
  assert.equal(received[1].url, '/api/v1/projects/913789848436664352?size=20');
});

test('untrusted origins and non-API paths never reach the backend', async t => {
  t.mock.method(globalThis, 'fetch', () => { throw new Error('Must not forward'); });
  for (const origin of ['https://untrusted.example', 'null', 'https://labflow.example.untrusted.example']) {
    const response = await proxy.fetch(new Request('https://labflow.example/api/v1/auth/login', {
      method: 'POST', headers: { origin }, body: '{}',
    }));
    assert.equal(response.status, 403);
  }
  assert.equal((await proxy.fetch(new Request('https://labflow.example/not-api'))).status, 404);
});

test('binary downloads stream unchanged and upstream failures are not cached', async t => {
  const data = Uint8Array.from({ length: 8192 }, (_, index) => index % 256);
  t.mock.method(globalThis, 'fetch', async () => new Response(data, {
    headers: { 'content-type': 'application/octet-stream', 'content-disposition': 'attachment; filename="result.bin"' },
  }));
  const request = new Request('https://labflow.example/api/v1/projects/1/runs/2/artifacts/3');
  const response = await proxy.fetch(request);
  assert.deepEqual(new Uint8Array(await response.arrayBuffer()), data);
  assert.equal(response.headers.get('content-disposition'), 'attachment; filename="result.bin"');
  t.mock.method(globalThis, 'fetch', async () => { throw new Error('Offline'); });
  const failure = await proxy.fetch(request);
  assert.equal(failure.status, 502);
  assert.equal((await failure.json()).code, 'BACKEND_UNAVAILABLE');
  assert.equal(failure.headers.get('cache-control'), 'private, no-store');
});
