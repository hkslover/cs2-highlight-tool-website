import assert from 'node:assert/strict'
import { test } from 'node:test'
import worker from './index.js'

const token = 'local-test-token-with-no-production-access'

function setup() {
  let stored = null
  let metadata = null
  let writes = 0
  const env = {
    MATCHES_WRITE_TOKEN: token,
    MATCHES_KV: {
      async put(key, value, options) {
        assert.equal(key, 'matches')
        stored = value
        metadata = options.metadata
        writes++
      },
      async getWithMetadata(key, type) {
        assert.equal(key, 'matches')
        assert.equal(type, 'text')
        return { value: stored, metadata }
      },
    },
  }
  const request = (method = 'GET', body, headers = {}, path = '/matches') => {
    const init = { method, headers: { ...headers } }
    if (body !== undefined) init.body = body
    if (body instanceof ReadableStream) init.duplex = 'half'
    return worker.fetch(new Request(`https://cs2.snowblog.xyz${path}`, init), env)
  }
  const post = (body, headers) => request('POST', body, {
    Authorization: `Bearer ${token}`,
    'Content-Type': 'application/json',
    ...headers,
  })
  return { env, request, post, writes: () => writes }
}

test('GET reports missing data before the first upload', async () => {
  const { request } = setup()
  const response = await request()
  assert.equal(response.status, 404)
  assert.deepEqual(await response.json(), { error: 'no_data' })
})

test('POST saves JSON unchanged; GET paginates it, and the next POST replaces it', async () => {
  const { env, request, post, writes } = setup()
  const first = '{ "matches": [{"team":"测试队伍","score":2}] }\n'
  const uploaded = await post(first)
  assert.equal(uploaded.status, 200)
  const result = await uploaded.json()
  assert.equal(result.bytes, new TextEncoder().encode(first).byteLength)
  const response = await request('GET', undefined, {}, '/matches/?refresh=1')
  assert.equal((await env.MATCHES_KV.getWithMetadata('matches', 'text')).value, first)
  assert.deepEqual(await response.json(), {
    data: [{ team: '测试队伍', score: 2 }], page: 1, size: 20, total: 1, totalPages: 1, hasNext: false,
  })
  assert.equal(response.headers.get('X-Matches-Updated-At'), result.updatedAt)
  assert.equal(response.headers.get('Cache-Control'), 'no-store')
  assert.equal(response.headers.get('Access-Control-Allow-Origin'), '*')
  assert.equal((await post('[1,2,3]')).status, 200)
  assert.deepEqual((await (await request()).json()).data, [1, 2, 3])
  assert.equal(writes(), 2)
})

test('non-list JSON values, including null and false, retain their original response', async () => {
  const { post, request } = setup()
  for (const json of ['null', 'false', '0', '"hello"', '{}']) {
    assert.equal((await post(json)).status, 200)
    assert.equal(await (await request()).text(), json)
  }
})

test('the default GET returns only 20 records instead of the complete snapshot', async () => {
  const { post, request } = setup()
  const matches = Array.from({ length: 167 }, (_, index) => ({ match_id: index + 1 }))
  await post(JSON.stringify(matches))
  assert.deepEqual(await (await request()).json(), {
    data: matches.slice(0, 20), page: 1, size: 20, total: 167, totalPages: 9, hasNext: true,
  })
})

test('page and pages both support middle and last pages without overlapping records', async () => {
  const { post, request } = setup()
  const matches = Array.from({ length: 47 }, (_, index) => ({ match_id: index + 1 }))
  await post(JSON.stringify({ matches }))
  for (const key of ['page', 'pages']) {
    for (const page of [2, 3]) {
      const response = await request('GET', undefined, {}, `/matches?${key}=${page}&size=20`)
      assert.deepEqual(await response.json(), {
        data: matches.slice((page - 1) * 20, page * 20), page, size: 20, total: 47, totalPages: 3, hasNext: page < 3,
      })
    }
  }
})

test('empty and out-of-range pages return an empty array with accurate totals', async () => {
  const { post, request } = setup()
  await post('[]')
  assert.deepEqual(await (await request()).json(), {
    data: [], page: 1, size: 20, total: 0, totalPages: 0, hasNext: false,
  })
  await post('[1,2,3]')
  const response = await request('GET', undefined, {}, '/matches?page=9007199254740991&size=100')
  assert.deepEqual(await response.json(), {
    data: [], page: Number.MAX_SAFE_INTEGER, size: 100, total: 3, totalPages: 1, hasNext: false,
  })
})

