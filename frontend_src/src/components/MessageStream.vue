<script setup>
import { nextTick, ref, watch } from 'vue'
import { chat, confirmAction, confirmDesktop, rejectAction, rejectDesktop, retry } from '../stores/chat.js'
import { mdToHTML } from '../lib/md.js'
import { t } from '../lib/i18n.js'

const box = ref(null)
let stick = true

function onScroll() {
  const el = box.value
  if (!el) return
  stick = el.scrollHeight - el.scrollTop - el.clientHeight < 80
}

watch(
  () =>
    chat.messages
      .map((m) => `${(m.content || '').length}:${(m.thinking || '').length}:${m.streaming ? 1 : 0}`)
      .join('|'),
  async () => {
    if (!stick) return
    await nextTick()
    const el = box.value
    if (el) el.scrollTop = el.scrollHeight
  }
)

function fmtTime(ts) {
  if (!ts) return ''
  return new Date(ts).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false })
}

function isUrl(x) {
  return /^https?:\/\//i.test((x && x.ref) || '')
}

function stepText(s) {
  if (typeof s === 'string') return s
  return s.desc || s.task || s.label || JSON.stringify(s)
}

const SRC_KEY = {
  memory: 'msg.srcMemory',
  knowledge: 'msg.srcKnowledge',
  web: 'msg.srcWeb',
  agent: 'msg.srcAgent',
}
function srcLabel(s) {
  return (s && SRC_KEY[s] ? t(SRC_KEY[s]) : s) || t('msg.srcEvidence')
}

const STATUS_KEY = {
  COMPLETED: 'completed', PARTIAL: 'partial', FAILED: 'failed',
  INTERRUPTED: 'interrupted', BLOCKED: 'blocked',
}
function statusKey(s) { return STATUS_KEY[s] || 'idle' }
function statusLabel(s) { return s ? t('msg.status.' + s) : '' }

const VERIFY_KEY = { verified: 'verified', unverified: 'unverified', failed: 'failed' }
function verifyKey(s) { return VERIFY_KEY[s] || 'unverified' }
function verifyLabel(s) { return s ? t('msg.verify.' + s) : '' }

const GATE_KEY = { PASS: 'PASS', FAIL: 'FAIL', UNKNOWN: 'UNKNOWN' }
function gateLabel(s) { return GATE_KEY[s] ? t('msg.gate.' + s) : (s || '') }

const TRACE_STAGE = { requested: 1, executed: 1, succeeded: 1, rejected: 1, failed: 1 }
function traceLabel(s) {
  return TRACE_STAGE[s] ? t('msg.traceStage.' + s) : (s || '')
}

const copiedKey = ref(-1)
let copyTimer = 0

async function copy(m, i) {
  const text = m.content || ''
  try {
    await navigator.clipboard.writeText(text)
  } catch {
    const ta = document.createElement('textarea')
    ta.value = text
    ta.style.position = 'fixed'
    ta.style.opacity = '0'
    document.body.appendChild(ta)
    ta.select()
    try {
      document.execCommand('copy')
    } catch {
    }
    ta.remove()
  }
  copiedKey.value = i
  clearTimeout(copyTimer)
  copyTimer = setTimeout(() => (copiedKey.value = -1), 1600)
}

function canRetry(i) {
  return i === chat.messages.length - 1
}
</script>

