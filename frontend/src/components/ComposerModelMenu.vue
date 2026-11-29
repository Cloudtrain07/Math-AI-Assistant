<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import {
  effectiveThinkingValue,
  formatComposerModelLabel,
  formatEffortLabel,
  type ResolvedModelCapability,
} from '../settings'

interface ModelGroup {
  id: string
  name: string
  models: string[]
}

const props = defineProps<{
  providers: ModelGroup[]
  providerId: string | null
  model: string
  thinking: boolean
  effort: string | null
  capability: ResolvedModelCapability
  disabled?: boolean
}>()

const emit = defineEmits<{
  'select-model': [providerId: string, model: string]
  'update:thinking': [value: boolean]
  'update:effort': [value: string]
}>()

const open = ref(false)
const view = ref<'main' | 'model' | 'effort'>('main')
const trigger = ref<HTMLButtonElement | null>(null)
const popover = ref<HTMLElement | null>(null)
const menuStyle = ref<Record<string, string>>({})
const modelSearch = ref('')
const modelSearchInput = ref<HTMLInputElement | null>(null)
const modelRow = ref<HTMLButtonElement | null>(null)
const hasModels = computed(() => props.providers.some(provider => provider.models.length > 0))
const modelGroups = computed(() => {
  const query = modelSearch.value.trim().toLowerCase()
  return props.providers.map(provider => ({
    ...provider,
    models: provider.name.toLowerCase().includes(query)
      ? provider.models
      : provider.models.filter(model => model.toLowerCase().includes(query)),
  })).filter(provider => provider.models.length > 0)
})

const effectiveThinking = computed(() =>
  effectiveThinkingValue(props.capability, props.thinking),
)

const effortAdjustable = computed(() =>
  props.capability.supportsThinking
  && effectiveThinking.value
  && props.capability.effortLevels.length > 0,
)

const effortStatusText = computed(() => {
  if (!props.capability.supportsThinking) return '不支持'
  if (!effectiveThinking.value) return '不可调'
  if (props.capability.effortLevels.length === 0) return '不支持'
  return formatEffortLabel(props.effort) || '默认'
})

const triggerLabel = computed(() =>
  formatComposerModelLabel({
    model: props.model,
    thinking: props.thinking,
    effort: props.effort,
    capability: props.capability,
  }),
)

function updatePosition() {
  const btn = trigger.value
  if (!btn) return
  const rect = btn.getBoundingClientRect()
  const vw = window.innerWidth
  const vh = window.innerHeight
  const width = Math.min(280, Math.max(210, vw - 16))
  const rightGap = Math.max(8, vw - rect.right)
  const clampedRight = Math.min(rightGap, Math.max(8, vw - width - 8))
  const bottom = Math.max(8, vh - rect.top + 8)
  const maxHeight = Math.max(0, rect.top - 16)
  menuStyle.value = {
    position: 'fixed',
    right: `${clampedRight}px`,
    bottom: `${bottom}px`,
    width: `${width}px`,
    maxHeight: `${maxHeight}px`,
  }
}

function closeMenu(restoreFocus = false) {
  if (!open.value) return
  open.value = false
  view.value = 'main'
  if (restoreFocus) {
    void nextTick(() => trigger.value?.focus({ preventScroll: true }))
  }
}

function toggleMenu() {
  if (props.disabled || !hasModels.value) return
  if (open.value) {
    closeMenu()
    return
  }
  view.value = 'main'
  updatePosition()
  open.value = true
  void nextTick(updatePosition)
}

function openModelPicker(event: MouseEvent) {
  modelSearch.value = ''
  view.value = 'model'
  if (event.detail === 0) {
    void nextTick(() => modelSearchInput.value?.focus({ preventScroll: true }))
  }
}

function returnFromModelPicker() {
  view.value = 'main'
  void nextTick(() => modelRow.value?.focus({ preventScroll: true }))
}

