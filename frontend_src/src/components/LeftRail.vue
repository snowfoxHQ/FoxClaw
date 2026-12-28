<script setup>
import { computed, nextTick, onMounted, ref } from 'vue'
import MenuPopover from './MenuPopover.vue'
import {
  state, loadSessions, openSession, moduleLabel, moduleIcon, setModule,
  railItems, moreItems, PINNED, RAIL,
} from '../stores/app.js'
import { deleteSession, loadSession, newSession, renameSession } from '../stores/chat.js'
import { loadInboxBadge } from '../stores/panels.js'
import { numberLocale, t } from '../lib/i18n.js'

const btnRef = ref(null)
const menuOpen = ref(false)
const anchor = ref(null)

const count = computed(() => state.sessions.length)
const rail = railItems()

const pinnedItems = PINNED.map((id) => ({ id, icon: moduleIcon(id) }))
const isMore = computed(() => moreItems().some((m) => m.id === state.module))
const moreCur = computed(() => (isMore.value && state.module !== 'overview' ? moduleLabel(state.module) : ''))

const ICONS = {
  book: [
    'M5 5.6A2.1 2.1 0 0 1 7.1 3.5H19v17H7.1A2.1 2.1 0 0 1 5 18.4z',
    'M5 18.4a2.1 2.1 0 0 1 2.1-2.1H19',
    'M9 8h6',
    'M9 11.2h4',
  ],
  clock: ['M12 3.2a8.8 8.8 0 1 0 0 17.6 8.8 8.8 0 0 0 0-17.6z', 'M12 7.4V12l3.3 1.9'],
  plug: ['M9 3v4.2', 'M15 3v4.2', 'M6.8 7.2h10.4v4.6a5.2 5.2 0 0 1-10.4 0z', 'M12 17v4'],
  bot: [
    'M4.8 8.2h14.4A1.8 1.8 0 0 1 21 10v6.6a1.8 1.8 0 0 1-1.8 1.8H4.8A1.8 1.8 0 0 1 3 16.6V10a1.8 1.8 0 0 1 1.8-1.8z',
    'M12 4.4v3.8',
    'M8.6 12.8h.01',
    'M15.4 12.8h.01',
  ],
  more: ['M6 12h.01', 'M12 12h.01', 'M18 12h.01'],
  review: [
    'M20.4 12a8.4 8.4 0 0 1-14.3 5.9',
    'M3.6 12a8.4 8.4 0 0 1 14.3-5.9',
    'M17.9 2.6v3.6h-3.6',
    'M6.1 21.4v-3.6h3.6',
  ],
  memory: ['M7.2 3.4h9.6v17.2L12 17.2l-4.8 3.4z'],
  inbox: [
    'M3.6 13.4h4.2l1.4 2.2h5.6l1.4-2.2h4.2',
    'M5.4 5.2h13.2l1.8 8.2v5.4H3.6v-5.4z',
  ],
  pulse: ['M3 12h4l2.4-5 3.2 10 2.4-5H21'],
  spark: ['M12 3.2l1.7 4.9 4.9 1.7-4.9 1.7L12 16.4l-1.7-4.9-4.9-1.7 4.9-1.7z', 'M18.2 16.4l.7 2 2 .7-2 .7-.7 2-.7-2-2-.7 2-.7z'],
  cloud: ['M6.6 18.6h10.8a3.6 3.6 0 0 0 .4-7.2 5.4 5.4 0 0 0-10.4-1.2 4.2 4.2 0 0 0-.8 8.4z'],
  shield: ['M12 3.2l7.2 2.8v5.4c0 4.4-3 7.6-7.2 9.4-4.2-1.8-7.2-5-7.2-9.4V6z'],
  seal: ['M12 3.4l2.4 1.8 3-.2 1 2.8 2.4 1.8-1 2.8 1 2.8-2.4 1.8-1 2.8-3-.2L12 20.6l-2.4-1.8-3 .2-1-2.8L3.2 14.4l1-2.8-1-2.8 2.4-1.8 1-2.8 3 .2z', 'M9.2 12.2l2 2 3.6-3.8'],
  gear: [
    'M12 15.2a3.2 3.2 0 1 0 0-6.4 3.2 3.2 0 0 0 0 6.4z',
    'M12 3.1v1.9',
    'M12 19v1.9',
    'M3.1 12h1.9',
    'M19 12h1.9',
    'M5.7 5.7l1.4 1.4',
    'M16.9 16.9l1.4 1.4',
    'M18.3 5.7l-1.4 1.4',
    'M7.1 16.9l-1.4 1.4',
  ],
  dot: ['M12 10.6a1.4 1.4 0 1 0 0 2.8 1.4 1.4 0 0 0 0-2.8z'],
}

