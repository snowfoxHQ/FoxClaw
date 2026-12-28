<script setup>
import { computed, onMounted, ref } from 'vue'
import PanelBox from './PanelBox.vue'
import { panels, loadPanel, refreshPanel, goalAction, createGoal } from '../../stores/panels.js'
import { t } from '../../lib/i18n.js'

const p = panels.proactive
onMounted(() => loadPanel('proactive'))

const ready = computed(() => !!p.status || !!p.goals)
const jobs = computed(() => p.status?.jobs || [])
const goals = computed(() => p.goals?.goals || [])
const audit = computed(() => p.status?.audit || p.goals?.status?.audit || [])
const newTitle = ref('')
const creating = ref(false)
const err = ref('')

async function addGoal() {
  const title = newTitle.value.trim()
  if (!title) return
  creating.value = true
  err.value = ''
  try {
    await createGoal({ title })
    newTitle.value = ''
  } catch (e) {
    err.value = String(e?.message || e)
  } finally {
    creating.value = false
  }
}
</script>

<template>
  <PanelBox
    :title="t('nav.proactive')"
    :tag="t('proactive.tag')"
    :state="p.state"
    :ready="ready"
    @refresh="refreshPanel('proactive')"
  >
    <div v-if="!p.status && !p.goals" class="pn-empty">{{ t('proactive.off') }}</div>
    <template v-else>
      <div class="pn-kpi">
        <div><b>{{ jobs.length }}</b><span>{{ t('proactive.jobs') }}</span></div>
        <div><b>{{ p.status?.pending_confirmations ?? 0 }}</b><span>{{ t('proactive.pending') }}</span></div>
        <div><b>{{ p.goals?.status?.total ?? 0 }}</b><span>{{ t('proactive.goals') }}</span></div>
        <div><b>{{ p.goals?.status?.by_status?.active ?? 0 }}</b><span>{{ t('proactive.activeGoals') }}</span></div>
      </div>

      <div class="pn-sec">
        <div class="pn-h">{{ t('proactive.cronJobs') }} <em>{{ jobs.length }}</em></div>
        <div v-if="!jobs.length" class="pn-empty">{{ t('proactive.noJobs') }}</div>
        <div v-for="(j, i) in jobs" :key="j.id || i" class="pn-row static">
          <span class="m">
            <b>{{ j.title || j.name || j.id }}</b>
            <span class="s">{{ j.expr || j.cron || j.every || t('proactive.heartbeat') }}</span>
          </span>
          <span class="pn-tag green">{{ j.enabled === false ? t('proactive.off') : 'ON' }}</span>
        </div>
      </div>

      <div class="pn-sec">
        <div class="pn-h">{{ t('proactive.goals') }} <em>{{ goals.length }}</em></div>
        <div class="add-row">
          <input v-model="newTitle" :placeholder="t('proactive.newGoalPh')" @keydown.enter.prevent="addGoal" />
          <button :disabled="creating || !newTitle.trim()" @click="addGoal">{{ t('proactive.add') }}</button>
        </div>
        <div v-if="err" class="err-line">{{ err }}</div>
        <div v-if="!goals.length" class="pn-empty">{{ t('proactive.noGoals') }}</div>
        <div v-for="g in goals" :key="g.id" class="goal">
          <div class="goal-h">
            <b>{{ g.title }}</b>
            <span class="pn-tag" :class="g.status === 'active' ? 'green' : 'amber'">{{ g.status }}</span>
          </div>
          <div class="goal-m">
            {{ t('proactive.progress', { done: g.done_steps, total: (g.steps || []).length }) }}
            <span v-if="g.next_step"> · {{ t('proactive.next') }}: {{ g.next_step }}</span>
          </div>
          <div class="acts">
            <button v-if="g.status === 'active'" :disabled="!!p.busy" @click="goalAction(g.id, 'pause')">{{ t('proactive.pause') }}</button>
            <button v-if="g.status === 'paused'" :disabled="!!p.busy" @click="goalAction(g.id, 'resume')">{{ t('proactive.resume') }}</button>
            <button v-if="g.status !== 'abandoned'" :disabled="!!p.busy" @click="goalAction(g.id, 'abandon')">{{ t('proactive.abandon') }}</button>
          </div>
        </div>
      </div>

      <div v-if="audit.length" class="pn-sec">
        <div class="pn-h">{{ t('proactive.audit') }} <em>{{ audit.length }}</em></div>
        <div v-for="(a, i) in audit.slice(-8).reverse()" :key="i" class="pn-row static">
          <span class="m"><b>{{ a.action || a.event || a.reason || '—' }}</b></span>
          <span class="r">{{ a.ts || '' }}</span>
        </div>
      </div>
    </template>
  </PanelBox>
</template>

<style scoped>
.goal, .add-row { margin-bottom: 8px; }
.add-row { display: flex; gap: 7px; }
.add-row input {
  flex: 1; min-width: 0; padding: 7px 10px; border-radius: var(--r-sm);
  font-size: 12.5px; color: var(--ink); background: #fff; border: 1px solid var(--line);
}
.add-row button {
  flex-shrink: 0; padding: 7px 12px; border-radius: var(--r-sm);
  font-size: 12px; font-weight: 600; color: #fff; background: var(--green);
}
.add-row button:disabled { opacity: 0.45; cursor: default; }
.err-line { margin: 4px 0 8px; font-size: 12px; color: var(--red); }
.goal {
  padding: 10px 11px; border-radius: var(--r-sm);
  background: rgba(255, 255, 255, 0.82); border: 1px solid var(--line);
}
.goal-h { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.goal-h b { font-size: 13px; font-weight: 600; color: var(--ink); }
.goal-m { margin-top: 5px; font-size: 11.5px; color: var(--dim); }
.acts { display: flex; gap: 6px; margin-top: 8px; }
.acts button {
  padding: 4px 9px; border-radius: var(--r-sm);
  font-size: 11px; font-weight: 600; color: var(--ink);
  background: #fff; border: 1px solid var(--line);
}
.acts button:hover:not(:disabled) { color: var(--green); border-color: rgba(26, 157, 95, 0.4); }
.acts button:disabled { opacity: 0.5; cursor: default; }
.pn-row.static:hover { background: transparent; }
</style>