function selectModel(providerId: string, nextModel: string) {
  emit('select-model', providerId, nextModel)
  returnFromModelPicker()
}

function selectEffort(nextEffort: string) {
  emit('update:effort', nextEffort)
  view.value = 'main'
}

function toggleThinking() {
  if (!props.capability.supportsThinking || props.capability.thinkingRequired) return
  emit('update:thinking', !props.thinking)
}

function onDocumentPointerDown(event: PointerEvent) {
  if (!open.value) return
  const target = event.target as Node | null
  if (!target) return
  if (trigger.value?.contains(target) || popover.value?.contains(target)) return
  closeMenu()
}

function onDocumentKeyDown(event: KeyboardEvent) {
  if (!open.value) return
  if (event.key === 'Escape') {
    event.preventDefault()
    event.stopPropagation()
    if (view.value === 'model') returnFromModelPicker()
    else closeMenu(true)
  }
}

function onViewportChange() {
  if (open.value) updatePosition()
}

watch(open, (isOpen) => {
  if (isOpen) {
    document.addEventListener('pointerdown', onDocumentPointerDown, true)
    document.addEventListener('keydown', onDocumentKeyDown, true)
    window.addEventListener('resize', onViewportChange)
    window.visualViewport?.addEventListener('resize', onViewportChange)
    window.visualViewport?.addEventListener('scroll', onViewportChange)
  } else {
    document.removeEventListener('pointerdown', onDocumentPointerDown, true)
    document.removeEventListener('keydown', onDocumentKeyDown, true)
    window.removeEventListener('resize', onViewportChange)
    window.visualViewport?.removeEventListener('resize', onViewportChange)
    window.visualViewport?.removeEventListener('scroll', onViewportChange)
  }
})

watch(() => props.disabled, (disabled) => {
  if (disabled) closeMenu()
})

watch(hasModels, (available) => {
  if (!available) closeMenu()
})

onBeforeUnmount(() => {
  document.removeEventListener('pointerdown', onDocumentPointerDown, true)
  document.removeEventListener('keydown', onDocumentKeyDown, true)
  window.removeEventListener('resize', onViewportChange)
  window.visualViewport?.removeEventListener('resize', onViewportChange)
  window.visualViewport?.removeEventListener('scroll', onViewportChange)
})
</script>