const icon = (name) => ICONS[name] || ICONS.dot
const quickOf = (m) => (m.quick || []).map((id) => ({
  id, label: moduleLabel(id), icon: moduleIcon(id),
}))

onMounted(() => {
  loadSessions()
  loadInboxBadge()
})

function toggleMenu() {
  if (menuOpen.value) {
    menuOpen.value = false
    return
  }
  const r = btnRef.value?.getBoundingClientRect()
  if (r) anchor.value = { left: r.left, bottom: r.bottom }
  menuOpen.value = true
}

function pick(id) {
  setModule(id)
  menuOpen.value = false
}

function pickSession(s) {
  openSession(s)
  loadSession(s.id)
}

const editingId = ref('')
const draft = ref('')
let editEl = null

function beginRename(s) {
  editingId.value = s.id
  draft.value = s.title || ''
  nextTick(() => {
    editEl?.focus()
    editEl?.select()
  })
}

function cancelRename() {
  editingId.value = ''
}

async function commitRename(s) {
  if (editingId.value !== s.id) return
  editingId.value = ''
  const next = draft.value.trim()
  if (!next || next === (s.title || '')) return
  await renameSession(s.id, next)
}

async function removeSession(s) {
  const name = s.title || t('rail.untitled')
  if (!confirm(t('rail.deleteConfirm', { name }))) return
  await deleteSession(s.id)
}

async function startNew() {
  await newSession()
  setModule('overview')
}

function fmt(ts) {
  if (!ts) return ''
  return new Date(ts * 1000).toLocaleString(numberLocale(), {
    month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false,
  })
}

function meta(s) {
  return [fmt(s.updated_at), s.message_count ? t('common.count', { n: s.message_count }) : ''].filter(Boolean).join(' · ')
}
</script>

