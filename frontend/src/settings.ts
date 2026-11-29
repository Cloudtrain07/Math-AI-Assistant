/**
 * 服务商切换的纯同步逻辑（与旧界面 on_provider_change 对齐）：
 * 切换服务商时模型列表与选中值同步为新服务商的配置，思考控件按能力显隐，
 * 避免残留上一个服务商的无效模型设置。
 *
 * 思考档位规则由后端 /api/settings 的 model_thinking 下发（共享同一份
 * 能力函数），前端只负责按元数据同步控件与合法选中值。
 */

import type { ModelThinking, ProviderOption, TurnSettings } from './api'

export interface ProviderView {
  /** 该服务商的模型选项 */
  models: string[]
  /** 切换后选中的模型：默认模型，缺省时取第一个选项 */
  model: string
  /** 是否显示深度思考开关与思考强度 */
  supportsThinking: boolean
}

export function providerView(
  providers: ProviderOption[],
  providerId: string | null,
): ProviderView {
  const provider = providers.find((p) => p.id === providerId)
  if (!provider) {
    return { models: [], model: '', supportsThinking: false }
  }
  const model = provider.default_model ?? provider.models[0] ?? ''
  return { models: provider.models, model, supportsThinking: provider.supports_thinking }
}

/** 无档位时的兜底能力：不显示强度选择，也不发送强度参数 */
export const EMPTY_THINKING: ModelThinking = { effort_levels: [], default_effort: null }

/** 当前模型的思考档位元数据；缺失（如元数据未覆盖）时按无档位处理 */
export function modelThinking(
  provider: ProviderOption | null | undefined,
  model: string,
): ModelThinking {
  return provider?.model_thinking?.[model] ?? EMPTY_THINKING
}

export interface ResolvedModelCapability {
  supportsThinking: boolean
  thinkingRequired: boolean
  effortLevels: string[]
  defaultEffort: string | null
}

/** 解析当前模型真实思考能力（支持服务商级与模型级能力及强制思考标记） */
export function resolveModelCapability(
  provider: ProviderOption | null | undefined,
  model: string,
): ResolvedModelCapability {
  const cap = modelThinking(provider, model)
  const supportsThinking = cap.supports_thinking ?? provider?.supports_thinking ?? false
  const thinkingRequired = supportsThinking && (cap.thinking_required ?? false)
  return {
    supportsThinking,
    thinkingRequired,
    effortLevels: supportsThinking ? cap.effort_levels : [],
    defaultEffort: supportsThinking ? cap.default_effort : null,
  }
}

export function effectiveThinkingValue(
  capability: ResolvedModelCapability,
  preferredThinking: boolean,
): boolean {
  if (!capability.supportsThinking) return false
  if (capability.thinkingRequired) return true
  return preferredThinking
}

const EFFORT_LABELS: Record<string, string> = {
  minimal: '极低',
  low: '低',
  medium: '中',
  high: '高',
  xhigh: '极高',
  max: '最高',
}

export function formatEffortLabel(effort: string | null | undefined): string {
  if (!effort) return ''
  return EFFORT_LABELS[effort] ?? effort
}

export function formatComposerModelLabel(params: {
  model: string
  thinking: boolean
  effort: string | null
  capability: ResolvedModelCapability
}): string {
  const { model, thinking, effort, capability } = params
  if (!model) return '选择模型'
  const activeThinking = effectiveThinkingValue(capability, thinking)
  if (
    activeThinking
    && capability.effortLevels.length > 0
    && effort !== null
    && capability.effortLevels.includes(effort)
  ) {
    return `${model} · ${formatEffortLabel(effort)}`
  }
  return model
}

export function buildTurnSettings(params: {
  hasPreset: boolean
  mode: string
  level: string
  thinking: boolean
  providerId: string | null
  model: string
  effort: string | null
  capability: ResolvedModelCapability
  maxOutputTokens: number | null
  maxWaitSeconds: number | null
}): TurnSettings {
  const {
    hasPreset, mode, level, thinking, providerId, model,
    effort, capability, maxOutputTokens, maxWaitSeconds,
  } = params
  return {
    ...(!hasPreset ? { mode, level } : {}),
    thinking: effectiveThinkingValue(capability, thinking),
    provider_id: providerId,
    model,
    reasoning_effort:
      effort !== null && capability.effortLevels.includes(effort) ? effort : null,
    max_output_tokens: maxOutputTokens,
    max_wait_seconds: maxWaitSeconds,
  }
}

export function thinkingPreferenceKey(username: string): string {
  return `maa.thinking.${encodeURIComponent(username)}`
}

/** 深度思考默认开启；若本机已保存用户明确选择的关闭/开启状态，优先恢复该选择 */
export function loadThinkingPreference(
  storage: Storage | null,
  username: string | null | undefined,
): boolean {
  if (!username) return true
  try {
    const saved = storage?.getItem(thinkingPreferenceKey(username))
    if (saved === '0' || saved === 'false') return false
    if (saved === '1' || saved === 'true') return true
  } catch { /* storage may be unavailable */ }
  return true
}

export function saveThinkingPreference(
  storage: Storage | null,
  username: string | null | undefined,
  enabled: boolean,
): void {
  if (!username) return
  try {
    storage?.setItem(thinkingPreferenceKey(username), enabled ? '1' : '0')
  } catch { /* storage may be unavailable */ }
}

/**
 * 切换服务商/模型后同步思考强度选中值：
 * - 新模型无档位（Qwen3.7、MiMo）：清空，不发送强度参数；
 * - 当前值仍合法：保留；
 * - 当前值非法（如从 DeepSeek 的 high 切到 Qwen3.8）：换成新模型的默认档位。
 */
export function syncEffort(capability: ModelThinking, current: string | null): string | null {
  if (capability.effort_levels.length === 0) return null
  if (current !== null && capability.effort_levels.includes(current)) return current
  return capability.default_effort ?? capability.effort_levels[0] ?? null
}
