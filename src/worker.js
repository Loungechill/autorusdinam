const FEED_URL = 'https://raw.githubusercontent.com/Loungechill/autorusdinam/feed-data/feed.xml';
const MAX_BYTES = 90_000_000;

function unavailable() {
  return new Response('Verified feed unavailable', {
    status: 503,
    headers: { 'Cache-Control': 'no-store', 'Retry-After': '3600' },
  });
}

export default {
  async fetch(request) {
    const { pathname } = new URL(request.url);
    if (!['/feed.xml', '/xml'].includes(pathname)) {
      return new Response('Not found. Open /feed.xml or /xml', { status: 404 });
    }
    if (!['GET', 'HEAD'].includes(request.method)) {
      return new Response('Method not allowed', { status: 405, headers: { Allow: 'GET, HEAD' } });
    }

    let reader;
    try {
      const upstream = await fetch(FEED_URL, {
        redirect: 'error',
        signal: AbortSignal.timeout(60_000),
        cf: { cacheTtl: 0 },
      });
      const length = upstream.headers.get('Content-Length');
      if (upstream.status !== 200 || !upstream.body || (length && Number(length) > MAX_BYTES)) {
        await upstream.body?.cancel();
        return unavailable();
      }

      reader = upstream.body.getReader();
      const decoder = new TextDecoder();
      const buffered = [];
      let prefix = '';
      let bytes = 0;
      while (!prefix.includes('<yml_catalog') && bytes < 1024) {
        const { done, value } = await reader.read();
        if (done) break;
        buffered.push(value);
        bytes += value.byteLength;
        prefix += decoder.decode(value.subarray(0, 1024 - prefix.length), { stream: true });
      }
      const expiresAt = prefix.match(/^<\?xml[^\n]+\?>\r?\n<!-- verified-feed expires=([^ ]+) -->\r?\n<yml_catalog\b/)?.[1];
      if (!expiresAt || !(Date.parse(expiresAt) > Date.now())) {
        await reader.cancel();
        return unavailable();
      }

      const headers = {
        'Content-Type': 'application/xml; charset=utf-8',
        'Cache-Control': 'no-store',
        'X-Feed-Expires-At': expiresAt,
      };
      if (request.method === 'HEAD') {
        await reader.cancel();
        return new Response(null, { headers });
      }
      return new Response(new ReadableStream({
        async pull(controller) {
          if (buffered.length) {
            controller.enqueue(buffered.shift());
            return;
          }
          const { done, value } = await reader.read();
          if (done) {
            controller.close();
            return;
          }
          bytes += value.byteLength;
          if (bytes > MAX_BYTES) {
            await reader.cancel();
            controller.error(new Error('Feed exceeds publication limit'));
            return;
          }
          controller.enqueue(value);
        },
        cancel(reason) {
          return reader.cancel(reason);
        },
      }), { headers });
    } catch (error) {
      await reader?.cancel().catch(() => {});
      console.error('Cannot load verified GitHub feed', error);
      return unavailable();
    }
  },
};