<template>
  <button
    ref="trigger"
    type="button"
    class="composer-model-trigger"
    :class="{ active: open }"
    :disabled="disabled || !hasModels"
    :aria-expanded="open"
    aria-haspopup="menu"
    :aria-label="`模型与思考设置：${triggerLabel}`"
    :title="triggerLabel"
    @click="toggleMenu"
  >
    <span class="trigger-label">{{ triggerLabel }}</span>
    <svg class="trigger-caret" viewBox="0 0 16 16" aria-hidden="true">
      <path d="M4.5 9.5 8 6l3.5 3.5" />
    </svg>
  </button>

  <Teleport to="body">
    <div
      v-if="open"
      ref="popover"
      class="composer-model-popover"
      :style="menuStyle"
      role="dialog"
      aria-label="模型与思考设置"
    >
      <div v-if="view === 'main'" class="menu-list" role="menu">
        <button ref="modelRow" type="button" class="menu-row" role="menuitem" @click="openModelPicker">
          <span class="row-label">模型</span>
          <span class="row-right">
            <span class="row-value">{{ model || '未选择' }}</span>
            <span class="row-chevron" aria-hidden="true">›</span>
          </span>
        </button>

        <button
          type="button"
          class="menu-row"
          :class="{ muted: !effortAdjustable }"
          role="menuitem"
          :disabled="!effortAdjustable"
          @click="effortAdjustable && (view = 'effort')"
        >
          <span class="row-label">思考强度</span>
          <span class="row-right">
            <span class="row-value">{{ effortStatusText }}</span>
            <span v-if="effortAdjustable" class="row-chevron" aria-hidden="true">›</span>
          </span>
        </button>

        <button
          type="button"
          class="menu-row switch-row"
          role="switch"
          :aria-checked="effectiveThinking"
          :disabled="!capability.supportsThinking || capability.thinkingRequired"
          @click="toggleThinking"
        >
          <span class="row-label">
            深度思考
            <span v-if="!capability.supportsThinking" class="row-badge">不支持</span>
            <span v-else-if="capability.thinkingRequired" class="row-badge">必开</span>
          </span>
          <span
            class="switch-track"
            :class="{
              on: effectiveThinking,
              disabled: !capability.supportsThinking || capability.thinkingRequired,
            }"
            aria-hidden="true"
          >
            <span class="switch-thumb"></span>
          </span>
        </button>
      </div>

      <div v-else-if="view === 'model'" class="sub-menu model-picker">
        <div class="sub-header model-search-bar">
          <button type="button" class="back-btn" aria-label="返回模型与思考设置" @click="returnFromModelPicker">
            <span aria-hidden="true">‹</span>
          </button>
          <input
            ref="modelSearchInput"
            v-model="modelSearch"
            type="search"
            class="model-search"
            aria-label="搜索模型"
            placeholder="搜索模型…"
            autocomplete="off"
            spellcheck="false"
          />
        </div>
        <div v-if="modelGroups.length" class="option-list model-group-list" role="menu" aria-label="选择模型">
          <div v-for="group in modelGroups" :key="group.id" role="group" :aria-label="group.name">
            <div class="model-group-name" aria-hidden="true">{{ group.name }}</div>
            <button
              v-for="item in group.models"
              :key="item"
              type="button"
              class="option-row"
              :class="{ selected: group.id === providerId && item === model }"
              role="menuitemradio"
              :aria-checked="group.id === providerId && item === model"
              :title="item"
              @click="selectModel(group.id, item)"
            >
              <span class="option-name">{{ item }}</span>
              <span v-if="group.id === providerId && item === model" class="option-check" aria-hidden="true">✓</span>
            </button>
          </div>
        </div>
        <p v-else class="model-empty" role="status">没有匹配的模型</p>
      </div>

      <div v-else class="sub-menu">
        <div class="sub-header">
          <button type="button" class="back-btn" @click="view = 'main'">
            <span aria-hidden="true">‹</span> 返回
          </button>
          <span class="sub-title">思考强度</span>
        </div>
        <div class="option-list" role="menu" aria-label="选择思考强度">
          <button
            v-for="lvl in capability.effortLevels"
            :key="lvl"
            type="button"
            class="option-row"
            :class="{ selected: lvl === effort }"
            role="menuitemradio"
            :aria-checked="lvl === effort"
            @click="selectEffort(lvl)"
          >
            <span class="option-name">{{ formatEffortLabel(lvl) }}</span>
            <span v-if="lvl === effort" class="option-check" aria-hidden="true">✓</span>
          </button>
        </div>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.composer-model-trigger {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  min-width: 0;
  max-width: min(260px, 42%);
  height: 38px;
  padding: 0 10px;
  border: 1px solid var(--line);
  border-radius: var(--radius-ctl);
  background: var(--surface-2);
  color: var(--ink-2);
  font: inherit;
  font-size: 0.83rem;
  cursor: pointer;
  transition: border-color 0.15s, color 0.15s, background 0.15s;
}
.composer-model-trigger:hover:not(:disabled),
.composer-model-trigger.active {
  border-color: var(--accent);
  color: var(--ink);
  background: var(--accent-weak);
}
.composer-model-trigger:disabled {
  border-color: var(--line-soft);
  color: var(--ink-3);
  background: var(--surface);
  cursor: default;
}
.trigger-label {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.trigger-caret {
  width: 13px;
  height: 13px;
  flex-shrink: 0;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.7;
  stroke-linecap: round;
  stroke-linejoin: round;
  transition: transform 0.15s;
}
.composer-model-trigger.active .trigger-caret {
  transform: rotate(180deg);
}

.composer-model-popover {
  z-index: 40;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  box-shadow: var(--shadow-pop);
  color: var(--ink);
}
.menu-list,
.option-list {
  display: flex;
  flex-direction: column;
  padding: 6px;
  gap: 2px;
  overflow-y: auto;
}
.menu-row,
.option-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  width: 100%;
  min-height: 40px;
  padding: 8px 10px;
  border: none;
  border-radius: var(--radius-ctl);
  background: transparent;
  color: var(--ink);
  font: inherit;
  font-size: 0.88rem;
  text-align: left;
  cursor: pointer;
}
.menu-row:hover:not(:disabled),
.option-row:hover {
  background: var(--surface-2);
}
.menu-row:disabled {
  color: var(--ink-3);
  cursor: default;
}
.row-label {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  flex-shrink: 0;
}
.row-badge {
  padding: 1px 6px;
  border: 1px solid var(--line);
  border-radius: 999px;
  color: var(--ink-3);
  font-size: 0.72rem;
}
.row-right {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
  color: var(--ink-2);
}
.menu-row:disabled .row-right {
  color: var(--ink-3);
}
.row-value {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 0.84rem;
}
.row-chevron {
  flex-shrink: 0;
  font-size: 1rem;
  line-height: 1;
  color: var(--ink-3);
}

