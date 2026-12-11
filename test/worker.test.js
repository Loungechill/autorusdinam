import test from 'node:test';
import assert from 'node:assert/strict';
import worker, { labelStream } from '../src/worker.js';
import ids from '../src/selected-ids.js';

const offer = (id, fields = '') => `<offer id="${id}" available="true"><name>Test</name><price>100</price><categoryId>105</categoryId>${fields}</offer>`;
const xml = offers => `<?xml version="1.0"?><yml_catalog><shop><offers>${offers}</offers></shop></yml_catalog>`;

test('selection has 691 unique IDs and excludes anomalous oil', () => {
  assert.equal(ids.length, 691);
  assert.equal(new Set(ids).size, 691);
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
  const output = await new Response(labelStream(stream)).text();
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
  const result = await new Response(labelStream(new Response(xml([good, ...invalid].join(''))).body)).text();
  assert.equal((result.match(/<custom_label_0>checked/g) || []).length, 1);
});

test('truncated source is rejected', async () => {
  await assert.rejects(new Response(labelStream(new Response('<yml_catalog><offer id="a">').body)).text(), /Incomplete/);
});

test('route and same-origin protection', async () => {
  assert.equal((await worker.fetch(new Request('https://example.com/'), {})).status, 404);
  assert.equal((await worker.fetch(new Request('https://example.com/feed.xml'), { SOURCE_FEED_URL: 'https://example.com/source.xml' })).status, 500);
});

test('source errors are propagated as 502 and successful response streams XML', async () => {
  const original = globalThis.fetch;
  try {
    globalThis.fetch = async () => new Response('fail', {status: 503});
    assert.equal((await worker.fetch(new Request('https://example.com/feed.xml'), {})).status, 502);
    globalThis.fetch = async (_url, options) => {
      assert.equal(options.redirect, 'manual');
      return new Response(xml(offer(ids[0])));
    };
    const response = await worker.fetch(new Request('https://example.com/feed.xml'), {});
    assert.equal(response.status, 200);
    assert.match(await response.text(), /<custom_label_0>checked<\/custom_label_0>/);
  } finally { globalThis.fetch = original; }
});
