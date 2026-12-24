<script setup>
import { computed, onMounted, ref } from 'vue'
import PanelBox from './PanelBox.vue'
import {
  panels, loadPanel, refreshPanel, desktopOpenLease, desktopRevokeLease,
  desktopCaptureFrame, desktopObserve, desktopRunInstant, desktopRunStream,
  desktopRunPlan, desktopConfirmPending, desktopRejectPending, desktopTakeover,
} from '../../stores/panels.js'

const p = panels.desktop
const busy = ref('')
const err = ref('')
const mode = ref('dry_run')
const instant = ref('')
const script = ref('')
const showScript = ref(false)
const planTask = ref('')
const showPlan = ref(false)

const leaseId = computed(() => p.lease?.lease_id || p.lease?.lease || '')
const frameId = computed(() => p.frame?.frame_id || '')
const cancelled = computed(() => !!p.takeover?.cancelled)

onMounted(() => loadPanel('desktop'))

async function run(fn, key) {
  if (busy.value) return
  busy.value = key
  err.value = ''
  try { await fn() } catch (e) { err.value = e.message || String(e) }
  finally { busy.value = '' }
}

const openLease = () => run(() => desktopOpenLease('full'), 'lease')
const revokeLease = () => run(() => desktopRevokeLease(), 'lease')
const capture = () => run(() => desktopCaptureFrame(false), 'frame')
const observe = (src) => run(() => desktopObserve(src), 'observe')
const sendInstant = () => run(async () => {
  const text = instant.value.trim()
  if (!text) return
  await desktopRunInstant(text, { mode: mode.value })
  instant.value = ''
}, 'instant')
const sendStream = () => run(async () => {
  const s = script.value.trim()
  if (!s) return
  await desktopRunStream(s, { lease_id: leaseId.value, mode: mode.value })
}, 'stream')
const sendPlan = () => run(async () => {
  const task = planTask.value.trim()
  if (!task) return
  await desktopRunPlan(task, { mode: mode.value })
}, 'plan')
const takeover = () => run(() => desktopTakeover('cancel', { reason: 'panel' }), 'takeover')
const resume = () => {
  if (!confirm('确认恢复计算机操控？未执行的命令不会自动续跑。')) return
  return run(() => desktopTakeover('resume', { confirmed: true }), 'takeover')
}
const pretty = (o) => {
  if (o == null) return ''
  try { return JSON.stringify(o, null, 2) } catch { return String(o) }
}
const summary = (o) => {
  if (!o || typeof o !== 'object') return pretty(o)
  const { pending_actions, confirm_nonce, ...rest } = o
  return pretty(rest)
}
</script>

