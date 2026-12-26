<script setup>
import { computed, ref, onMounted, onUnmounted, nextTick, watch } from 'vue'
import ConversationList from './components/ConversationList.vue'
import MessageList from './components/MessageList.vue'
import SearchBar from './components/SearchBar.vue'
import ScreenshotView from './components/ScreenshotView.vue'
import InsightsModal from './components/InsightsModal.vue'
import UpdateRestartModal from './components/UpdateRestartModal.vue'
import {
  applyAppearance,
  cachedAppearance,
  fetchAppearance,
  setThemeOverride,
  themeOverride,
} from './lib/appearance.js'
import { cutoffLabel } from './lib/insightMeta.js'

// 截图模式：后端 headless 浏览器访问 /screenshot?...&token=<临时token>
const isScreenshotMode = location.pathname === '/screenshot'

const activeConversation = ref(null)
const searchHighlight = ref('')
const jumpToMsgId = ref(null)
// 群邀请卡「发消息」的并发保护。请求号挡住「先点的邀请卡被后点的盖掉」；
// 选择标记挡住「用户已经自己点了别的会话，结果又被这个慢响应拽走」。
let openConversationRequestId = 0
let selectionEpoch = 0
const mobileLayout = window.matchMedia('(max-width: 768px)')
// 手机端还没选会话时直接展开会话列表，省一次点击
const sidebarOpen = ref(true)
const syncSidebarLayout = () => { sidebarOpen.value = !mobileLayout.matches || !activeConversation.value }
mobileLayout.addEventListener('change', syncSidebarLayout)
onUnmounted(() => mobileLayout.removeEventListener('change', syncSidebarLayout))
// 侧栏 / 查找面板收放的过渡时长，跟 CSS 里的 --dur-panel-open 对齐
const PANEL_ANIM_MS = 300
// 过渡期间临时关掉毛玻璃：每帧重算一次大面积模糊，正是之前收起、展开卡顿的主因
const panelsAnimating = ref(false)
let panelsAnimTimer = 0
function markPanelsAnimating() {
  panelsAnimating.value = true
  clearTimeout(panelsAnimTimer)
  panelsAnimTimer = setTimeout(() => { panelsAnimating.value = false }, PANEL_ANIM_MS + 40)
}
onUnmounted(() => clearTimeout(panelsAnimTimer))
// 只改状态，动画交给 CSS：桌面端收放会话栏的宽度，手机端平移整块面板
function setSidebarOpen(open) {
  if (sidebarOpen.value === open) return
  markPanelsAnimating()
  sidebarOpen.value = open
}
const searchOpen = ref(false)
// 手机端点结果跳转后，查找面板只隐藏不卸载，再点"查找"能回到原来的结果
const searchMounted = ref(false)
// 数据洞察弹窗开关
const insightsOpen = ref(false)
// 工具栏里「数据统计截止至 …」：和弹窗顶部同一套规则，没有采集记录就不显示
const cutoffLabelText = computed(() => cutoffLabel(activeConversation.value?.collected_at || 0))
const readerLayout = ref(null)
// 等两帧再改状态：先让面板以「收起」的姿态完成排版，展开时才知道从哪儿开始滑
function nextFrames() {
  return new Promise(resolve => {
    if (typeof requestAnimationFrame === 'function') requestAnimationFrame(() => requestAnimationFrame(resolve))
    else setTimeout(resolve, 16)
  })
}
let searchToggleSeq = 0
async function setSearchOpen(open) {
  if (searchOpen.value === open) return
  const seq = ++searchToggleSeq
  const list = readerLayout.value?.querySelector('.msg-list')
  // 面板占位一变，聊天区宽度跟着变、文字重新折行：先记住现在读到的位置，动画结束再补回来
  const bottom = !!list && list.scrollHeight - list.scrollTop - list.clientHeight < 2
  const top = list?.getBoundingClientRect().top || 0
  const anchor = list && [...list.querySelectorAll(':scope > .msg-item')]
    .find(row => row.getBoundingClientRect().bottom > top)
  const offset = anchor?.getBoundingClientRect().top
  markPanelsAnimating()
  if (open) {
    searchMounted.value = true
    await nextTick()
    await nextFrames()
    if (seq !== searchToggleSeq) return
  }
  searchOpen.value = open
  await new Promise(resolve => setTimeout(resolve, PANEL_ANIM_MS))
  if (seq !== searchToggleSeq || !list?.isConnected) return
  if (bottom) list.scrollTop = list.scrollHeight - list.clientHeight
  else if (anchor?.isConnected) list.scrollTop += anchor.getBoundingClientRect().top - offset
}
function closeSearch() {
  setSearchOpen(false).then(() => {
    if (!searchOpen.value) searchMounted.value = false
  })
}

