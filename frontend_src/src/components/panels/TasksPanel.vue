<script setup>
import { computed, onMounted } from 'vue'
import PanelBox from './PanelBox.vue'
import { panels, loadPanel, refreshPanel, openProcess, closeProcess } from '../../stores/panels.js'
import { fmtAgo, fmtTime, clip } from '../../lib/fmt.js'

const p = panels.tasks
onMounted(() => loadPanel('tasks'))

const ready = computed(() => p.state === 'ok' && Object.keys(p.sched).length > 0)
const byState = computed(() => p.procStats?.by_state || {})

const DETAIL_FIELDS = [
  ['任务', 'task'], ['状态', 'state'], ['代理', 'agent_id'], ['路由提示', 'route_hint'],
  ['状态轨迹', 'state_history'], ['失败原因', 'fail_reason'],
  ['创建', 'created_at'], ['更新', 'updated_at'],
]
const detailRows = computed(() => {
  const d = p.detail
  if (!d) return []
  return DETAIL_FIELDS
    .filter(([, k]) => d[k] !== null && d[k] !== undefined && d[k] !== '')
    .map(([label, k]) => [label, safeText(Array.isArray(d[k]) ? d[k].join(' → ')
      : (k === 'created_at' || k === 'updated_at') ? fmtTime(d[k]) : String(d[k]))])
})
const related = computed(() => {
  const d = p.detail
  if (!d) return []
  return (panels.activity.events || []).filter((e) => {
    const pl = e.payload || {}
    return pl.process_id === p.selected || pl.task_id === p.selected || (d.task && pl.task === d.task)
  }).slice(0, 12)
})
const auditRows = computed(() => p.audit && typeof p.audit === 'object'
  ? Object.entries(p.audit).filter(([k]) => k !== 'ok')
  : [])

function safeText(s) {
  return String(s || '')
    .replace(/(confirm_nonce|lease_token|api_key)\s*[:=]\s*\S+/gi, '$1=***')
    .replace(/sk-[A-Za-z0-9_-]{6,}/g, '***')
}
function evText(e) {
  const pl = e.payload || {}
  return safeText(pl.task || pl.reason || pl.phase || pl.status || pl.agent_id || e.topic || e.channel || '')
}
function chainLabel(k) {
  return k === 'governance' ? '治理链' : k === 'shared_write' ? '共享写链' : k
}
function chainText(v) {
  if (!v || typeof v !== 'object') return ''
  if (v.enabled === false || v.ok === null) return '未启用'
  return v.ok === false ? '异常' : `正常${v.chained ? ` · ${v.chained} 条` : ''}`
}
async function toggle(id) {
  if (p.selected === id) { closeProcess(); return }
  if (!panels.activity.events.length) loadPanel('activity').catch(() => {})
  await openProcess(id)
}

function stateTag(s) {
  return s === 'completed' ? 'green' : s === 'failed' ? 'red' : s === 'running' ? 'amber' : ''
}
const STATE_CN = {
  created: '已创建', queued: '排队中', scheduled: '已调度',
  running: '执行中', completed: '已完成', failed: '失败',
}
const cn = (s) => STATE_CN[s] || s
</script>