<template>
  <PanelBox
    title="电脑操控"
    tag="Computer"
    :state="p.state"
    :ready="!!p.status"
    @refresh="refreshPanel('desktop')"
  >
    <div class="pn-kpi">
      <div><b>{{ p.status?.available ? '可用' : '不可用' }}</b><span>桌面能力</span></div>
      <div><b>{{ leaseId ? '已开启' : '未开启' }}</b><span>观察租约</span></div>
      <div><b>{{ frameId ? '已授权' : '无' }}</b><span>当前帧</span></div>
      <div><b :class="cancelled ? 'bad' : ''">{{ cancelled ? '接管中' : '正常' }}</b><span>用户接管</span></div>
    </div>

    <div class="pn-sec">
      <div class="pn-h">用户接管 / 急停</div>
      <div class="dk-bar">
        <button class="dk-btn danger" :disabled="busy" @click="takeover">
          {{ busy === 'takeover' ? '处理中…' : '急停 / 接管' }}
        </button>
        <button v-if="cancelled" class="dk-btn warn" :disabled="busy" @click="resume">
          显式确认恢复
        </button>
        <span class="dk-tip">
          {{ cancelled ? `已暂停:${p.takeover?.reason || '用户接管'}` : '接管后不会自动续跑剩余命令' }}
        </span>
      </div>
    </div>

    <div class="pn-sec">
      <div class="pn-h">观察流 <em>只回元数据,不含画面</em></div>
      <div class="dk-bar">
        <button v-if="!leaseId" class="dk-btn" :disabled="busy" @click="openLease">
          {{ busy === 'lease' ? '开启中…' : '开启观察租约' }}
        </button>
        <button v-else class="dk-btn" :disabled="busy" @click="revokeLease">
          释放租约
        </button>
        <button class="dk-btn" :disabled="!leaseId || busy" @click="capture">
          {{ busy === 'frame' ? '采集中…' : '采集授权帧' }}
        </button>
        <button class="dk-btn" :disabled="busy" @click="observe('uia')">读控件增量</button>
        <button class="dk-btn" :disabled="busy" @click="observe('ocr')">读文字增量</button>
      </div>
      <div v-if="leaseId || frameId" class="dk-meta">
        <div v-if="leaseId">租约 <code>{{ leaseId }}</code></div>
        <div v-if="frameId">帧 <code>{{ frameId }}</code></div>
        <div v-if="p.frame?.change">变化门控 <code>{{ p.frame.change.event || p.frame.change.status || 'changed' }}</code></div>
        <div v-if="p.frame?.wakeup">唤醒 <code>{{ p.frame.wakeup.status || 'wakeup' }}</code></div>
      </div>
      <div v-if="p.observe" class="dk-res">
        <div class="dk-h">{{ p.observe.source === 'ocr' ? 'OCR 增量' : '控件树增量' }} · {{ p.observe.allowed ? '已放行' : '未放行' }}</div>
        <pre v-if="p.observe.wrapped">{{ p.observe.wrapped }}</pre>
        <div v-else-if="p.observe.reason" class="dk-bad">{{ p.observe.reason }}</div>
      </div>
    </div>

    <div class="pn-sec">
      <div class="pn-h">受控执行 <em>逐条仍走执行边界</em></div>
      <label class="dk-f">
        <span>运行模式</span>
        <select v-model="mode">
          <option value="dry_run">dry_run · 试运行,不落真实动作</option>
          <option value="background">background · 后台,不抢焦点</option>
          <option value="guide">guide · 仅只读</option>
          <option value="drive">drive · 真实驱动</option>
        </select>
      </label>
      <label class="dk-f">
        <span>即时指令(本地命中才执行,不猜测)</span>
        <div class="dk-bar">
          <input v-model="instant" placeholder="例如:下一页 / 向下滚动 2" spellcheck="false" />
          <button class="dk-btn go" :disabled="!frameId || !instant.trim() || busy" @click="sendInstant">
            {{ busy === 'instant' ? '提交中…' : '执行' }}
          </button>
        </div>
      </label>
      <div class="dk-bar">
        <button class="dk-btn" @click="showScript = !showScript">
          {{ showScript ? '收起命令脚本' : '+ 一行一条命令脚本' }}
        </button>
        <span class="dk-tip">{{ frameId ? `绑定帧 ${frameId}` : '需先采集授权帧' }}</span>
      </div>
      <div v-if="showScript" class="dk-script">
        <textarea
          v-model="script"
          rows="5"
          spellcheck="false"
          placeholder="wait_for &quot;保存&quot;&#10;click &quot;保存&quot;&#10;done"
        />
        <div class="dk-bar">
          <button class="dk-btn go" :disabled="!frameId || !script.trim() || busy" @click="sendStream">
            {{ busy === 'stream' ? '执行中…' : '提交命令流' }}
          </button>
          <span class="dk-tip">确认暂停后续行;拒绝或校验失败立即停止</span>
        </div>
      </div>
      <div class="dk-bar">
        <button class="dk-btn" @click="showPlan = !showPlan">
          {{ showPlan ? '收起任务规划' : '+ 按任务规划执行' }}
        </button>
        <span class="dk-tip">只产候选命令并逐条过边界;未配置规划器不会调用模型</span>
      </div>
      <div v-if="showPlan" class="dk-script">
        <textarea
          v-model="planTask"
          rows="3"
          spellcheck="false"
          placeholder="例如:在记事本里写下一条备忘并保存"
        />
        <div class="dk-bar">
          <button class="dk-btn go" :disabled="!frameId || !planTask.trim() || busy" @click="sendPlan">
            {{ busy === 'plan' ? '规划执行中…' : '开始规划执行' }}
          </button>
          <span class="dk-tip">画面变化会丢弃未执行命令</span>
        </div>
      </div>
    </div>

    <div v-if="p.pending.length" class="pn-sec">
      <div class="pn-h">待确认动作 <em>{{ p.pending.length }}</em></div>
      <div v-for="c in p.pending" :key="c.id" class="dk-card">
        <div class="dk-h"><b>{{ c.action }}</b><span>{{ c.state }}</span></div>
        <pre v-if="pretty(c.args)">{{ pretty(c.args) }}</pre>
        <div v-if="c.result" class="dk-tip">{{ c.result }}</div>
        <div v-if="c.state === 'pending'" class="dk-bar">
          <button class="dk-btn go" @click="desktopConfirmPending(c)">确认执行</button>
          <button class="dk-btn" @click="desktopRejectPending(c)">拒绝</button>
        </div>
      </div>
    </div>

    <div v-if="err || p.error" class="pn-note bad">{{ err || p.error }}</div>
    <div v-if="p.result" class="dk-res">
      <div class="dk-h">最近一次执行 · {{ p.result.status || (p.result.ok ? 'ok' : 'blocked') }}</div>
      <pre>{{ summary(p.result) }}</pre>
    </div>
    <div class="pn-note">
      原始画面不会进入界面或请求;写动作需逐条确认,恢复操控需显式确认。
    </div>
  </PanelBox>
