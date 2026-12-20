<script setup>
import { computed, onUnmounted, ref } from 'vue'
import { getForwardInfo } from '@/lib/douyinMessage'
import { renderRichText } from '@/lib/highlight'
import { stopDialogVideos } from '@/lib/mediaPlayback'
import MessageList from './MessageList.vue'

const props = defineProps({ message: Object, selfUid: String })

// 同一条转发记录在一页里被反复打开很常见（关掉再点、点「重试」）。正文取到后按
// msg_id 记一份，第二次直接显示，不再等接口。
const detailCache = new Map()
// 请求最多等这么久：网络卡住时宁可报错让人点「重试」，也别让「加载中」一直转。
const FORWARD_TIMEOUT = 15000
const info = computed(() => getForwardInfo(props.message))
const dialog = ref(null)
const detail = ref(null)
const loading = ref(false)
const error = ref('')
const closing = ref(false)
let closeTimer = 0
// 打开时记住那张卡片在屏幕上的位置和大小。关闭时按原路缩回去 —— 从哪儿来就回哪儿去，
// 而不是在屏幕中间淡掉。
let originRect = null
const reduceMotion = () => window.matchMedia('(prefers-reduced-motion: reduce)').matches

function cardRect(event) {
  const card = event?.currentTarget?.closest?.('.forward-card')
  return card ? card.getBoundingClientRect() : null
}

// 原生 <dialog>.close() 是瞬间消失的：先把弹窗缩回卡片那一格，播完再真正关闭。
function requestClose() {
  const node = dialog.value
  if (!node?.open || closing.value) return
  clearTimeout(closeTimer)
  const finish = () => {
    clearTimeout(closeTimer)
    closing.value = false
    if (node.open) node.close()
  }
  if (reduceMotion() || typeof node.animate !== 'function') {
    node.close()
    return
  }
  // 打开时那段 WAAPI 动画会压住后面的属性，先撤掉再往回缩。
  node.getAnimations?.().forEach(anim => anim.cancel())
  closing.value = true
  const from = node.getBoundingClientRect()
  const to = originRect
  const end = to && from.width && from.height
    ? {
        transform: `translate(${to.left + to.width / 2 - (from.left + from.width / 2)}px, `
          + `${to.top + to.height / 2 - (from.top + from.height / 2)}px) `
          + `scale(${to.width / from.width}, ${to.height / from.height})`,
        opacity: 0,
      }
    : { transform: 'scale(0.96)', opacity: 0 }
  const animation = node.animate([{ transform: 'none', opacity: 1 }, end],
    { duration: 220, easing: 'cubic-bezier(.4, 0, .2, 1)' })
  animation.finished.then(finish).catch(finish)
  // 兜底：动画被打断（切走标签页之类）也要关掉，不能卡在半截
  closeTimer = window.setTimeout(finish, 500)
}

function onClosed() {
  clearTimeout(closeTimer)
  closing.value = false
  stopDialogVideos(dialog.value)
}
// 合并转发的三行预览里同样可能有 [钱] 这类文字式表情，跟正文一样换成图片。
function previewText(item) {
  const name = item.nick_name ? `${item.nick_name}：` : ''
  return renderRichText(`${name}${item.text ?? ''}`)
}
onUnmounted(onClosed)
async function open(event) {
  clearTimeout(closeTimer)
  closing.value = false
  // 「重试」按钮也会走到这里：只有点卡片时才更新起点，别把关闭动画的落点冲掉。
  const rect = cardRect(event)
  if (rect) originRect = rect
  const opening = !dialog.value.open
  if (opening) dialog.value.showModal()
  if (opening && originRect && !reduceMotion()) {
    const target = dialog.value.getBoundingClientRect()
    const x = originRect.left + originRect.width / 2 - target.left - target.width / 2
    const y = originRect.top + originRect.height / 2 - target.top - target.height / 2
    dialog.value.animate([
      { transform: `translate(${x}px, ${y}px) scale(${originRect.width / target.width}, ${originRect.height / target.height})`, opacity: 0 },
      { transform: 'none', opacity: 1 },
    ], { duration: 240, easing: 'cubic-bezier(.2,.8,.2,1)' })
  }
  if (detail.value || loading.value) return
  loading.value = true
  error.value = ''
  try {
    detail.value = props.message.forward_detail || await loadDetail()
  } catch (err) {
    error.value = err && err.name === 'AbortError' ? '读取超时，请重试' : '加载失败，请重试'
  } finally { loading.value = false }
}

// 取正文：先看缓存，再走接口；超过 FORWARD_TIMEOUT 就中断，交给「重试」按钮。
async function loadDetail() {
  const id = String(props.message.msg_id || '')
  if (id && detailCache.has(id)) return detailCache.get(id)
  const controller = typeof AbortController === 'function' ? new AbortController() : null
  const timer = controller ? window.setTimeout(() => controller.abort(), FORWARD_TIMEOUT) : 0
  try {
    const res = await fetch(`/api/messages/${encodeURIComponent(id)}/forward`,
      controller ? { signal: controller.signal } : undefined)
    if (!res.ok) throw new Error(String(res.status))
    const data = await res.json()
    // 只缓存完整结果：补全正文后重新打开弹窗，仍能取到新内容。
    if (id && data.complete) detailCache.set(id, data)
    return data
  } finally {
    if (timer) clearTimeout(timer)
  }
}

// 鼠标停在卡片上（或键盘聚焦）就先取一次：点开时正文通常已经在缓存里，直接就是内容。
function prefetch() {
  if (props.message.forward_detail) return
  const id = String(props.message.msg_id || '')
  if (!id || detailCache.has(id) || loading.value) return
  loadDetail().catch(() => {})
}
</script>

