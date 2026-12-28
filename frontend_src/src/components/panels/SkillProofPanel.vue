<script setup>
import { computed, onMounted, ref } from 'vue'
import PanelBox from './PanelBox.vue'
import { panels, loadPanel, refreshPanel, retireSkill } from '../../stores/panels.js'
import { t } from '../../lib/i18n.js'

const p = panels.skillproof
onMounted(() => loadPanel('skillproof'))
const err = ref('')
const ready = computed(() => !!p.data)
const status = computed(() => p.data?.status || {})
const records = computed(() => p.data?.records || [])

async function retire(id) {
  const reason = window.prompt(t('skillproof.retireReason')) || ''
  err.value = ''
  try { await retireSkill(id, reason) } catch (e) { err.value = String(e?.message || e) }
}
</script>

<template>
  <PanelBox
    :title="t('nav.skillproof')"
    :tag="t('skillproof.tag')"
    :state="p.state"
    :ready="ready"
    @refresh="refreshPanel('skillproof')"
  >
    <div v-if="!p.data" class="pn-empty">{{ t('skillproof.off') }}</div>
    <template v-else>
      <div class="pn-kpi">
        <div><b>{{ status.total_records ?? 0 }}</b><span>{{ t('skillproof.records') }}</span></div>
        <div><b>{{ status.by_lifecycle?.verified ?? 0 }}</b><span>{{ t('skillproof.verified') }}</span></div>
        <div><b>{{ status.by_lifecycle?.rejected ?? 0 }}</b><span>{{ t('skillproof.rejected') }}</span></div>
        <div><b>{{ status.by_lifecycle?.retired ?? 0 }}</b><span>{{ t('skillproof.retired') }}</span></div>
      </div>
      <div v-if="err" class="err-line">{{ err }}</div>

      <div class="pn-sec">
        <div class="pn-h">{{ t('skillproof.ledger') }} <em>{{ records.length }}</em></div>
        <div v-if="!records.length" class="pn-empty">{{ t('skillproof.noRecords') }}</div>
        <div v-for="(r, i) in records.slice(0, 30)" :key="r.skill_id || i" class="rec">
          <div class="r-top">
            <b>{{ r.skill_id }}</b>
            <span class="pn-tag" :class="r.status === 'PASS' || r.lifecycle === 'verified' ? 'green' : 'amber'">{{ r.lifecycle || r.status }}</span>
          </div>
          <div class="r-meta"><code>{{ (r.sha256 || '').slice(0, 16) }}</code> · {{ r.reason || r.status || '' }}</div>
          <button v-if="r.lifecycle !== 'retired'" :disabled="!!p.busy" @click="retire(r.skill_id)">{{ t('skillproof.retire') }}</button>
        </div>
      </div>
    </template>
  </PanelBox>
</template>

<style scoped>
.err-line { margin-bottom: 10px; font-size: 12px; color: var(--red); }
.rec {
  padding: 9px 11px; margin-bottom: 5px; border-radius: var(--r-sm);
  background: rgba(255, 255, 255, 0.82); border: 1px solid var(--line-soft);
}
.r-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.r-top b { font-size: 13px; font-weight: 600; color: var(--ink); }
.r-meta { margin-top: 5px; font-size: 11.5px; color: var(--dim); }
.r-meta code { font-family: var(--mono); font-size: 11px; }
.rec button {
  margin-top: 7px; padding: 4px 9px; border-radius: var(--r-sm);
  font-size: 11px; color: var(--ink); background: #fff; border: 1px solid var(--line);
}
.rec button:hover:not(:disabled) { color: var(--red); border-color: rgba(229, 72, 77, 0.4); }
.rec button:disabled { opacity: 0.5; cursor: default; }
</style>
