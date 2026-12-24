import { reactive } from 'vue'
import { getJSON, getRaw, delJSON, patchJSON, postJSON, desktopApi } from '../api.js'
import { openDoc } from './app.js'

const safe = (p) => p.then((v) => v, () => null)

export const panels = reactive({
  activity: { state: 'idle', events: [], traces: [], thought: null },
  tasks: { state: 'idle', sched: {}, processes: [], procStats: {} },
  agents: { state: 'idle', list: [], info: null },
  tools: { state: 'idle', skills: [], md: [], breakers: {} },
  usage: { state: 'idle', tokens: null, gateway: {}, metrics: null, slow: [] },
  knowledge: {
    state: 'idle', stats: {}, index: {}, sources: [], abilities: [],
    recent: [], recentTotal: 0,
    ingest: 'idle', ingestMsg: '', ingestErr: '',
  },
  memory: { state: 'idle', stats: {}, recent: [], prefs: [], pending: [] },
  desktop: {
    state: 'idle', status: null, takeover: null,
    lease: null, frame: null, observe: null,
    result: null, pending: [], error: '',
  },
  review: {
    state: 'idle',
    stats: { cards: 0, learned: 0, fresh: 0, due: 0, avg_mastery: 0, load7: {}, risk: [] },
    queue: [],
    index: 0,
    revealed: false,
    session: 'idle',
    lastMsg: '',
  },
})

const LOADERS = {
  async desktop(p) {
    const [st, tk] = await Promise.all([
      safe(desktopApi.status()),
      safe(desktopApi.takeover('status')),
    ])
    p.status = st
    p.takeover = tk
    return !!(st || tk)
  },

  async activity(p) {
    const [bus, traces, thought] = await Promise.all([
      safe(getJSON('/bus/history?limit=40')),
      safe(getJSON('/traces?limit=25')),
      safe(getJSON('/thoughtchain/supervisor/summary')),
    ])
    p.events = bus?.events || []
    p.traces = (traces?.traces || []).slice().sort((a, b) => (b.duration_ms || 0) - (a.duration_ms || 0))
    p.thought = thought
    return !!(bus || traces || thought)
  },

  async tasks(p) {
    const [sched, proc] = await Promise.all([
      safe(getJSON('/scheduler/stats')),
      safe(getJSON('/processes?limit=30')),
    ])
    p.sched = sched || {}
    p.processes = proc?.processes || []
    p.procStats = proc?.stats || {}
    return !!(sched || proc)
  },

  async agents(p) {
    const [all, info] = await Promise.all([
      safe(getJSON('/status')),
      safe(getJSON('/system/info')),
    ])
    p.list = all ? Object.values(all) : []
    p.info = info
    return !!(all || info)
  },

  async tools(p) {
    const [sk, md, br] = await Promise.all([
      safe(getJSON('/ahs/skills')),
      safe(getJSON('/ahs/md-skills')),
      safe(getJSON('/ahs/breaker')),
    ])
    p.skills = sk?.skills || []
    p.md = md?.skills || []
    p.breakers = br?.breakers || {}
    return !!(sk || md || br)
  },

  async usage(p) {
    const [tk, gw, mt] = await Promise.all([
      safe(getJSON('/tokens')),
      safe(getJSON('/gateway/stats')),
      safe(getJSON('/metrics')),
    ])
    p.tokens = tk && !tk.error ? tk : null
    p.gateway = gw || {}
    p.metrics = mt
    p.slow = Object.entries(mt?.endpoints || {})
      .map(([name, v]) => ({ name, ...v }))
      .sort((a, b) => (b.p95_ms || 0) - (a.p95_ms || 0))
      .slice(0, 6)
    return !!(tk || gw || mt)
  },

  async knowledge(p) {
    const [st, src, ab, rc] = await Promise.all([
      safe(getRaw('/stats')),
      safe(getRaw('/knowledge/sources')),
      safe(getJSON('/knowledge/abilities')),
      safe(getJSON('/knowledge/recent?limit=50')),
    ])
    p.stats = st || {}
    p.index = st?.index_build || {}
    p.sources = src?.sources || []
    p.abilities = ab?.abilities || []
    p.recent = rc?.kus || []
    p.recentTotal = rc?.total ?? p.recent.length
    return !!(st || src || ab || rc)
  },

  async review(p) {
    const [st, q] = await Promise.all([
      safe(getJSON('/review/stats')),
      safe(getJSON('/review/queue?limit=20&fresh_limit=10')),
    ])
    if (st) p.stats = { ...p.stats, ...st }
    if (q?.cards && p.session !== 'running') {
      p.queue = q.cards
      p.index = 0
      p.revealed = false
      if (p.session === 'done') p.session = 'idle'
    }
    return !!(st || q)
  },

  async memory(p) {
    const [st, rc, pf, pd] = await Promise.all([
      safe(getJSON('/memory/stats')),
      safe(getJSON('/memory/recent?limit=12')),
      safe(getJSON('/preferences')),
      safe(getJSON('/memory/pending')),
    ])
    p.stats = st || {}
    p.recent = rc?.memories || []
    p.prefs = pf?.preferences || []
    p.pending = pd?.pending || []
    return !!(st || rc || pf || pd)
  },
}