.switch-track {
  position: relative;
  flex-shrink: 0;
  width: 36px;
  height: 20px;
  border-radius: 999px;
  background: var(--surface-2);
  border: 1px solid var(--line);
  transition: background 0.15s, border-color 0.15s;
}
.switch-track.on {
  background: var(--accent);
  border-color: var(--accent);
}
.switch-track.disabled {
  opacity: 0.55;
}
.switch-thumb {
  position: absolute;
  top: 2px;
  left: 2px;
  width: 14px;
  height: 14px;
  border-radius: 50%;
  background: var(--ink);
  transition: transform 0.15s, background 0.15s;
}
.switch-track.on .switch-thumb {
  transform: translateX(16px);
  background: var(--accent-contrast);
}

.sub-menu {
  display: flex;
  flex-direction: column;
  min-height: 0;
}
.sub-header {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 8px;
  border-bottom: 1px solid var(--line-soft);
}
.back-btn {
  display: inline-flex;
  align-items: center;
  gap: 3px;
  padding: 4px 8px;
  border: none;
  border-radius: var(--radius-ctl);
  background: transparent;
  color: var(--ink-2);
  font: inherit;
  font-size: 0.82rem;
  cursor: pointer;
}
.back-btn:hover {
  background: var(--surface-2);
  color: var(--ink);
}
.sub-title {
  font-size: 0.84rem;
  font-weight: 600;
  color: var(--ink);
}
.model-picker {
  max-height: 360px;
}
.model-search-bar {
  flex-shrink: 0;
}
.model-search {
  flex: 1;
  min-width: 0;
  min-height: 32px;
  padding: 4px 8px;
  border: 1px solid var(--line);
  border-radius: var(--radius-ctl);
  background: var(--surface-2);
  color: var(--ink);
  font: inherit;
  font-size: 1rem;
}
.model-search:focus-visible {
  outline: 2px solid var(--accent);
  outline-offset: 1px;
}
.model-group-list {
  overscroll-behavior: contain;
}
.model-group-name {
  padding: 7px 10px 4px;
  color: var(--ink-2);
  font-size: 0.75rem;
  font-weight: 600;
}
.model-empty {
  margin: 0;
  padding: 12px;
  color: var(--ink-2);
  font-size: 0.84rem;
}
.option-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.option-row.selected {
  color: var(--accent-deep);
  background: var(--accent-weak);
}
.option-check {
  flex-shrink: 0;
  font-weight: 700;
}

@media (max-width: 560px) {
  .composer-model-trigger {
    max-width: 100%;
    height: 44px;
    padding: 0 9px;
    font-size: 0.82rem;
  }
}
</style>
