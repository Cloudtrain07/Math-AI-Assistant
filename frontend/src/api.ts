/**
 * 新 API 客户端：登录会话走 HttpOnly Cookie（同源自动携带），
 * 聊天走 fetch + SSE 流式解析。浏览器不保存账号密码与任何内部配置。
 */

import { SseParser } from './sse'

export interface UserInfo {
  conversation_mode?: 'account' | 'single'
  username: string
  display_name: string
  level: string
  /** 仅本机直连的登录用户为 true；远程用户据此不展示、不请求管理数据 */
  local_admin?: boolean
}

export interface ChatMessage {
  retry_save_available?: boolean
  reasoning_text?: string
  turn_id?: string
  status?: string
  role: 'user' | 'assistant'
  content: string
}

export interface DonePayload {
  answer: string
  reasoning_text: string
  truncated: boolean
  error: string
  empty_reply: boolean
  turn_total: number | null
  usage_note: string
  cumulative_usage: string
  save_note: string
  save_status: string | null
  turn_id?: string
  generation_status?: string
  daily_status: string | null
  daily_note: string
  daily_used: number | null
  global_used: number | null
  daily_limit: number
  global_daily_limit: number
  image_status: string
  /** 本轮结束后核心是否仍保留图片状态（false 表示已被消费或按新题丢弃） */
  image_kept: boolean
  completion_tokens?: number | null
  gen_seconds?: number | null
  first_token_seconds?: number | null
  tok_s?: number | null
  tok_s_estimated?: boolean
}

export interface RejectedPayload {
  status: string
  message: string
}

export interface TeachingPreset {
  level: string
  mode: string
}

export interface StartPayload {
  /** 本轮用户消息原文 */
  message: string
  preset?: TeachingPreset
  preview_id?: string
  preview_unavailable?: boolean
  turn_id?: string
}

/** 单轮界面设置：随聊天请求提交，后端验证后选择对应客户端。
 * reasoning_effort 为 null 表示当前模型不提供思考强度（后端按缺省处理）；
 * 两个覆盖值为 null 表示留空、沿用服务器 .env 配置，仅作用于本轮请求 */
export interface TurnSettings {
  mode?: string
  level?: string
  thinking: boolean
  provider_id: string | null
  model: string
  reasoning_effort: string | null
  max_output_tokens: number | null
  max_wait_seconds: number | null
}

/** 单个模型的思考档位信息（来自后端共享能力规则，前端不自行维护） */
export interface ModelThinking {
  /** 可选档位；空数组表示该模型不提供思考强度选择 */
  effort_levels: string[]
  /** 切换到该模型时同步的默认档位；无档位时为 null */
  default_effort: string | null
  /** 可选的模型级思考能力覆盖；缺省时沿用服务商 supports_thinking */
  supports_thinking?: boolean
  /** 为 true 时表示模型强制开启思考，不可关闭 */
  thinking_required?: boolean
}

/** /api/settings 返回的界面设置清单：只含展示字段，无任何内部配置 */
export interface ProviderOption {
  id: string
  name: string
  models: string[]
  default_model: string | null
  supports_thinking: boolean
  /** 模型名 → 思考档位；覆盖该服务商的全部模型 */
  model_thinking: Record<string, ModelThinking>
}

export interface SettingsInfo {
  reasoning_translation?: { service: string; max_units: number }
  providers: ProviderOption[]
  default_provider: string | null
  account_provider_preference: { available_provider_ids: string[] } | null
  levels: string[]
  modes: string[]
  default_level: string
  default_mode: string
  default_thinking: boolean
  default_reasoning_effort: string
  /** 网页覆盖值的展示默认：输入框留空时提示沿用这两个服务器配置值 */
  default_max_output_tokens: number
  default_max_wait_seconds: number
  startup_hint: string
}

export interface StreamHandlers {
  onStart?: (payload: StartPayload) => void
  onDelta?: (delta: { answer: string; reasoning: string }) => void
  onUsage?: (tokens: number) => void
  onPing?: () => void
  /** 返回 done 载荷；被拒（rejected）时返回 null */
  onDone?: (payload: DonePayload | null, rejected?: RejectedPayload) => void
}

async function readJson(resp: Response): Promise<any> {
  try {
    return await resp.json()
  } catch {
    return null
  }
}

export async function translateReasoning(texts: string[], signal: AbortSignal): Promise<string[]> {
  const resp = await fetch('/api/reasoning/translate', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ texts }),
    signal,
  })
  const body = await readJson(resp)
  if (!resp.ok || !Array.isArray(body?.translations) || body.translations.length !== texts.length
      || !body.translations.every((text: unknown) => typeof text === 'string' && text.trim())) {
    throw new Error(typeof body?.detail === 'string' ? body.detail : '翻译失败，请重试。')
  }
  return body.translations
}

