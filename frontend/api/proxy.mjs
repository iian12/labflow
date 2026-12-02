// Keep browser cookies on the frontend origin while using the existing backend.
const backend = new URL(process.env.LABFLOW_BACKEND_URL);
if (backend.protocol !== 'https:' || backend.username || backend.password || backend.search || backend.hash) {
  throw new Error('LABFLOW_BACKEND_URL must be an HTTPS backend URL');
}

function cleanHeaders(original) {
  const headers = new Headers(original);
  const connection = headers.get('connection') ?? '';
  for (const name of [
    ...connection.split(',').map(value => value.trim()).filter(Boolean),
    'connection', 'keep-alive', 'proxy-connection', 'proxy-authenticate',
    'proxy-authorization', 'te', 'trailer', 'transfer-encoding', 'upgrade',
  ]) headers.delete(name);
  return headers;
}

function error(status, code, message) {
  return Response.json({ code, message }, { status, headers: { 'cache-control': 'private, no-store' } });
}

export default {
  async fetch(request) {
    const url = new URL(request.url);
    // Vercel rewrites the nested API routes to this single function.
    const route = url.searchParams.get('__labflow_path');
    url.searchParams.delete('__labflow_path');
    if (url.pathname === '/api/proxy' && route !== null) url.pathname = '/api/v1/' + route;
    if (!url.pathname.startsWith('/api/v1/')) return error(404, 'NOT_FOUND', 'API not found');

    // Check Origin before stripping it, matching the existing same-origin gateway.
    const origin = request.headers.get('origin');
    if (origin && origin !== url.origin) return error(403, 'FORBIDDEN', 'Invalid request origin');

    const headers = cleanHeaders(request.headers);
    for (const name of [
      'host', 'origin', 'content-length', 'forwarded', 'x-forwarded-for',
      'x-forwarded-host', 'x-forwarded-proto', 'x-real-ip', 'cf-connecting-ip',
    ]) headers.delete(name);
    headers.set('accept-encoding', 'identity');
    const target = new URL(backend.href);
    target.pathname = backend.pathname.replace(/\/$/, '') + url.pathname;
    target.search = url.search;
    try {
      const result = await fetch(target, {
        method: request.method,
        headers,
        body: ['GET', 'HEAD'].includes(request.method) ? undefined : request.body,
        duplex: 'half',
        redirect: 'manual',
        signal: AbortSignal.any([request.signal, AbortSignal.timeout(25000)]),
      });
      const responseHeaders = cleanHeaders(result.headers);
      // fetch decodes compressed bodies; do not forward their old encoding/length.
      responseHeaders.delete('content-encoding');
      responseHeaders.delete('content-length');
      responseHeaders.set('cache-control', 'private, no-store');
      responseHeaders.delete('cdn-cache-control');
      responseHeaders.delete('vercel-cdn-cache-control');
      return new Response(result.body, { status: result.status, headers: responseHeaders });
    } catch {
      return error(502, 'BACKEND_UNAVAILABLE', 'Backend unavailable');
    }
  },
};