// Auth
const authChecking = ref(true)
const authenticated = ref(false)
const loginPassword = ref('')
const loginError = ref('')
const authToken = ref(localStorage.getItem('authToken') || '')
const updateReadyData = ref(null)

async function checkUpdateReady() {
  if (isScreenshotMode) return
  try {
    const res = await fetch('/api/update/pending', { cache: 'no-store' })
    if (!res.ok) return
    const data = await res.json()
    if (data && data.update_ready) updateReadyData.value = data
  } catch {}
}

// 打开查看器（登录完成后）检查是否有已下载好的新版本等待重启
watch(authenticated, (ok) => { if (ok) checkUpdateReady() }, { immediate: true })
if (isScreenshotMode) {
  const qsToken = new URLSearchParams(location.search).get('token')
  if (qsToken) authToken.value = qsToken
}

async function checkAuth() {
  try {
    const headers = authToken.value ? { Authorization: `Bearer ${authToken.value}` } : {}
    const res = await fetch('/api/auth/check', { headers })
    const data = await res.json()
    if (!data.need_password || data.authenticated) {
      authenticated.value = true
    }
  } catch {}
  authChecking.value = false
}

async function doLogin() {
  loginError.value = ''
  try {
    const res = await fetch('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ password: loginPassword.value }),
    })
    if (!res.ok) {
      const data = await res.json().catch(() => ({}))
      if (data.error === 'login_locked' && data.locked_seconds) {
        // 连续输错太多次：整个登录入口锁住了（本机不会走到这里，外来设备才会）
        const at = new Date(Date.now() + data.locked_seconds * 1000)
        const when = data.locked_seconds > 3600 ? at.toLocaleString() : at.toLocaleTimeString()
        loginError.value = '尝试次数过多，登录已暂时锁定，大约 ' + when + ' 后可以再试'
      } else if (data.error === 'device_paused') {
        loginError.value = '这台设备因多次输错密码已被暂停，请在运行服务的那台电脑上解除'
      } else {
        loginError.value = '密码错误'
      }
      return
    }
    const data = await res.json()
    authToken.value = data.token
    localStorage.setItem('authToken', data.token)
    authenticated.value = true
  } catch {
    loginError.value = '登录失败'
  }
}

// Inject auth token into all fetch requests; a 401 means the token is no
// longer valid (e.g. the password was changed): drop back to the login screen
// right away instead of letting every request fail silently.
const _origFetch = window.fetch
window.fetch = function(url, opts = {}) {
  if (authToken.value && typeof url === 'string' && url.startsWith('/api/')) {
    opts.headers = opts.headers || {}
    if (opts.headers instanceof Headers) {
      opts.headers.set('Authorization', `Bearer ${authToken.value}`)
    } else {
      opts.headers['Authorization'] = `Bearer ${authToken.value}`
    }
  }
  const promise = _origFetch.call(this, url, opts)
  if (typeof url === 'string' && url.startsWith('/api/')) {
    promise.then(async response => {
      if (response.status !== 401 || !authenticated.value) return
      // 分清是哪道锁出了问题：访问密码失效去解锁页，面板密码失效弹登录框
      try {
        const data = await response.clone().json()
        if (data && data.error === 'lan_access_password_required') {
          location.href = '/access?next=' + encodeURIComponent('/')
          return
        }
      } catch { /* body 不是 JSON：按面板密码失效处理 */ }
      // 登录态作废（多半是主人改了密码）：清 token、回登录框重新输
      authToken.value = ''
      localStorage.removeItem('authToken')
      authenticated.value = false
    }).catch(() => {})
  }
  return promise
}

