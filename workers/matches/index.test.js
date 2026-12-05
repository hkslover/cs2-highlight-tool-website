import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { DatabaseSync } from 'node:sqlite'
import { test } from 'node:test'
import worker from './index.js'

const token = 'local-test-token-with-no-production-access'
const schema = readFileSync(new URL('./migrations/0001_matches.sql', import.meta.url), 'utf8')

function setup(t) {
  const sqlite = new DatabaseSync(':memory:')
  sqlite.exec(schema)
  t.after(() => sqlite.close())
  class Statement {
    constructor(sql, params = []) { this.sql = sql; this.params = params }
    bind(...params) { return new Statement(this.sql, params) }
    execute() {
      const statement = sqlite.prepare(this.sql)
      if (statement.columns().length) {
        return { success: true, results: statement.all(...this.params).map(row => ({ ...row })), meta: {} }
      }
      return { success: true, results: [], meta: { changes: statement.run(...this.params).changes } }
    }
    async all() { return this.execute() }
  }
  const env = {
    MATCHES_WRITE_TOKEN: token,
    // Any accidental fallback must fail; old KV snapshots can be stale.
    MATCHES_KV: { getWithMetadata() { assert.fail('Do not read the KV backup at runtime') } },
    MATCHES_DB: {
      prepare(sql) { return new Statement(sql) },
      async batch(statements) {
        sqlite.exec('BEGIN')
        try {
          const results = statements.map(statement => statement.execute())
          sqlite.exec('COMMIT')
          return results
        } catch (error) {
          sqlite.exec('ROLLBACK')
          throw error
        }
      },
    },
  }
  const request = (method = 'GET', body, headers = {}, path = '/matches') => {
    const init = { method, headers }
    if (body !== undefined) init.body = body
    if (body instanceof ReadableStream) init.duplex = 'half'
    return worker.fetch(new Request(`https://cs2.snowblog.xyz${path}`, init), env)
  }
  const post = (data, path = '/matches', headers = {}) => request('POST', typeof data === 'string' || data instanceof ReadableStream ? data : JSON.stringify(data), {
    Authorization: `Bearer ${token}`, 'Content-Type': 'application/json', ...headers,
  }, path)
  const page = async (query = '') => (await request('GET', undefined, {}, `/matches${query}`)).json()
  return { env, sqlite, request, post, page }
}

const match = (id, fields = {}) => ({ match_id: id, team1: 'A', team2: 'B', ...fields })

test('empty D1 returns a ready, empty paginated collection', async t => {
  const { request } = setup(t)
  const response = await request()
  assert.equal(response.status, 200)
  assert.deepEqual(await response.json(), { data: [], page: 1, size: 20, total: 0, totalPages: 0, hasNext: false })
})

test('POST appends; duplicate IDs never overwrite old fields or bump snapshot metadata', async t => {
  const { post, page, sqlite } = setup(t)
  const original = match(1, { demo_link: null, custom: { keep: true } })
  const uploaded = await (await post({ matches: [original] })).json()
  assert.equal(uploaded.inserted, 1)
  assert.equal(uploaded.skipped, 0)
  const duplicate = await (await post([match(1, { demo_link: 'new-demo', team1: 'changed' })])).json()
  assert.equal(duplicate.inserted, 0)
  assert.equal(duplicate.skipped, 1)
  assert.equal(duplicate.updatedAt, uploaded.updatedAt)
  assert.deepEqual((await page()).data, [original])
  const added = await (await post([match(2), match(2), match(3)])).json()
  assert.equal(added.inserted, 2)
  assert.equal(added.skipped, 1)
  assert.equal(added.total, 3)
  assert.equal(sqlite.prepare('SELECT COUNT(*) AS total FROM matches').get().total, 3)
  assert.equal(sqlite.prepare('SELECT total FROM match_stats').get().total, 3)
})

test('old full snapshots remain accepted, but omissions never delete historical records', async t => {
  const { post, page } = setup(t)
  await post([match(1), match(2)])
  const result = await (await post([match(2), match(3)])).json()
  assert.equal(result.inserted, 1)
  assert.equal(result.skipped, 1)
  assert.deepEqual((await page()).data.map(x => x.match_id), [3, 2, 1])
  assert.equal((await (await post([])).json()).total, 3)
})

