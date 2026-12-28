<script setup>
import { computed, onMounted, ref } from 'vue'
import PanelBox from './PanelBox.vue'
import { panels, loadPanel, refreshPanel, runDream, deleteFact } from '../../stores/panels.js'
import { t } from '../../lib/i18n.js'

const p = panels.sovereignty
onMounted(() => loadPanel('sovereignty'))
const err = ref('')
const ready = computed(() => !!p.data)
const facts = computed(() => p.data?.facts || [])
const episodes = computed(() => p.data?.episodes || [])
const semantic = computed(() => p.data?.semantic || [])

function fmtList(v) {
  return Array.isArray(v) ? v.join(', ') : String(v ?? '—')
}

async function dream() {
  err.value = ''
  try { await runDream() } catch (e) { err.value = String(e?.message || e) }
}

async function remove(id) {
  err.value = ''
  try { await deleteFact(id) } catch (e) { err.value = String(e?.message || e) }
}
</script>

<template>
  <PanelBox
    :title="t('nav.sovereignty')"
    :tag="t('sovereignty.tag')"
    :state="p.state"
    :ready="ready"
    @refresh="refreshPanel('sovereignty')"
  >
    <div v-if="!p.data" class="pn-empty">{{ t('sovereignty.off') }}</div>
    <template v-else>
      <div class="pn-kpi">
        <div><b>{{ facts.length }}</b><span>{{ t('sovereignty.facts') }}</span></div>
        <div><b>{{ episodes.length }}</b><span>{{ t('sovereignty.episodes') }}</span></div>
        <div><b>{{ semantic.length }}</b><span>{{ t('sovereignty.semantic') }}</span></div>
        <div><b>{{ p.data.last_dream || '—' }}</b><span>{{ t('sovereignty.lastDream') }}</span></div>
      </div>
      <div v-if="err" class="err-line">{{ err }}</div>

      <div class="pn-sec">
        <div class="pn-h">{{ t('sovereignty.facts') }} <em>{{ facts.length }}</em></div>
        <div class="dream-row">
          <button :disabled="!!p.busy" @click="dream">{{ p.busy === 'dream' ? t('sovereignty.dreaming') : t('sovereignty.dream') }}</button>
        </div>
        <div v-if="!facts.length" class="pn-empty">{{ t('sovereignty.noFacts') }}</div>
        <div v-for="f in facts" :key="f.id" class="fact">
          <div class="f-top">
            <b>{{ f.content }}</b>
            <button :disabled="!!p.busy" :title="t('sovereignty.forget')" @click="remove(f.id)">✕</button>
          </div>
          <div class="f-meta">{{ fmtList(f.tags) }} · {{ f.source_tag || f.source || f.provenance?.source || '—' }}</div>
        </div>
      </div>

      <div v-if="semantic.length" class="pn-sec">
        <div class="pn-h">{{ t('sovereignty.semantic') }} <em>{{ semantic.length }}</em></div>
        <div v-for="(s, i) in semantic" :key="i" class="pn-row static">
          <span class="m"><b>{{ s.topic ? `${s.topic} (${s.count ?? 0})` : (s.summary || s.content || s.title || '—') }}</b></span>
        </div>
      </div>
    </template>
  </PanelBox>
</template>

<style scoped>
.err-line { margin-bottom: 10px; font-size: 12px; color: var(--red); }
.dream-row { margin-bottom: 10px; }
.dream-row button {
  padding: 6px 12px; border-radius: var(--r-sm);
  font-size: 11.5px; font-weight: 600; color: var(--green);
  background: rgba(26, 157, 95, 0.1); border: 1px solid rgba(26, 157, 95, 0.3);
}
.dream-row button:disabled { opacity: 0.5; cursor: default; }
.fact {
  padding: 9px 11px; margin-bottom: 5px; border-radius: var(--r-sm);
  background: rgba(255, 255, 255, 0.82); border: 1px solid var(--line-soft);
}
.f-top { display: flex; align-items: flex-start; gap: 8px; }
.f-top b { flex: 1; font-size: 12.5px; line-height: 1.55; color: var(--ink); font-weight: 600; }
.f-top button { font-size: 11px; color: var(--faint); padding: 1px 4px; }
.f-top button:hover:not(:disabled) { color: var(--red); }
.f-meta { margin-top: 4px; font-size: 11px; color: var(--dim); }
.pn-row.static:hover { background: transparent; }
</style>