onMounted(async () => {
  if (isScreenshotMode) return  // 截图模式由 ScreenshotView 按 theme 参数自己套用外观
  checkAuth()
  const payload = await fetchAppearance()
  if (!payload) return
  appearance.value = payload
  applyAppearance(payload, { theme: overrideId.value || undefined })
})

const themes = [
  { id: 'dark',   label: '深蓝', color: '#1a1a2e' },
  { id: 'wechat', label: '微信', color: '#95ec69' },
  { id: 'light',  label: '浅色', color: '#ffffff' },
  { id: 'warm',   label: '暖棕', color: '#8b5e3c' },
  { id: 'purple', label: '紫夜', color: '#6a2fad' },
]
themes.unshift({ id: null, label: '服务器样式', color: '#8a8f9c' })

const BUILTIN_DOT_COLORS = { dark: '#1a1a2e', wechat: '#95ec69', light: '#ffffff', warm: '#8b5e3c', purple: '#6a2fad' }

// 服务器上的外观配置（接口返回的 {appearance, defaults, fonts}）。拿不到时保持
// style.css 里的默认外观，不影响使用。
const appearance = ref(cachedAppearance())
const overrideId = ref(themeOverride())
const currentTheme = computed(() => overrideId.value || appearance.value?.appearance?.viewer?.theme || 'dark')

// 右上角圆点：第一颗是「跟随服务器样式」，其余是内置主题的本机临时覆盖。
function themeDotColor(t) {
  if (t.id) return t.color
  const viewer = appearance.value?.appearance?.viewer
  if (viewer?.theme === 'custom') return viewer.colors?.accent || '#8a8f9c'
  return BUILTIN_DOT_COLORS[viewer?.theme] || '#8a8f9c'
}

applyAppearance(appearance.value, { theme: overrideId.value || undefined })

// 主题切换：整页快照交叉淡化。以前给每个元素挂颜色过渡，长会话里上万个节点
// 同时重算样式、重绘文字，切一次掉一次帧；快照淡化只花两张位图，跟元素数量无关。
function applyTheme(id, animate = false) {
  // id 为 null 表示「跟随服务器样式」；否则只是本机临时覆盖，不影响别人。
  overrideId.value = id || null
  setThemeOverride(id || null)
  const paint = () => applyAppearance(appearance.value, { theme: id || undefined })
  const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches
  if (!animate || reduce || typeof document.startViewTransition !== 'function') {
    paint()
    return
  }
  document.startViewTransition(paint)
}

// 从列表点进来时会话对象已经带火花/采集时间；搜索结果只带 id 和名字，
// 这时后台补一次会话详情再合并，头部才能显示火花、数据洞察才有截止时间。
function hydrateConversationMeta(convId) {
  if (!convId) return
  fetch(`/api/conversations/${encodeURIComponent(convId)}`)
    .then((res) => (res.ok ? res.json() : null))
    .then((detail) => {
      if (!detail || activeConversation.value?.conv_id !== convId) return
      // 就地合并，别换成新对象：换对象会让 MessageList 的会话 watcher 再跑一次，
      // 把正在进行的「跳转到搜索结果」那次加载顶成过期请求（表现是一直转圈、跳不过去）。
      Object.assign(activeConversation.value, detail)
    })
    .catch(() => {})
}

function selectConversation(conv) {
  selectionEpoch++
  activeConversation.value = conv
  searchHighlight.value = ''
  if (mobileLayout.matches) setSidebarOpen(false)
  if (conv?.conv_id && conv.spark_days === undefined) hydrateConversationMeta(conv.conv_id)
}

function onConversationDeleted(convId) {
  if (activeConversation.value?.conv_id === convId) {
    selectionEpoch++
    activeConversation.value = null
  }
}