test('sorts by actual UTC time, then ID; date-only and unknown dates retain their precision', async t => {
  const { post, page } = setup(t)
  const records = [
    match(100, { fetched_at: '2099-01-01T00:00:00Z' }),
    match(4, { match_date: '2026-12-04', match_time: null }),
    match(6, { match_time: '2026-12-04T08:00:00+08:00' }),
    match(7, { match_time: '2026-12-04T01:00:00Z' }),
    match(8, { match_time: '2026-12-04T01:00:00Z' }),
  ]
  await post(records)
  assert.deepEqual((await page()).data.map(x => x.match_id), [8, 7, 6, 4, 100])
  const dateOnly = (await page()).data.find(x => x.match_id === 4)
  assert.equal(dateOnly.match_time, null)
  assert.equal(dateOnly.match_date, '2026-12-04')
})

test('defaults to 20 records, supports both page aliases, and reports accurate last-page totals', async t => {
  const { post, page } = setup(t)
  await post(Array.from({ length: 47 }, (_, i) => match(i + 1)))
  const first = await page()
  assert.equal(first.data.length, 20)
  assert.equal(first.data[0].match_id, 47)
  assert.equal(first.total, 47)
  assert.equal(first.totalPages, 3)
  for (const key of ['page', 'pages']) {
    const second = await page(`?${key}=2&size=20`)
    assert.deepEqual(second.data.map(x => x.match_id), Array.from({ length: 20 }, (_, i) => 27 - i))
    const last = await page(`?${key}=3&size=20`)
    assert.deepEqual(last.data.map(x => x.match_id), [7, 6, 5, 4, 3, 2, 1])
    assert.equal(last.hasNext, false)
  }
  assert.deepEqual((await page('?page=9007199254740991&size=100')).data, [])
  assert.deepEqual((await page('?page=2&pages=2&size=2')).data.map(x => x.match_id), [45, 44])
})

test('invalid pagination is rejected without accessing D1', async t => {
  const { env, request } = setup(t)
  env.MATCHES_DB.batch = async () => assert.fail('Do not read D1 for invalid pagination')
  for (const query of ['page=0', 'pages=-1', 'page=1.5', 'page=abc', 'page=', 'page=1e2', 'page=9007199254740992', 'size=0', 'size=-1', 'size=1.2', 'size=101', 'size=', 'page=1&page=2', 'pages=1&pages=2', 'size=10&size=20', 'page=1&pages=2']) {
    assert.equal((await request('GET', undefined, {}, `/matches?${query}`)).status, 400, query)
  }
})

test('exists checks return known and missing IDs without changing stored data', async t => {
  const { post, sqlite } = setup(t)
  await post([match(1), match(3)])
  const before = sqlite.prepare('SELECT updated_at FROM match_stats').get().updated_at
  const response = await post({ match_ids: [3, '1', 2, 3] }, '/matches/exists')
  assert.equal(response.status, 200)
  assert.deepEqual(await response.json(), { existing: [3, 1], missing: [2] })
  assert.deepEqual(await (await post({ match_ids: [] }, '/matches/exists/')).json(), { existing: [], missing: [] })
  assert.equal(sqlite.prepare('SELECT updated_at FROM match_stats').get().updated_at, before)
  assert.equal((await post({ match_ids: Array.from({ length: 101 }, (_, i) => i + 1) }, '/matches/exists')).status, 400)
  assert.equal((await post({ match_ids: [1, -2] }, '/matches/exists')).status, 400)
})

test('opt-in existence checks identify missing demos and preserve the old response contract', async t => {
  const { post } = setup(t)
  await post([match(1), match(2, { demo_link: null }), match(3, { demo_link: '' }),
    match(4, { demo_link: '  ' }), match(5, { demo_link: 'https://www.hltv.org/download/demo/111' })])
  assert.deepEqual(await (await post({ match_ids: [1, 2, 3, 4, 5, 6], include_demo_status: true }, '/matches/exists')).json(),
    { existing: [1, 2, 3, 4, 5], missing: [6], missing_demo: [1, 2, 3, 4] })
  assert.deepEqual(await (await post({ match_ids: [], include_demo_status: true }, '/matches/exists')).json(),
    { existing: [], missing: [], missing_demo: [] })
  assert.equal((await post({ match_ids: [1], include_demo_status: 'yes' }, '/matches/exists')).status, 400)
})

