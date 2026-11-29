import { describe, expect, it } from 'vitest'
import {
  buildTurnSettings,
  effectiveThinkingValue,
  formatComposerModelLabel,
  formatEffortLabel,
  loadThinkingPreference,
  modelThinking,
  providerView,
  resolveModelCapability,
  saveThinkingPreference,
  syncEffort,
} from './settings'
import type { ModelThinking, ProviderOption } from './api'

const providers: ProviderOption[] = [
  {
    id: 'deepseek',
    name: 'DeepSeek',
    models: ['deepseek-v4-flash', 'deepseek-v4-pro'],
    default_model: 'deepseek-v4-flash',
    supports_thinking: true,
    model_thinking: {
      'deepseek-v4-flash': { effort_levels: ['low', 'high', 'max'], default_effort: 'high' },
      'deepseek-v4-pro': { effort_levels: ['low', 'high', 'max'], default_effort: 'high' },
    },
  },
  {
    id: 'plain',
    name: 'Plain',
    models: ['plain-model'],
    default_model: null,
    supports_thinking: false,
    model_thinking: {
      'plain-model': { effort_levels: [], default_effort: null },
    },
  },
]

describe('providerView', () => {
  it('返回所选服务商的模型列表与默认模型', () => {
    expect(providerView(providers, 'deepseek')).toEqual({
      models: ['deepseek-v4-flash', 'deepseek-v4-pro'],
      model: 'deepseek-v4-flash',
      supportsThinking: true,
    })
  })

  it('默认模型缺失时回退到第一个选项', () => {
    expect(providerView(providers, 'plain')).toEqual({
      models: ['plain-model'],
      model: 'plain-model',
      supportsThinking: false,
    })
  })

  it('未知或未选服务商返回空视图（思考控件隐藏）', () => {
    expect(providerView(providers, 'nope')).toEqual({
      models: [],
      model: '',
      supportsThinking: false,
    })
    expect(providerView(providers, null)).toEqual({
      models: [],
      model: '',
      supportsThinking: false,
    })
  })
})

describe('modelThinking', () => {
  it('返回当前模型的档位元数据', () => {
    expect(modelThinking(providers[0], 'deepseek-v4-flash')).toEqual({
      effort_levels: ['low', 'high', 'max'],
      default_effort: 'high',
    })
  })

  it('无档位的模型返回空档位列表', () => {
    expect(modelThinking(providers[1], 'plain-model')).toEqual({
      effort_levels: [],
      default_effort: null,
    })
  })

  it('服务商缺失或元数据未覆盖时按无档位处理（不发送强度参数）', () => {
    expect(modelThinking(null, 'deepseek-v4-flash')).toEqual({
      effort_levels: [],
      default_effort: null,
    })
    expect(modelThinking(providers[0], 'unknown-model')).toEqual({
      effort_levels: [],
      default_effort: null,
    })
  })
})

describe('syncEffort', () => {
  const deepseek = modelThinking(providers[0], 'deepseek-v4-flash')
  const qwen38: ModelThinking = {
    effort_levels: ['low', 'medium', 'xhigh'],
    default_effort: 'xhigh',
  }
  const noLevels: ModelThinking = { effort_levels: [], default_effort: null }

  it('合法值保留：DeepSeek 的 high 切换后不变', () => {
    expect(syncEffort(deepseek, 'high')).toBe('high')
  })

  it('DeepSeek 的 high 切到 Qwen3.8 时同步为默认档位 xhigh（官方映射值不再展示）', () => {
    expect(syncEffort(qwen38, 'high')).toBe('xhigh')
  })

  it('Qwen3.8 的 xhigh 切回 DeepSeek 时换成 DeepSeek 默认档位', () => {
    expect(syncEffort(deepseek, 'xhigh')).toBe('high')
  })

  it('切到无档位模型（Qwen3.7 / MiMo）时清空强度', () => {
    expect(syncEffort(noLevels, 'high')).toBeNull()
    expect(syncEffort(noLevels, null)).toBeNull()
  })

  it('当前值为 null 且模型有档位时取默认档位', () => {
    expect(syncEffort(qwen38, null)).toBe('xhigh')
  })
})

function memoryStorage(initial: Record<string, string> = {}): Storage {
  const data = new Map(Object.entries(initial))
  return {
    get length() { return data.size },
    clear() { data.clear() },
    getItem(key: string) { return data.get(key) ?? null },
    key(index: number) { return Array.from(data.keys())[index] ?? null },
    removeItem(key: string) { data.delete(key) },
    setItem(key: string, value: string) { data.set(key, String(value)) },
  }
}