function navigateToMessage(item) {
  selectionEpoch++
  activeConversation.value = {
    conv_id: item.conv_id,
    name: item.conv_name || '未知',
  }
  hydrateConversationMeta(item.conv_id)
  searchHighlight.value = item.search_query ?? ''
  jumpToMsgId.value = item.msg_id || null
  // 手机端查找面板盖住了聊天区，跳转后先收起它（覆盖层，不影响聊天区排版，无需滚动锚定）
  if (mobileLayout.matches) {
    searchToggleSeq++
    markPanelsAnimating()
    searchOpen.value = false
  }
}

// 群邀请卡上的「发消息」：跳到被邀请的那个群。群名问后端要（卡片里带的是
// 拉你进群那会儿的名字，可能已经改过），后端说没有这个会话就什么都不做 ——
// MessageList 只在确认归档过这个群时才画按钮。
async function openConversation(conv) {
  if (!conv?.conv_id || activeConversation.value?.conv_id === conv.conv_id) return
  const requestId = ++openConversationRequestId
  const epoch = selectionEpoch
  try {
    const res = await fetch(`/api/conversations/${encodeURIComponent(conv.conv_id)}`)
    if (!res.ok) return
    const detail = await res.json()
    // 响应回来时已经不是最新那次请求，或者用户在这期间自己选过会话了：都不切，
    // 否则一张慢卡的响应会把用户刚点开的会话拽走。
    if (requestId !== openConversationRequestId || epoch !== selectionEpoch) return
    selectConversation(detail)
  } catch {}
}
</script>

<template>
  <!-- Screenshot mode: chrome-less static render for headless capture -->
  <ScreenshotView v-if="isScreenshotMode" />
  <!-- Loading -->
  <div v-else-if="authChecking" class="login-screen">
    <div class="login-box">
      <div class="login-loading"><span class="ui-spinner"></span>正在检查登录状态</div>
    </div>
  </div>
  <!-- Login -->
  <div v-else-if="!authenticated" class="login-screen">
    <div class="login-box">
      <div class="login-title">抖音聊天记录</div>
      <div class="login-subtitle">请输入密码</div>
      <form @submit.prevent="doLogin" class="login-form">
        <input
          v-model="loginPassword"
          type="password"
          placeholder="密码"
          class="login-input"
          autofocus
        />
        <button type="submit" class="login-btn">登录</button>
      </form>
      <div v-if="loginError" class="login-error" role="alert">{{ loginError }}</div>
    </div>
  </div>
  <!-- Main app -->
  <div v-else class="app-layout" :class="{ 'panels-animating': panelsAnimating }">
    <div class="sidebar-overlay" :class="{ visible: sidebarOpen }" @click="setSidebarOpen(false)"></div>
    <div id="conversation-sidebar" class="app-sidebar" :class="{ open: sidebarOpen }" :inert="!sidebarOpen">
      <ConversationList
        :activeId="activeConversation?.conv_id"
        @select="selectConversation"
        @deleted="onConversationDeleted"
      />
    </div>
    <div class="app-main">
      <div class="app-toolbar">
        <button class="sidebar-toggle" :aria-label="sidebarOpen ? '收起会话列表' : '展开会话列表'" :title="sidebarOpen ? '收起会话列表' : '展开会话列表'" :aria-expanded="sidebarOpen" aria-controls="conversation-sidebar" @click="setSidebarOpen(!sidebarOpen)">
          <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M9 4v16"/></svg>
        </button>
        <div class="app-title">抖音聊天记录</div>
        <button class="search-toggle" :disabled="!activeConversation" :aria-expanded="searchOpen" @click="setSearchOpen(!searchOpen)">⌕ 查找聊天记录</button>
        <button class="search-toggle insights-toggle" :disabled="!activeConversation" @click="insightsOpen = true">📊 数据洞察</button>
        <span v-if="cutoffLabelText" class="toolbar-cutoff">{{ cutoffLabelText }}</span>
        <div class="theme-switcher">
          <button
            v-for="t in themes"
            :key="t.id || 'server'"
            class="theme-btn"
            :class="{ active: currentTheme === t.id }"
            :title="t.label"
            :style="{ background: themeDotColor(t) }"
            @click="applyTheme(t.id, true)"
          />
        </div>
      </div>
      <div ref="readerLayout" class="reader-layout">
        <MessageList
          :conversation="activeConversation"
          :searchHighlight="searchHighlight"
          :jumpToMsgId="jumpToMsgId"
          @jumped="jumpToMsgId = null"
          @openConversation="openConversation"
        />
        <div v-if="searchMounted && activeConversation" class="search-slot" :class="{ open: searchOpen }" :inert="!searchOpen">
          <SearchBar :convId="activeConversation.conv_id" :convName="activeConversation.name" @navigate="navigateToMessage" @close="closeSearch" />
        </div>
      </div>
      <InsightsModal
        :open="insightsOpen"
        :convId="activeConversation?.conv_id || ''"
        :convName="activeConversation?.name || ''"
        :collectedAt="activeConversation?.collected_at || 0"
        :sparkDays="activeConversation?.spark_days || 0"
        :sparkIcon="activeConversation?.spark_icon || ''"
        :sparkNote="activeConversation?.spark_note || ''"
        @close="insightsOpen = false"
      />
      <Transition name="modal-fade">
        <UpdateRestartModal
          v-if="updateReadyData"
          :data="updateReadyData"
          @later="updateReadyData = null"
        />
      </Transition>
    </div>
  </div>
