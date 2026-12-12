<template>
  <Teleport to="body">
    <!-- 大图装在原生 <dialog> 里：它会进浏览器的 top layer，所以哪怕是从合并转发弹窗里
         点开的，也能铺满整页，不会被弹窗的边框和裁剪限制住 -->
    <dialog ref="dialogEl" class="lightbox-dialog" @cancel.prevent="close" @close="onClosed">
      <div class="lightbox-stage" @click="close">
        <!-- 实况图：放大后点「实况」小标能播，鼠标停在图上也会按悬停规则播 -->
        <div v-if="live" class="lightbox-live">
          <LivePhoto variant="zoom" :cover="displaySrc" :video="live" loading="eager" />
        </div>
        <img v-else class="lightbox-img" :src="displaySrc" />
        <button class="lightbox-close" @click.stop="close">×</button>
      </div>
    </dialog>
  </Teleport>
</template>

<script setup>
import { onMounted, onUnmounted, ref, watch } from 'vue'
import LivePhoto from './LivePhoto.vue'

// 全屏看图：v-model 传图片地址，null 表示关闭。
// ``live`` 是实况图那段小视频的地址（普通图片不传），放大后同样跟着鼠标播放。
const props = defineProps({
  modelValue: { type: String, default: null },
  live: { type: String, default: null },
})
const emit = defineEmits(['update:modelValue'])

const dialogEl = ref(null)
// displaySrc 记住最后一张图：收起动画播放期间画面不会先变空。
const displaySrc = ref(props.modelValue || '')
let closing = false

function reducedMotion() {
  return window.matchMedia('(prefers-reduced-motion: reduce)').matches
}

function playIn() {
  const el = dialogEl.value
  if (!el || reducedMotion() || typeof el.animate !== 'function') return
  el.animate(
    [{ opacity: 0, transform: 'scale(0.96)' }, { opacity: 1, transform: 'none' }],
    { duration: 180, easing: 'cubic-bezier(.2,.9,.25,1)' },
  )
}

function openDialog() {
  const el = dialogEl.value
  if (!el) return
  if (!el.open) el.showModal()
  playIn()
}

function close() {
  const el = dialogEl.value
  if (!el?.open || closing) return
  closing = true
  emit('update:modelValue', null)
  const finish = () => {
    closing = false
    if (el.open) el.close()
  }
  if (reducedMotion() || typeof el.animate !== 'function') {
    finish()
    return
  }
  const animation = el.animate(
    [{ opacity: 1, transform: 'none' }, { opacity: 0, transform: 'scale(0.96)' }],
    { duration: 150, easing: 'cubic-bezier(.4,0,.2,1)' },
  )
  animation.finished.then(finish).catch(finish)
}

function onClosed() {
  closing = false
}

watch(() => props.modelValue, (src) => {
  if (src) {
    displaySrc.value = src
    closing = false
    openDialog()
  } else if (dialogEl.value?.open) {
    // 父组件把 v-model 置空：跟着收起，不再重复 emit
    close()
  }
})

onMounted(() => {
  if (props.modelValue) {
    displaySrc.value = props.modelValue
    openDialog()
  }
})
onUnmounted(() => {
  if (dialogEl.value?.open) dialogEl.value.close()
})
</script>

<style scoped>
/* 整页铺满：宽高都跟视口一致，浏览器给 <dialog> 的 margin/max-width 全部覆盖掉 */
.lightbox-dialog {
  margin: 0; padding: 0; border: 0; background: transparent;
  width: 100vw; height: 100vh; max-width: none; max-height: none;
  color: #fff; overflow: hidden;
}
/* 大图前面垫一层磨砂：图片以外的地方是虚化的聊天记录，不是一块死黑 */
.lightbox-dialog::backdrop {
  background: var(--mask-strong);
  -webkit-backdrop-filter: blur(24px) saturate(1.25);
  backdrop-filter: blur(24px) saturate(1.25);
}
.lightbox-stage {
  position: fixed; inset: 0;
  display: flex; align-items: center; justify-content: center;
  cursor: zoom-out;
}
.lightbox-live { line-height: 0; }
.lightbox-img {
  max-width: 92vw; max-height: 92vh;
  object-fit: contain;
  box-shadow: 0 8px 32px rgba(0, 0, 0, 0.5);
  border-radius: 4px;
}
.lightbox-close {
  position: absolute; top: 20px; right: 28px;
  width: 40px; height: 40px;
  background: rgba(255, 255, 255, 0.1);
  border: none; border-radius: 50%;
  color: #fff; font-size: 28px; line-height: 1;
  cursor: pointer;
  transition: background 0.15s, transform 0.15s var(--ease-out);
}
.lightbox-close:hover { background: rgba(255, 255, 255, 0.2); transform: scale(1.06); }
</style>
