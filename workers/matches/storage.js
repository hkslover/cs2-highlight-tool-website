export const INSERT_MATCH_SQL = `INSERT INTO matches (match_id, sort_time, payload, ingested_at)
VALUES (?, ?, ?, ?) ON CONFLICT(match_id) DO NOTHING RETURNING match_id`

export const STATS_SQL = 'SELECT total, updated_at FROM match_stats WHERE id = 1'
export class MatchValidationError extends Error {}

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

export async function existingIds(db, ids) {
  const unique = [...new Set(ids.map(matchId))]
  if (!unique.length) return { existing: [], missing: [] }
  const result = await db.prepare(`SELECT match_id FROM matches WHERE match_id IN (${unique.map(() => '?').join(',')})`).bind(...unique).all()
  const existing = new Set(result.results.map(row => row.match_id))
  return { existing: unique.filter(id => existing.has(id)), missing: unique.filter(id => !existing.has(id)) }
}