</template>

<style scoped>
/* 侧栏 / 查找面板收放：只改外层宽度，内容按固定宽度被裁切，聊天区平滑补位。
   过渡期间临时摘掉毛玻璃 —— 大面积 backdrop-filter 每帧都要重算一次，是之前卡顿的主因。 */
@media (prefers-reduced-motion: no-preference) {
  .app-layout.panels-animating :deep(.conv-list),
  .app-layout.panels-animating :deep(.search-panel) {
    -webkit-backdrop-filter: none;
    backdrop-filter: none;
  }
}

.reader-layout { display: flex; flex: 1; min-height: 0; overflow: hidden; position: relative; }
.reader-layout > .msg-panel { min-width: 0; }
/* 查找面板：桌面端占位宽度从 0 长到 320px，面板自身固定 320px 宽，收放时被裁切而不是重排 */
.search-slot {
  --search-panel-width: 320px;
  flex: 0 0 0;
  width: 0;
  min-height: 0;
  overflow: hidden;
  transition: flex-basis var(--dur-panel-close) var(--ease-panel-close),
    width var(--dur-panel-close) var(--ease-panel-close);
}
.search-slot.open {
  flex-basis: 320px;
  width: 320px;
  transition: flex-basis var(--dur-panel-open) var(--ease-panel-open),
    width var(--dur-panel-open) var(--ease-panel-open);
}
/* 桌面端：查找面板自己也会跟着滑一段 + 淡入淡出，跟外层的收放同一节奏。
   窄屏下面板是整块平移的浮层（见下面 800px 那段），这里不掺和。 */