export async function loadPanel(id, force = false) {
  const p = panels[id]
  if (!p || !LOADERS[id]) return
  if (!force && p.state !== 'idle' && p.state !== 'error') return
  p.state = 'loading'
  let ok = false
  try { ok = await LOADERS[id](p) } catch { ok = false }
  p.state = ok ? 'ok' : 'error'
}

export const refreshPanel = (id) => loadPanel(id, true)

export async function toggleMdSkill(id, enabled) {
  await patchJSON(`/ahs/md-skills/${encodeURIComponent(id)}`, { enabled })
  await refreshPanel('tools')
}

export async function ingestKnowledge({ text, title = '', domain = '' }) {
  const p = panels.knowledge
  const body = (text || '').trim()
  if (!body) throw new Error('先写点内容再收录')

  p.ingest = 'busy'
  p.ingestMsg = ''
  p.ingestErr = ''
  try {
    const d = await postJSON('/knowledge/ingest', {
      text: body,
      source_title: (title || '').trim(),
      domain: (domain || '').trim(),
    })
    const counts = Object.entries(d?.counts || {})
      .map(([k, v]) => `${k} ${v}`)
      .join(' · ')
    p.ingest = 'ok'
    const n = d?.ku_count ?? 0
    p.ingestMsg = n
      ? `已抽取 ${n} 条知识单元${counts ? ` · ${counts}` : ''}`
      : '模型没从这段文字里抽出知识条目 —— 试试写得更具体(谁 / 是什么 / 为什么)'
    try { await LOADERS.knowledge(p); p.state = 'ok' } catch {}
    return d
  } catch (e) {
    p.ingest = 'error'
    p.ingestErr = String(e?.message || e)
    throw e
  }
}

export async function startReview() {
  const p = panels.review
  if (!p.queue.length) await loadPanel('review', true)
  if (!p.queue.length) return
  p.session = 'running'
  p.index = 0
  p.revealed = false
  p.lastMsg = ''
}

export function revealCard() {
  panels.review.revealed = true
}

export async function gradeCard(grade) {
  const p = panels.review
  const card = p.queue[p.index]
  if (!card) return null
  const d = await postJSON('/review/grade', { ku_id: card.ku_id, grade })
  const nd = d?.next_in_days ?? 1
  p.lastMsg = `${card.name} → ${nd > 1 ? `${nd} 天后` : '明天'}再复习`
  p.index += 1
  p.revealed = false
  if (p.index >= p.queue.length) p.session = 'done'
  const st = await getJSON('/review/stats').catch(() => null)
  if (st) p.stats = { ...p.stats, ...st }
  return d
}

