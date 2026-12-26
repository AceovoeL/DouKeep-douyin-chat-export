<script setup>
import { computed, onBeforeUnmount, ref } from 'vue'

const props = defineProps({ data: { type: Object, required: true } })
const emit = defineEmits(['later'])
const busy = ref(false)
const error = ref('')
let pollTimer = 0
let stopped = false

const versions = computed(() => (Array.isArray(props.data?.versions) ? props.data.versions : []))
const rangeText = computed(() => 'v' + (props.data?.from_version || '?') + ' → v' + (props.data?.to_version || '?'))

function escapeHtml(raw) {
  return String(raw || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;')
}

function renderInline(raw) {
  const bt = String.fromCharCode(96)
  return escapeHtml(raw)
    .replace(new RegExp(bt + '([^' + bt + ']+)' + bt, 'g'), '<code>$1</code>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>')
    .replace(/\\-/g, '-')
}

function renderMarkdown(text) {
  const lines = String(text || '').split(/\r?\n/)
  let html = ''
  let list = ''
  const flush = () => {
    if (list) {
      html += '</' + list + '>'
      list = ''
    }
  }
  for (const raw of lines) {
    const line = raw.trim()
    if (!line) { flush(); continue }
    const head = line.match(/^#{1,6}\s+(.*)$/)
    if (head) { flush(); html += '<h4>' + renderInline(head[1]) + '</h4>'; continue }
    const ordered = line.match(/^\d+[.)]\s+(.*)$/)
    if (ordered) {
      if (list !== 'ol') { flush(); html += '<ol>'; list = 'ol' }
      html += '<li>' + renderInline(ordered[1]) + '</li>'
      continue
    }
    const bullet = line.match(/^[-*]\s+(.*)$/)
    if (bullet) {
      if (list !== 'ul') { flush(); html += '<ul>'; list = 'ul' }
      html += '<li>' + renderInline(bullet[1]) + '</li>'
      continue
    }
    flush()
    html += '<p>' + renderInline(line) + '</p>'
  }
  flush()
  return html
}

function later() {
  if (busy.value) return
  emit('later')
}

function stopWaiting() {
  stopped = true
  if (pollTimer) {
    clearTimeout(pollTimer)
    pollTimer = 0
  }
}

function waitForRestart() {
  const started = Date.now()
  let sawDown = false
  let sawRestarting = false
  const tick = async () => {
    if (stopped) return
    let alive = false
    let body = null
    try {
      const r = await fetch('/api/update/pending', { cache: 'no-store' })
      alive = r.ok
      if (alive) body = await r.json().catch(() => null)
    } catch {
      alive = false
    }
    if (!alive) sawDown = true
    if (alive && body && body.status === 'restarting') sawRestarting = true
    if (alive && (sawDown || (sawRestarting && body && body.status !== 'restarting'))) {
      stopWaiting()
      window.location.reload()
      return
    }
    if (Date.now() - started > 180000) {
      stopWaiting()
      busy.value = false
      error.value = '服务还没起来，请查看日志后手动刷新页面'
      return
    }
    pollTimer = window.setTimeout(tick, 2000)
  }
  tick()
}

async function confirmRestart() {
  if (busy.value) return
  busy.value = true
  error.value = ''
  try {
    const res = await fetch('/api/update/restart', { method: 'POST' })
    const body = await res.json().catch(() => ({}))
    if (!res.ok || body.ok === false) {
      const err = new Error(body.error || ('HTTP ' + res.status))
      err.code = body.code
      throw err
    }
    waitForRestart()
  } catch (e) {
    busy.value = false
    error.value = (e && e.code === 'dev_mode')
      ? '开发模式下由前端自动重载，请手动刷新页面'
      : '重启失败：' + ((e && e.message) || e)
  }
}

onBeforeUnmount(stopWaiting)
</script>

<template>
  <div class="confirm-modal update-ready-modal" @click.self="later">
    <div class="confirm-dialog ab-dialog modal-fade-panel" role="dialog" aria-modal="true" aria-labelledby="viewerUpdateReadyTitle">
      <div class="confirm-head">
        <div class="confirm-icon ab-icon" aria-hidden="true">⇪</div>
        <div style="min-width:0">
          <div class="confirm-title" id="viewerUpdateReadyTitle">新版本已就绪</div>
          <div class="ab-version-range">{{ rangeText }}</div>
        </div>
      </div>
      <div class="ab-dialog-body">
        <div class="ab-dialog-sub">各版本更新内容</div>
        <div class="ab-rels">
          <div v-for="(item, index) in versions" :key="item.version || index" class="ab-rel">
            <div class="ab-rel-head">
              <span class="ab-rel-v">v{{ item.version }}</span>
              <span v-if="item.date" class="ab-rel-date">{{ item.date }}</span>
              <span v-if="index === 0" class="ab-rel-latest">最新</span>
              <a v-if="item.url" class="ab-rel-link" :href="item.url" target="_blank" rel="noopener noreferrer">发布页 ↗</a>
            </div>
            <div class="ab-rel-body">
              <div v-if="item.body && item.body.trim()" class="ab-md" v-html="renderMarkdown(item.body)"></div>
              <div v-else class="ab-loading">这一版没有填写更新说明。</div>
            </div>
          </div>
          <div v-if="!versions.length" class="ab-loading">这一版没有填写更新说明。</div>
        </div>
      </div>
      <div class="ab-dialog-note">新版本已经下载并替换了代码，重启服务后生效。聊天记录、设置等数据不受影响。</div>
      <div class="confirm-actions">
        <button class="btn btn-outline" type="button" :disabled="busy" @click="later">稍后再说</button>
        <button class="btn btn-primary" type="button" :disabled="busy" @click="confirmRestart">{{ busy ? '正在重启服务…' : '重启服务' }}</button>
      </div>
      <div v-if="error" class="update-ready-error">{{ error }}</div>
    </div>
  </div>
</template>

<style scoped>
.confirm-modal {
  position: fixed;
  inset: 0;
  z-index: 10000;
  display: grid;
  place-items: center;
  padding: 24px;
  background: var(--dialog-mask);
  -webkit-backdrop-filter: blur(18px) saturate(1.3);
  backdrop-filter: blur(18px) saturate(1.3);
  animation: modalFadeIn 0.16s ease-out;
}
.confirm-dialog {
  width: min(620px, 100%);
  padding: 24px 24px 20px;
  background: color-mix(in srgb, var(--dialog-bg) 92%, transparent);
  -webkit-backdrop-filter: blur(26px) saturate(1.4);
  backdrop-filter: blur(26px) saturate(1.4);
  border: 0;
  border-radius: 18px;
  box-shadow: var(--dialog-shadow);
  animation: modalSlideIn 0.18s ease-out;
  max-height: calc(100vh - 48px);
  overflow-y: auto;
  display: flex;
  flex-direction: column;
}
.confirm-head { display: flex; align-items: flex-start; gap: 12px; }
.confirm-icon {
  width: 38px;
  height: 38px;
  flex: 0 0 auto;
  display: grid;
  place-items: center;
  border-radius: 12px;
  font-size: 19px;
  font-weight: 800;
  line-height: 1;
}
.ab-icon { color: var(--accent); background: color-mix(in srgb, var(--accent) 14%, transparent); }
.confirm-title { color: var(--dialog-title); font-size: 16px; font-weight: 700; line-height: 1.4; }
.ab-version-range { margin-top: 5px; font-size: 12px; color: var(--dialog-hint); font-family: var(--font-mono); }
.ab-dialog-body { margin-top: 16px; display: flex; flex-direction: column; flex: 1 1 auto; min-height: 0; }
.ab-dialog-sub { font-size: 12px; font-weight: 600; color: var(--dialog-text); margin-bottom: 7px; }
.ab-rels { margin-top: 12px; display: flex; flex-direction: column; gap: 8px; flex: 1 1 auto; min-height: 0; overflow-y: auto; padding-right: 2px; }
.ab-rels > * { flex-shrink: 0; }
.ab-rel { border: 1px solid var(--dialog-divider); border-radius: 10px; overflow: hidden; background: color-mix(in srgb, var(--dialog-bg) 72%, transparent); }
.ab-rel-head {
  display: flex;
  align-items: center;
  gap: 9px;
  flex-wrap: wrap;
  padding: 8px 12px;
  background: color-mix(in srgb, var(--accent) 12%, transparent);
  border-bottom: 1px solid var(--dialog-divider);
}
.ab-rel-v { font-size: 12px; font-weight: 700; color: var(--accent); letter-spacing: 0.2px; font-family: var(--font-mono); }
.ab-rel-date { font-size: 11px; color: var(--dialog-hint); font-variant-numeric: tabular-nums; }
.ab-rel-latest { font-size: 10px; font-weight: 600; color: var(--accent); opacity: 0.75; }
.ab-rel-link { margin-left: auto; font-size: 11px; color: var(--accent); text-decoration: none; font-weight: 600; white-space: nowrap; }
.ab-rel-link:hover { text-decoration: underline; }
.ab-rel-body { padding: 10px 12px 11px; }
.ab-md { font-size: 12px; color: var(--dialog-text); line-height: 1.72; }
.ab-md :deep(h4) { margin: 11px 0 6px; font-size: 12px; font-weight: 700; color: var(--dialog-title); }
.ab-md :deep(h4:first-child) { margin-top: 0; }
.ab-md :deep(p) { margin: 0 0 7px; }
.ab-md :deep(p:last-child) { margin-bottom: 0; }
.ab-md :deep(ol), .ab-md :deep(ul) { margin: 0 0 8px; padding-left: 20px; }
.ab-md :deep(li) { margin: 2px 0; }
.ab-md :deep(strong) { color: var(--dialog-title); font-weight: 600; }
.ab-md :deep(code) { padding: 1px 5px; border-radius: 4px; background: var(--surface-soft); font-family: var(--font-mono); font-size: 11px; }
.ab-md :deep(a) { color: var(--accent); text-decoration: none; }
.ab-md :deep(a:hover) { text-decoration: underline; }
.ab-loading { padding: 14px; text-align: center; font-size: 12px; color: var(--dialog-hint); }
.ab-dialog-note {
  margin-top: 13px;
  font-size: 11px;
  color: var(--dialog-hint);
  line-height: 1.7;
  padding: 9px 11px;
  border-radius: 9px;
  background: var(--surface-soft);
}
.confirm-actions { display: flex; justify-content: flex-end; gap: 10px; margin-top: 22px; }
.btn { border: 0; border-radius: 9px; padding: 8px 20px; box-shadow: none; font-weight: 600; cursor: pointer; font-size: 13px; }
.btn-outline { background: var(--dialog-cancel-bg); color: var(--dialog-cancel-fg); }
.btn-outline:hover:not(:disabled) { background: var(--dialog-cancel-bg-hover); }
.btn-primary { background: var(--accent); color: #fff; }
.btn-primary:hover:not(:disabled) { filter: brightness(1.08); }
.btn:disabled { opacity: 0.4; cursor: not-allowed; }
.btn:active:not(:disabled) { transform: scale(0.97); }
.update-ready-error { margin-top: 12px; color: var(--dialog-danger); font-size: 12px; line-height: 1.6; }
@keyframes modalFadeIn { from { opacity: 0; } to { opacity: 1; } }
@keyframes modalSlideIn { from { opacity: 0; transform: translateY(5px) scale(0.98); } to { opacity: 1; transform: none; } }
@media (max-width: 780px) { .ab-rel-date { display: none; } }
@media (prefers-reduced-motion: reduce) { .confirm-modal, .confirm-dialog { animation: none; } }
</style>