describe('thinking preference persistence', () => {
  it('未保存过设置时默认开启深度思考', () => {
    const storage = memoryStorage()
    expect(loadThinkingPreference(storage, 'alice')).toBe(true)
    expect(loadThinkingPreference(null, 'alice')).toBe(true)
  })

  it('已保存用户明确关闭的状态时优先恢复关闭', () => {
    const storage = memoryStorage()
    saveThinkingPreference(storage, 'alice', false)
    expect(loadThinkingPreference(storage, 'alice')).toBe(false)
    expect(loadThinkingPreference(storage, 'bob')).toBe(true)
  })

  it('重新开启后保存并恢复开启状态', () => {
    const storage = memoryStorage()
    saveThinkingPreference(storage, 'alice', false)
    saveThinkingPreference(storage, 'alice', true)
    expect(loadThinkingPreference(storage, 'alice')).toBe(true)
  })
})

describe('resolveModelCapability & composer label', () => {
  const mixedProvider: ProviderOption = {
    id: 'mixed',
    name: 'Mixed',
    models: ['toggleable', 'no-effort', 'no-thinking', 'mandatory'],
    default_model: 'toggleable',
    supports_thinking: true,
    model_thinking: {
      toggleable: { effort_levels: ['low', 'high', 'max'], default_effort: 'high' },
      'no-effort': { effort_levels: [], default_effort: null },
      'no-thinking': { effort_levels: [], default_effort: null, supports_thinking: false },
      mandatory: { effort_levels: ['low', 'high'], default_effort: 'high', thinking_required: true },
    },
  }

  it('深度思考开启且支持强度时显示 模型名 · 中文强度', () => {
    const cap = resolveModelCapability(mixedProvider, 'toggleable')
    expect(formatEffortLabel('high')).toBe('高')
    expect(formatComposerModelLabel({
      model: 'toggleable',
      thinking: true,
      effort: 'high',
      capability: cap,
    })).toBe('toggleable · 高')
  })

  it('关闭深度思考后仅显示模型名', () => {
    const cap = resolveModelCapability(mixedProvider, 'toggleable')
    expect(formatComposerModelLabel({
      model: 'toggleable',
      thinking: false,
      effort: 'high',
      capability: cap,
    })).toBe('toggleable')
  })

  it('不支持强度的模型即使开启思考也只显示模型名', () => {
    const cap = resolveModelCapability(mixedProvider, 'no-effort')
    expect(formatComposerModelLabel({
      model: 'no-effort',
      thinking: true,
      effort: null,
      capability: cap,
    })).toBe('no-effort')
  })

  it('不支持思考的模型始终返回 effectiveThinking=false 并仅显示模型名', () => {
    const cap = resolveModelCapability(mixedProvider, 'no-thinking')
    expect(cap.supportsThinking).toBe(false)
    expect(effectiveThinkingValue(cap, true)).toBe(false)
    expect(formatComposerModelLabel({
      model: 'no-thinking',
      thinking: true,
      effort: 'high',
      capability: cap,
    })).toBe('no-thinking')
  })

  it('强制思考模型即使偏好关闭仍体现开启状态与当前档位', () => {
    const cap = resolveModelCapability(mixedProvider, 'mandatory')
    expect(cap.thinkingRequired).toBe(true)
    expect(effectiveThinkingValue(cap, false)).toBe(true)
    expect(formatComposerModelLabel({
      model: 'mandatory',
      thinking: false,
      effort: 'high',
      capability: cap,
    })).toBe('mandatory · 高')
  })

  it('buildTurnSettings 在切换开关和档位后生成对应请求配置', () => {
    const cap = resolveModelCapability(mixedProvider, 'toggleable')
    const offPayload = buildTurnSettings({
      hasPreset: false,
      mode: '互动模式',
      level: '高中',
      thinking: false,
      providerId: 'mixed',
      model: 'toggleable',
      effort: 'max',
      capability: cap,
      maxOutputTokens: null,
      maxWaitSeconds: null,
    })
    expect(offPayload.thinking).toBe(false)
    expect(offPayload.model).toBe('toggleable')
    expect(offPayload.reasoning_effort).toBe('max')

    const onPayload = buildTurnSettings({
      hasPreset: false,
      mode: '互动模式',
      level: '高中',
      thinking: true,
      providerId: 'mixed',
      model: 'toggleable',
      effort: 'low',
      capability: cap,
      maxOutputTokens: 2048,
      maxWaitSeconds: 120,
    })
    expect(onPayload).toEqual({
      mode: '互动模式',
      level: '高中',
      thinking: true,
      provider_id: 'mixed',
      model: 'toggleable',
      reasoning_effort: 'low',
      max_output_tokens: 2048,
      max_wait_seconds: 120,
    })

    const mandatoryCap = resolveModelCapability(mixedProvider, 'mandatory')
    expect(buildTurnSettings({
      hasPreset: true,
      mode: '互动模式',
      level: '高中',
      thinking: false,
      providerId: 'mixed',
      model: 'mandatory',
      effort: 'high',
      capability: mandatoryCap,
      maxOutputTokens: null,
      maxWaitSeconds: null,
    })).toEqual({
      thinking: true,
      provider_id: 'mixed',
      model: 'mandatory',
      reasoning_effort: 'high',
      max_output_tokens: null,
      max_wait_seconds: null,
    })
  })
})