test('invalid and ambiguous pagination is rejected before reading KV', async () => {
  const { env, request } = setup()
  env.MATCHES_KV.getWithMetadata = async () => { assert.fail('Invalid pagination must not read KV') }
  for (const query of [
    'page=0', 'pages=-1', 'page=1.5', 'page=abc', 'page=', 'page=1e2',
    'page=9007199254740992', 'size=0', 'size=-1', 'size=1.2', 'size=101', 'size=',
    'page=1&page=2', 'pages=1&pages=2', 'size=10&size=20', 'page=1&pages=2',
  ]) {
    const response = await request('GET', undefined, {}, `/matches?${query}`)
    assert.equal(response.status, 400, query)
    assert.equal((await response.json()).error, 'invalid_pagination', query)
  }
})

test('size alone uses the first page, matching aliases work, and HEAD supports pagination', async () => {
  const { post, request } = setup()
  await post('[1,2,3,4,5]')
  assert.deepEqual((await (await request('GET', undefined, {}, '/matches?size=2')).json()).data, [1, 2])
  const second = await request('GET', undefined, {}, '/matches?page=2&pages=2&size=2')
  assert.deepEqual((await second.json()).data, [3, 4])
  const head = await request('HEAD', undefined, {}, '/matches?pages=2&size=2')
  assert.equal(head.status, 200)
  assert.equal(await head.text(), '')
  assert.ok(head.headers.get('X-Matches-Updated-At'))
})

test('explicit pagination cannot silently return non-list JSON', async () => {
  const { post, request } = setup()
  await post('{"saved":true}')
  const response = await request('GET', undefined, {}, '/matches?page=1')
  assert.equal(response.status, 400)
  assert.equal((await response.json()).error, 'data_not_paginateable')
})

test('missing, incorrect, query-string and malformed credentials cannot write', async () => {
  const { request, post, writes } = setup()
  for (const auth of ['', 'Bearer wrong-token', 'Basic abc', `Bearer ${token} extra`]) {
    assert.equal((await post('{}', { Authorization: auth })).status, 401)
  }
  assert.equal((await request('POST', '{}', {
    'Content-Type': 'application/json',
  }, `/matches?token=${token}`)).status, 401)
  assert.equal(writes(), 0)
})

test('an unconfigured secret fails closed', async () => {
  const { env, post, writes } = setup()
  delete env.MATCHES_WRITE_TOKEN
  assert.equal((await post('{}')).status, 503)
  assert.equal(writes(), 0)
})

test('invalid JSON or media types preserve the last valid upload', async () => {
  const { post, request, writes } = setup()
  await post('{"saved":true}')
  for (const body of ['', '{', '{"a":1} trailing']) {
    assert.equal((await post(body)).status, 400)
  }
  assert.equal((await post('{}', { 'Content-Type': 'text/plain' })).status, 415)
  assert.deepEqual(await (await request()).json(), { saved: true })
  assert.equal(writes(), 1)
})

test('oversized payloads are rejected by actual streamed bytes as well as Content-Length', async () => {
  const { post, writes } = setup()
  assert.equal((await post('{}', { 'Content-Length': String(1024 * 1024 + 1) })).status, 413)
  const body = new ReadableStream({
    start(controller) {
      controller.enqueue(new Uint8Array(1024 * 1024))
      controller.enqueue(new Uint8Array(1))
      controller.close()
    },
  })
  assert.equal((await post(body)).status, 413)
  assert.equal(writes(), 0)
})

test('OPTIONS supports authenticated CORS writes; HEAD returns headers without a body', async () => {
  const { request, post } = setup()
  const options = await request('OPTIONS')
  assert.equal(options.status, 204)
  assert.match(options.headers.get('Access-Control-Allow-Headers'), /Authorization/)
  await post('{}')
  const head = await request('HEAD')
  assert.equal(head.status, 200)
  assert.equal(await head.text(), '')
  assert.ok(head.headers.get('X-Matches-Updated-At'))
})

test('unsupported methods and prefix lookalikes cannot update data', async () => {
  const { request, writes } = setup()
  const response = await request('DELETE')
  assert.equal(response.status, 405)
  assert.match(response.headers.get('Allow'), /POST/)
  for (const path of ['/', '/matches-other', '/matches/nested']) {
    assert.equal((await request('GET', undefined, {}, path)).status, 404)
  }
  assert.equal(writes(), 0)
})

test('KV failures return a JSON service error instead of a success response', async () => {
  const { env, post, request } = setup()
  env.MATCHES_KV.put = async () => { throw new Error('KV unavailable') }
  env.MATCHES_KV.getWithMetadata = async () => { throw new Error('KV unavailable') }
  for (const response of [await post('{}'), await request()]) {
    assert.equal(response.status, 503)
    assert.deepEqual(await response.json(), { error: 'storage_unavailable' })
  }
})