@media (min-width: 801px) {
  .search-slot :deep(.search-panel) {
    transform: translateX(calc(var(--panel-travel) * var(--search-panel-width)));
    opacity: 0;
    transition: transform var(--dur-panel-close) var(--ease-panel-close),
      opacity var(--dur-panel-close) var(--ease-panel-close);
  }
  .search-slot.open :deep(.search-panel) {
    transform: none;
    opacity: 1;
    transition: transform var(--dur-panel-open) var(--ease-panel-open),
      opacity var(--dur-panel-open) var(--ease-panel-open);
  }
}
/* 窄屏：面板压在聊天区上滑进滑出，聊天区宽度不变，不触发重排 */
@media (max-width: 800px) {
  .search-slot,
  .search-slot.open {
    --search-panel-width: 100%;
    position: absolute;
    inset: 0 0 0 auto;
    flex: none;
    width: min(340px, 100%);
    z-index: 120;
    transform: translateX(100%);
    opacity: 0;
    pointer-events: none;
    transition: transform var(--dur-base) var(--ease-out), opacity var(--dur-base) var(--ease-out), box-shadow var(--dur-base) var(--ease-out);
  }
  .search-slot.open {
    transform: none;
    opacity: 1;
    pointer-events: auto;
    box-shadow: -8px 0 28px #0003;
  }
}
/* 手机竖屏：查找面板占满聊天区，不留一条看不清的聊天缝 */
@media (max-width: 600px) {
  .search-slot,
  .search-slot.open { width: 100%; }
  .search-slot.open { box-shadow: none; }
}
.search-toggle { padding: 6px 13px; background: var(--surface-soft); color: var(--text-secondary); border: 1px solid transparent; border-radius: 999px; font-size: 12.5px; font-weight: 500; cursor: pointer; white-space: nowrap; transition: color var(--dur-fast) var(--ease-out), background var(--dur-fast) var(--ease-out), border-color var(--dur-fast) var(--ease-out), transform var(--dur-fast) var(--ease-out); }
.search-toggle:hover:not(:disabled) { color: var(--text-primary); background: color-mix(in srgb, var(--accent) 12%, transparent); }
.search-toggle[aria-expanded="true"] { color: var(--accent); background: color-mix(in srgb, var(--accent) 16%, transparent); }
.search-toggle:active:not(:disabled) { transform: scale(0.97); }
.search-toggle:disabled { opacity: .4; cursor: default; }
.toolbar-cutoff { font-size: 12px; color: var(--text-muted); white-space: nowrap; font-variant-numeric: tabular-nums; }

.login-screen {
  display: flex;
  align-items: center;
  justify-content: center;
  height: 100vh;
  background: color-mix(in srgb, var(--bg-primary) 58%, transparent);
  -webkit-backdrop-filter: blur(26px) saturate(1.2);
  backdrop-filter: blur(26px) saturate(1.2);
}
.login-box {
  text-align: center;
  padding: 40px;
  background: var(--glass-bg);
  -webkit-backdrop-filter: blur(var(--glass-blur)) saturate(var(--glass-saturate));
  backdrop-filter: blur(var(--glass-blur)) saturate(var(--glass-saturate));
  border-radius: 20px;
  border: 1px solid var(--glass-ring);
  min-width: 300px;
  animation: login-in var(--dur-base) var(--ease-out) both;
  box-shadow: var(--glass-shadow), var(--glass-sheen);
}
@keyframes login-in {
  from { opacity: 0; transform: translateY(10px) scale(0.985); }
  to { opacity: 1; transform: none; }
}
.login-title {
  font-size: 22px;
  font-weight: 700;
  color: var(--accent);
  margin-bottom: 6px;
}
.login-subtitle {
  font-size: 14px;
  color: var(--text-muted);
  margin-bottom: 24px;
}
.login-form {
  display: flex;
  flex-direction: column;
  gap: 12px;
}
.login-input {
  padding: 10px 14px;
  border: 1px solid var(--glass-ring);
  border-radius: 10px;
  background: color-mix(in srgb, var(--bg-primary) 70%, transparent);
  color: var(--text-primary);
  font-size: 15px;
  outline: none;
  text-align: center;
  transition: border-color var(--dur-fast), box-shadow var(--dur-fast);
}
.login-input:focus {
  border-color: var(--accent);
  box-shadow: 0 0 0 3px color-mix(in srgb, var(--accent) 18%, transparent);
}
.login-btn {
  padding: 10px;
  border: none;
  border-radius: 8px;
  background: var(--accent);
  color: #fff;
  font-size: 15px;
  font-weight: 600;
  cursor: pointer;
  transition: filter 0.15s, transform 0.15s;
}
.login-btn:hover {
  filter: brightness(1.15);
}
.login-btn:active {
  transform: scale(0.985);
}
.login-error {
  margin-top: 12px;
  color: #ff4d4f;
  font-size: 13px;
  animation: login-shake 0.32s var(--ease-out);
}
@keyframes login-shake {
  0%, 100% { transform: translateX(0); }
  20% { transform: translateX(-5px); }
  40% { transform: translateX(4px); }
  60% { transform: translateX(-3px); }
  80% { transform: translateX(2px); }
}
.login-loading {
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  color: var(--text-muted);
  font-size: 14px;
}