<template>
  <PanelBox
    title="任务"
    tag="Tasks"
    :state="p.state"
    :ready="ready"
    @refresh="refreshPanel('tasks')"
  >
    <div class="pn-kpi">
      <div><b>{{ p.sched.submitted ?? 0 }}</b><span>已提交</span></div>
      <div><b>{{ p.sched.running ?? 0 }}</b><span>执行中</span></div>
      <div><b>{{ p.sched.completed ?? 0 }}</b><span>已完成</span></div>
      <div><b>{{ p.sched.failed ?? 0 }}</b><span>失败</span></div>
      <div><b>{{ p.procStats?.active ?? 0 }}</b><span>活跃进程</span></div>
    </div>

    <div class="pn-sec">
      <div class="pn-h">进程生命周期 <em>{{ p.processes.length }}</em></div>
      <div v-if="!p.processes.length" class="pn-empty">
        还没有任务进程。任务是按「进程」记录的：提交后排入调度,执行完进入终态,
        每一步的 <code>state_history</code> 都能追溯。
      </div>
      <div
        v-for="r in p.processes" :key="r.process_id" class="pn-row click"
        :class="{ on: p.selected === r.process_id }"
        :title="p.selected === r.process_id ? '收起执行记录' : '查看执行记录'"
        @click="toggle(r.process_id)"
      >
        <span class="m">
          <b>{{ clip(r.task, 52) }}</b>
          <span class="s">
            {{ r.agent_id || '未分配' }}
            <template v-if="r.route_hint"> · {{ r.route_hint }}</template>
            · {{ (r.state_history || []).join(' → ') }}
          </span>
        </span>
        <span class="pn-tag" :class="stateTag(r.state)">{{ cn(r.state) }}</span>
        <span class="r">{{ fmtAgo(r.created_at) }}</span>
      </div>
    </div>

    <div v-if="p.selected" class="pn-sec">
      <div class="pn-h">
        执行记录审阅 <em>{{ clip(p.selected, 24) }}</em>
        <button class="rv-close" @click="closeProcess()">收起</button>
      </div>
      <div v-if="p.detailState === 'loading'" class="pn-empty">加载中…</div>
      <div v-else-if="!p.detail" class="pn-empty">该进程的执行记录不可用。</div>
      <template v-else>
        <div class="rv-grid">
          <div v-for="[label, val] in detailRows" :key="label" class="rv-row">
            <span class="k">{{ label }}</span>
            <span class="v">{{ clip(val, 180) }}</span>
          </div>
        </div>
        <div class="pn-h sub">关联事件 <em>{{ related.length }}</em></div>
        <div v-if="!related.length" class="pn-empty">暂无关联执行事件。</div>
        <div v-for="(e, i) in related" :key="i" class="pn-row static">
          <span class="m">
            <b>{{ clip(e.topic || e.channel || 'event', 36) }}</b>
            <span class="s">{{ clip(evText(e), 90) }}</span>
          </span>
          <span class="r">{{ fmtAgo(e.ts) }}</span>
        </div>
        <div v-if="auditRows.length" class="pn-h sub">审计链</div>
        <div v-if="auditRows.length" class="pn-chips">
          <span v-for="[k, v] in auditRows" :key="k" class="pn-chip">{{ chainLabel(k) }} {{ chainText(v) }}</span>
        </div>
      </template>
    </div>

    <div class="pn-sec">
      <div class="pn-h">按状态分布</div>
      <div v-if="!Object.keys(byState).length" class="pn-empty">暂时没有进程状态。</div>
      <div v-else class="pn-chips">
        <span v-for="(n, s) in byState" :key="s" class="pn-chip">{{ cn(s) }} {{ n }}</span>
      </div>
    </div>

    <div class="pn-note">
      并发峰值 {{ p.sched.peak_running ?? 0 }} / 上限
      {{ p.sched.max_concurrency ?? '未设' }}。
      数据来自 <code>/api/scheduler/stats</code> 与 <code>/api/processes</code>。
    </div>
  </PanelBox>
</template>

<style scoped>
.pn-row.click { cursor: pointer; }
.pn-row.click:hover { background: rgba(255, 255, 255, 0.72); }
.pn-row.click.on { background: rgba(26, 157, 95, 0.08); }
.rv-close {
  margin-left: auto; padding: 3px 9px; border-radius: var(--r-pill);
  font-size: 11px; color: var(--dim);
  background: rgba(255, 255, 255, 0.8); border: 1px solid var(--line);
}
.rv-close:hover { color: var(--green); }
.pn-h.sub { margin-top: 12px; font-size: 11px; }
.rv-grid { display: flex; flex-direction: column; gap: 4px; }
.rv-row { display: flex; gap: 10px; font-size: 12px; line-height: 1.6; }
.rv-row .k { flex: 0 0 64px; color: var(--dim); }
.rv-row .v { color: var(--ink); word-break: break-word; }
</style>