export async function dropPreference(id) {
  await delJSON(`/preferences/${encodeURIComponent(id)}`)
  await refreshPanel('memory')
}

// 高敏感内容被闸门拦下后停在这里,用户点头才落库(见 foxclaw/core/sensitive_write.py)
export async function approveSensitiveWrite(id) {
  await postJSON(`/memory/pending/${encodeURIComponent(id)}/approve`, {})
  await refreshPanel('memory')
}

export async function rejectSensitiveWrite(id) {
  await postJSON(`/memory/pending/${encodeURIComponent(id)}/reject`, {})
  await refreshPanel('memory')
}

export async function openMdSkill(id) {
  const d = await getJSON(`/ahs/md-skills/${encodeURIComponent(id)}`)
  openDoc({
    id: `skill:${d.id}`,
    kind: 'text',
    lang: 'markdown',
    title: d.name || d.id,
    path: `skills/${d.id}/SKILL.md`,
    meta: `指令技能 · v${d.version || '—'} · trust ${d.trust || '—'}`,
    content: d.body || d.description || '(正文为空)',
  })
}

const KU_FIELDS = [
  ['statement', '陈述'],
  ['definition', '定义'],
  ['summary', '摘要'],
  ['description', '描述'],
  ['aliases', '别名'],
  ['verifiable', '可验证'],
  ['source', '来源'],
  ['source_type', '来源类型'],
  ['author', '作者'],
  ['year', '年份'],
  ['page', '页码'],
  ['quote', '原文引用'],
  ['supports', '支持'],
  ['contradicts', '矛盾'],
]

const kuVal = (v) => {
  if (Array.isArray(v)) return v.length ? v.join('、') : ''
  if (typeof v === 'boolean') return v ? '是' : '否'
  return v === 0 || v === '' || v == null ? '' : String(v)
}

export async function openKu(id) {
  const d = await getRaw(`/knowledge/ku/${encodeURIComponent(id)}`)
  const extra = d.extra || {}

  const rows = KU_FIELDS
    .map(([k, label]) => [label, kuVal(extra[k])])
    .filter(([, v]) => v)
  const body = rows.filter(([, v]) => v !== d.summary && v !== d.name)

  const parts = []
  if (body.length) parts.push(body.map(([k, v]) => `- **${k}**: ${v}`).join('\n'))
  if (extra.source_text) parts.push(`### 出处原文\n\n${extra.source_text}`)

  openDoc({
    id: `ku:${d.ku_id}`,
    kind: 'text',
    lang: 'markdown',
    title: d.name || d.ku_id,
    path: `knowledge/${d.ku_type}/${d.ku_id}`,
    meta: `${d.ku_type} · ${d.domain || '未分域'} · 置信度 ${Math.round((d.confidence || 0) * 100)}%`,
    content: parts.join('\n\n') || '这条知识单元没有附带正文,只有一个名称。',
  })
}

export async function openTokenReport() {
  const d = await getJSON('/tokens/report')
  openDoc({
    id: 'token-report',
    kind: 'code',
    lang: 'text',
    title: 'token-report',
    path: 'foxclaw/api/routes/system.py',
    meta: 'Token 消耗报告 · 实时生成',
    content: d.report || '(暂无报告)',
  })
}

const deskErr = (d) => (d && (d.reason || d.error)) || '桌面操控请求失败'

export async function desktopOpenLease(scope = 'full') {
  const p = panels.desktop
  const d = await desktopApi.openLease(scope)
  if (d?.ok) {
    p.lease = d.lease || d
    p.frame = null
    p.observe = null
    p.result = null
    p.pending = []
    p.error = ''
  } else {
    p.error = deskErr(d)
  }
  return d
}

export async function desktopRevokeLease() {
  const p = panels.desktop
  const id = p.lease?.lease_id || p.lease?.lease || ''
  if (!id) return { ok: true }
  const d = await desktopApi.revokeLease(id)
  p.lease = null
  p.frame = null
  p.pending = []
  p.result = null
  p.error = d?.ok === false ? deskErr(d) : ''
  return d
}

