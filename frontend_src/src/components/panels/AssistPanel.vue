<script setup>
import { computed, onMounted, ref } from 'vue'
import PanelBox from './PanelBox.vue'
import {
  panels, loadPanel, refreshPanel, observeAssist, assistFeedback,
  addAssistRule, removeAssistRule, resetAssist,
} from '../../stores/panels.js'
import { clip } from '../../lib/fmt.js'
import { t } from '../../lib/i18n.js'

const p = panels.assist
onMounted(() => loadPanel('assist'))

const ready = computed(() => !!p.data)
const status = computed(() => p.data?.status || {})
const rules = computed(() => p.data?.rules || [])
const pending = computed(() => (p.data?.suggestions || []).filter((s) => s.state === 'proposed'))
const settled = computed(() => (p.data?.suggestions || []).filter((s) => s.state !== 'proposed').slice(-6).reverse())
const observations = computed(() => (p.data?.observations || []).slice(-12).reverse())
const propositions = computed(() => p.data?.propositions || [])
const draft = ref('')
const ruleText = ref('')
const busy = ref(false)

async function runObserve() {
  const text = draft.value.trim()
  if (!text) return
  busy.value = true
  try {
    await observeAssist(text)
    draft.value = ''
  } catch {} finally {
    busy.value = false
  }
}

async function addRule() {
  const text = ruleText.value.trim()
  if (!text) return
  await addAssistRule(text)
  ruleText.value = ''
}
</script>

<template>
  <PanelBox
    :title="t('nav.assist')"
    :tag="t('assist.tag')"
    :state="p.state"
    :ready="ready"
    @refresh="refreshPanel('assist')"
  >
    <div class="sub">{{ t('assist.sub') }}</div>
    <div v-if="p.err" class="err-line">{{ p.err }}</div>
    <div v-if="!p.data" class="pn-empty">{{ t('assist.off') }}</div>
    <template v-else>
      <div class="pn-kpi">
        <div><b>{{ status.observations ?? 0 }}</b><span>{{ t('assist.observations') }}</span></div>
        <div><b>{{ status.rules ?? 0 }}</b><span>{{ t('assist.rules') }}</span></div>
        <div><b>{{ pending.length }}</b><span>{{ t('assist.pending') }}</span></div>
        <div><b>{{ status.feedback?.accepted ?? 0 }}</b><span>{{ t('assist.accepted') }}</span></div>
        <div><b>{{ status.feedback?.rejected ?? 0 }}</b><span>{{ t('assist.rejected') }}</span></div>
        <div><b>{{ status.feedback?.ambiguous ?? 0 }}</b><span>{{ t('assist.ambiguous') }}</span></div>
      </div>

      <div class="pn-sec">
        <div class="pn-h">{{ t('assist.pending') }} <em>{{ pending.length }}</em></div>
        <div v-if="!pending.length" class="pn-empty">{{ t('assist.noPending') }}</div>
        <div v-for="s in pending" :key="s.id" class="item">
          <b>{{ s.invite }}</b>
          <p>{{ s.detail }}</p>
          <div class="acts">
            <button class="ok" :disabled="p.busy === s.id" @click="assistFeedback(s.id, 'accept')">{{ t('assist.accept') }}</button>
            <button class="no" :disabled="p.busy === s.id" @click="assistFeedback(s.id, 'dismiss')">{{ t('assist.dismiss') }}</button>
            <button :disabled="p.busy === s.id" @click="assistFeedback(s.id, 'closed')">{{ t('assist.closed') }}</button>
          </div>
        </div>
        <div v-if="settled.length" class="settled">
          <span v-for="s in settled" :key="s.id" class="pn-tag" :class="s.feedback === 1 ? 'green' : s.feedback === 0 ? 'amber' : ''">
            {{ s.state }} · {{ clip(s.invite, 24) }}
          </span>
        </div>
      </div>

      <div class="pn-sec">
        <div class="pn-h">{{ t('assist.rules') }} <em>{{ rules.length }}</em></div>
        <div class="add-row">
          <input v-model="ruleText" :placeholder="t('assist.rulePh')" @keydown.enter.prevent="addRule" />
          <button :disabled="!ruleText.trim()" @click="addRule">{{ t('assist.addRule') }}</button>
          <button class="ghost" @click="resetAssist('rules')">{{ t('assist.resetRules') }}</button>
        </div>
        <div v-if="!rules.length" class="pn-empty">{{ t('assist.noRules') }}</div>
        <div v-for="r in rules" :key="r.id" class="rule-row">
          <span>{{ r.text }}</span>
          <em v-if="r.evidence?.length" class="pn-tag">{{ t('assist.ruleEvidence', { n: r.evidence.length }) }}</em>
          <button :disabled="p.busy === r.id" :title="t('assist.removeRule')" @click="removeAssistRule(r.id)">✕</button>
        </div>
      </div>

      <div v-if="propositions.length" class="pn-sec">
        <div class="pn-h">{{ t('assist.propositions') }} <em>{{ propositions.length }}</em></div>
        <div v-for="pr in propositions" :key="pr.id" class="item">
          <b>{{ pr.claim }}</b>
          <p>{{ t('assist.evidenceCount', { n: (pr.evidence || []).length }) }}</p>
        </div>
      </div>

      <div class="pn-sec">
        <div class="pn-h">{{ t('assist.observeTry') }}</div>
        <div class="add-row">
          <input v-model="draft" :placeholder="t('assist.observePh')" @keydown.enter.prevent="runObserve" />
          <button :disabled="busy || !draft.trim()" @click="runObserve">{{ t('assist.observeBtn') }}</button>
        </div>
        <div class="pn-note">{{ t('assist.observeNote') }}</div>
      </div>

      <div class="pn-sec">
        <div class="pn-h">{{ t('assist.observations') }} <em>{{ observations.length }}</em></div>
        <div v-if="!observations.length" class="pn-empty">{{ t('assist.noObservations') }}</div>
        <div v-for="o in observations" :key="o.id" class="obs-row">
          <span class="pn-tag" :class="o.need_support ? 'amber' : ''">{{ o.need_support ? t('assist.help') : 'quiet' }}</span>
          <div class="obs-m">
            <b>{{ clip(o.observation, 40) }}</b>
            <span>{{ o.rationale }} · {{ o.source }}</span>
          </div>
        </div>
      </div>
    </template>
  </PanelBox>
