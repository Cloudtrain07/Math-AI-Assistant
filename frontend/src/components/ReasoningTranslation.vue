<script lang="ts">
import { ref } from 'vue'

// Shared across expanded messages in this page.
const activeRequests = ref(0)
const MAX_ACTIVE_REQUESTS = 2
</script>

<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, watch, watchEffect } from 'vue'
import StreamMessage from './StreamMessage.vue'
import { translateReasoning } from '../api'
import { reasoningBatches, translatedReasoning, type TranslationBatch } from '../streaming/reasoningSegments'

const props = defineProps<{
  text: string
  done: boolean
  enabled: boolean
  expanded: boolean
  maxUnits: number
  captureAnchor: () => () => void
}>()

const original = ref(false)
const results = reactive(new Map<string, string[]>())
const errors = reactive(new Map<string, string>())
const pending = reactive(new Map<string, AbortController>())
const body = ref<HTMLElement | null>(null)
const batches = computed(() => props.enabled ? reasoningBatches(props.text, props.done, props.maxUnits) : [])
const text = computed(() => props.enabled && !original.value
  ? translatedReasoning(props.text, batches.value, results)
  : props.text)
const failures = computed(() => batches.value.flatMap((batch, index) => {
  const message = errors.get(batch.key)
  return message ? [{ batch, index, message }] : []
}))

function updateDisplay(change: () => void) {
  const restore = props.expanded && body.value ? props.captureAnchor() : undefined
  change()
  restore?.()
}

async function request(batch: TranslationBatch) {
  const controller = new AbortController()
  pending.set(batch.key, controller)
  activeRequests.value++
  try {
    const translated = await translateReasoning(batch.parts.map(part => part.text), controller.signal)
    if (!controller.signal.aborted && batches.value.some(item => item.key === batch.key)) {
      updateDisplay(() => results.set(batch.key, translated))
    }
  } catch (error) {
    if (!controller.signal.aborted) {
      const message = error instanceof Error ? error.message : '翻译失败，请重试。'
      updateDisplay(() => errors.set(batch.key, message))
    }
  } finally {
    if (pending.get(batch.key) === controller) pending.delete(batch.key)
    activeRequests.value--
  }
}

watchEffect(() => {
  if (!props.enabled || !props.expanded || original.value) return
  for (const batch of batches.value) {
    if (activeRequests.value >= MAX_ACTIVE_REQUESTS) break
    if (!results.has(batch.key) && !errors.has(batch.key) && !pending.has(batch.key)) void request(batch)
  }
}, { flush: 'post' })

function cancelPending() {
  for (const controller of pending.values()) controller.abort()
  pending.clear()
}

watch(() => props.enabled, enabled => {
  if (!enabled) {
    cancelPending()
    original.value = false
  }
})
onBeforeUnmount(cancelPending)
</script>

<template>
  <div ref="body" class="reasoning-translation" :class="{ 'translation-enabled': enabled }">
    <div v-if="enabled && expanded" class="translation-toolbar">
      <button type="button" :aria-pressed="!original" @click="updateDisplay(() => { original = false })">译文</button>
      <button type="button" :aria-pressed="original" @click="updateDisplay(() => { original = true })">原文</button>
      <span v-if="pending.size && !original" role="status">翻译中…</span>
    </div>
    <StreamMessage scope="think" :text="text" :done="done" :show-pending="enabled" />
    <div v-if="enabled && expanded && !original && failures.length" class="translation-errors">
      <div v-for="{ batch, index, message } in failures" :key="batch.key" role="status">
        <span>片段 {{ index + 1 }} · {{ message }}</span>
        <button type="button" @click="updateDisplay(() => errors.delete(batch.key))">重试片段 {{ index + 1 }}</button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.reasoning-translation { min-width: 0; overflow-wrap: anywhere; }
.translation-enabled :deep(.math-inline) { display: inline-block; max-width: 100%; overflow-x: auto; vertical-align: middle; }
.translation-toolbar, .translation-errors > div { display: flex; flex-wrap: wrap; align-items: center; gap: 0.35rem; }
.translation-toolbar, .translation-errors { margin-block: 0.3rem; font-size: 0.8rem; color: var(--ink-2); }
button { font: inherit; color: inherit; border: 1px solid var(--line); border-radius: 5px; background: var(--surface); padding: 0.25rem 0.55rem; cursor: pointer; }
button[aria-pressed="true"] { border-color: var(--accent, #829aff); color: var(--ink); }
.translation-errors > div { margin-top: 0.35rem; }
</style>