<template>
  <div ref="box" class="ms scroll" @scroll="onScroll">
    <div class="ms-in">
      <article v-for="(m, i) in chat.messages" :key="i" class="msg" :class="m.role">
        <div v-if="m.role === 'user'" class="u-body">
          <div v-if="m.attachments && m.attachments.length" class="u-atts">
            <span v-for="(a, j) in m.attachments" :key="j" class="u-att">{{ a.name }}</span>
          </div>
          <p class="u-text">{{ m.content }}</p>
          <div class="u-time">{{ fmtTime(m.ts) }}</div>
        </div>

        <div v-else class="a-body">
          <div class="a-head">
            <span class="avatar" :class="{ live: m.streaming }" />
            <span class="who">{{ t('msg.supervisor') }}</span>
            <span v-if="m.stage" class="stage">◌ {{ m.stage }}</span>
            <span v-if="m.streaming" class="live-tag">{{ t('msg.generating') }}</span>
            <span class="a-time">{{ fmtTime(m.ts) }}</span>
          </div>

          <div v-if="m.task_status || m.verification" class="delivery">
            <span v-if="m.task_status" class="d-status" :class="statusKey(m.task_status)">
              {{ statusLabel(m.task_status) }}
            </span>
            <span v-if="m.verification" class="d-meta">
              {{ t('msg.toolCalls', { n: m.verification.tool_calls || 0 }) }}
              · {{ t('msg.verifiedCount', { n: m.verification.verified || 0 }) }}
              · {{ t('msg.unverifiedCount', { n: m.verification.unverified || 0 }) }}
              · {{ t('msg.failedCount', { n: m.verification.failed || 0 }) }}
            </span>
            <span v-if="m.verification && m.verification.status" class="d-verify"
                  :class="verifyKey(m.verification.status)">
              {{ verifyLabel(m.verification.status) }}
            </span>
          </div>
          <div v-if="m.finish_gate && m.finish_gate.status !== 'PASS'" class="gate">
            <b>{{ gateLabel(m.finish_gate.status) }}</b>
            <span v-for="(f, k) in m.finish_gate.failures" :key="k">
              {{ f.reason || f.ref }}
            </span>
          </div>

          <details v-if="m.thinking" class="fold think">
            <summary>{{ t('msg.reasoning') }} <em>{{ t('msg.chars', { n: m.thinking.length }) }}</em></summary>
            <pre class="fold-body">{{ m.thinking }}</pre>
          </details>

          <details v-if="m.plan && (m.plan.steps || []).length" class="fold plan" open>
            <summary>
              {{ t('msg.plan') }} <em>{{ t('msg.steps', { n: m.plan.steps.length }) }} · {{ m.plan.flow || 'single' }}</em>
            </summary>
            <ol class="fold-body">
              <li v-for="(s, k) in m.plan.steps" :key="k">{{ stepText(s) }}</li>
            </ol>
          </details>

          <div v-if="m.search" class="sres">
            <div class="sres-h">
              <span class="sroute">{{ m.search.route }}</span>
              <span>{{ t('msg.confidence', { n: Math.round((m.search.confidence || 0) * 100) }) }}</span>
              <span>{{ t('msg.iterations', { n: m.search.iterations }) }}</span>
            </div>
            <div v-for="(n, k) in m.search.nodes" :key="k" class="srow">
              <span class="ssrc" :class="n.source">{{ srcLabel(n.source) }}</span>
              <p>{{ n.fact }}</p>
              <em>{{ Math.round((n.confidence || 0) * 100) }}</em>
            </div>
          </div>

          <div
            v-if="m.content"
            class="a-text"
            :class="{ streaming: m.streaming }"
            v-html="mdToHTML(m.content)"
          />
          <p v-else-if="m.streaming" class="a-text waiting"><span class="dots">···</span></p>

          <div v-if="m.notice" class="notice">{{ m.notice }}</div>

          <div v-if="m.pending" class="confirm-card" role="alertdialog" aria-live="assertive">
            <div class="c-head">
              <span class="c-badge">⚠</span>
              <b class="c-title">{{ t('msg.confirmTitle') }}</b>
            </div>
            <p class="c-msg">{{ m.pending.message }}</p>
            <div class="c-acts">
              <button class="c-ok" @click="confirmAction(m)">{{ t('msg.confirmOk') }}</button>
              <button class="c-no" @click="rejectAction(m)">{{ t('msg.confirmNo') }}</button>
            </div>
          </div>

          <div v-for="c in (m.deskPending || [])" :key="c.id"
               class="confirm-card desk-card" :class="['st-' + c.state, { crit: c.critical }]"
               role="alertdialog" aria-live="assertive">
            <div class="c-head">
              <span class="c-badge">{{ c.critical ? '!' : '⚠' }}</span>
              <b class="c-title">{{ t('desk.title') }}</b>
              <code class="d-act">{{ c.action }}</code>
            </div>
            <pre class="d-args">{{ JSON.stringify(c.args, null, 2) }}</pre>
            <p v-if="c.message" class="c-msg">{{ c.message }}</p>
            <p class="d-hint">{{ t('desk.hint') }}</p>
            <div v-if="c.state === 'pending' || c.state === 'running'" class="c-acts">
              <button class="c-ok" :disabled="c.state === 'running'" @click="confirmDesktop(c)">
                {{ c.state === 'running' ? t('desk.running') : t('desk.ok') }}
              </button>
              <button class="c-no" :disabled="c.state === 'running'" @click="rejectDesktop(c)">
                {{ t('msg.confirmNo') }}
              </button>
            </div>
            <p v-else class="d-res">
              <b>{{ t('desk.st.' + c.state) }}</b>
              <span v-if="c.result"> · {{ c.result }}</span>
            </p>
          </div>

          <div v-if="m.error" class="err">✕ {{ m.error }}</div>

          <details v-if="m.tool_trace && m.tool_trace.length" class="fold trace">
            <summary>{{ t('msg.trace') }} <em>{{ t('msg.items', { n: m.tool_trace.length }) }}</em></summary>
            <div class="fold-body">
              <div v-for="(s, k) in m.tool_trace" :key="k" class="tr-row">
                <span class="tr-stage">{{ traceLabel(s.stage) }}</span>
                <template v-if="s.steps && s.steps.length">
                  <span v-for="(st, j) in s.steps" :key="j" class="tr-step">
                    {{ st.tool || st.stage || t('msg.tool') }}
                    <em v-if="st.verified">{{ st.verified }}</em>
                  </span>
                </template>
                <span v-else-if="s.tool || s.error" class="tr-step">{{ s.tool || s.error }}</span>
              </div>
            </div>
          </details>

          <details v-if="m.evidence && m.evidence.length" class="fold ev">
            <summary>{{ t('msg.evidence') }} <em>{{ t('msg.items', { n: m.evidence.length }) }}</em></summary>
            <div class="fold-body">
              <div v-for="(e, k) in m.evidence" :key="k" class="ev-row">
                <span class="ev-dot" :class="e.status || 'unverified'" />
                <b>{{ e.tool || e.kind || t('msg.tool') }}</b>
                <span class="ev-st">{{ e.status || e.reason || '' }}</span>
                <template v-for="(x, y) in e.evidence || []" :key="y">
                  <a v-if="isUrl(x)" class="ev-link" :href="x.ref" target="_blank" rel="noreferrer">
                    {{ x.label || x.ref }}
                  </a>
                  <span v-else class="ev-file">{{ x.label || x.ref }}</span>
                </template>
              </div>
            </div>
          </details>

          <div v-if="!m.streaming && (m.content || m.error)" class="a-acts">
            <button v-if="m.content" class="mini" @click="copy(m, i)">
              {{ copiedKey === i ? t('msg.copied') : t('msg.copy') }}
            </button>
            <button v-if="canRetry(i)" class="mini" @click="retry(m)">{{ t('msg.retry') }}</button>
          </div>
        </div>
      </article>
    </div>
  </div>