<template>
  <button class="forward-card" @click="open" @mouseenter="prefetch" @focus="prefetch">
    <strong>{{ info.title }}</strong>
    <span v-for="(item, index) in info.preview.slice(0, 3)" :key="index" v-html="previewText(item)"></span>
    <small>聊天记录<span v-if="info.count !== null"> · {{ info.count }} 条</span> · 点击查看</small>
  </button>
  <dialog ref="dialog" class="forward-dialog" :class="{ closing }" @close="onClosed" @cancel.prevent="requestClose" @click="e => { if (e.target === dialog) requestClose() }">
    <header><strong>{{ info.title }}</strong><button aria-label="关闭聊天记录" @click="requestClose">关闭</button></header>
    <p v-if="loading" class="forward-loading" role="status"><span class="ui-spinner" aria-hidden="true"></span>正在读取转发内容…</p>
    <p v-else-if="error" role="alert">{{ error }} <button @click="open">重试</button></p>
    <template v-else-if="detail">
      <p v-if="!detail.complete" class="forward-notice">已取得 {{ detail.available }}/{{ detail.total }} 条详情，其余仅保留摘要或尚未采集。</p>
      <MessageList :conversation="{ conv_id: message.conv_id || '', name: detail.title }" :embeddedMessages="detail.items" :selfUidOverride="selfUid" />
    </template>
  </dialog>
</template>

<style scoped>
.forward-card { width: 280px; max-width: 100%; display: flex; flex-direction: column; gap: 8px; padding: 14px; background: var(--bg-secondary); border: 1px solid var(--card-border); color: var(--text-primary); border-radius: var(--radius); text-align: left; cursor: pointer; transition: border-color var(--dur-fast), transform var(--dur-fast) var(--ease-out); }
.forward-card:hover { border-color: color-mix(in srgb, var(--accent) 55%, var(--card-border)); transform: translateY(-1px); }
.forward-card:active { transform: scale(0.99); }
.forward-card > span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; width: 100%; font-size: 12px; color: var(--text-secondary); }
.forward-card small { width: 100%; padding-top: 8px; border-top: 1px solid var(--card-border); color: var(--text-muted); }
/* 原生 <dialog> 的遮罩长在 ::backdrop 上：同样走全站毛玻璃材料，别留一块死黑 */
.forward-dialog {
  margin: auto; width: min(760px, 94vw); padding: 0;
  border: 1px solid var(--glass-ring); border-radius: 18px;
  /* 弹窗本体也是一块毛玻璃：比消息区薄一档，背后的聊天记录透过来才像玻璃 */
  background: linear-gradient(158deg,
    color-mix(in srgb, var(--bg-secondary) 74%, transparent),
    color-mix(in srgb, var(--bg-secondary) 58%, transparent));
  -webkit-backdrop-filter: blur(30px) saturate(var(--glass-saturate));
  backdrop-filter: blur(30px) saturate(var(--glass-saturate));
  color: var(--text-primary); opacity: 1; overflow: hidden;
  box-shadow: var(--glass-shadow), var(--glass-sheen);
}
/* 高度跟着消息条数走：几条消息就是一张小窗，不会再出现「上半截白、下半截灰」；
   超过上限才滚动，消息区始终撑满整块。 */
/* 模态 <dialog> 自带的 inset: 0 会把 height: auto 撑满整屏，所以这里用 fit-content：
   几条消息就是一张小窗，内容超长才收到上限并让消息区自己滚动。 */
.forward-dialog[open] { display: flex; flex-direction: column; height: fit-content; max-height: min(760px, 85vh); min-height: 200px; }
.forward-dialog::backdrop { background: var(--mask-strong); -webkit-backdrop-filter: blur(18px) saturate(1.3); backdrop-filter: blur(18px) saturate(1.3); animation: backdrop-in var(--dur-base) var(--ease-out); transition: opacity var(--dur-fast) var(--ease-out); }
.forward-dialog.closing::backdrop { opacity: 0; }
@keyframes backdrop-in { from { opacity: 0; } to { opacity: 1; } }
/* 内嵌的消息区：撑满弹窗剩余高度并能滚动，背景比弹窗再薄一档（磨砂要透得出来）。
   注意这里不能用 :deep(.msg-panel) —— 消息区就是子组件的根节点，父组件的 scoped
   属性同样会落在它身上，直接写选择器就够。 */
.forward-dialog.forward-dialog > .msg-panel {
  flex: 1 1 auto; min-height: 0;
  background: color-mix(in srgb, var(--bg-primary) 62%, transparent);
  -webkit-backdrop-filter: none; backdrop-filter: none;
}
.forward-dialog header { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 14px 16px; position: sticky; top: 0; background: color-mix(in srgb, var(--bg-secondary) 55%, transparent); border-bottom: 1px solid var(--glass-ring); z-index: 1; }
/* 次要按钮不描边：玻璃上的一道细线最难看，用一层淡底表达可点就够了 */
.forward-dialog header button { cursor: pointer; background: color-mix(in srgb, var(--text-primary) 8%, transparent); color: var(--text-primary); border: 1px solid transparent; border-radius: 999px; padding: 5px 14px; font-size: 12.5px; transition: background var(--dur-fast) var(--ease-out); }
.forward-dialog header button:hover { background: color-mix(in srgb, var(--text-primary) 14%, transparent); }
.forward-dialog p { padding: 12px; font-size: 13px; }
.forward-loading { display: flex; align-items: center; gap: 8px; color: var(--text-secondary); }
.forward-notice { color: var(--text-secondary); }
</style>