export async function login(
  username: string,
  password: string,
): Promise<UserInfo> {
  const resp = await fetch('/api/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, password }),
  })
  const body = await readJson(resp)
  if (!resp.ok) {
    throw new Error((body && body.detail) || '登录失败，请稍后重试')
  }
  return body as UserInfo
}

export async function logout(): Promise<void> {
  await fetch('/api/logout', { method: 'POST' })
}

/** 会话有效返回用户信息；未登录/过期返回 null。 */
export async function fetchMe(): Promise<UserInfo | null> {
  const resp = await fetch('/api/me')
  if (!resp.ok) return null
  return (await resp.json()) as UserInfo
}

export interface ConversationInfo {
  id: string
  title: string
  updated_at: string
  pinned_at: string | null
  project_id: string | null
}

export interface ProjectInfo { id: string; name: string }

export function conversationUrl(path: string, id?: string | null): string {
  return id ? path + (path.includes('?') ? '&' : '?') + 'conversation_id=' + encodeURIComponent(id) : path
}

async function conversationRequest<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, { ...init, cache: 'no-store' })
  const body = await readJson(response)
  if (!response.ok) throw new TurnHttpError(typeof body?.detail === 'string' ? body.detail : '会话操作失败', response.status)
  return body as T
}

export const listConversations = () =>
  conversationRequest<{ conversations: ConversationInfo[]; projects: ProjectInfo[] }>('/api/conversations')
export const createConversation = (projectId: string | null = null) =>
  conversationRequest<ConversationInfo>('/api/conversations', {
    method: 'POST',
    ...(projectId ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ project_id: projectId }) } : {}),
  })
export const createProject = (name: string) =>
  conversationRequest<ProjectInfo>('/api/projects', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name }),
  })
export const renameProject = (id: string, name: string) =>
  conversationRequest<ProjectInfo>('/api/projects/' + encodeURIComponent(id), {
    method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name }),
  })
export const deleteProject = (id: string) =>
  conversationRequest<{ ok: boolean }>('/api/projects/' + encodeURIComponent(id), { method: 'DELETE' })
export const moveConversation = (id: string, projectId: string | null) =>
  conversationRequest<ConversationInfo>('/api/conversations/' + encodeURIComponent(id), {
    method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ project_id: projectId }),
  })
export const renameConversation = (id: string, title: string) =>
  conversationRequest<ConversationInfo>('/api/conversations/' + encodeURIComponent(id), {
    method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ title }),
  })
export const setConversationPinned = (id: string, pinned: boolean) =>
  conversationRequest<ConversationInfo>('/api/conversations/' + encodeURIComponent(id), {
    method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ pinned }),
  })
export const deleteConversation = (id: string) =>
  conversationRequest<{ ok: boolean }>('/api/conversations/' + encodeURIComponent(id), { method: 'DELETE' })

export async function fetchHistory(conversationId?: string | null): Promise<{
  history: ChatMessage[]
  preset: TeachingPreset | null
  notice: string
  generation?: { id: string; history_length: number } | null
  image_previews?: { index: number; id: string }[]
  image_preview_missing?: boolean
  active_preview_id?: string
}> {
  const resp = await fetch(conversationUrl('/api/history', conversationId), { cache: 'no-store' })
  // 非成功状态一律抛错：调用方必须能区分「读到了空对话」与「没读到」。
  // 失败若被吞成空历史，界面像新对话而服务端旧历史仍在（模型记得旧对话）。
  if (!resp.ok) throw new TurnHttpError(`读取聊天记录失败（HTTP ${resp.status}）`, resp.status)
  return await resp.json()
}

/** 按原轮次读取已保存结果；此请求不会发起模型调用。 */
export async function fetchTurn(turnId: string, conversationId?: string | null): Promise<{
  turn_id: string
  status: string
  messages: ChatMessage[]
  history_length: number
  preview_id?: string
  retry_save_available?: boolean
}> {
  const resp = await fetch(conversationUrl(`/api/chat/turn/${encodeURIComponent(turnId)}`, conversationId))
  const body = await readJson(resp)
  if (!resp.ok) throw new TurnHttpError(typeof body?.detail === 'string' ? body.detail : `读取回答失败（HTTP ${resp.status}）`, resp.status)
  if (!body || !Array.isArray(body.messages) || typeof body.status !== 'string') throw new Error('读取回答失败：返回格式无效')
  return body
}