<template>
  <aside class="col col--left rail-left">
    <button class="new-sess" :title="t('rail.newSession')" @click="startNew">{{ t('rail.newSessionBtn') }}</button>

    <nav class="rail-nav">
      <div
        v-for="m in rail"
        :key="m.id"
        class="rail-row"
        :class="{ on: state.module === m.id, sub: (m.quick || []).includes(state.module) }"
      >
        <button class="rail-item" @click="pick(m.id)">
          <span class="ic">
            <svg viewBox="0 0 24 24"><path v-for="(d, i) in icon(m.icon)" :key="i" :d="d" /></svg>
          </span>
          <b>{{ moduleLabel(m.id) }}</b>
          <span v-if="m.id === 'inbox' && state.inboxCount" class="badge">{{ state.inboxCount }}</span>
          <span v-if="m.beta" class="beta">BETA</span>
        </button>

        <span v-if="m.quick" class="rail-acts">
          <button
            v-for="q in quickOf(m)"
            :key="q.id"
            class="act"
            :title="t('rail.open', { label: q.label })"
            :aria-label="q.label"
            @click.stop="pick(q.id)"
          >
            <svg viewBox="0 0 24 24"><path v-for="(d, i) in icon(q.icon)" :key="i" :d="d" /></svg>
          </button>
        </span>
      </div>

      <div class="rail-row" :class="{ on: isMore }">
        <button
          ref="btnRef"
          class="rail-item rail-anchor"
          :aria-expanded="menuOpen"
          :title="t('rail.otherFeatures')"
          @click="toggleMenu"
        >
          <span class="ic">
            <svg viewBox="0 0 24 24"><path v-for="(d, i) in icon('more')" :key="i" :d="d" /></svg>
          </span>
          <b>{{ t('rail.more') }}</b>
          <span v-if="moreCur" class="cur">{{ moreCur }}</span>
          <span class="caret" :class="{ open: menuOpen }">▾</span>
        </button>
      </div>
    </nav>

    <div class="sec-head">
      {{ t('rail.history') }} <em>{{ count }}</em>
    </div>

    <div class="ns-list scroll">
      <div v-if="state.sessionsState === 'loading'" class="empty">{{ t('common.loading') }}</div>
      <div v-else-if="state.sessionsState === 'error'" class="empty">{{ t('common.offline') }}</div>
      <div v-else-if="!count" class="empty">{{ t('rail.empty') }}</div>
      <template v-else>
        <div
          v-for="s in state.sessions"
          :key="s.id"
          class="ns-row"
          :class="{ on: s.id === state.sessionId }"
        >
          <input
            v-if="editingId === s.id"
            :ref="(el) => (editEl = el)"
            v-model="draft"
            class="ns-edit"
            maxlength="60"
            :aria-label="t('rail.sessionTitle')"
            @keydown.enter.prevent="commitRename(s)"
            @keydown.esc.prevent="cancelRename"
            @blur="commitRename(s)"
          />
          <template v-else>
            <button class="ns-item" :title="s.title || t('rail.untitled')" @click="pickSession(s)">
              <b>{{ s.title || t('rail.untitled') }}</b>
              <span>{{ meta(s) }}</span>
            </button>
            <span class="ns-acts">
              <button class="act" :title="t('rail.rename')" @click.stop="beginRename(s)">
                <svg viewBox="0 0 24 24">
                  <path d="M4.4 19.6h4l10.8-10.8-4-4L4.4 15.6z" />
                  <path d="M14.4 5.6l3.8 3.8" />
                </svg>
              </button>
              <button class="act del" :title="t('rail.delete')" @click.stop="removeSession(s)">
                <svg viewBox="0 0 24 24">
                  <path d="M5 7h14" />
                  <path d="M9.6 7V4.6h4.8V7" />
                  <path d="M6.8 7l.8 12.4h8.8L17.2 7" />
                </svg>
              </button>
            </span>
          </template>
        </div>
      </template>
    </div>

    <div class="rail-foot">
      <div
        v-for="m in pinnedItems"
        :key="m.id"
        class="rail-row"
        :class="{ on: state.module === m.id }"
      >
        <button class="rail-item" :title="moduleLabel(m.id)" @click="pick(m.id)">
          <span class="ic">
            <svg viewBox="0 0 24 24"><path v-for="(d, i) in icon(m.icon)" :key="i" :d="d" /></svg>
          </span>
          <b>{{ moduleLabel(m.id) }}</b>
        </button>
      </div>
    </div>

    <MenuPopover
      v-if="menuOpen"
      :anchor="anchor"
      :active="state.module"
      @pick="pick"
      @close="menuOpen = false"
    />
  </aside>
</template>

<style scoped>
.rail-left { padding: 12px; gap: 10px; }

.new-sess {
  display: flex; align-items: center; justify-content: center; gap: 6px;
  padding: 9px 12px; flex-shrink: 0;
  font-size: 13px; font-weight: 600; color: var(--green);
  background: rgba(26, 157, 95, 0.1);
  border-radius: var(--r-sm);
  transition: background 0.16s, transform 0.1s;
}
.new-sess:hover { background: rgba(26, 157, 95, 0.17); }
.new-sess:active { transform: scale(0.985); }

.rail-nav { display: flex; flex-direction: column; gap: 2px; flex-shrink: 0; }

.rail-row { position: relative; display: flex; align-items: center; }

