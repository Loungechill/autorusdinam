const SOURCE_FEED = 'https://autorusfeed.rta.workers.dev/autorus-direct.xml';
const GITHUB_IDS = 'https://raw.githubusercontent.com/Loungechill/autorusdinam/main/src/selected-ids.json';
const CATEGORY_IDS = new Set(['105', '389', '117']);

async function loadSelectedIds() {
  const response = await fetch(GITHUB_IDS, { redirect: 'manual' });
  if (!response.ok) {
    await response.body?.cancel();
    throw new Error(`GitHub returned HTTP ${response.status}`);
  }
  const ids = await response.json();
  if (!Array.isArray(ids) || !ids.length ||
      ids.some(id => typeof id !== 'string' || !/^00-\d{8}$/.test(id))) {
    throw new Error('Invalid product ID list');
  }
  return new Set(ids);
}

function value(xml, tag) {
  return xml.match(new RegExp(`<${tag}\\b[^>]*>([\\s\\S]*?)</${tag}\\s*>`))?.[1]?.trim() ?? '';
}

function markOffer(block, selectedIds) {
  const start = block.match(/<offer\b[^>]*>/);
  if (!start) return block;
  const id = start[0].match(/\sid\s*=\s*["']([^"']+)["']/)?.[1];
  if (!selectedIds.has(id)) return block;
  const available = /\bavailable\s*=\s*["']true["']/.test(start[0]);
  const name = value(block, 'name');
  const price = Number(value(block, 'price'));
  const noImage = /<param\b[^>]*\bname\s*=\s*["']noImage["'][^>]*>\s*true\s*<\/param\s*>/.test(block);
  const valid = CATEGORY_IDS.has(value(block, 'categoryId'))
    && available && Number.isFinite(price) && price > 0
    && !/\*|&#(?:0*42|x0*2a);/i.test(name) && !noImage;
  // custom_label_0 is reserved for this selection. Clear any old value first.
  block = block.replace(/<custom_label_0\b[^>]*(?:\/>|>[\s\S]*?<\/custom_label_0\s*>)/g, '');
  return valid ? block.replace(/<\/offer\s*>$/, '<custom_label_0>checked</custom_label_0>\n</offer>') : block;
}

export function labelStream(body, selectedIds) {
  const decoder = new TextDecoder('utf-8', { fatal: true });
  const encoder = new TextEncoder();
  let pending = '';
  return body.pipeThrough(new TransformStream({
    transform(chunk, controller) {
      pending += decoder.decode(chunk, { stream: true });
      let end;
      while ((end = pending.indexOf('</offer>')) !== -1) {
        end += '</offer>'.length;
        controller.enqueue(encoder.encode(markOffer(pending.slice(0, end), selectedIds)));
        pending = pending.slice(end);
      }
      if (pending.length > 4 * 1024 * 1024) {
        throw new Error('Unexpected XML structure: offer/header exceeds 4 MB');
      }
    },
    flush(controller) {
      pending += decoder.decode();
      if (/<offer\b/.test(pending) || !/<\/yml_catalog\s*>/.test(pending)) {
        throw new Error('Incomplete YML feed');
      }
      controller.enqueue(encoder.encode(pending));
    },
  }));
}

export default {
  async fetch(request, env) {
    const incoming = new URL(request.url);
    if (!['/feed.xml', '/xml'].includes(incoming.pathname)) {
      return new Response('Not found. Open /feed.xml or /xml', { status: 404 });
    }
    if (!['GET', 'HEAD'].includes(request.method)) {
      return new Response('Method not allowed', { status: 405, headers: { Allow: 'GET, HEAD' } });
    }

    let source;
    try {
      source = new URL(env?.SOURCE_FEED_URL || SOURCE_FEED);
    } catch {
      return new Response('Invalid SOURCE_FEED_URL', { status: 500 });
    }
    if (!['https:', 'http:'].includes(source.protocol) || source.hostname === incoming.hostname) {
      return new Response('Set SOURCE_FEED_URL to the original source', { status: 500 });
    }

    let selectedIds;
    try {
      selectedIds = await loadSelectedIds();
    } catch (error) {
      console.error('Cannot load IDs from GitHub', error);
      return new Response('Cannot load product IDs from GitHub', { status: 502 });
    }

    let upstream;
    try {
      upstream = await fetch(source.href, { redirect: 'manual' });
    } catch (error) {
      console.error('Cannot fetch source feed', error);
      return new Response('Cannot fetch source feed', { status: 502 });
    }
    if (!upstream.ok || !upstream.body) {
      await upstream.body?.cancel();
      return new Response(`Source feed returned HTTP ${upstream.status}`, { status: 502 });
    }

    const headers = {
      'Content-Type': 'application/xml; charset=utf-8',
      'Cache-Control': 'no-store',
      'X-Feed-Selection': `checked-${selectedIds.size}`,
    };
    if (request.method === 'HEAD') {
      await upstream.body.cancel();
      return new Response(null, { headers });
    }
    return new Response(labelStream(upstream.body, selectedIds), { headers });
  },
};