export async function clearConversation(): Promise<{
  ok: boolean
  message: string
}> {
  const resp = await fetch('/api/clear', { method: 'POST' })
  return await resp.json()
}

export class RetrySaveError extends Error {
  constructor(message: string, public status: number) { super(message) }
}

/** 仅重试持久化服务端已完成的回答，不重新请求模型。 */
export async function retrySave(turnId: string, conversationId?: string | null): Promise<void> {
  const resp = await fetch(conversationUrl('/api/chat/retry-save', conversationId), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ turn_id: turnId }),
  })
  const body = await readJson(resp)
  if (!resp.ok || body?.ok !== true) {
    const fallback = resp.status === 404 ? '这条回答已过期，无法重试保存。'
      : resp.status === 409 ? '对话已变化，无法保存这条回答。'
      : '保存失败，请稍后重试。'
    throw new RetrySaveError(typeof body?.detail === 'string' ? body.detail : fallback, resp.status)
  }
}

/** 登录后读取界面设置清单；读取失败返回 null（前端按缺省值展示）。 */
function expectedAccount(username: string): Record<string, string> {
  return { 'X-MAA-Expected-Account': encodeURIComponent(username) }
}

export async function fetchSettings(username: string): Promise<SettingsInfo | null> {
  const resp = await fetch('/api/settings', { cache: 'no-store', headers: expectedAccount(username) })
  if (!resp.ok) return null
  try {
    return (await resp.json()) as SettingsInfo
  } catch {
    return null
  }
}

export interface AccountProviderPreference {
  provider_id: string | null
  revision: string | null
}

const providerPreferencePath = '/api/settings/provider-preference'

async function readPreferenceResult(response: Response): Promise<AccountProviderPreference> {
  const body = await readJson(response)
  if (body?.provider_id === null && body?.revision === null) return body
  if (typeof body?.provider_id === 'string' && typeof body?.revision === 'string') return body
  throw new Error('偏好响应无效')
}

export async function fetchProviderPreference(username: string): Promise<AccountProviderPreference> {
  const response = await fetch(providerPreferencePath, {
    cache: 'no-store', headers: expectedAccount(username),
  })
  if (!response.ok) throw new Error('偏好读取失败')
  return readPreferenceResult(response)
}

export async function writeProviderPreference(
  username: string, providerId: string, revision: string | null,
): Promise<{ saved: boolean; preference: AccountProviderPreference }> {
  const response = await fetch(providerPreferencePath, {
    method: 'PUT',
    headers: { ...expectedAccount(username), 'Content-Type': 'application/json' },
    body: JSON.stringify({ provider_id: providerId, expected_revision: revision }),
  })
  if (!response.ok && response.status !== 409) throw new Error('偏好保存失败')
  return { saved: response.ok, preference: await readPreferenceResult(response) }
}

export class TurnHttpError extends Error {
  constructor(message: string, public status: number) { super(message) }
}

/**
 * 消费一轮聊天的 SSE 流（/api/chat）。
 * - 网络错误 / HTTP 非 2xx：抛出异常（含可展示信息）；
 * - 被拒：返回 { kind: 'rejected', ... }；
 * - 正常收尾：返回 { kind: 'done', payload }；
 * - 调用方 abort（停止按钮）：fetch 抛 AbortError，原样向上抛。
 */
async function consumeTurnStream(
  resp: Response,
  handlers: StreamHandlers,
): Promise<
  { kind: 'done'; payload: DonePayload } | { kind: 'rejected'; payload: RejectedPayload }
> {
  if (resp.status === 401) {
    throw new TurnHttpError('登录已过期，请重新登录', 401)
  }
  if (!resp.ok || !resp.body) {
    // 后端 400/503 返回的字符串 detail 直接展示（含设置校验的中文提示）；
    // 没有可读 detail（如 422 的结构化明细）时保留通用错误
    const body = await readJson(resp)
    const detail = body && typeof body.detail === 'string' ? body.detail : ''
    throw new TurnHttpError(detail || `请求失败（HTTP ${resp.status}）`, resp.status)
  }

  const parser = new SseParser()
  const reader = resp.body.getReader()
  let done: DonePayload | null = null
  let rejected: RejectedPayload | null = null

  for (;;) {
    const { value, done: finished } = await reader.read()
    if (value) {
      for (const ev of parser.push(value)) {
        if (ev.event === 'start') handlers.onStart?.(JSON.parse(ev.data))
        else if (ev.event === 'delta') {
          const d = JSON.parse(ev.data)
          handlers.onDelta?.({ answer: d.answer || '', reasoning: d.reasoning || '' })
        } else if (ev.event === 'usage') {
          const d = JSON.parse(ev.data)
          if (Number.isInteger(d.completion_tokens) && d.completion_tokens >= 0) handlers.onUsage?.(d.completion_tokens)
        } else if (ev.event === 'ping') handlers.onPing?.()
        else if (ev.event === 'rejected') rejected = JSON.parse(ev.data)
        else if (ev.event === 'done') done = JSON.parse(ev.data)
      }
    }
    if (finished) break
  }
  for (const ev of parser.flush()) {
    if (ev.event === 'done') done = JSON.parse(ev.data)
    else if (ev.event === 'rejected') rejected = JSON.parse(ev.data)
  }

  if (rejected) return { kind: 'rejected', payload: rejected }
  if (done) return { kind: 'done', payload: done }
  throw new Error('连接中断：未收到完整回答')
}

