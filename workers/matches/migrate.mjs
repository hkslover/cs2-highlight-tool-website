import { readFile } from 'node:fs/promises'
import { INSERT_MATCH_SQL, prepareMatch, STATS_SQL } from './storage.js'

// Run before switching the Worker to D1, then repeat after cutover to catch late KV writes.
// Existing D1 rows and the original KV snapshot are never overwritten or deleted.
const config = JSON.parse(await readFile(new URL('./deployment.json', import.meta.url), 'utf8'))
const token = process.env.CLOUDFLARE_API_TOKEN
if (!token) throw new Error('Set CLOUDFLARE_API_TOKEN (KV read and D1 edit permissions).')
const database = config.metadata.bindings.find(binding => binding.name === 'MATCHES_DB')
const backup = config.metadata.bindings.find(binding => binding.name === 'MATCHES_KV')
const queryPath = `/accounts/${config.account_id}/d1/database/${database.database_id}/query`

async function api(path, body) {
  const response = await fetch(`https://api.cloudflare.com/client/v4${path}`, {
    method: body ? 'POST' : 'GET',
    headers: { Authorization: `Bearer ${token}`, ...(body ? { 'Content-Type': 'application/json' } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  })
  if (!response.ok) throw new Error(`Cloudflare request failed (HTTP ${response.status}).`)
  const text = await response.text()
  const result = JSON.parse(text)
  if (body) {
    if (!result.success || result.result.some(query => query.success === false)) throw new Error('D1 query failed.')
    return result.result
  }
  // KV's value endpoint returns the JSON value directly, without an API envelope.
  return result
}

const snapshot = await api(`/accounts/${config.account_id}/storage/kv/namespaces/${backup.namespace_id}/values/matches`)
const records = Array.isArray(snapshot) ? snapshot : snapshot.matches
if (!Array.isArray(records)) throw new Error('KV snapshot must be a match array.')
const now = new Date().toISOString()
const rows = records.map(record => prepareMatch(record, now))
const schema = await readFile(new URL('./migrations/0001_matches.sql', import.meta.url), 'utf8')
await api(queryPath, { sql: schema })
let inserted = 0
for (let offset = 0; offset < rows.length; offset += 100) {
  const results = await api(queryPath, { batch: rows.slice(offset, offset + 100).map(params => ({ sql: INSERT_MATCH_SQL, params })) })
  inserted += results.reduce((count, query) => count + query.results.length, 0)
}
const [stats] = await api(queryPath, { sql: STATS_SQL })
console.log(JSON.stringify({ sourceRecords: rows.length, inserted, skipped: rows.length - inserted, total: stats.results[0].total }))
