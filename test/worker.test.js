import test from 'node:test';
import assert from 'node:assert/strict';
import worker, { labelStream } from '../src/worker.js';
import ids from '../src/selected-ids.json' with { type: 'json' };
const selectedIds = new Set(ids);

const offer = (id, fields = '') => `<offer id="${id}" available="true"><name>Test</name><price>100</price><categoryId>105</categoryId>${fields}</offer>`;
const xml = offers => `<?xml version="1.0"?><yml_catalog><shop><offers>${offers}</offers></shop></yml_catalog>`;

test('selection contains unique valid IDs and excludes anomalous oil', () => {
  assert.ok(ids.length > 0);
  assert.equal(new Set(ids).size, ids.length);
  assert.ok(ids.every(id => /^00-\d{8}$/.test(id)));
  assert.equal(ids.includes('00-04298797'), false);
});

test('stream handles split XML tags and split UTF-8 bytes', async () => {
  const source = xml(offer(ids[0]).replace('Test', 'Шина'));
  const bytes = new TextEncoder().encode(source);
  let offset = 0;
  const stream = new ReadableStream({ pull(c) {
    if (offset >= bytes.length) return c.close();
    c.enqueue(bytes.slice(offset, ++offset));
  }});
  const output = await new Response(labelStream(stream, selectedIds)).text();
  assert.equal(output.replace('<custom_label_0>checked</custom_label_0>\n', ''), source);
});

test('only eligible selected IDs receive label', async () => {
  const good = offer(ids[0]);
  const invalid = [
    offer('not-selected'),
    good.replace('available="true"', 'available="false"'),
    good.replace('<price>100', '<price>0'),
    good.replace('Test', 'Test **'),
    good.replace('Test', 'Test &#42;'),
    good.replace('<categoryId>105', '<categoryId>999'),
    offer(ids[0], '<param name="noImage">true</param>'),
  ];
  const result = await new Response(labelStream(new Response(xml([good, ...invalid].join(''))).body, selectedIds)).text();
  assert.equal((result.match(/<custom_label_0>checked/g) || []).length, 1);
});

test('truncated source is rejected', async () => {
  await assert.rejects(new Response(labelStream(new Response('<yml_catalog><offer id="a">').body, selectedIds)).text(), /Incomplete/);
});

test('route and same-origin protection', async () => {
  assert.equal((await worker.fetch(new Request('https://example.com/'), {})).status, 404);
  assert.equal((await worker.fetch(new Request('https://example.com/feed.xml'), { SOURCE_FEED_URL: 'https://example.com/source.xml' })).status, 500);
});

test('both routes use the live GitHub ID list and stream XML', async (t) => {
  const source = xml(offer(ids[0]) + offer(ids[1]));
  t.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(options.redirect, 'manual');
    if (url.startsWith('https://raw.githubusercontent.com/')) {
      assert.match(url, /\/main\/src\/selected-ids\.json$/);
      return Response.json([ids[1]]);
    }
    assert.equal(url, 'https://autorusfeed.rta.workers.dev/autorus-direct.xml');
    return new Response(source);
  });
  for (const path of ['/xml', '/feed.xml']) {
    const response = await worker.fetch(new Request('https://example.com' + path), {});
    assert.equal(response.status, 200);
    assert.equal(response.headers.get('x-feed-selection'), 'checked-1');
    assert.equal(await response.text(), source.replace(
      offer(ids[1]), offer(ids[1], '<custom_label_0>checked</custom_label_0>\n'),
    ));
  }
  const head = await worker.fetch(new Request('https://example.com/feed.xml', { method: 'HEAD' }), {});
  assert.equal(head.status, 200);
  assert.equal(await head.text(), '');
});

test('GitHub errors and malformed lists return 502 before fetching the source', async (t) => {
  const fetchMock = t.mock.method(globalThis, 'fetch', async () => new Response(null, { status: 404 }));
  const request = new Request('https://example.com/feed.xml');
  assert.equal((await worker.fetch(request, {})).status, 502);
  assert.equal(fetchMock.mock.callCount(), 1);
  fetchMock.mock.mockImplementation(async () => Response.json([]));
  assert.equal((await worker.fetch(request, {})).status, 502);
  assert.equal(fetchMock.mock.callCount(), 2);
});

test('source errors are propagated as 502', async (t) => {
  t.mock.method(globalThis, 'fetch', async (url) => url.startsWith('https://raw.githubusercontent.com/')
    ? Response.json(ids)
    : new Response(null, { status: 503 }));
  const response = await worker.fetch(new Request('https://example.com/feed.xml'), {});
  assert.equal(response.status, 502);
});
