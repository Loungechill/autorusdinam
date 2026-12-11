// Deploy as a NEW Worker. Do not replace the source Worker with this proxy.
// Alternatively set SOURCE_FEED_URL to the original upstream XML source.
const DEFAULT_SOURCE = 'https://autorusfeed.rta.workers.dev/autorus-direct.xml';
import selectedIds from "./selected-ids.js";
const SELECTED_IDS = new Set(selectedIds);
const CATEGORY_IDS = new Set(['105', '389', '117']);

function value(xml, tag) {
  return xml.match(new RegExp(`<${tag}\\b[^>]*>([\\s\\S]*?)</${tag}\\s*>`))?.[1]?.trim() ?? '';
}

function markOffer(block) {
  const start = block.match(/<offer\b[^>]*>/);
  if (!start) return block;
  const id = start[0].match(/\bid\s*=\s*["']([^"']+)["']/)?.[1];
  const available = /\bavailable\s*=\s*["']true["']/.test(start[0]);
  const name = value(block, 'name');
  const price = Number(value(block, 'price'));
  const noImage = /<param\b[^>]*\bname\s*=\s*["']noImage["'][^>]*>\s*true\s*<\/param\s*>/.test(block);
  const valid = SELECTED_IDS.has(id) && CATEGORY_IDS.has(value(block, 'categoryId'))
    && available && Number.isFinite(price) && price > 0
    && !/\*|&#(?:0*42|x0*2a);/i.test(name) && !noImage;
  if (!SELECTED_IDS.has(id)) return block;
  // custom_label_0 is reserved for this selection. Clear any old value first.
  block = block.replace(/<custom_label_0\b[^>]*(?:\/>|>[\s\S]*?<\/custom_label_0\s*>)/g, '');
  return valid ? block.replace(/<\/offer\s*>$/, '<custom_label_0>checked</custom_label_0>\n</offer>') : block;
}

export function labelStream(body) {
  const decoder = new TextDecoder('utf-8', { fatal: true });
  const encoder = new TextEncoder();
  let pending = '';
  return body.pipeThrough(new TransformStream({
    transform(chunk, controller) {
      pending += decoder.decode(chunk, { stream: true });
      let end;
      while ((end = pending.indexOf('</offer>')) !== -1) {
        end += '</offer>'.length;
        controller.enqueue(encoder.encode(markOffer(pending.slice(0, end))));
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
    if (incoming.pathname !== '/feed.xml') return new Response('Not found', { status: 404 });
    if (request.method !== 'GET' && request.method !== 'HEAD') {
      return new Response('Method not allowed', { status: 405, headers: { Allow: 'GET, HEAD' } });
    }
    let source;
    try { source = new URL(env?.SOURCE_FEED_URL || DEFAULT_SOURCE); }
    catch { return new Response('Invalid SOURCE_FEED_URL', { status: 500 }); }
    if (!['https:', 'http:'].includes(source.protocol) || source.origin === incoming.origin) {
      return new Response('Set SOURCE_FEED_URL to the original source, not this Worker', { status: 500 });
    }
    let upstream;
    try { upstream = await fetch(source.href, { redirect: 'manual' }); }
    catch (error) { console.error(error); return new Response(`Cannot fetch source feed: ${error.message}`, { status: 502 }); }
    if (!upstream.ok || !upstream.body) {
      await upstream.body?.cancel();
      return new Response('Source feed returned an error', { status: 502 });
    }
    const headers = {
      'Content-Type': 'application/xml; charset=utf-8',
      'Cache-Control': 'no-store',
      'X-Feed-Selection': 'checked-691-snapshot-2026-12-10',
    };
    if (request.method === 'HEAD') {
      await upstream.body.cancel();
      return new Response(null, { headers });
    }
    return new Response(labelStream(upstream.body), { headers });
  },
};
