const DATA_KEY = 'matches'
const MAX_BODY_BYTES = 1024 * 1024
const ALLOWED_METHODS = 'GET, HEAD, POST, OPTIONS'
const DEFAULT_PAGE_SIZE = 20
const MAX_PAGE_SIZE = 100

function paginationParams(searchParams) {
  const keys = ['page', 'pages', 'size']
  if (keys.some(key => searchParams.getAll(key).length > 1)) return null
  const pageValue = searchParams.get('page') ?? searchParams.get('pages') ?? '1'
  const sizeValue = searchParams.get('size') ?? String(DEFAULT_PAGE_SIZE)
  if (!/^[1-9]\d*$/.test(pageValue) || !/^[1-9]\d*$/.test(sizeValue)) return null
  if (searchParams.has('page') && searchParams.has('pages')
    && searchParams.get('page') !== searchParams.get('pages')) return null
  const page = Number(pageValue)
  const size = Number(sizeValue)
  if (!Number.isSafeInteger(page) || !Number.isSafeInteger(size) || size > MAX_PAGE_SIZE) return null
  return { page, size, explicit: keys.some(key => searchParams.has(key)) }
}

function jsonResponse(value, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(value), {
    status,
    headers: responseHeaders(extraHeaders),
  })
}

function responseHeaders(extraHeaders = {}) {
  return {
    'Content-Type': 'application/json; charset=utf-8',
    'Cache-Control': 'no-store',
    'X-Content-Type-Options': 'nosniff',
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Expose-Headers': 'X-Matches-Updated-At',
    ...extraHeaders,
  }
}

// Web Crypto verifies HMAC signatures without a JavaScript string comparison.
async function validToken(provided, expected) {
  const encoder = new TextEncoder()
  const key = await crypto.subtle.importKey(
    'raw',
    crypto.getRandomValues(new Uint8Array(32)),
    { name: 'HMAC', hash: 'SHA-256' },
    false,
    ['sign', 'verify'],
  )
  const signature = await crypto.subtle.sign('HMAC', key, encoder.encode(expected))
  return crypto.subtle.verify('HMAC', key, signature, encoder.encode(provided))
}

async function readBody(request) {
  const declaredLength = Number(request.headers.get('Content-Length'))
  if (declaredLength > MAX_BODY_BYTES) {
    throw new RangeError('Body too large')
  }
  if (!request.body) return { text: '', bytes: 0 }

  const reader = request.body.getReader()
  const chunks = []
  let bytes = 0
  try {
    while (true) {
      const { done, value } = await reader.read()
      if (done) break
      bytes += value.byteLength
      if (bytes > MAX_BODY_BYTES) {
        await reader.cancel()
        throw new RangeError('Body too large')
      }
      chunks.push(value)
    }
  } finally {
    reader.releaseLock()
  }

  const body = new Uint8Array(bytes)
  let offset = 0
  for (const chunk of chunks) {
    body.set(chunk, offset)
    offset += chunk.byteLength
  }
  return { text: new TextDecoder('utf-8', { fatal: true }).decode(body), bytes }
}

async function handleRequest(request, env) {
  const url = new URL(request.url)
  if (url.pathname !== '/matches' && url.pathname !== '/matches/') {
    return jsonResponse({ error: 'not_found' }, 404)
  }

  if (request.method === 'OPTIONS') {
    return new Response(null, {
      status: 204,
      headers: responseHeaders({
        'Access-Control-Allow-Methods': ALLOWED_METHODS,
        'Access-Control-Allow-Headers': 'Authorization, Content-Type',
        'Access-Control-Max-Age': '86400',
      }),
    })
  }

  if (!['GET', 'HEAD', 'POST'].includes(request.method)) {
    return jsonResponse({ error: 'method_not_allowed' }, 405, { Allow: ALLOWED_METHODS })
  }

  if (request.method === 'POST') {
    if (!env.MATCHES_WRITE_TOKEN) {
      return jsonResponse({ error: 'write_not_configured' }, 503)
    }
    const authorization = request.headers.get('Authorization') || ''
    const token = /^Bearer ([^\s]+)$/i.exec(authorization)?.[1] || ''
    if (!(await validToken(token, env.MATCHES_WRITE_TOKEN))) {
      return jsonResponse({ error: 'unauthorized' }, 401, {
        'WWW-Authenticate': 'Bearer realm="matches"',
      })
    }

    const contentType = (request.headers.get('Content-Type') || '').split(';')[0].trim()
    if (!/^application\/(?:json|[^/;\s]+\+json)$/i.test(contentType)) {
      return jsonResponse({ error: 'content_type_must_be_json' }, 415)
    }

    let body
    try {
      body = await readBody(request)
    } catch (error) {
      return error instanceof RangeError
        ? jsonResponse({ error: 'payload_too_large', maxBytes: MAX_BODY_BYTES }, 413)
        : jsonResponse({ error: 'invalid_request_body' }, 400)
    }
    try {
      JSON.parse(body.text)
    } catch {
      return jsonResponse({ error: 'invalid_json' }, 400)
    }

    const updatedAt = new Date().toISOString()
    await env.MATCHES_KV.put(DATA_KEY, body.text, { metadata: { updatedAt } })
    return jsonResponse({ ok: true, updatedAt, bytes: body.bytes })
  }

  const pagination = paginationParams(url.searchParams)
  if (!pagination) {
    return jsonResponse({
      error: 'invalid_pagination',
      message: 'page (or pages) must be a positive safe integer; size must be an integer from 1 to 100. Do not repeat parameters.',
    }, 400)
  }
  const { value, metadata } = await env.MATCHES_KV.getWithMetadata(DATA_KEY, 'text')
  if (value === null) {
    return jsonResponse({ error: 'no_data' }, 404)
  }
  const headers = metadata?.updatedAt ? { 'X-Matches-Updated-At': metadata.updatedAt } : {}
  const stored = JSON.parse(value)
  const items = Array.isArray(stored) ? stored : Array.isArray(stored?.matches) ? stored.matches : null
  if (items === null) {
    // Preserve the original response for non-list JSON unless pagination is requested.
    return pagination.explicit
      ? jsonResponse({ error: 'data_not_paginateable', message: 'Store an array or an object with a matches array.' }, 400, headers)
      : new Response(value, { headers: responseHeaders(headers) })
  }
  const { page, size } = pagination
  const total = items.length
  const totalPages = Math.ceil(total / size)
  const start = page > totalPages ? total : (page - 1) * size
  return jsonResponse({ data: items.slice(start, start + size), page, size, total, totalPages, hasNext: page < totalPages }, 200, headers)
}

export default {
  async fetch(request, env) {
    let response
    try {
      response = await handleRequest(request, env)
    } catch {
      // Never log the request, its Authorization header, or uploaded JSON.
      console.error(JSON.stringify({ event: 'matches_storage_unavailable', method: request.method }))
      response = jsonResponse({ error: 'storage_unavailable' }, 503, { 'Retry-After': '60' })
    }
    return request.method === 'HEAD'
      ? new Response(null, { status: response.status, headers: response.headers })
      : response
  },
}
