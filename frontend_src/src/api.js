export const API = '/api'

const API_KEY_STORAGE = 'foxclawApiKey'

export function getApiKey() {
  try { return String(localStorage.getItem(API_KEY_STORAGE) || '').trim() } catch { return '' }
}

export function setApiKey(value) {
  try {
    const v = String(value || '').trim()
    if (v) localStorage.setItem(API_KEY_STORAGE, v)
    else localStorage.removeItem(API_KEY_STORAGE)
  } catch {}
}

export function withAuth(init = {}) {
  const headers = new Headers(init.headers || {})
  const key = getApiKey()
  if (key) headers.set('X-API-Key', key)
  return { ...init, headers }
}

function detailMsg(d) {
  if (typeof d === 'string') return d
  if (d && typeof d === 'object') {
    const list = d.reasons || d.warnings || []
    const head = d.error || d.message || ''
    if (head || list.length) {
      return [head, ...(Array.isArray(list) ? list : [list])].filter(Boolean).join(' · ')
    }
    return JSON.stringify(d)
  }
  return ''
}

async function toError(r, path) {
  let msg = `${path} -> ${r.status}`
  let detail = null
  try {
    const j = await r.json()
    if (j && j.detail !== undefined) {
      detail = j.detail
      msg = detailMsg(j.detail) || msg
    }
  } catch {}
  const e = new Error(msg)
  e.status = r.status
  e.detail = detail
  return e
}

export async function getJSON(path, init) {
  const r = await fetch(API + path, withAuth(init))
  if (!r.ok) throw await toError(r, path)
  return r.json()
}

export async function postJSON(path, body, headers = {}) {
  return getJSON(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...headers },
    body: JSON.stringify(body),
  })
}

export async function delJSON(path) {
  return getJSON(path, { method: 'DELETE' })
}

export async function patchJSON(path, body) {
  return getJSON(path, {
    method: 'PATCH',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
}

export async function putJSON(path, body) {
  return getJSON(path, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  })
}

export async function postForm(path, form) {
  const r = await fetch(API + path, withAuth({ method: 'POST', body: form }))
  if (!r.ok) throw await toError(r, path)
  return r.json()
}

export async function getRaw(path, init) {
  const r = await fetch(path, withAuth(init))
  if (!r.ok) throw await toError(r, path)
  return r.json()
}

export async function postFormRaw(path, form) {
  const r = await fetch(path, withAuth({ method: 'POST', body: form }))
  if (!r.ok) throw await toError(r, path)
  return r.json()
}