test('demo fill changes only empty demo_link and preserves original match fields, order, count and ingestion time', async t => {
  const { post, page, sqlite } = setup(t)
  const original = match(1, { demo_link: null, match_time: '2026-12-04T14:20:00Z', score: '2 - 0', custom: { keep: true } })
  await post([original])
  const before = { ...sqlite.prepare('SELECT * FROM matches WHERE match_id=1').get() }
  sqlite.prepare("UPDATE match_stats SET updated_at='2000-01-01T00:00:00Z'").run()
  const result = await (await post({ matches: [{ match_id: '1', demo_link: 'https://www.hltv.org/download/demo/114434' }] }, '/matches/demo-links')).json()
  assert.equal(result.filled, 1)
  assert.equal(result.skipped, 0)
  assert.equal(result.total, 1)
  assert.deepEqual(result.complete, [1])
  assert.notEqual(result.updatedAt, '2000-01-01T00:00:00Z')
  assert.deepEqual((await page()).data, [{ ...original, demo_link: 'https://www.hltv.org/download/demo/114434' }])
  const after = { ...sqlite.prepare('SELECT * FROM matches WHERE match_id=1').get() }
  assert.deepEqual({ ...after, payload: before.payload }, before)
  const retry = await (await post({ matches: [{ match_id: 1, demo_link: 'https://www.hltv.org/download/demo/999' }] }, '/matches/demo-links/')).json()
  assert.equal(retry.filled, 0)
  assert.equal(retry.updatedAt, result.updatedAt)
  assert.equal((await page()).data[0].demo_link, 'https://www.hltv.org/download/demo/114434')
})

test('demo fill supports absent and blank links but never creates a missing match', async t => {
  const { post, page } = setup(t)
  await post([match(1), match(2, { demo_link: '' }), match(3, { demo_link: ' \t\n\u00a0' })])
  const result = await (await post({ matches: [1, 2, 3, 4].map(match_id => ({ match_id, demo_link: 'https://www.hltv.org/download/demo/111' })) }, '/matches/demo-links')).json()
  assert.equal(result.filled, 3)
  assert.equal(result.skipped, 1)
  assert.equal(result.total, 3)
  assert.deepEqual(result.complete.sort(), [1, 2, 3])
  assert.equal((await page()).data.some(m => m.match_id === 4), false)
  const empty = await (await post({ matches: [] }, '/matches/demo-links')).json()
  assert.equal(empty.filled, 0)
  assert.equal(empty.updatedAt, result.updatedAt)
})

test('invalid demo updates reject the whole request, including attempts to modify other match fields', async t => {
  const { post, page } = setup(t)
  await post([match(1, { demo_link: null })])
  const valid = { match_id: 1, demo_link: 'https://www.hltv.org/download/demo/111' }
  for (const bad of [{ ...valid, team1: 'changed' }, { ...valid, demo_link: null },
    { ...valid, demo_link: 'https://example.com/demo' }, { ...valid, match_id: 0 }]) {
    assert.equal((await post({ matches: [valid, bad] }, '/matches/demo-links')).status, 400)
    assert.equal((await page()).data[0].demo_link, null)
  }
  assert.equal((await post({ matches: [valid, { ...valid, demo_link: 'https://www.hltv.org/download/demo/222' }] }, '/matches/demo-links')).status, 400)
  assert.equal((await post({ matches: Array.from({ length: 101 }, () => valid) }, '/matches/demo-links')).status, 400)
  assert.equal((await post([valid], '/matches/demo-links')).status, 400)
})

test('demo updates roll back if archive metadata cannot be updated', async t => {
  const { post, page, sqlite } = setup(t)
  await post([match(1, { demo_link: null })])
  sqlite.exec("CREATE TRIGGER reject_demo_stats BEFORE UPDATE ON match_stats BEGIN SELECT RAISE(ABORT, 'test failure'); END")
  assert.equal((await post({ matches: [{ match_id: 1, demo_link: 'https://www.hltv.org/download/demo/111' }] }, '/matches/demo-links')).status, 503)
  assert.equal((await page()).data[0].demo_link, null)
  assert.equal((await page()).total, 1)
})

test('demo fill handles one full batch and duplicate IDs without replacing existing links', async t => {
  const { post } = setup(t)
  await post(Array.from({ length: 100 }, (_, i) => match(i + 1, { demo_link: null })))
  const updates = Array.from({ length: 100 }, (_, i) => ({ match_id: i + 1, demo_link: `https://www.hltv.org/download/demo/${i + 1}` }))
  const result = await (await post({ matches: updates }, '/matches/demo-links')).json()
  assert.equal(result.filled, 100)
  assert.equal(result.complete.length, 100)
  const duplicate = await (await post({ matches: [updates[0], updates[0]] }, '/matches/demo-links')).json()
  assert.equal(duplicate.filled, 0)
  assert.equal(duplicate.skipped, 2)
})

