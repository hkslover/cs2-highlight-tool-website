export const INSERT_MATCH_SQL = `INSERT INTO matches (match_id, sort_time, payload, ingested_at)
VALUES (?, ?, ?, ?) ON CONFLICT(match_id) DO NOTHING RETURNING match_id`

export const STATS_SQL = 'SELECT total, updated_at FROM match_stats WHERE id = 1'
export class MatchValidationError extends Error {}
// Match JavaScript trim() when detecting blank legacy values in SQLite.
const DEMO_WHITESPACE = '\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff'

function missingDemoLink(value) {
  return value == null || (typeof value === 'string' && !value.trim())
}

export function matchId(value) {
  const id = typeof value === 'string' && /^[1-9]\d*$/.test(value) ? Number(value) : value
  if (!Number.isSafeInteger(id) || id <= 0) throw new MatchValidationError('match_id must be a positive safe integer')
  return id
}

function validDate(value) {
  if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(value)) return false
  const time = Date.parse(`${value}T00:00:00Z`)
  return Number.isFinite(time) && new Date(time).toISOString().slice(0, 10) === value
}

export function prepareMatch(record, ingestedAt) {
  if (!record || typeof record !== 'object' || Array.isArray(record)) {
    throw new MatchValidationError('Each match must be an object')
  }
  const id = matchId(record.match_id)
  let sortTime = null
  if (record.match_date != null && !validDate(record.match_date)) {
    throw new MatchValidationError('match_date must be a valid YYYY-MM-DD date or null')
  }
  if (record.match_time != null) {
    if (typeof record.match_time !== 'string'
      || !validDate(record.match_time.slice(0, 10))
      || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?::\d{2}(?:\.\d{1,9})?)?(?:Z|[+-]\d{2}:\d{2})$/.test(record.match_time)
      || !Number.isFinite(Date.parse(record.match_time))) {
      throw new MatchValidationError('match_time must be an ISO timestamp with a timezone, or null')
    }
    sortTime = Date.parse(record.match_time)
  } else if (record.match_date != null) {
    // Date-only records sort at the start of that UTC day; keep the payload unchanged.
    sortTime = Date.parse(`${record.match_date}T00:00:00Z`)
  }
  return [id, sortTime, JSON.stringify({ ...record, match_id: id }), ingestedAt]
}

export async function insertMatches(db, records, ingestedAt) {
  // Validate the entire request before starting the transaction.
  const rows = records.map(record => prepareMatch(record, ingestedAt))
  const results = await db.batch([
    ...rows.map(params => db.prepare(INSERT_MATCH_SQL).bind(...params)),
    db.prepare(STATS_SQL),
  ])
  const inserted = results.slice(0, -1).reduce((count, result) => count + result.results.length, 0)
  const stats = results.at(-1).results[0]
  return { inserted, skipped: records.length - inserted, total: stats.total, updatedAt: stats.updated_at }
}

export async function readPage(db, page, size) {
  const offset = (page - 1) * size
  const safeOffset = Number.isSafeInteger(offset) ? offset : Number.MAX_SAFE_INTEGER
  const [statsResult, pageResult] = await db.batch([
    db.prepare(STATS_SQL),
    db.prepare(`SELECT payload FROM matches
      WHERE ? < (SELECT total FROM match_stats WHERE id = 1)
      ORDER BY sort_time DESC, match_id DESC LIMIT ? OFFSET ?`).bind(safeOffset, size, safeOffset),
  ])
  const stats = statsResult.results[0]
  const totalPages = Math.ceil(stats.total / size)
  return {
    body: { data: pageResult.results.map(row => JSON.parse(row.payload)), page, size, total: stats.total, totalPages, hasNext: page < totalPages },
    updatedAt: stats.updated_at,
  }
}

export async function existingIds(db, ids, includeDemoStatus = false) {
  const unique = [...new Set(ids.map(matchId))]
  if (!unique.length) return { existing: [], missing: [], ...(includeDemoStatus ? { missing_demo: [] } : {}) }
  const result = await db.prepare(`SELECT match_id${includeDemoStatus ? ', payload' : ''} FROM matches WHERE match_id IN (${unique.map(() => '?').join(',')})`).bind(...unique).all()
  const existing = new Set(result.results.map(row => row.match_id))
  const output = { existing: unique.filter(id => existing.has(id)), missing: unique.filter(id => !existing.has(id)) }
  if (includeDemoStatus) {
    const pending = new Set(result.results.filter(row => missingDemoLink(JSON.parse(row.payload).demo_link)).map(row => row.match_id))
    output.missing_demo = unique.filter(id => pending.has(id))
  }
  return output
}

export async function fillDemoLinks(db, records, updatedAt) {
  const unique = new Map()
  for (const record of records) {
    if (!record || typeof record !== 'object' || Array.isArray(record)
      || Object.keys(record).some(key => !['match_id', 'demo_link'].includes(key))) {
      throw new MatchValidationError('Each update must contain only match_id and demo_link')
    }
    const id = matchId(record.match_id)
    const link = typeof record.demo_link === 'string' ? record.demo_link.trim() : ''
    if (!/^https:\/\/www\.hltv\.org\/download\/demo\/[1-9]\d*$/.test(link)) {
      throw new MatchValidationError('demo_link must be an HTTPS HLTV demo URL')
    }
    if (unique.has(id) && unique.get(id) !== link) {
      throw new MatchValidationError('Conflicting demo links for the same match_id')
    }
    unique.set(id, link)
  }
  const patches = JSON.stringify([...unique].map(([match_id, demo_link]) => ({ match_id, demo_link })))
  const results = await db.batch([
    db.prepare(`WITH patches AS (
      SELECT json_extract(value, '$.match_id') AS match_id,
        json_extract(value, '$.demo_link') AS demo_link FROM json_each(?)
    ) UPDATE matches SET payload = json_set(payload, '$.demo_link',
      (SELECT patches.demo_link FROM patches WHERE patches.match_id = matches.match_id))
      WHERE match_id IN (SELECT match_id FROM patches)
        AND COALESCE(trim(json_extract(payload, '$.demo_link'), ?), '') = ''
      RETURNING match_id`).bind(patches, DEMO_WHITESPACE),
    // changes() refers to the preceding UPDATE; retries with no changes do not
    // bump archive metadata. All statements commit or roll back together.
    db.prepare('UPDATE match_stats SET updated_at = ? WHERE id = 1 AND changes() > 0').bind(updatedAt),
    db.prepare(STATS_SQL),
    db.prepare(`SELECT match_id, payload FROM matches WHERE match_id IN
      (SELECT json_extract(value, '$.match_id') FROM json_each(?))`).bind(patches),
  ])
  const filled = results[0].results.length
  const stats = results[2].results[0]
  const complete = results[3].results.filter(row => !missingDemoLink(JSON.parse(row.payload).demo_link)).map(row => row.match_id)
  return { filled, skipped: records.length - filled, complete, total: stats.total, updatedAt: stats.updated_at }
}