/**
 * 上传编辑确认后的待发送图片，返回服务端临时图片 id（仅点击发送时调用）。
 * signal 用于上传阶段停止：中止后不再发起聊天请求。
 */
export async function uploadImage(
  blob: Blob,
  name = 'edited.jpg',
  signal?: AbortSignal,
  conversationId?: string | null,
): Promise<{ image_id: string; width: number; height: number }> {
  const form = new FormData()
  form.append('file', blob, name)
  const resp = await fetch(conversationUrl('/api/images', conversationId), { method: 'POST', body: form, signal })
  const body = await readJson(resp)
  if (!resp.ok) {
    throw new Error((body && body.detail) || '图片上传失败，请重试')
  }
  return body as { image_id: string; width: number; height: number }
}

/** 显式移除图片（含阻止上一条消息的附图在后续轮次重新附带）。 */
export async function removeImage(conversationId?: string | null): Promise<{ ok: boolean; message?: string }> {
  const resp = await fetch(conversationUrl('/api/images', conversationId), { method: 'DELETE' })
  if (!resp.ok) return { ok: false }
  return await resp.json()
}

// ---- 管理员接口（后端仅放行本机直连的已登录用户） ----

export interface AdminAccountUsage {
  username: string
  display_name: string
  enabled: boolean
  /** 今日已用 tokens */
  used: number
}

export interface AdminStats {
  date: string
  global_used: number
  global_daily_limit: number
  logins: number
  questions: number
  accounts: AdminAccountUsage[]
}

/** 读取今日管理统计；未登录 401、非本机 403、读取失败 503，均抛可展示错误 */
export async function fetchAdminStats(): Promise<AdminStats> {
  const resp = await fetch('/api/admin/stats')
  const body = await readJson(resp)
  if (!resp.ok) {
    throw new Error((body && body.detail) || '用量数据读取失败，请稍后重试')
  }
  return body as AdminStats
}

/** 重置指定账号密码；请求与响应、日志都不包含任何密码 */
export async function adminResetPassword(
  username: string,
  newPassword: string,
): Promise<{ ok: boolean }> {
  const resp = await fetch('/api/admin/reset-password', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ username, new_password: newPassword }),
  })
  const body = await readJson(resp)
  if (!resp.ok) {
    throw new Error((body && body.detail) || '重置失败，请稍后重试')
  }
  return body as { ok: boolean }
}

/** 发送一条消息并消费 SSE 流；imageId 来自发送前的 uploadImage。 */
export async function streamChat(
  message: string,
  settings: TurnSettings,
  handlers: StreamHandlers & { signal?: AbortSignal; imageId?: string | null; generationId?: string; conversationId?: string | null },
): Promise<
  { kind: 'done'; payload: DonePayload } | { kind: 'rejected'; payload: RejectedPayload }
> {
  const body: Record<string, unknown> = { message, ...settings }
  if (handlers.imageId) body.image_id = handlers.imageId
  if (handlers.generationId) Object.assign(body, { background: true, generation_id: handlers.generationId })
  const resp = await fetch(conversationUrl('/api/chat', handlers.conversationId), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal: handlers.signal,
  })
  return consumeTurnStream(resp, handlers)
}

export async function attachGeneration(id: string, handlers: StreamHandlers & { signal?: AbortSignal; conversationId?: string | null }) {
  const resp = await fetch(conversationUrl('/api/chat', handlers.conversationId), { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action: 'attach', generation_id: id }), signal: handlers.signal })
  return consumeTurnStream(resp, handlers)
}

export async function stopGeneration(id: string, conversationId?: string | null) {
  const resp = await fetch(conversationUrl('/api/chat', conversationId), { method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action: 'stop', generation_id: id }) })
  if (!resp.ok) throw new Error('停止请求失败，请重试。')
}