.app-layout {
  display: flex;
  height: 100vh;
  /* 同上：手机地址栏一冒出来，100vh 就比看得见的地方高，顶栏会被顶出去 */
  height: 100dvh;
}

.app-sidebar {
  width: var(--sidebar-width);
  flex-shrink: 0;
  /* 会话列表保持固定宽度：外层宽度收放时只裁切，列表本身不跟着重排 */
  --conv-list-width: var(--sidebar-width);
}

/* 桌面：收起时宽度收到 0，聊天区平滑补位，而不是整块突然消失。
   宽度和面板内容各走一条过渡，但时长、曲线完全一致：外层收到 0 的同时，
   列表自己也往左滑一段并淡出，看起来是「整个面板在动」，不是只有边框往里挤。 */
@media (min-width: 769px) {
  .app-sidebar {
    flex: 0 0 var(--sidebar-width);
    min-width: 0;
    overflow: hidden;
    transition: flex-basis var(--dur-panel-open) var(--ease-panel-open),
      width var(--dur-panel-open) var(--ease-panel-open);
  }
  .app-sidebar :deep(.conv-list) {
    transform: none;
    opacity: 1;
    transition: transform var(--dur-panel-open) var(--ease-panel-open),
      opacity var(--dur-panel-open) var(--ease-panel-open);
  }
  .app-sidebar:not(.open) {
    flex-basis: 0;
    width: 0;
    transition: flex-basis var(--dur-panel-close) var(--ease-panel-close),
      width var(--dur-panel-close) var(--ease-panel-close);
  }
  .app-sidebar:not(.open) :deep(.conv-list) {
    /* 位移只取面板宽度的一半，且跟宽度收缩用同一条曲线，永远不会露出空白 */
    transform: translateX(calc(var(--panel-travel) * -1 * var(--sidebar-width)));
    opacity: 0;
    transition: transform var(--dur-panel-close) var(--ease-panel-close),
      opacity var(--dur-panel-close) var(--ease-panel-close);
  }
  /* 只在真正滑动的那两百多毫秒里提示合成层，平时不常驻 */
  .app-layout.panels-animating .app-sidebar :deep(.conv-list) {
    will-change: transform, opacity;
  }
}

.app-main {
  flex: 1;
  display: flex;
  flex-direction: column;
  min-width: 0;
  overflow: hidden;
}

.app-toolbar {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 12px 20px;
  background: linear-gradient(180deg,
    color-mix(in srgb, var(--bg-secondary) 62%, transparent),
    color-mix(in srgb, var(--bg-secondary) 44%, transparent));
  -webkit-backdrop-filter: blur(22px) saturate(1.35);
  backdrop-filter: blur(22px) saturate(1.35);
  border-bottom: 1px solid var(--border-soft);
  box-shadow: 0 1px 0 color-mix(in srgb, var(--text-primary) 4%, transparent);
  /* 工具栏永远不许被内容压扁：它是唯一能开侧栏的地方，被压没了就出不去了 */
  flex-shrink: 0;
}