</template>

<style scoped>
.sub { margin-bottom: 12px; font-size: 12px; color: var(--dim); }
.err-line { margin-bottom: 10px; font-size: 12px; color: var(--red); }
.item {
  padding: 10px 11px; margin-bottom: 6px; border-radius: var(--r-sm);
  background: rgba(255, 255, 255, 0.82); border: 1px solid var(--line);
}
.item b { display: block; font-size: 12.5px; color: var(--ink); }
.item p { margin-top: 4px; font-size: 11.5px; line-height: 1.55; color: var(--dim); white-space: pre-wrap; word-break: break-word; }
.acts { display: flex; gap: 6px; margin-top: 8px; }
.acts button {
  padding: 4px 10px; border-radius: var(--r-sm); font-size: 11px; font-weight: 600;
  color: var(--ink); background: #fff; border: 1px solid var(--line);
}
.acts button:disabled { opacity: 0.5; cursor: default; }
.acts .ok { color: #fff; background: var(--green); border-color: var(--green); }
.acts .no:hover { color: var(--red); border-color: rgba(229, 72, 77, 0.4); }
.settled { display: flex; flex-wrap: wrap; gap: 5px; }
.add-row { display: flex; gap: 6px; margin-bottom: 8px; }
.add-row input {
  flex: 1; min-width: 0; padding: 7px 10px; border-radius: var(--r-sm);
  font-size: 12.5px; color: var(--ink); background: #fff; border: 1px solid var(--line);
}
.add-row button {
  flex-shrink: 0; padding: 7px 11px; border-radius: var(--r-sm);
  font-size: 11.5px; font-weight: 600; color: #fff; background: var(--green);
}
.add-row button.ghost { color: var(--dim); background: #fff; border: 1px solid var(--line); }
.add-row button:disabled { opacity: 0.45; cursor: default; }
.rule-row {
  display: flex; align-items: center; gap: 8px;
  padding: 7px 10px; margin-bottom: 4px; border-radius: var(--r-sm);
  font-size: 12.5px; color: var(--ink);
  background: rgba(255, 255, 255, 0.82); border: 1px solid var(--line-soft);
}
.rule-row span { flex: 1; line-height: 1.5; }
.rule-row button { font-size: 11px; color: var(--faint); padding: 1px 4px; }
.rule-row button:hover:not(:disabled) { color: var(--red); }
.obs-row { display: flex; align-items: flex-start; gap: 8px; padding: 6px 8px; border-radius: var(--r-sm); }
.obs-m { flex: 1; min-width: 0; }
.obs-m b { display: block; font-size: 12px; color: var(--ink); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.obs-m span { font-size: 11px; color: var(--dim); }
</style>
