<script setup>
import { computed, onBeforeUnmount, ref } from 'vue'
import PanelBox from './PanelBox.vue'
import { postJSON, delJSON } from '../../api.js'
import { t } from '../../lib/i18n.js'

const MAX_BYTES = 960000
const TARGET_RATE = 16000

const recording = ref(false)
const busy = ref(false)
const err = ref('')
const status = ref('')
const prompt = ref('')
const seconds = ref(0)
const result = ref(null)
const chunks = ref([])
let stream = null
let ctx = null
let node = null
let mute = null
let timer = null
let totalBytes = 0

const state = computed(() => (busy.value ? 'loading' : 'idle'))
const ready = computed(() => !!totalBytes || !!result.value)
const texts = computed(() => (result.value?.texts || []).join(''))
const actions = computed(() => result.value?.results || [])

function floatToPcm16(buf) {
  const out = new Int16Array(buf.length)
  for (let i = 0; i < buf.length; i++) {
    const s = Math.max(-1, Math.min(1, buf[i]))
    out[i] = s < 0 ? s * 0x8000 : s * 0x7fff
  }
  return out
}

function resample(input, from) {
  if (from === TARGET_RATE) return input
  const len = Math.max(1, Math.round(input.length * TARGET_RATE / from))
  const out = new Float32Array(len)
  for (let i = 0; i < len; i++) {
    const pos = i * from / TARGET_RATE
    const a = Math.floor(pos)
    const b = Math.min(input.length - 1, a + 1)
    out[i] = input[a] + (input[b] - input[a]) * (pos - a)
  }
  return out
}

function pcmBase64() {
  const total = chunks.value.reduce((n, c) => n + c.length, 0)
  const out = new Uint8Array(total * 2)
  let off = 0
  for (const c of chunks.value) {
    for (let i = 0; i < c.length; i++) {
      out[off++] = c[i] & 0xff
      out[off++] = (c[i] >> 8) & 0xff
    }
  }
  let bin = ''
  for (let i = 0; i < out.length; i += 0x8000) {
    bin += String.fromCharCode.apply(null, out.subarray(i, i + 0x8000))
  }
  return btoa(bin)
}

function stopRecord() {
  recording.value = false
  if (timer) { clearInterval(timer); timer = null }
  if (node) { node.onaudioprocess = null; try { node.disconnect() } catch {} node = null }
  if (mute) { try { mute.disconnect() } catch {} mute = null }
  if (stream) { stream.getTracks().forEach((tr) => tr.stop()); stream = null }
  if (ctx) { ctx.close().catch(() => {}); ctx = null }
}

let starting = false
async function startRecord() {
  if (starting || recording.value) return
  starting = true
  err.value = ''
  status.value = ''
  result.value = null
  chunks.value = []
  totalBytes = 0
  seconds.value = 0
  if (!navigator.mediaDevices?.getUserMedia) {
    starting = false
    err.value = t('cualive.noMic')
    return
  }
  try {
    stream = await navigator.mediaDevices.getUserMedia({
      audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
      video: false,
    })
    const Ctor = window.AudioContext || window.webkitAudioContext
    ctx = new Ctor({ sampleRate: TARGET_RATE })
    const source = ctx.createMediaStreamSource(stream)
    node = ctx.createScriptProcessor(4096, 1, 1)
    mute = ctx.createGain()
    mute.gain.value = 0
    node.onaudioprocess = (e) => {
      const pcm = floatToPcm16(resample(e.inputBuffer.getChannelData(0), ctx?.sampleRate || TARGET_RATE))
      if (totalBytes + pcm.length * 2 > MAX_BYTES) {
        stopRecord()
        status.value = t('cualive.tooLong')
        return
      }
      chunks.value.push(pcm)
      totalBytes += pcm.length * 2
      seconds.value = Math.floor(totalBytes / (TARGET_RATE * 2))
    }
    source.connect(node)
    node.connect(mute)
    mute.connect(ctx.destination)
    recording.value = true
  } catch (e) {
    stopRecord()
    err.value = t('cualive.errMic', { msg: e?.message || e })
  } finally {
    starting = false
  }
}

async function send() {
  if (busy.value || recording.value) return
  err.value = ''
  status.value = ''
  result.value = null
  if (!totalBytes) { err.value = t('cualive.noAudio'); return }
  busy.value = true
  let leaseId = ''
  try {
    status.value = t('cualive.openLease')
    const lease = await postJSON('/desktop/observe/lease', { scope: 'full' })
    if (!lease?.ok || !lease.lease_id) throw new Error(lease?.reason || t('cualive.noLease'))
    leaseId = lease.lease_id
    status.value = t('cualive.capture')
    const frame = await postJSON('/desktop/observe/frame', { lease_id: leaseId, force: true })
    if (!frame?.ok || !frame.frame_id) throw new Error(frame?.status || t('cualive.noFrame'))
    status.value = t('cualive.sending')
    result.value = await postJSON('/desktop/cua/live', {
      audio_pcm_b64: pcmBase64(),
      frame_ids: [frame.frame_id],
      decision_id: frame.public?.decision_id || lease.decision_id || '',
      prompt: prompt.value.trim(),
      mode: 'dry_run',
      session: 'ui-live',
    })
    status.value = result.value?.ok ? t('cualive.ok') : (result.value?.reason || result.value?.code || t('cualive.failed'))
  } catch (e) {
    err.value = String(e?.message || e)
  } finally {
    if (leaseId) await delJSON(`/desktop/observe/lease?lease_id=${encodeURIComponent(leaseId)}`).catch(() => {})
    busy.value = false
  }
}

onBeforeUnmount(stopRecord)
</script>

<template>
  <PanelBox :title="t('nav.cualive')" :tag="t('cualive.tag')" :state="state" :ready="ready">
    <div class="sub">{{ t('cualive.sub') }}</div>
    <div v-if="err" class="err-line">{{ err }}</div>

    <div class="pn-sec">
      <div class="pn-h">{{ t('cualive.mic') }} <em>{{ seconds }}s</em></div>
      <div class="acts">
        <button v-if="!recording" class="ok" :disabled="busy" @click="startRecord">{{ t('cualive.record') }}</button>
        <button v-else class="no" @click="stopRecord">{{ t('cualive.stop') }}</button>
        <button :disabled="busy || recording || !totalBytes" @click="send">{{ t('cualive.send') }}</button>
      </div>
      <div class="pn-note">{{ t('cualive.note') }}</div>
    </div>

    <div class="pn-sec">
      <div class="pn-h">{{ t('cualive.prompt') }}</div>
      <div class="add-row">
        <input v-model="prompt" :placeholder="t('cualive.promptPh')" @keydown.enter.prevent="send" />
      </div>
    </div>

    <div v-if="status" class="pn-st">{{ status }}</div>

    <div v-if="result" class="pn-sec">
      <div class="pn-h">{{ t('cualive.result') }}</div>
      <div v-if="texts" class="item">{{ texts }}</div>
      <div v-for="(a, i) in actions" :key="i" class="item">
        <b>{{ a.action || '—' }} · {{ a.status }}</b>
        <p v-if="a.reason">{{ a.reason }}</p>
      </div>
      <div v-if="!texts && !actions.length" class="pn-empty">{{ t('cualive.empty') }}</div>
    </div>
  </PanelBox>
</template>

<style scoped>
.acts { display: flex; gap: 8px; flex-wrap: wrap; }
.err-line { color: var(--red, #d94f4f); font-size: 12px; margin-bottom: 10px; }
</style>