.app-title {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 15px;
  font-weight: 600;
  white-space: nowrap;
  color: var(--text-primary);
  letter-spacing: 0.01em;
  /* 屏幕窄的时候允许标题先让路，不然整个工具栏会被它顶出屏幕 */
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}
.app-title::before {
  content: "";
  width: 10px;
  height: 10px;
  border-radius: 4px;
  background: linear-gradient(140deg, var(--accent), color-mix(in srgb, var(--accent) 55%, #fff));
  box-shadow: 0 0 0 4px color-mix(in srgb, var(--accent) 16%, transparent);
}


.theme-switcher {
  display: flex;
  gap: 6px;
  align-items: center;
  margin-left: auto;
}

.theme-btn {
  width: 18px;
  height: 18px;
  border-radius: 50%;
  border: 1px solid transparent;
  cursor: pointer;
  opacity: 0.55;
  transition: transform var(--dur-fast) var(--ease-out), opacity var(--dur-fast) var(--ease-out);
  padding: 0;
}

.theme-btn:hover {
  transform: scale(1.15);
  opacity: 0.9;
}

/* 选中的那颗不再套一圈强调色：亮起来、稍微放大就够了 */
.theme-btn.active {
  opacity: 1;
  transform: scale(1.15);
}
.theme-btn:active {
  transform: scale(0.88);
}
/* 选中瞬间的轻微回弹，让换肤动作有反馈 */
.theme-btn.active {
  animation: theme-pop 0.3s var(--ease-out);
}
@keyframes theme-pop {
  0% { transform: scale(0.75); }
  60% { transform: scale(1.22); }
  100% { transform: scale(1.1); }
}

.sidebar-toggle {
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--surface-soft);
  border: 1px solid transparent;
  color: var(--text-secondary);
  font-size: 22px;
  cursor: pointer;
  padding: 5px 8px;
  border-radius: 10px;
  flex-shrink: 0;
  transition: background var(--dur-fast) var(--ease-out), color var(--dur-fast) var(--ease-out), border-color var(--dur-fast) var(--ease-out), transform var(--dur-fast) var(--ease-out);
}
.sidebar-toggle:hover {
  background: color-mix(in srgb, var(--accent) 10%, transparent);
  border-color: color-mix(in srgb, var(--accent) 35%, transparent);
  color: var(--accent);
}
.sidebar-toggle:active {
  transform: scale(0.94);
}

.sidebar-overlay {
  display: none;
}

@media (max-width: 768px) {
  .sidebar-toggle {
    display: flex;
    align-items: center;
    justify-content: center;
    /* 手指点的目标别太小：以前是 36×34 还贴着屏幕左边缘，很容易点空 ——
       而它是手机上唯一能打开会话侧栏的入口，点不到就真的进不去。 */
    min-width: 44px;
    min-height: 44px;
    padding: 0;
    margin-left: -6px;
  }

  .app-sidebar {
    position: fixed;
    left: 0;
    top: 0;
    height: 100vh;
    height: 100dvh;
    z-index: 1000;
    transform: translateX(-100%);
    /* 窄屏上别把整屏占满：右边留一条，既能看见聊天内容也够点到遮罩来收起它 */
    width: min(320px, 86vw);
    --conv-list-width: 100%;
    transition: transform var(--dur-base) var(--ease-out), box-shadow var(--dur-base) var(--ease-out);
  }

  /* 只在真正滑动的那 200 多毫秒里提示合成层，平时不常驻 */
  .app-layout.panels-animating .app-sidebar { will-change: transform; }

  .app-sidebar.open {
    transform: translateX(0);
    box-shadow: 0 0 44px rgba(0, 0, 0, 0.4);
  }

  .sidebar-overlay {
    display: block;
    position: fixed;
    inset: 0;
    background: var(--mask-soft);
    -webkit-backdrop-filter: blur(10px) saturate(1.2);
    backdrop-filter: blur(10px) saturate(1.2);
    z-index: 999;
    opacity: 0;
    pointer-events: none;
    transition: opacity var(--dur-base) var(--ease-out);
  }

  .sidebar-overlay.visible {
    opacity: 1;
    pointer-events: auto;
  }

  /* 手机上地方小，工具栏允许换行：挤在一行反而谁都不好点。
     内边距和间隙都比桌面略大一点，手指按下去不容易误触到隔壁。 */
  .app-toolbar {
    flex-wrap: wrap;
    padding: 10px 14px;
    gap: 10px 12px;
  }

  .app-title {
    flex: 0 1 auto;
    font-size: 15px;
  }

  .search-toggle {
    padding: 8px 14px;
    font-size: 13px;
  }

  .theme-switcher {
    order: 0;
    gap: 8px;
    /* 换到第二行时靠右站，和上面一行错开 */
    margin-left: auto;
  }

  .theme-btn {
    width: 20px;
    height: 20px;
  }
}
</style>