test('invalid IDs, unsupported bodies and invalid timestamps cannot partially insert data', async t => {
  const { post, page } = setup(t)
  for (const payload of [null, false, 0, {}, [1], [match(0)], [match(-1)], [match(1.5)], [match(Number.MAX_SAFE_INTEGER + 1)], [match(1), match(2, { match_date: '2026-02-30' })], [match(1, { match_time: '2026-12-04T12:00:00' })], [match(1, { match_time: 'not-a-time' })], Array.from({ length: 1001 }, (_, i) => match(i + 1))]) {
    assert.equal((await post(payload)).status, 400, JSON.stringify(payload).slice(0, 100))
  }
  assert.equal((await page()).total, 0)
  assert.equal((await post([match('123')])).status, 200)
  assert.equal((await page()).data[0].match_id, 123)
})

test('a SQL error rolls back the whole insertion batch, including stats triggers', async t => {
  const { post, page, sqlite } = setup(t)
  sqlite.exec("CREATE TRIGGER reject_test BEFORE INSERT ON matches WHEN NEW.match_id = 2 BEGIN SELECT RAISE(ABORT, 'test failure'); END")
  assert.equal((await post([match(1), match(2), match(3)])).status, 503)
  assert.equal((await page()).total, 0)
  assert.equal(sqlite.prepare('SELECT COUNT(*) AS total FROM matches').get().total, 0)
})

test('query uses the match-time index rather than a temporary sort', t => {
  const { sqlite } = setup(t)
  const plan = sqlite.prepare('EXPLAIN QUERY PLAN SELECT payload FROM matches ORDER BY sort_time DESC, match_id DESC LIMIT 20').all().map(x => x.detail).join(' ')
  assert.match(plan, /idx_matches_time/)
  assert.doesNotMatch(plan, /TEMP B-TREE/)
})

test('all write endpoints require the token, including checks and demo fills; URL tokens are not accepted', async t => {
  const { post, request, page } = setup(t)
  for (const path of ['/matches', '/matches/exists', '/matches/demo-links']) {
    for (const authorization of ['', 'Bearer wrong', 'Basic abc', `Bearer ${token} extra`]) {
      assert.equal((await post([], path, { Authorization: authorization })).status, 401)
    }
  }
  assert.equal((await request('POST', '[]', { 'Content-Type': 'application/json' }, `/matches?token=${token}`)).status, 401)
  assert.equal((await page()).total, 0)
})

test('an unconfigured secret fails closed', async t => {
  const { env, post } = setup(t)
  delete env.MATCHES_WRITE_TOKEN
  assert.equal((await post([])).status, 503)
})

test('bad JSON or Content-Type preserves existing records', async t => {
  const { post, page } = setup(t)
  await post([match(1)])
  for (const text of ['', '{', '[] trailing']) assert.equal((await post(text)).status, 400)
  assert.equal((await post('[]', '/matches', { 'Content-Type': 'text/plain' })).status, 415)
  assert.equal((await page()).total, 1)
})

test('oversized payloads are rejected by declared length and actual streamed bytes', async t => {
  const { post, page } = setup(t)
  assert.equal((await post('[]', '/matches', { 'Content-Length': String(1024 * 1024 + 1) })).status, 413)
  const body = new ReadableStream({ start(controller) { controller.enqueue(new Uint8Array(1024 * 1024)); controller.enqueue(new Uint8Array(1)); controller.close() } })
  assert.equal((await post(body)).status, 413)
  assert.equal((await page()).total, 0)
})

test('HEAD and CORS retain pagination metadata and suppress the response body', async t => {
  const { post, request } = setup(t)
  const uploaded = await (await post([match(1)])).json()
  const head = await request('HEAD', undefined, {}, '/matches?pages=1&size=2')
  assert.equal(head.status, 200)
  assert.equal(await head.text(), '')
  assert.equal(head.headers.get('X-Matches-Updated-At'), uploaded.updatedAt)
  assert.equal(head.headers.get('Cache-Control'), 'no-store')
  assert.equal(head.headers.get('Access-Control-Allow-Origin'), '*')
  const options = await request('OPTIONS', undefined, {}, '/matches/exists')
  assert.equal(options.status, 204)
  assert.match(options.headers.get('Access-Control-Allow-Headers'), /Authorization/)
})

test('unsupported routes and methods cannot modify data', async t => {
  const { request } = setup(t)
  assert.equal((await request('DELETE')).status, 405)
  assert.equal((await request('GET', undefined, {}, '/matches/exists')).status, 405)
  for (const path of ['/', '/matches-other', '/matches/nested']) assert.equal((await request('GET', undefined, {}, path)).status, 404)
})

test('D1 failures return a JSON error and never silently use the old KV backup', async t => {
  const { env, request, post } = setup(t)
  env.MATCHES_DB.batch = async () => { throw new Error('database unavailable') }
  for (const response of [await request(), await post([match(1)])]) {
    assert.equal(response.status, 503)
    assert.deepEqual(await response.json(), { error: 'storage_unavailable' })
  }
})
