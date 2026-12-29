import { createApp } from 'vue'
import App from './App.vue'
import './styles/tokens.css'
import './styles/base.css'
import './styles/panel.css'
import { getApiKey } from './api.js'
import { state } from './stores/app.js'
import { loadInboxBadge, loadPanel } from './stores/panels.js'
import { applyLangTag } from './lib/i18n.js'

applyLangTag()
createApp(App).mount('#app')

let _wsRetry = 0
let _wsTimer = null
function connectEvents() {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:'
  const key = getApiKey()
  const url = `${proto}//${location.host}/ws/harness${key ? `?key=${encodeURIComponent(key)}` : ''}`
  let ws
  try { ws = new WebSocket(url) } catch { schedule(); return }
  ws.onopen = () => { _wsRetry = 0 }
  ws.onmessage = (ev) => {
    let msg
    try { msg = JSON.parse(ev.data) } catch { return }
    const topic = String(msg?.event || '')
    if (topic.startsWith('memory.') || topic.startsWith('proactive')) loadInboxBadge().catch(() => {})
    if (state.module && (topic.startsWith('process.') || topic.startsWith('memory.') || topic.startsWith('policy.'))) {
      loadPanel(state.module, true).catch(() => {})
    }
  }
  ws.onclose = () => schedule()
  ws.onerror = () => { try { ws.close() } catch {} }
}
function schedule() {
  if (_wsTimer) return
  const delay = Math.min(30000, 1000 * Math.pow(2, _wsRetry++))
  _wsTimer = setTimeout(() => { _wsTimer = null; connectEvents() }, delay)
}
connectEvents()
