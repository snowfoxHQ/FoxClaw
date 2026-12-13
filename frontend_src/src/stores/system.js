import { reactive } from 'vue'
import { getJSON, postJSON } from '../api.js'

export const system = reactive({
  version: '',
  update: null,   // { enabled, current, latest, update_available, checked_at, error }
  executionMode: null, // { mode, source, allowed_modes, updated_at }
  executionBackend: '',
  serveHealth: null,
  recentDegradation: null,
  modeLoading: false,
  modeError: '',
  loaded: false,
})

let inflight = null
let modeInflight = null

export function loadSystemInfo(force = false) {
  if (system.loaded && !force) return Promise.resolve(system)
  if (inflight) return inflight
  inflight = getJSON('/system/info')
    .then((d) => {
      system.version = d.version || ''
      system.update = d.update || null
      system.executionBackend = d.execution_backend || ''
      system.serveHealth = d.serve_health || null
      system.recentDegradation = d.recent_degradation || null
      system.loaded = true
      return system
    })
    .catch(() => system)      // 拿不到就维持旧值:顶栏不显示版本,不显示更新
    .finally(() => { inflight = null })
  return inflight
}

export function loadExecutionMode(force = false) {
  if (system.executionMode && !force) return Promise.resolve(system.executionMode)
  if (modeInflight) return modeInflight
  system.modeError = ''
  modeInflight = getJSON('/execution-mode')
    .then((d) => {
      system.executionMode = d
      return d
    })
    .catch((e) => {
      system.modeError = e.message || String(e)
      return system.executionMode
    })
    .finally(() => { modeInflight = null })
  return modeInflight
}

export async function switchExecutionMode(payload, adminToken) {
  if (system.modeLoading) return null
  system.modeLoading = true
  system.modeError = ''
  try {
    const result = await postJSON('/execution-mode', payload, {
      'X-FoxClaw-Admin-Token': adminToken,
    })
    await Promise.all([loadExecutionMode(true), loadSystemInfo(true)])
    return result
  } catch (e) {
    system.modeError = e.message || String(e)
    throw e
  } finally {
    system.modeLoading = false
  }
}
