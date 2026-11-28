<script setup lang="ts">
import { nextTick, ref, watch } from 'vue'

const props = defineProps<{
  mobile: boolean
  title: string
  newDisabled: boolean
  clearArmed: boolean
}>()
const emit = defineEmits<{ scroll: []; new: [] }>()
const collapsed = ref(false)
const reader = ref<HTMLElement | null>(null)
const drawer = ref<HTMLDialogElement | null>(null)
const opener = ref<HTMLButtonElement | null>(null)
const sidebar = ref<HTMLElement | null>(null)
const gutter = ref(0)
defineExpose({ reader, closeDrawer, revealSidebar })

function revealSidebar() {
  if (props.mobile) {
    if (!drawer.value?.open) drawer.value?.showModal()
  } else {
    collapsed.value = false
    void nextTick(() => sidebar.value?.querySelector<HTMLButtonElement>('.sidebar-toggle')?.focus({ preventScroll: true }))
  }
}

function closeDrawer() {
  drawer.value?.close()
}

function closeSidebar() {
  if (props.mobile) closeDrawer()
  else {
    collapsed.value = true
    void nextTick(() => opener.value?.focus({ preventScroll: true }))
  }
}

watch(() => props.mobile, closeDrawer)
watch(reader, (element, _, onCleanup) => {
  if (!element) return
  const observer = new ResizeObserver(() => {
    gutter.value = (element.offsetWidth - element.clientWidth) / 2
  })
  observer.observe(element)
  onCleanup(() => observer.disconnect())
}, { flush: 'post' })
</script>

<template>
  <div class="workspace" :class="{ 'with-sidebar': !mobile && !collapsed }">
    <div v-show="!mobile && !collapsed" ref="sidebar" class="sidebar-host">
      <Teleport v-if="drawer" :to="drawer" :disabled="!mobile">
        <slot name="sidebar" :close="closeSidebar" />
      </Teleport>
    </div>
    <section class="chat-workspace">
      <header class="conversation-header">
        <button v-if="mobile || collapsed" ref="opener" type="button" class="sidebar-opener"
          :aria-label="mobile ? '打开会话抽屉' : '展开侧栏'"
          :aria-haspopup="mobile ? 'dialog' : undefined" @click="revealSidebar">
          <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2" /><path d="M9 5v14" /></svg>
        </button>
        <h1 :title="title">{{ title }}</h1>
        <button v-if="mobile" type="button" class="mobile-new" :class="{ armed: clearArmed }"
          :aria-label="clearArmed ? '确认清空对话' : '新对话'" :disabled="newDisabled" @click="emit('new')">
          <svg viewBox="0 0 24 24" aria-hidden="true">
            <path d="M12 5v14M5 12h14" />
          </svg>
        </button>
      </header>
      <div ref="reader" class="chat-reader" tabindex="0" aria-label="聊天正文" @scroll="emit('scroll')">
        <div class="chat-column"><slot /></div>
      </div>
      <div class="footer-frame" :style="{ paddingInline: gutter + 'px' }"><div class="chat-column"><slot name="composer" /></div></div>
    </section>
    <dialog ref="drawer" class="conversation-drawer" aria-label="会话"
      @click.self="closeDrawer" @close="opener?.focus({ preventScroll: true })"></dialog>
  </div>
</template>

<style scoped>
.workspace { height: var(--workspace-height, 100dvh); display: grid; grid-template-columns: minmax(0, 1fr); overflow: hidden; }
.workspace.with-sidebar { grid-template-columns: 248px minmax(0, 1fr); }
.sidebar-host, .chat-workspace { min-width: 0; min-height: 0; }
.chat-workspace { display: grid; grid-template-rows: auto minmax(0, 1fr) auto; }
.conversation-header {
  display: flex;
  align-items: center;
  gap: 10px;
  min-height: calc(50px + env(safe-area-inset-top, 0px));
  padding: env(safe-area-inset-top, 0px) 20px 0;
  border-bottom: 1px solid var(--line-soft);
}
.conversation-header h1 { margin: 0; font-size: .97rem; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.sidebar-opener {
  display: grid;
  flex: none;
  place-items: center;
  width: 40px;
  height: 40px;
  color: var(--ink);
  background: transparent;
  border: 0;
  border-radius: var(--radius-ctl);
  cursor: pointer;
}
.mobile-new {
  display: grid;
  flex: none;
  place-items: center;
  margin-inline-start: auto;
  min-width: 44px;
  min-height: 44px;
  color: var(--accent-deep);
  background: transparent;
  border: 0;
  border-radius: var(--radius-ctl);
  cursor: pointer;
}
.mobile-new svg { width: 20px; fill: none; stroke: currentColor; stroke-width: 1.8; stroke-linecap: round; }
.mobile-new:hover:not(:disabled) { background: var(--accent-weak); }
.mobile-new:disabled { opacity: .5; cursor: default; }
.mobile-new.armed { color: var(--danger); background: var(--danger-bg); }
.sidebar-opener:hover { background: var(--surface-2); }
.sidebar-opener svg { width: 21px; fill: none; stroke: currentColor; stroke-width: 1.6; }
.chat-reader { overflow: auto; min-width: 0; overscroll-behavior: contain; }
.chat-reader:focus-visible { outline: 1px solid var(--accent); outline-offset: -1px; box-shadow: none; }
.chat-reader { scrollbar-gutter: stable both-edges; }
.chat-column { width: min(864px, calc(100% - 40px)); min-width: 0; margin-inline: auto; }
.conversation-drawer {
  position: fixed;
  inset: 0 auto 0 0;
  margin: 0;
  border: 0;
  padding: 0;
  width: min(288px, calc(100% - 44px));
  height: 100%;
  max-height: none;
  color: var(--ink);
  background: var(--surface);
}
.conversation-drawer::backdrop { background: rgb(0 0 0 / .58); }
@media (max-width: 560px) {
  .conversation-header { padding-inline: 8px; }
  .chat-column { width: calc(100% - 20px); }
  .chat-reader { scrollbar-gutter: auto; }
}
</style>