export async function desktopCaptureFrame(force = false) {
  const p = panels.desktop
  const leaseId = p.lease?.lease_id || p.lease?.lease || ''
  if (!leaseId) throw new Error('先开启观察租约')
  const d = await desktopApi.captureFrame(leaseId, force)
  if (d?.ok) {
    const pub = d.public || {}
    p.frame = {
      frame_id: d.frame_id || pub.frame_id || '',
      decision_id: pub.decision_id || '',
      change: d.change || null,
      wakeup: d.wakeup || null,
      public: pub,
    }
    p.error = ''
  } else {
    p.error = deskErr(d)
  }
  return d
}

export async function desktopObserve(source) {
  const p = panels.desktop
  const d = source === 'ocr' ? await desktopApi.ocr({ delta: true }) : await desktopApi.uitree({ delta: true })
  p.observe = { source, allowed: !!d?.ok, wrapped: d?.wrapped || '', reason: d?.reason || '' }
  if (!d?.ok) p.error = deskErr(d)
  return d
}

function collectPending(d) {
  const list = Array.isArray(d?.pending_actions) ? d.pending_actions : []
  return list.filter((a) => a && a.confirm_nonce).map((a, i) => ({
    id: `${a.decision_id || 'd'}-${i}`,
    action: a.action || '',
    args: a.args || {},
    confirm_nonce: a.confirm_nonce,
    expires_at: a.confirm_expires_at || 0,
    state: 'pending',
    result: '',
  }))
}

async function runCua(body, runner) {
  const p = panels.desktop
  const frameId = p.frame?.frame_id || ''
  if (!frameId) throw new Error('先采集授权帧')
  const d = await runner({ frame_id: frameId, decision_id: p.frame?.decision_id || '', ...body })
  p.result = d
  p.pending = collectPending(d)
  p.error = d?.ok === false && !p.pending.length ? deskErr(d) : ''
  const tk = await safe(desktopApi.takeover('status'))
  if (tk) p.takeover = tk
  return d
}

export const desktopRunInstant = (text, opts = {}) =>
  runCua({ text, ...opts }, desktopApi.cuaInstant)

export const desktopRunStream = (script, opts = {}) =>
  runCua({ script, ...opts }, desktopApi.cuaStream)

export const desktopRunPlan = (task, opts = {}) =>
  runCua({ task, ...opts }, desktopApi.cuaPlan)

export async function desktopConfirmPending(card) {
  const p = panels.desktop
  if (!card || card.state !== 'pending') return
  if (card.expires_at && Date.now() / 1000 > card.expires_at) {
    card.state = 'expired'
    card.result = '确认码已过期'
    return
  }
  card.state = 'running'
  try {
    const d = await desktopApi.act({
      action: card.action,
      args: card.args,
      confirmed: true,
      confirm_nonce: card.confirm_nonce,
    })
    card.confirm_nonce = ''
    const ok = d && d.ok !== false && !d.denied && !d.needs_confirmation
    card.state = ok ? 'done' : 'failed'
    card.result = ok ? '已执行' : (d?.reason || d?.error || '未通过执行边界')
  } catch (e) {
    card.confirm_nonce = ''
    card.state = 'failed'
    card.result = e.message || '执行失败'
  }
  const tk = await safe(desktopApi.takeover('status'))
  if (tk) p.takeover = tk
}

export function desktopRejectPending(card) {
  if (!card || card.state !== 'pending') return
  card.confirm_nonce = ''
  card.state = 'rejected'
  card.result = '已拒绝'
}

export async function desktopTakeover(action, extra = {}) {
  const p = panels.desktop
  const d = await desktopApi.takeover(action, extra)
  const tk = await safe(desktopApi.takeover('status'))
  if (tk) p.takeover = tk
  else if (d?.status) p.takeover = d.status
  p.error = d?.ok === false ? deskErr(d) : ''
  return d
}
