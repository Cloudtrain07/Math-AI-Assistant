<script setup lang="ts">
import { ref } from 'vue'
import AdminPanel from './AdminPanel.vue'
import type { SettingsInfo } from '../api'
import { OUTPUT_TOKENS_BOUNDS, WAIT_SECONDS_BOUNDS } from '../webLimits'

defineProps<{
  settings: SettingsInfo | null
  providerId: string | null
  providerInitializing: boolean
  failedPreference: boolean
  sending: boolean
  models: string[] | undefined
  supportsThinking: boolean
  effortLevels: string[]
  autoTranslateThinking: boolean
  admin: boolean
}>()
const emit = defineEmits<{ provider: [event: Event]; translation: [event: Event]; retry: [] }>()
const model = defineModel<string>('model', { required: true })
const thinking = defineModel<boolean>('thinking', { required: true })
const effort = defineModel<string | null>('effort', { required: true })
const maxOutputTokensInput = defineModel<string | number>('maxOutputTokensInput', { required: true })
const maxWaitSecondsInput = defineModel<string | number>('maxWaitSecondsInput', { required: true })
const dialog = ref<HTMLDialogElement | null>(null)
defineExpose({ open: () => dialog.value?.showModal() })
</script>

<template>
  <dialog ref="dialog" class="settings-dialog" aria-labelledby="settings-title" @click.self="dialog?.close()">
    <div class="settings-content">
      <header>
        <h2 id="settings-title">设置</h2>
        <button class="control" type="button" autofocus @click="dialog?.close()">关闭</button>
      </header>
    <div class="panel-grid">
      <label>
        服务商
        <select
          :value="providerId ?? ''"
          :disabled="sending || !settings || providerInitializing
            || settings.account_provider_preference?.available_provider_ids.length === 0"
          @change="emit('provider', $event)"
        >
          <option v-if="providerId === null" value="" disabled>请选择服务商</option>
          <option v-for="p in settings?.providers ?? []" :key="p.id" :value="p.id">
            {{ p.name }}
          </option>
        </select>
        <span v-if="failedPreference" role="status">{{ settings ? '偏好未同步' : '设置读取失败' }}</span>
        <button v-if="failedPreference" class="control" type="button" @click.prevent="emit('retry')">
          重试
        </button>
      </label>
      <label>
        模型
        <select v-model="model" :disabled="sending || !models">
          <option v-for="m in models ?? []" :key="m" :value="m">
            {{ m }}
          </option>
        </select>
      </label>
      <template v-if="supportsThinking">
        <label class="checkbox">
          <input v-model="thinking" type="checkbox" :disabled="sending" />
          深度思考模式（更严谨，稍慢）
        </label>
        <label v-if="effortLevels.length > 0">
          思考强度
          <select v-model="effort" :disabled="sending">
            <option v-for="l in effortLevels" :key="l" :value="l">{{ l }}</option>
          </select>
        </label>
      </template>
      <label>
        最大输出 token
        <input
          v-model="maxOutputTokensInput"
          class="num-input"
          type="number"
          inputmode="numeric"
          :min="OUTPUT_TOKENS_BOUNDS.min"
          :max="OUTPUT_TOKENS_BOUNDS.max"
          step="1"
          :placeholder="`留空=${settings?.default_max_output_tokens ?? 30000}`"
          :disabled="sending"
        />
      </label>
      <label>
        最大等待时间（秒）
        <input
          v-model="maxWaitSecondsInput"
          class="num-input"
          type="number"
          inputmode="numeric"
          :min="WAIT_SECONDS_BOUNDS.min"
          :max="WAIT_SECONDS_BOUNDS.max"
          step="1"
          :placeholder="`留空=${settings?.default_max_wait_seconds ?? 600}`"
          :disabled="sending"
        />
      </label>
      <p class="panel-hint">
        两项留空沿用服务器配置，填写后用于接下来的发送，刷新后复位。最大输出 token 可填 {{ OUTPUT_TOKENS_BOUNDS.min }}–{{ OUTPUT_TOKENS_BOUNDS.max }}。
      </p>
      <label class="thinking-translation-setting">
        <span><input type="checkbox" :checked="autoTranslateThinking" @change="emit('translation', $event)" /> 自动翻译思考</span>
        <small>展开的思考文字片段会发送至 {{ settings?.reasoning_translation?.service ?? 'Bing 翻译（Microsoft Edge）' }}，翻译为简体中文。</small>
      </label>
    </div>
      <AdminPanel v-if="admin" />
    </div>
  </dialog>
</template>

<style scoped>
.settings-dialog {
  width: min(560px, calc(100% - 24px));
  max-height: calc(100dvh - 24px);
  padding: 0;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  color: var(--ink);
  background: var(--surface);
}
.settings-dialog::backdrop { background: rgb(0 0 0 / .58); }
.settings-content { padding: 16px; }
header { display: flex; align-items: center; justify-content: space-between; margin-bottom: 12px; }
h2 { margin: 0; font-size: 1.1rem; }
.control { min-height: 36px; color: var(--ink); background: var(--surface-2); border: 1px solid var(--line); border-radius: var(--radius-ctl); cursor: pointer; }

select {
  font: inherit;
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 5px 8px;
  background: var(--surface);
  font-size: 0.88rem;
  color: var(--ink);
}
.panel-grid {
  display: flex;
  flex-wrap: wrap;
  gap: 10px 18px;
  padding: 6px 14px 14px;
}
.panel-grid label {
  display: flex;
  flex-direction: column;
  gap: 4px;
  color: var(--ink-2);
  font-size: 0.84rem;
}
.panel-grid label.checkbox {
  flex-direction: row;
  align-items: center;
  gap: 7px;
  color: var(--ink);
  padding-top: 18px;
}
.panel-grid input[type='checkbox'] {
  width: 16px;
  height: 16px;
  accent-color: var(--accent);
}
.panel-grid input[type='number'].num-input {
  width: 150px;
  font-variant-numeric: tabular-nums;
}
.panel-hint {
  flex-basis: 100%;
  margin: 2px 0 0;
  color: var(--ink-3);
  font-size: 0.78rem;
}
.thinking-translation-setting { grid-column: 1 / -1; min-width: 0; }
.thinking-translation-setting small { color: var(--ink-2); }


.panel-grid select { width: 100%; min-width: 0; }
.panel-grid label { min-width: 0; }
@media (max-width: 460px) { .panel-grid { grid-template-columns: minmax(0, 1fr); } }
</style>