.rail-item {
  flex: 1; min-width: 0;
  display: flex; align-items: center; gap: 9px;
  padding: 7px 9px; border-radius: var(--r-sm);
  border: 1px solid transparent;
  transition: background 0.14s, border-color 0.14s;
}
.rail-item .ic { width: 15px; height: 15px; display: grid; place-items: center; color: var(--dim); flex-shrink: 0; }
.rail-item .ic svg {
  width: 15px; height: 15px;
  fill: none; stroke: currentColor; stroke-width: 1.7;
  stroke-linecap: round; stroke-linejoin: round;
}
.rail-item b {
  flex: 1; min-width: 0; text-align: left;
  font-size: 13px; font-weight: 600; color: var(--ink);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.rail-row:hover .rail-item { background: rgba(255, 255, 255, 0.6); }
.rail-row.on .rail-item {
  background: rgba(255, 255, 255, 0.92);
  border-color: var(--line);
  box-shadow: 0 1px 2px rgba(23, 32, 26, 0.05);
}
.rail-row.on .rail-item .ic { color: var(--green); }
.rail-row.on .rail-item b { font-weight: 600; }

.rail-row.sub .rail-item { background: rgba(255, 255, 255, 0.5); }
.rail-row.sub .rail-item .ic { color: var(--green); }

.badge {
  flex-shrink: 0;
  min-width: 18px; height: 18px; padding: 0 5px;
  display: grid; place-items: center;
  border-radius: var(--r-pill);
  font-size: 10.5px; font-weight: 700;
  color: #fff; background: var(--amber);
}

.beta {
  flex-shrink: 0;
  font-size: 10px; font-weight: 700; letter-spacing: 0.08em;
  color: var(--amber);
  padding: 2px 5px; border-radius: 4px;
  background: rgba(199, 116, 0, 0.12);
}

.rail-acts {
  position: absolute; right: 5px; top: 50%; transform: translateY(-50%);
  display: flex; gap: 2px;
  padding-left: 14px;
  background: linear-gradient(90deg, rgba(255, 255, 255, 0) 0%, rgba(255, 255, 255, 0.94) 34%);
  opacity: 0;
  transition: opacity 0.13s;
  pointer-events: none;
}
.rail-row:hover .rail-acts,
.rail-acts:focus-within { opacity: 1; pointer-events: auto; }
.act {
  width: 21px; height: 21px; display: grid; place-items: center;
  border-radius: 6px; color: var(--dim);
  transition: background 0.13s, color 0.13s;
}
.act svg {
  width: 13px; height: 13px;
  fill: none; stroke: currentColor; stroke-width: 1.8;
  stroke-linecap: round; stroke-linejoin: round;
}
.act:hover { background: rgba(26, 157, 95, 0.12); color: var(--green); }

.cur { font-size: 11.5px; color: var(--dim); flex-shrink: 0; }
.caret { font-size: 10.5px; color: var(--dim); transition: transform 0.18s; flex-shrink: 0; }
.caret.open { transform: rotate(180deg); }

.sec-head {
  display: flex; align-items: center; justify-content: space-between;
  padding: 2px 4px 0;
  font-size: 11px; font-weight: 700; letter-spacing: 0.06em;
  color: var(--dim); text-transform: uppercase;
  flex-shrink: 0;
}
.sec-head em {
  font-size: 11px; font-weight: 700; color: var(--ink);
  padding: 2px 7px; border-radius: var(--r-pill);
  background: rgba(255, 255, 255, 0.86); border: 1px solid var(--line);
}

.ns-list { display: flex; flex-direction: column; gap: 3px; flex: 1; margin: 0 -4px; padding: 0 4px; }

.rail-foot {
  flex-shrink: 0;
  margin-top: 2px;
  padding-top: 8px;
  border-top: 1px solid var(--line);
}

.ns-row {
  position: relative; display: flex; align-items: center;
  border-radius: var(--r-sm);
  border: 1px solid transparent;
  transition: background 0.14s, border-color 0.14s;
}
.ns-row:hover { background: rgba(255, 255, 255, 0.66); }
.ns-row.on {
  background: rgba(255, 255, 255, 0.92);
  border-color: var(--line);
  box-shadow: 0 1px 2px rgba(23, 32, 26, 0.05);
}

.ns-item {
  flex: 1; min-width: 0;
  text-align: left;
  display: flex; flex-direction: column; gap: 2px;
  padding: 8px 10px;
}
.ns-item b {
  font-size: 13px; font-weight: 600; color: var(--ink);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.ns-item span { font-size: 11.5px; color: var(--dim); }

.ns-acts {
  position: absolute; right: 4px; top: 50%; transform: translateY(-50%);
  display: flex; gap: 2px;
  padding-left: 16px;
  background: linear-gradient(90deg, rgba(255, 255, 255, 0) 0%, rgba(255, 255, 255, 0.96) 36%);
  opacity: 0;
  pointer-events: none;
  transition: opacity 0.13s;
}
.ns-row:hover .ns-acts,
.ns-acts:focus-within { opacity: 1; pointer-events: auto; }

.act.del:hover { background: rgba(180, 68, 58, 0.12); color: #b4443a; }

.ns-edit {
  width: 100%; padding: 7px 9px;
  font-size: 12.5px; color: var(--ink);
  background: #fff;
  border: 1px solid var(--green);
  border-radius: var(--r-sm);
  outline: none;
}
</style>