</template>

<style scoped>
.ms { flex: 1; min-height: 0; overflow-y: auto; }
.ms-in {
  max-width: 780px; margin: 0 auto;
  padding: 18px 22px 26px;
  display: flex; flex-direction: column; gap: 20px;
}

.msg.user { display: flex; justify-content: flex-end; }
.u-body { max-width: 78%; display: flex; flex-direction: column; align-items: flex-end; gap: 5px; }
.u-atts { display: flex; gap: 5px; flex-wrap: wrap; justify-content: flex-end; }
.u-att {
  font-size: 11.5px; padding: 3px 9px; border-radius: var(--r-pill);
  color: var(--ink); background: rgba(255, 255, 255, 0.9); border: 1px solid var(--line);
}
.u-text {
  padding: 9px 14px; border-radius: 14px 14px 4px 14px;
  font-size: 13.5px; line-height: 1.65; color: var(--ink);
  background: linear-gradient(180deg, #ffffff, #f2f8ee);
  border: 1px solid var(--line-soft);
  box-shadow: 0 1px 2px rgba(23, 32, 26, 0.05);
  white-space: pre-wrap; word-break: break-word;
}
.u-time { font-size: 11px; color: var(--faint); font-family: var(--mono); }

.a-body { display: flex; flex-direction: column; gap: 9px; }
.a-head { display: flex; align-items: center; gap: 7px; font-size: 11.5px; color: var(--dim); }
.avatar {
  width: 7px; height: 7px; border-radius: 50%;
  background: var(--green); box-shadow: 0 0 6px rgba(26, 157, 95, 0.5);
}
.avatar.live { animation: pulse 1.1s ease-in-out infinite; }
@keyframes pulse { 50% { opacity: 0.35; transform: scale(0.8); } }
.who { font-weight: 700; color: var(--ink); }
.a-head .stage {
  padding: 2px 8px; border-radius: var(--r-pill);
  background: rgba(26, 157, 95, 0.12); color: var(--green);
  font-family: var(--mono); font-size: 10.5px; font-weight: 600;
}
.a-head .live-tag { color: var(--green); font-size: 10.5px; font-weight: 600; }
.a-time { margin-left: auto; font-family: var(--mono); }

.a-text {
  font-size: 13.5px; line-height: 1.8; color: var(--ink);
  word-break: break-word;
  white-space: pre-wrap;
}
.a-text :deep(pre),
.a-text :deep(pre code) { white-space: pre; }
.a-text.waiting { color: var(--faint); }

.a-text :deep(p) { margin: 0 0 8px; }
.a-text :deep(p:last-child) { margin-bottom: 0; }
.a-text :deep(h2),
.a-text :deep(h3),
.a-text :deep(h4),
.a-text :deep(h5) {
  font-family: var(--serif); color: var(--ink);
  line-height: 1.5; margin: 14px 0 6px;
}
.a-text :deep(h2) { font-size: 16.5px; font-weight: 650; }
.a-text :deep(h3) { font-size: 15px; font-weight: 650; }
.a-text :deep(h4),
.a-text :deep(h5) { font-size: 13.5px; font-weight: 650; }
.a-text :deep(ul),
.a-text :deep(ol) { margin: 0 0 8px; padding-left: 20px; }
.a-text :deep(li) { margin-bottom: 3px; }
.a-text :deep(li::marker) { color: var(--faint); }
.a-text :deep(blockquote) {
  margin: 0 0 8px; padding: 3px 10px;
  border-left: 2px solid var(--line);
  color: var(--dim);
}
.a-text :deep(hr) { margin: 12px 0; border: 0; border-top: 1px solid var(--line-soft); }
.a-text :deep(strong) { font-weight: 650; color: var(--ink); }
.a-text :deep(del) { color: var(--faint); }
.a-text :deep(code) {
  font-family: var(--mono); font-size: 12px;
  padding: 1px 5px; border-radius: 4px;
  background: rgba(26, 157, 95, 0.09); color: var(--green);
  white-space: pre-wrap;
}
.a-text :deep(pre) {
  margin: 8px 0; padding: 10px 12px;
  background: #17211c; border-radius: var(--r-sm);
  overflow-x: auto;
}
.a-text :deep(pre code) {
  padding: 0; background: none;
  color: #dfe9e2; font-size: 12px; line-height: 1.7;
  white-space: pre;
}
.a-text :deep(table) {
  display: block; overflow-x: auto;
  border-collapse: collapse; margin: 8px 0;
  font-size: 12.5px;
}
.a-text :deep(th),
.a-text :deep(td) {
  padding: 4px 9px; border-bottom: 1px solid var(--line-soft);
  text-align: left; vertical-align: top;
}
.a-text :deep(th) { color: var(--dim); font-size: 11.5px; }
.a-text :deep(a) { color: var(--green); border-bottom: 1px solid rgba(26, 157, 95, 0.3); }

.a-text.streaming > :last-child::after {
  content: '';
  display: inline-block; width: 6px; height: 13px; margin-left: 3px;
  vertical-align: -2px; background: var(--green);
  animation: blink 1s step-end infinite;
}

@keyframes blink { 50% { opacity: 0; } }
.dots { animation: blink 1.2s step-end infinite; letter-spacing: 2px; }

.fold {
  border-radius: var(--r-sm);
  background: rgba(241, 244, 239, 0.7);
  border: 1px solid var(--line-soft);
  overflow: hidden;
}
.fold summary {
  display: flex; align-items: center; gap: 7px;
  padding: 7px 11px; cursor: pointer;
  font-size: 12px; font-weight: 600; color: var(--ink);
  list-style: none;
}
.fold summary::-webkit-details-marker { display: none; }
.fold summary::before { content: '▸'; font-size: 10px; color: var(--dim); }
.fold[open] summary::before { content: '▾'; }
.fold summary em { font-style: normal; font-family: var(--mono); font-size: 10.5px; color: var(--dim); }
.fold-body {
  margin: 0; padding: 2px 12px 10px;
  font-size: 11.5px; line-height: 1.7; color: var(--dim);
  white-space: pre-wrap; word-break: break-word;
  max-height: 280px; overflow-y: auto;
}
.fold-body ol { margin: 0; padding-left: 18px; }
.fold.think .fold-body { font-family: var(--mono); font-size: 11px; }
.fold.ev .fold-body { padding-bottom: 8px; }

.ev-row { display: flex; align-items: baseline; gap: 7px; padding: 3px 0; flex-wrap: wrap; }
.ev-row b { font-size: 12px; font-weight: 700; color: var(--ink); }
.ev-st { font-family: var(--mono); font-size: 10.5px; color: var(--dim); }
.ev-dot { width: 5px; height: 5px; border-radius: 50%; background: var(--amber); flex-shrink: 0; }
.ev-dot.verified { background: var(--green); }
.ev-dot.failed { background: var(--red); }
.ev-link, .ev-file { font-size: 11.5px; color: var(--accent); text-decoration: none; }
.ev-file { color: var(--dim); }
.ev-link:hover { text-decoration: underline; }

.delivery {
  display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
  padding: 5px 9px; border-radius: var(--r-sm);
  background: rgba(255, 255, 255, 0.7); border: 1px solid var(--line-soft);
}
.d-status {
  font-size: 11px; font-weight: 700; padding: 2px 8px;
  border-radius: var(--r-pill); color: var(--green);
  background: rgba(26, 157, 95, 0.12);
}
.d-status.partial { color: var(--amber); background: rgba(200, 140, 40, 0.12); }
.d-status.failed, .d-status.blocked { color: var(--red); background: rgba(229, 72, 77, 0.12); }
.d-status.interrupted { color: var(--dim); background: var(--surface-2); }
.d-meta { font-family: var(--mono); font-size: 10.5px; color: var(--dim); }
.d-verify {
  margin-left: auto; font-size: 10.5px; font-weight: 600;
  padding: 2px 7px; border-radius: var(--r-pill);
  color: var(--amber); background: rgba(200, 140, 40, 0.1);
}
.d-verify.verified { color: var(--green); background: rgba(26, 157, 95, 0.12); }
.d-verify.failed { color: var(--red); background: rgba(229, 72, 77, 0.12); }

.gate {
  display: flex; gap: 8px; flex-wrap: wrap; align-items: baseline;
  padding: 5px 9px; border-radius: var(--r-sm);
  font-size: 11px; color: var(--red);
  background: rgba(229, 72, 77, 0.08); border: 1px solid rgba(229, 72, 77, 0.18);
}
.gate b { font-weight: 700; }
.gate span { color: var(--dim); }

.fold.trace .fold-body { display: flex; flex-direction: column; gap: 3px; }
.tr-row { display: flex; gap: 7px; flex-wrap: wrap; align-items: baseline; }
.tr-stage {
  flex-shrink: 0; min-width: 28px; font-family: var(--mono);
  font-size: 10.5px; color: var(--dim);
}
.tr-step {
  font-size: 11.5px; color: var(--ink);
  padding: 1px 6px; border-radius: 4px; background: var(--surface-2);
}
.tr-step em { font-style: normal; font-family: var(--mono); font-size: 10px; color: var(--dim); }

.sres {
  border-radius: var(--r-sm);
  background: rgba(255, 255, 255, 0.75);
  border: 1px solid var(--line-soft);
  overflow: hidden;
}
.sres-h {
  display: flex; align-items: center; gap: 10px;
  padding: 7px 11px;
  border-bottom: 1px solid var(--line-soft);
  font-size: 10.5px; color: var(--dim); font-family: var(--mono);
}
.sres-h .sroute {
  padding: 2px 7px; border-radius: var(--r-pill);
  color: var(--green); background: rgba(26, 157, 95, 0.12);
  font-weight: 700;
}
.srow {
  display: flex; align-items: baseline; gap: 8px;
  padding: 6px 10px;
  border-bottom: 1px solid rgba(23, 32, 26, 0.04);
}
.srow:last-child { border-bottom: 0; }
.ssrc {
  flex-shrink: 0; font-size: 10.5px; font-weight: 600; padding: 2px 6px; border-radius: 4px;
  color: var(--dim); background: var(--surface-2);
}
.ssrc.knowledge { color: var(--green); background: rgba(26, 157, 95, 0.12); }
.ssrc.web { color: var(--accent); background: rgba(10, 132, 255, 0.12); }
.srow p {
  flex: 1; min-width: 0;
  font-size: 12px; line-height: 1.6; color: var(--ink);
  word-break: break-word;
}
.srow em { font-style: normal; font-family: var(--mono); font-size: 10.5px; color: var(--dim); }

.notice {
  padding: 6px 10px; border-radius: var(--r-sm);
  font-size: 11.5px; color: var(--amber);
  background: rgba(200, 140, 40, 0.09);
}

/* 高危操作审批卡:只有 critical(send/pay/destructive)待确认才出现 */
.confirm-card {
  border-radius: var(--r-sm);
  border: 1px solid rgba(200, 140, 40, 0.35);
  background: rgba(255, 251, 243, 0.95);
  padding: 11px 13px;
  display: flex; flex-direction: column; gap: 8px;
}
.c-head { display: flex; align-items: center; gap: 7px; }
.c-badge {
  flex-shrink: 0; width: 20px; height: 20px; border-radius: 50%;
  display: flex; align-items: center; justify-content: center;
  font-size: 11px; color: #fff; background: var(--amber);
}
.c-title { font-size: 12.5px; color: var(--ink); }
.c-msg {
  margin: 0; font-size: 12px; line-height: 1.65; color: var(--dim);
  word-break: break-word; white-space: pre-wrap;
}
.c-acts { display: flex; gap: 8px; }
.c-ok, .c-no {
  font-size: 12px; font-weight: 650; padding: 6px 16px;
  border-radius: var(--r-pill); cursor: pointer;
  transition: filter 0.13s, background 0.13s;
}
.c-ok { color: #fff; background: var(--amber); border: 1px solid var(--amber); }
.c-ok:hover { filter: brightness(1.08); }
.c-no {
  color: var(--dim); background: transparent;
  border: 1px solid var(--line);
}
.c-no:hover { color: var(--red); border-color: rgba(229, 72, 77, 0.4); }

/* 桌面写操作确认卡:动作与参数原样展示,用户看清楚再点 */
.desk-card.crit { border-color: rgba(229, 72, 77, 0.45); }
.desk-card.crit .c-badge { background: var(--red); }
.d-act { font-size: 11.5px; padding: 1px 7px; border-radius: 6px; background: rgba(0, 0, 0, 0.05); }
.d-args {
  margin: 0; max-height: 180px; overflow: auto;
  font-size: 11.5px; line-height: 1.5; padding: 7px 9px;
  border-radius: 6px; background: rgba(0, 0, 0, 0.04);
  white-space: pre-wrap; word-break: break-all;
}
.d-hint { margin: 0; font-size: 11px; color: var(--dim); }
.d-res { margin: 0; font-size: 12px; color: var(--dim); white-space: pre-wrap; word-break: break-word; }
.st-done .d-res b { color: var(--green, #2f9e5b); }
.st-failed .d-res b, .st-expired .d-res b { color: var(--red); }
.c-ok:disabled, .c-no:disabled { opacity: 0.55; cursor: default; }

.a-acts { display: flex; gap: 6px; opacity: 0; transition: opacity 0.13s; }
.msg:hover .a-acts,
.a-acts:focus-within { opacity: 1; }
.mini {
  font-size: 11.5px; padding: 3px 10px;
  border-radius: var(--r-pill);
  color: var(--dim); background: rgba(255, 255, 255, 0.86);
  border: 1px solid var(--line);
  transition: color 0.13s, border-color 0.13s, background 0.13s;
}
.mini:hover {
  color: var(--green); background: #fff;
  border-color: rgba(26, 157, 95, 0.35);
}

@media (hover: none) {
  .a-acts { opacity: 1; }
}
.err {
  padding: 7px 10px; border-radius: var(--r-sm);
  font-size: 11.5px; color: var(--red);
  background: rgba(229, 72, 77, 0.07);
  border: 1px solid rgba(229, 72, 77, 0.16);
  white-space: pre-wrap;
}
</style>
