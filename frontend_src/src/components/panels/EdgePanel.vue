<script setup>
import { computed, onMounted, ref } from 'vue'
import PanelBox from './PanelBox.vue'
import { panels, loadPanel, refreshPanel, probeEdgePlan } from '../../stores/panels.js'
import { t } from '../../lib/i18n.js'
import { fmtNum } from '../../lib/fmt.js'

const p = panels.edge
onMounted(() => loadPanel('edge'))

const ready = computed(() => p.state === 'ok' || !!p.decisions.length)
const conf = ref(0.6)
const bytesOut = ref(0)
const err = ref('')

function clipReason(s) {
  const v = String(s || '').replace(/\s+/g, ' ').trim()
  return v.length > 72 ? v.slice(0, 72) + '…' : v || '—'
}

async function plan() {
  err.value = ''
  try {
    await probeEdgePlan({ conf: Number(conf.value), bytes_out: Number(bytesOut.value) || 0 })
  } catch (e) {
    err.value = String(e?.message || e)
  }
}
</script>

<template>
  <PanelBox
    :title="t('nav.edge')"
    :tag="t('edge.tag')"
    :state="p.state"
    :ready="ready"
    @refresh="refreshPanel('edge')"
  >
    <div class="pn-kpi">
      <div><b>{{ p.stats.total ?? 0 }}</b><span>{{ t('edge.steps') }}</span></div>
      <div><b>{{ Math.round((p.stats.cloud_ratio || 0) * 100) }}%</b><span>{{ t('edge.cloudRatio') }}</span></div>
      <div><b>{{ p.stats.degraded ?? 0 }}</b><span>{{ t('edge.degraded') }}</span></div>
      <div><b>{{ fmtNum(p.stats.bytes_out_total ?? 0) }}</b><span>{{ t('edge.bytes') }}</span></div>
    </div>

    <div class="pn-sec">
      <div class="pn-h">{{ t('edge.dryRun') }} <em>{{ p.policy }}</em></div>
      <div class="probe">
        <label>{{ t('edge.conf') }} <input v-model.number="conf" type="number" min="0" max="1" step="0.1" /></label>
        <label>{{ t('edge.bytes') }} <input v-model.number="bytesOut" type="number" min="0" step="256" /></label>
        <button @click="plan">{{ t('edge.probe') }}</button>
      </div>
      <div v-if="err" class="err-line">{{ err }}</div>
      <div v-if="p.plan" class="plan">
        <span class="pn-tag" :class="p.plan.backend === 'serve' ? 'green' : ''">{{ p.plan.action }}</span>
        <span class="pn-tag">{{ p.plan.backend }}</span>
        <span class="pn-tag">{{ p.plan.model_tier }}</span>
        <div class="reason">{{ clipReason(p.plan.reason) }}</div>
      </div>
    </div>

    <div class="pn-sec">
      <div class="pn-h">{{ t('edge.decisions') }} <em>{{ p.decisions.length }}</em></div>
      <div v-if="!p.decisions.length" class="pn-empty">{{ t('edge.noDecisions') }}</div>
      <div v-for="(d, i) in p.decisions.slice(0, 20)" :key="d.decision_id || i" class="dec">
        <div class="dec-h">
          <b>{{ d.action || d.action_type || '—' }}</b>
          <span>
            <span class="pn-tag" :class="d.backend === 'serve' ? 'green' : ''">{{ d.backend }}</span>
            <span v-if="d.degraded" class="pn-tag amber">DEGRADED</span>
          </span>
        </div>
        <div class="dec-m">{{ clipReason(d.reason) }} · {{ fmtNum(d.bytes_out || 0) }} B</div>
        <div class="dec-id">{{ d.decision_id }}</div>
      </div>
    </div>

    <div v-if="p.audit" class="pn-sec">
      <div class="pn-h">{{ t('insp.evidence') }}</div>
      <template v-for="(v, k) in p.audit" :key="k">
        <div v-if="k !== 'ok'" class="pn-row static">
          <span class="m"><b>{{ k }}</b></span>
          <span class="pn-tag" :class="v.ok === false ? 'red' : 'green'">{{ v.ok ? 'PASS' : 'FAIL' }}</span>
        </div>
      </template>
    </div>
  </PanelBox>
</template>

<style scoped>
.probe { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-bottom: 8px; }
.probe label { display: flex; align-items: center; gap: 5px; font-size: 11.5px; color: var(--dim); }
.probe input {
  width: 66px; padding: 5px 7px; border-radius: 6px;
  font-size: 12px; color: var(--ink); background: #fff; border: 1px solid var(--line);
}
.probe button {
  padding: 6px 11px; border-radius: var(--r-sm);
  font-size: 11.5px; font-weight: 600; color: #fff; background: var(--green);
}
.plan { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; padding: 10px; border-radius: var(--r-sm); background: rgba(255,255,255,0.82); border: 1px solid var(--line); }
.plan .reason { flex: 1 1 100%; font-size: 11.5px; color: var(--dim); }
.err-line { margin-bottom: 8px; font-size: 12px; color: var(--red); }
.dec {
  padding: 9px 10px; margin-bottom: 5px; border-radius: var(--r-sm);
  background: rgba(255, 255, 255, 0.8); border: 1px solid var(--line-soft);
}
.dec-h { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
.dec-h b { font-family: var(--mono); font-size: 12px; color: var(--ink); }
.dec-h span { display: flex; gap: 4px; }
.dec-m { margin-top: 4px; font-size: 11.5px; color: var(--dim); }
.dec-id { margin-top: 3px; font-family: var(--mono); font-size: 10.5px; color: var(--faint); }
.pn-row.static:hover { background: transparent; }
</style>
