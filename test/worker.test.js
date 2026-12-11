import test from 'node:test';
import assert from 'node:assert/strict';
import worker from '../src/worker.js';
import ids from '../src/selected-ids.json' with { type: 'json' };

const base = 'https://autorusdinam.rta.workers.dev';
const xml = expires => `<?xml version='1.0' encoding='UTF-8'?>
<!-- verified-feed expires=${expires} -->
<yml_catalog><shop><name>АвтоРусь</name></shop></yml_catalog>`;
const fresh = () => xml(new Date(Date.now() + 60_000).toISOString());

test('preselection contains 691 distinct original IDs without the anomalous oil', () => {
  assert.equal(new Set(ids).size, 691);
  assert.equal(ids.length, 691);
  assert.ok(ids.every(id => /^00-\d{8}$/.test(id)));
  assert.equal(ids.includes('00-04298797'), false);
});

test('both endpoints stream the verified XML byte for byte', async t => {
  const source = fresh();
  const data = new TextEncoder().encode(source);
  t.mock.method(globalThis, 'fetch', async url => {
    assert.match(url, /\/autorusdinam\/feed-data\/feed\.xml$/);
    let offset = 0;
    return new Response(new ReadableStream({
      pull(controller) {
        if (offset >= data.length) {
          controller.close();
        } else {
          controller.enqueue(data.subarray(offset, ++offset));
        }
      },
    }));
  });
  for (const path of ['/xml', '/feed.xml']) {
    const response = await worker.fetch(new Request(base + path));
    assert.equal(response.status, 200);
    assert.equal(response.headers.get('content-type'), 'application/xml; charset=utf-8');
    assert.equal(await response.text(), source);
  }
  const head = await worker.fetch(new Request(base + '/feed.xml', { method: 'HEAD' }));
  assert.equal(head.status, 200);
  assert.equal(await head.text(), '');
});

test('expired, unverified, oversized and missing files return 503', async t => {
  const expected = [
    new Response(xml('2020-01-01T00:00:00Z')),
    new Response('<yml_catalog/>'),
    new Response(fresh(), { headers: { 'Content-Length': '90000001' } }),
    new Response(null, { status: 404 }),
  ];
  t.mock.method(globalThis, 'fetch', async () => expected.shift());
  for (let index = 0; index < 4; index += 1) {
    const response = await worker.fetch(new Request(base + '/feed.xml'));
    assert.equal(response.status, 503);
    assert.equal(response.headers.get('cache-control'), 'no-store');
  }
});

test('only feed paths and GET/HEAD are supported', async () => {
  assert.equal((await worker.fetch(new Request(base))).status, 404);
  assert.equal((await worker.fetch(new Request(base + '/feed.xml', { method: 'POST' }))).status, 405);
});