</template>

<style scoped>
.dk-bar { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }
.dk-tip { flex: 1 1 auto; font-size: 11.5px; color: var(--dim); }
.dk-bad, .bad { color: var(--red); }
.dk-btn {
  flex-shrink: 0; padding: 5px 11px; border-radius: var(--r-pill);
  font-size: 11.5px; font-weight: 600; color: var(--ink);
  background: rgba(255, 255, 255, 0.86); border: 1px solid var(--line);
  transition: color 0.13s, border-color 0.13s, background 0.13s;
}
.dk-btn:hover:not(:disabled) { color: var(--green); background: #fff; border-color: rgba(26, 157, 95, 0.4); }
.dk-btn:disabled { opacity: 0.45; }
.dk-btn.go { color: #fff; background: var(--green); border-color: transparent; }
.dk-btn.go:hover:not(:disabled) { color: #fff; opacity: 0.9; }
.dk-btn.warn { color: var(--amber); border-color: rgba(199, 116, 0, 0.4); }
.dk-btn.danger { color: var(--red); border-color: rgba(229, 72, 77, 0.4); }
.dk-btn.danger:hover:not(:disabled) { color: var(--red); background: rgba(229, 72, 77, 0.08); }
.dk-f { display: block; margin-bottom: 10px; }
.dk-f > span { display: block; margin-bottom: 4px; font-size: 11.5px; color: var(--dim); }
.dk-f input, .dk-f select, .dk-script textarea {
  width: 100%; padding: 6px 9px; border-radius: 7px;
  font-family: inherit; font-size: 12.5px; color: var(--ink);
  background: rgba(255, 255, 255, 0.82); border: 1px solid var(--line-soft); outline: none;
}
.dk-bar input { flex: 1 1 180px; min-width: 0; }
.dk-script { margin-top: 8px; }
.dk-script textarea { resize: vertical; font-family: var(--mono); line-height: 1.6; }
.dk-meta {
  margin-top: 8px; padding: 8px 10px; border-radius: var(--r-sm);
  background: rgba(255, 255, 255, 0.7); border: 1px solid var(--line-soft);
  font-size: 11.5px; color: var(--dim); line-height: 1.7;
}
.dk-meta code { font-family: var(--mono); color: var(--ink); word-break: break-all; }
.dk-res, .dk-card {
  margin-top: 8px; padding: 8px 10px; border-radius: var(--r-sm);
  background: rgba(255, 255, 255, 0.7); border: 1px solid var(--line-soft);
}
.dk-h {
  display: flex; justify-content: space-between; gap: 8px;
  font-size: 11.5px; color: var(--dim); margin-bottom: 5px;
}
.dk-h b { font-family: var(--mono); color: var(--ink); }
.dk-res pre, .dk-card pre {
  margin: 0; max-height: 200px; overflow: auto;
  font-family: var(--mono); font-size: 11px; line-height: 1.6; color: var(--dim);
  white-space: pre-wrap; word-break: break-word;
}
.dk-card .dk-bar { margin-top: 6px; }
</style>
