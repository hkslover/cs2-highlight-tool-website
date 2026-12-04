import { readFile } from 'node:fs/promises'

// Deploy only the API Worker. The website's existing build stays independent.
const config = JSON.parse(await readFile(new URL('./deployment.json', import.meta.url), 'utf8'))
const modules = await Promise.all(['index.js', 'storage.js'].map(async name => ({
  name,
  source: await readFile(new URL(`./${name}`, import.meta.url), 'utf8'),
})))
const apiToken = process.env.CLOUDFLARE_API_TOKEN
if (!apiToken) throw new Error('Set CLOUDFLARE_API_TOKEN before deploying.')

async function api(path, method = 'GET', body) {
  const headers = { Authorization: `Bearer ${apiToken}` }
  if (body && !(body instanceof FormData)) {
    headers['Content-Type'] = 'application/json'
    body = JSON.stringify(body)
  }
  const response = await fetch(`https://api.cloudflare.com/client/v4${path}`, {
    method,
    headers,
    body,
  })
  const result = await response.json()
  if (!response.ok || !result.success) {
    // Cloudflare messages can contain submitted values; don't log response bodies.
    throw new Error(`Cloudflare ${method} ${path} failed (HTTP ${response.status}).`)
  }
  return result.result
}

const basePath = `/accounts/${config.account_id}/workers/scripts/${config.script_name}`
const routesPath = `/zones/${config.zone_id}/workers/routes`
const routes = await api(routesPath)
const existing = routes.find(route => route.pattern === config.route_pattern)
if (existing && existing.script !== config.script_name) {
  throw new Error('This route already belongs to another Worker; deployment stopped.')
}

// On first deployment a token is mandatory. Subsequent deployments preserve it.
const workers = await api(`/accounts/${config.account_id}/workers/scripts`)
if (!workers.some(worker => worker.id === config.script_name) && !process.env.MATCHES_WRITE_TOKEN) {
  throw new Error('Set MATCHES_WRITE_TOKEN for the first deployment.')
}

const form = new FormData()
form.append('metadata', new Blob([JSON.stringify(config.metadata)], { type: 'application/json' }))
for (const { name, source } of modules) {
  form.append(name, new Blob([source], { type: 'application/javascript+module' }), name)
}
await api(basePath, 'PUT', form)
if (process.env.MATCHES_WRITE_TOKEN) {
  await api(`${basePath}/secrets`, 'PUT', {
    name: 'MATCHES_WRITE_TOKEN',
    type: 'secret_text',
    text: process.env.MATCHES_WRITE_TOKEN,
  })
}
await api(`${basePath}/subdomain`, 'POST', { enabled: false, previews_enabled: false })
if (!existing) {
  await api(routesPath, 'POST', { pattern: config.route_pattern, script: config.script_name })
}
console.log(`Deployed ${config.script_name} at https://cs2.snowblog.xyz/matches`)
