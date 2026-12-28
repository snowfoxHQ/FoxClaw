import { reactive } from 'vue'
import { getJSON } from '../api.js'
import { t } from '../lib/i18n.js'

export const state = reactive({
  sessions: [],
  sessionsState: 'idle', // idle | loading | error
  sessionId: null,

  module: 'overview',
  doc: null, // { id, title, kind:'text'|'code', lang, path, content, meta }

  railOpen: true,
  railMode: 'progress', // 'progress' | 'context'

  officeStats: { waypoints: 0, conflicts: 0, alerts: 0, active: 0, total: 0 },
  inboxCount: 0,
})

export const MODULES = [
  { id: 'overview', label: '概览', tag: 'Overview', group: '', groupKey: '' },
  { id: 'inbox', label: '待确认', tag: 'Inbox', group: '工作台', groupKey: 'group.workspace', icon: 'inbox' },
  { id: 'activity', label: '活动', tag: 'Activity', group: '工作台', groupKey: 'group.workspace' },
  { id: 'tasks', label: '定时任务', tag: 'Tasks', group: '工作台', groupKey: 'group.workspace', icon: 'clock' },
  { id: 'agents', label: '代理', tag: 'Agents', group: '工作台', groupKey: 'group.workspace', icon: 'bot', beta: true },
  { id: 'proactive', label: '主动调度·Goal', tag: 'Proactive', group: '工作台', groupKey: 'group.workspace', icon: 'pulse' },
  { id: 'tools', label: '技能·连接器', tag: 'Tools', group: '能力', groupKey: 'group.capability', icon: 'plug', quick: ['skillproof'] },
  { id: 'usage', label: '使用情况', tag: 'Usage', group: '能力', groupKey: 'group.capability' },
  { id: 'skillproof', label: '技能存证', tag: 'Skill Proof', group: '能力', groupKey: 'group.capability', icon: 'seal' },
  { id: 'knowledge', label: '学习库', tag: 'Knowledge', group: '知识', groupKey: 'group.knowledge', icon: 'book', quick: ['review', 'memory', 'sovereignty'] },
  { id: 'review', label: '复习', tag: 'Review', group: '知识', groupKey: 'group.knowledge', icon: 'review' },
  { id: 'memory', label: '记忆中心', tag: 'Memory', group: '知识', groupKey: 'group.knowledge', icon: 'memory' },
  { id: 'sovereignty', label: '记忆主权', tag: 'Sovereignty', group: '知识', groupKey: 'group.knowledge', icon: 'shield' },
  { id: 'assist', label: '主动协助', tag: 'Assist', group: '运行治理', groupKey: 'group.governance', icon: 'spark' },
  { id: 'edge', label: '端云决策', tag: 'Edge·Cloud', group: '运行治理', groupKey: 'group.governance', icon: 'cloud' },
  { id: 'cualive', label: '桌面实时', tag: 'CUA Live', group: '运行治理', groupKey: 'group.governance', icon: 'pulse' },
  { id: 'settings', label: '设置', tag: 'Settings', group: '系统', groupKey: 'group.system', icon: 'gear' },
]

export const RAIL = ['inbox', 'knowledge', 'proactive', 'tools', 'edge']

// 设置是侧栏底部的固定入口,不参与主导航与「更多」弹层
export const PINNED = ['settings']

export const railItems = () => RAIL.map((id) => MODULES.find((m) => m.id === id)).filter(Boolean)
export const moreItems = () => MODULES.filter((m) => !RAIL.includes(m.id) && !PINNED.includes(m.id))

export const moduleLabel = (id) => (MODULES.some((m) => m.id === id) ? t(`nav.${id}`) : id)
export const groupLabel = (key) => (key ? t(key) : '')
export const moduleIcon = (id) => MODULES.find((m) => m.id === id)?.icon ?? 'dot'

export async function loadSessions() {
  state.sessionsState = 'loading'
  try {
    const d = await getJSON('/sessions?limit=50')
    state.sessions = d.sessions || []
    state.sessionsState = 'ok'
  } catch {
    state.sessions = []
    state.sessionsState = 'error'
  }
}

export function openSession(s) {
  state.sessionId = s.id
  state.doc = null
  state.railMode = 'progress'
}

export async function loadProgress() {

  const [sit, proc] = await Promise.all([
    getJSON('/orchestration/situation').catch(() => null),
    getJSON('/processes?limit=5').catch(() => null),
  ])
  state.officeStats = {
    waypoints: sit?.itinerary?.waypoints ?? 0,
    conflicts: sit?.itinerary?.conflicts ?? 0,
    alerts: (sit?.alerts || []).length,
    active: proc?.stats?.active ?? 0,
    total: proc?.stats?.total ?? 0,
  }
}

export function setModule(id) {
  state.module = id
  state.doc = null
}

export function openDoc(doc) {
  state.doc = doc
  state.railMode = 'context'
  state.railOpen = true
}

export function closeDoc() {
  state.doc = null
  state.railMode = 'progress'
}
