<script setup>
import { computed, onMounted } from 'vue'
import PanelBox from './PanelBox.vue'
import { panels, loadPanel, refreshPanel, decidePending } from '../../stores/panels.js'
import { t } from '../../lib/i18n.js'

const p = panels.inbox
onMounted(() => loadPanel('inbox'))

const proactiveCount = computed(() => p.proactive?.pending_confirmations || 0)
const ready = computed(() => !!p.proactive || p.state === 'ok')
</script>

<template>
  <PanelBox
    :title="t('inbox.title')"
    :tag="t('inbox.tag')"
    :state="p.state"
    :ready="ready"
    @refresh="refreshPanel('inbox')"
  >
    <div class="sub">{{ t('inbox.sub') }}</div>
    <div v-if="p.err" class="err-line">{{ t('inbox.err', { msg: p.err }) }}</div>

    <div class="pn-kpi">
      <div><b>{{ p.memPending.length }}</b><span>{{ t('inbox.memorySec') }}</span></div>
      <div><b>{{ proactiveCount }}</b><span>{{ t('inbox.proactiveSec') }}</span></div>
    </div>

    <div class="pn-sec">
      <div class="pn-h">{{ t('inbox.memorySec') }} <em>{{ p.memPending.length }}</em></div>
      <div v-if="!p.memPending.length" class="pn-empty">{{ t('inbox.memoryEmpty') }}</div>
      <div v-for="it in p.memPending" :key="it.id" class="item">
        <div class="content">{{ it.content }}</div>
        <div class="meta">
          <span v-if="it.categories?.length" class="pn-tag amber">{{ t('inbox.cats', { cats: it.categories.join(', ') }) }}</span>
          <span v-if="it.type" class="pn-tag">{{ it.type }}</span>
          <span v-if="it.agent_id" class="pn-tag">{{ it.agent_id }}</span>
        </div>
        <div class="acts">
          <button class="ok" :disabled="!!p.busy" @click="decidePending(it.id, true)">
            {{ p.busy === it.id ? t('inbox.busy') : t('inbox.approve') }}
          </button>
          <button class="no" :disabled="!!p.busy" @click="decidePending(it.id, false)">
            {{ t('inbox.reject') }}
          </button>
        </div>
      </div>
    </div>

    <div class="pn-sec">
      <div class="pn-h">{{ t('inbox.proactiveSec') }} <em>{{ proactiveCount }}</em></div>
      <div v-if="!p.proactive" class="pn-empty">{{ t('inbox.off') }}</div>
      <div v-else-if="!proactiveCount" class="pn-empty">{{ t('inbox.proactiveEmpty') }}</div>
      <div v-else class="pn-note">
        <b>{{ t('inbox.proactiveCount', { n: proactiveCount }) }}</b><br>
        {{ t('inbox.proactiveHint') }}
      </div>
    </div>

    <div class="pn-sec">
      <div class="pn-h">{{ t('inbox.chatSec') }}</div>
      <div class="pn-note">{{ t('inbox.chatHint') }}</div>
    </div>
  </PanelBox>
</template>

<style scoped>
.sub { margin-bottom: 14px; font-size: 12px; color: var(--dim); }
.err-line { margin-bottom: 10px; font-size: 12px; color: var(--red); }
.item {
  padding: 11px 12px; margin-bottom: 8px;
  border-radius: var(--r-sm);
  background: rgba(255, 255, 255, 0.82);
  border: 1px solid var(--line);
}
.content { font-size: 13px; line-height: 1.6; color: var(--ink); white-space: pre-wrap; word-break: break-word; }
.meta { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 8px; }
.acts { display: flex; gap: 7px; margin-top: 10px; }
.acts button {
  padding: 5px 11px; border-radius: var(--r-sm);
  font-size: 11.5px; font-weight: 600;
  border: 1px solid var(--line);
}
.acts button:disabled { opacity: 0.5; cursor: default; }
.acts .ok { color: #fff; background: var(--green); border-color: var(--green); }
.acts .ok:hover:not(:disabled) { filter: brightness(1.06); }
.acts .no { color: var(--ink); background: #fff; }
.acts .no:hover:not(:disabled) { color: var(--red); border-color: rgba(229, 72, 77, 0.4); }
</style>
