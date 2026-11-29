<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import StreamMessage from './components/StreamMessage.vue'
import ReasoningTranslation from './components/ReasoningTranslation.vue'
import ImageEditorDialog from './components/ImageEditorDialog.vue'
import ChatWorkspace from './components/ChatWorkspace.vue'
import ConversationSidebar from './components/ConversationSidebar.vue'
import ChatSettingsDialog from './components/ChatSettingsDialog.vue'
import ComposerModelMenu from './components/ComposerModelMenu.vue'
import {
  TurnHttpError,
  RetrySaveError,
  attachGeneration,
  stopGeneration,
  clearConversation,
  conversationUrl,
  listConversations,
  createConversation,
  renameConversation,
  setConversationPinned,
  deleteConversation,
  type ConversationInfo,
  type ProjectInfo,
  createProject,
  renameProject,
  deleteProject,
  moveConversation,
  fetchHistory,
  fetchTurn,
  fetchMe,
  fetchSettings,
  fetchProviderPreference,
  writeProviderPreference,
  login as apiLogin,
  logout as apiLogout,
  removeImage as apiRemoveImage,
  retrySave,
  streamChat,
  uploadImage,
  type SettingsInfo,
  type AccountProviderPreference,
  type TurnSettings,
  type StartPayload,
  type TeachingPreset,
  type UserInfo,
} from './api'
import { blockSendWhileHistoryBusy, HISTORY_LOAD_ERROR_TEXT } from './historyGate'
import {
  isOverSize,
  isSupportedImageFile,
  type EditParams,
  type EditorResult,
  type EditorSource,
} from './imageEdit'
import { shouldSendOnEnter } from './ime'
import { classifyDone, composeDaily, composeNotice } from './notice'
import { collapsedScrollAdjustment } from './collapseAnchor'
import { distanceFromBottom, isFollowingBottom, shouldShowJumpToBottom } from './scrollFollow'
import { OUTPUT_TOKENS_BOUNDS, WAIT_SECONDS_BOUNDS, parseWebLimit } from './webLimits'
import {
  buildTurnSettings,
  loadThinkingPreference,
  defaultProviderModel,
  resolveModelCapability,
  saveThinkingPreference,
  syncEffort,
} from './settings'
import { copyText } from './clipboard'
import { formatAvgSpeed } from './speed'
import { browserStorage, clearImportedProvider, selectedProvider, saveProvider } from './providerPreference'

interface ChatEntry {
  role: 'user' | 'assistant'
  content: string
  reasoning: string
  reasoningOpen?: boolean
  done: boolean
  /** 本会话内随消息发送的图片（仅当前页面内存，恢复历史没有此项） */
  imageUrl?: string
  copied?: boolean
  speedSummary?: string
  retrySaveTurnId?: string
  retryingSave?: boolean
  retrySaveMessage?: string
  turnId?: string
  turnStatus?: string
}

/** 待发送图片：始终保留原始文件，重新编辑从原图+参数恢复 */
interface PendingImage {
  source: EditorSource
  editedBlob: Blob
  editedUrl: string
  editedWidth: number
  editedHeight: number
  params: EditParams
  /** 已随上一条消息发送（服务端仍保留，供同题追问重新附带） */
  sent: boolean
}

type StatusKind = 'info' | 'success' | 'warn' | 'error' | 'stopped'

const me = ref<UserInfo | null>(null)
const authChecked = ref(false)
const loginName = ref('')
const loginPassword = ref('')
const loginError = ref('')
const loggingIn = ref(false)

const messages = ref<ChatEntry[]>([])
const messageKeys = new WeakMap<ChatEntry, number>()
let nextMessageKey = 0
function messageKey(message: ChatEntry): number {
  if (!messageKeys.has(message)) messageKeys.set(message, ++nextMessageKey)
  return messageKeys.get(message)!
}
const autoTranslateThinking = ref(false)
function preferenceKey(username: string) {
  return `maa.translate-thinking.${encodeURIComponent(username)}`
}
watch(() => me.value?.username, username => {
  try {
    autoTranslateThinking.value = !!username && browserStorage()?.getItem(preferenceKey(username)) === '1'
  } catch {
    autoTranslateThinking.value = false
  }
}, { flush: 'sync' })
function setThinkingTranslation(event: Event) {
  const enabled = (event.target as HTMLInputElement).checked
  for (const message of messages.value) message.reasoningOpen = enabled ? false : message.reasoningOpen
  autoTranslateThinking.value = enabled
  if (!me.value) return
  try {
    browserStorage()?.setItem(preferenceKey(me.value.username), enabled ? '1' : '0')
  } catch { /* keep the current page preference */ }
}
const input = ref('')
const sending = ref(false)
const statusText = ref('')
const statusKind = ref<StatusKind>('info')
const usageText = ref('')
const elapsedSeconds = ref(0)
const genSeconds = ref(0)
const liveTokens = ref<number | null>(null)
const activeAssistant = ref<ChatEntry | null>(null)
let firstDeltaAt: number | null = null
const restoreNotice = ref('')
/** 历史恢复状态门禁：加载中/读取失败时锁定发送，防止界面与模型上下文分叉 */
const historyLoading = ref(false)
const historyError = ref('')
/** 恢复结果的代次：清空/登出后递增，过期恢复结果直接丢弃（不覆盖最新状态） */
let restoreEpoch = 0
const conversationId = ref<string | null>(null)
const conversations = ref<ConversationInfo[]>([])
const projects = ref<ProjectInfo[]>([])
let creationProject: string | null = null
const multipleConversations = computed(() => me.value?.conversation_mode === 'account')
const conversationError = ref('')
const conversationLoading = ref(false)
const conversationListReady = ref(false)
const workspace = ref<InstanceType<typeof ChatWorkspace> | null>(null)
const settingsDialog = ref<InstanceType<typeof ChatSettingsDialog> | null>(null)

function openSettings() {
  workspace.value?.closeDrawer()
  settingsDialog.value?.open()
}
const creationState = ref<'idle' | 'creating' | 'failed'>('idle')
const creationError = ref('')
const newConversationDisabled = computed(() =>
  conversationLoading.value || creationState.value === 'creating' || historyLoading.value
  || (sending.value && (!multipleConversations.value || !accepted.value)),
)
interface ConversationDraft {
  text: string
  image: PendingImage | null
  level: string
  mode: string
}
interface RemovedDraft {
  id: string
  title: string
  draft: ConversationDraft
}
const drafts = new Map<string | null, ConversationDraft>()
const removedDrafts = ref<RemovedDraft[]>([])
const activeTitle = computed(() => conversations.value.find(item => item.id === conversationId.value)?.title)
let conversationListRequest = 0
const historyBusy = computed(() =>
  blockSendWhileHistoryBusy(historyLoading.value, historyError.value)
    || (multipleConversations.value && !conversationListReady.value),
)
const mode = ref('互动模式')
const preset = ref<TeachingPreset | null>(null)
const clearArmed = ref(false)
let clearTimer: ReturnType<typeof setTimeout> | null = null

/** 状态提示统一入口：文字 + 种类（图标与颜色由种类决定，不只靠颜色区分） */
function setStatus(text: string, kind: StatusKind = 'info') {
  statusText.value = text
  statusKind.value = kind
}

// ---- 待发送图片：选择/粘贴 → 编辑确认 → 缩略图 → 点击发送才上传 ----
const pendingImage = ref<PendingImage | null>(null)
const canRetrieveDraft = computed(() =>
  !sending.value && !removingImage.value && !editorOpen.value
  && !input.value.trim() && (!pendingImage.value || pendingImage.value.sent),
)
const removingImage = ref(false)
const canRequestGuidance = computed(() =>
  (preset.value?.mode ?? mode.value) === '互动模式' &&
  (pendingImage.value !== null || messages.value.some((message) => message.role === 'user')),
)
let imageRestoreSerial = 0
const editorOpen = ref(false)
const editorSource = ref<EditorSource | null>(null)
const editorParams = ref<EditParams | null>(null)
const fileInput = ref<HTMLInputElement | null>(null)
const composerInput = ref<HTMLTextAreaElement | null>(null)

/** 多行输入自动增高：按内容高度撑开，超出 CSS max-height 时局部滚动，不撑破页面 */
function autosizeComposer() {
  const el = composerInput.value
  if (!el) return
  el.style.height = 'auto'
  el.style.height = `${el.scrollHeight}px`
}

// 内容变化（含发送后清空、粘贴、换行）后重新计算高度
watch(input, () => void nextTick(autosizeComposer))

function discardPendingImage() {
  imageRestoreSerial++
  if (pendingImage.value) {
    URL.revokeObjectURL(pendingImage.value.editedUrl)
    pendingImage.value = null
  }
}

/**
 * 已发送消息的缩略图地址：为每条消息创建独立 blob URL。
 * 与待发送预览的 editedUrl 不共享，预览的重新编辑/移除不会让历史缩略图失效；
 * 消息 URL 由消息持有，在清空、退出、恢复历史和组件卸载时统一释放。
 */
function createSentImageUrl(): string | undefined {
  const blob = pendingImage.value?.editedBlob
  return blob ? URL.createObjectURL(blob) : undefined
}

/** 释放所有已发送消息持有的图片地址（messages 即将被整体替换或组件销毁时） */
function releaseMessageImages() {
  for (const m of messages.value) {
    if (m.imageUrl?.startsWith('blob:')) URL.revokeObjectURL(m.imageUrl)
  }
}

function previewUrl(id: string): string {
  return conversationUrl(`/api/history?preview_id=${encodeURIComponent(id)}`, conversationId.value)
}

async function restoreActiveImage(id: string, epoch: number) {
  const serial = imageRestoreSerial
  try {
    const response = await fetch(previewUrl(id), { cache: 'no-store' })
    if (!response.ok) return
    const blob = await response.blob()
    const bitmap = await decodeImage(blob)
    const width = bitmap.width, height = bitmap.height
    bitmap.close()
    if (epoch !== restoreEpoch || serial !== imageRestoreSerial || pendingImage.value) return
    pendingImage.value = {
      source: { blob, name: 'restored-image' }, editedBlob: blob,
      editedUrl: URL.createObjectURL(blob), editedWidth: width, editedHeight: height,
      params: { rotate: 0, crop: null }, sent: true,
    }
  } catch { /* A missing preview must not prevent history restoration. */ }
}

function openFilePicker() {
  fileInput.value?.click()
}

async function onFileChange(event: Event) {
  const picker = event.target as HTMLInputElement
  const file = picker.files?.[0]
  picker.value = ''
  if (file) await acceptNewImage(file)
}

function onPaste(event: ClipboardEvent) {
  if (!me.value || !composerVisible.value || sending.value || editorOpen.value) return
  const item = Array.from(event.clipboardData?.items ?? []).find((i) =>
    i.type.startsWith('image/'),
  )
  if (!item) return
  const file = item.getAsFile()
  if (!file) return
  event.preventDefault()
  void acceptNewImage(file)
}

/** 校验并在浏览器中预解码，再进入编辑弹窗；失败给出明确提示 */
async function acceptNewImage(file: File) {
  if (sending.value) return
  const epoch = restoreEpoch
  if (!isSupportedImageFile(file)) {
    showComposerError('不支持的图片格式，仅支持 jpg / png / webp / bmp / gif。')
    return
  }
  if (isOverSize(file)) {
    showComposerError('图片超过 10MB，请压缩后再试。')
    return
  }
  setStatus('')
  composerError.value = ''
  try {
    const bitmap = await decodeImage(file)
    bitmap.close()
  } catch {
    if (epoch !== restoreEpoch) return
    showComposerError('浏览器无法解码该图片（如 HEIC 格式），请先转换为 jpg 或 png。')
    return
  }
  // 新图从零开始编辑；重新编辑则由 reEdit 带入原参数
  if (epoch !== restoreEpoch) return
  editorSource.value = { blob: file, name: file.name }
  editorParams.value = null
  editorOpen.value = true
}

function decodeImage(blob: Blob): Promise<ImageBitmap> {
  return createImageBitmap(blob)
}

function onEditorConfirm(result: EditorResult) {
  editorOpen.value = false
  const source = editorSource.value
  if (!source) return
  discardPendingImage()
  pendingImage.value = {
    source,
    editedBlob: result.blob,
    editedUrl: URL.createObjectURL(result.blob),
    editedWidth: result.width,
    editedHeight: result.height,
    params: result.params,
    sent: false,
  }
  if (result.note) setStatus(result.note, 'info')
}

function reEdit() {
  const pending = pendingImage.value
  if (!pending || sending.value) return
  editorSource.value = pending.source
  editorParams.value = pending.params
  editorOpen.value = true
}

async function removePending() {
  if (!pendingImage.value || sending.value || removingImage.value) return
  const image = pendingImage.value
  const epoch = restoreEpoch
  if (multipleConversations.value && !conversationId.value) {
    discardPendingImage()
    return
  }
  removingImage.value = true
  try {
    const result = await apiRemoveImage(conversationId.value)
    if (!result.ok) throw new Error(result.message || '移除图片失败，请重试。')
    if (pendingImage.value === image && epoch === restoreEpoch) discardPendingImage()
  } catch (error) {
    if (epoch === restoreEpoch) {
      showComposerError(error instanceof Error ? error.message : '移除图片失败，请重试。')
    }
  } finally {
    if (epoch === restoreEpoch) removingImage.value = false
  }
}

// ---- 界面设置（来自 /api/settings，均可在折叠区修改） ----
const settings = ref<SettingsInfo | null>(null)
const level = ref('高中')
const providerId = ref<string | null>(null)
const providerInitializing = ref(false)
type PreferenceAction = { kind: 'settings' | 'read' } | { kind: 'write'; providerId: string }
const failedPreference = ref<PreferenceAction | null>(null)
let accountPreference: AccountProviderPreference | undefined
let preferenceOperation = 0

function resetProviderPreference() {
  ++preferenceOperation
  settings.value = null
  setProvider(null)
  providerInitializing.value = false
  failedPreference.value = null
  accountPreference = undefined
}

watch(() => me.value?.username, (username) => {
  resetProviderPreference()
  thinking.value = loadThinkingPreference(browserStorage(), username)
}, { flush: 'sync' })
const model = ref('')
const thinking = ref(true)
/** 当前模型的思考强度；null 表示该模型不提供强度选择（不随请求发送） */
const effort = ref<string | null>(null)
/** 网页覆盖的输出上限：v-model 对 type=number 输入会把填写值转成 number、
 * 留空仍是空字符串，因此声明为 string | number；发送前统一解析校验 */
const maxOutputTokensInput = ref<string | number>('')
const maxWaitSecondsInput = ref<string | number>('')

const currentProvider = computed(
  () => settings.value?.providers.find((p) => p.id === providerId.value) ?? null,
)
const selectableProviders = computed(() => {
  const available = settings.value?.account_provider_preference?.available_provider_ids
  return (settings.value?.providers ?? []).filter(provider => !available || available.includes(provider.id))
})
const providerSendNotice = computed(() => {
  if (providerInitializing.value) return '正在读取服务商偏好，请稍候。'
  if (!settings.value) return '设置尚未载入，请在设置区重试。'
  if (failedPreference.value?.kind === 'read') return '请重试读取偏好，或在设置区选择本轮服务商。'
  const provider = currentProvider.value
  if (!provider || !provider.models.includes(model.value)
    || settings.value.account_provider_preference?.available_provider_ids.includes(provider.id) === false) {
    return '请在输入框的模型菜单中选择可用的模型。'
  }
  return ''
})
const newTurnBlocked = computed(() =>
  historyBusy.value || creationState.value !== 'idle' || !!providerSendNotice.value,
)
// 思考能力与强度档位按当前模型能力计算
const modelCapability = computed(() => resolveModelCapability(currentProvider.value, model.value))
// 解答风格只在解答模式下显示（与旧界面一致）
const modes = computed(() => settings.value?.modes ?? ['互动模式', '解答模式'])

function setModel(nextModel: string, preferredEffort = effort.value) {
  model.value = nextModel
  effort.value = syncEffort(modelCapability.value, preferredEffort)
}

function setProvider(nextProvider: string | null, preferredEffort = effort.value, nextModel?: string) {
  providerId.value = nextProvider
  setModel(nextModel ?? defaultProviderModel(currentProvider.value), preferredEffort)
}

function setThinking(enabled: boolean) {
  thinking.value = enabled
  saveThinkingPreference(browserStorage(), me.value?.username, enabled)
}

const chatScroll = computed(() => workspace.value?.reader ?? null)

let stickToBottom = true
/** 用户明显离开底部时的「回到底部」入口（流式输出不会把阅读位置拉回去） */
const showJump = ref(false)
const mobile = ref(false)
const composerOpen = ref(false)
const accepted = ref(false)
const hasConversation = computed(() => messages.value.length > 0)
const composerVisible = computed(() => !mobile.value || !hasConversation.value || composerOpen.value)
const composerError = ref('')
const stopError = ref('')
const followUpButton = ref<HTMLButtonElement | null>(null)
const closeComposerButton = ref<HTMLButtonElement | null>(null)
const composerDock = ref<HTMLElement | null>(null)
const visualBottom = ref(0)
const composerClearance = ref(0)

watch([composerDock, mobile, hasConversation, composerVisible], ([dock, isMobile, existing, visible], _, onCleanup) => {
  if (!dock || !isMobile || !existing || !visible) {
    composerClearance.value = 0
    return
  }
  const observer = new ResizeObserver(() => {
    composerClearance.value = dock.offsetHeight + 12
  })
  observer.observe(dock)
  onCleanup(() => observer.disconnect())
}, { flush: 'post' })
const visualHeight = ref(0)
let mobileQuery: MediaQueryList
let lastMobileTop = 0
let readerRevision = 0

function syncMobileLayout() {
  mobile.value = mobileQuery.matches
  const viewport = window.visualViewport
  visualHeight.value = viewport?.height ?? window.innerHeight
  visualBottom.value = viewport
    ? Math.max(0, window.innerHeight - viewport.height - viewport.offsetTop)
    : 0
}

async function toggleComposer(open: boolean) {
  if (!open) composerInput.value?.blur()
  composerOpen.value = open
  await nextTick()
  const button = open ? closeComposerButton.value : followUpButton.value
  button?.focus({ preventScroll: true })
}

function showComposerError(message: string) {
  composerError.value = message
  if (mobile.value) {
    composerOpen.value = true
    void nextTick(() => {
      if (composerDock.value) composerDock.value.scrollTop = 0
    })
  } else {
    setStatus(message, 'error')
  }
}

watch(composerVisible, () => void nextTick(autosizeComposer))

const interruptedNotice = '回答已中断，可发送追问'

let controller: AbortController | null = null
let generationId: string | null = null
let stopRequested = false
let reconnectRequested = false
function resumeVisible() {
  if (!document.hidden && generationId && controller) {
    reconnectRequested = true
    controller.abort()
  }
}
function onVisibilityChange() {
  resumeVisible()
  if (!document.hidden && me.value && multipleConversations.value && conversationListReady.value) {
    void refreshConversations().catch(() => {})
  }
}
let elapsedTimer: ReturnType<typeof setInterval> | null = null

onMounted(async () => {
  mobileQuery = window.matchMedia('(max-width: 560px)')
  mobileQuery.addEventListener('change', syncMobileLayout)
  window.addEventListener('resize', syncMobileLayout)
  window.visualViewport?.addEventListener('resize', syncMobileLayout)
  window.visualViewport?.addEventListener('scroll', syncMobileLayout)
  syncMobileLayout()
  window.addEventListener('paste', onPaste)
  document.addEventListener('visibilitychange', onVisibilityChange)
  window.addEventListener('pageshow', resumeVisible)
  window.addEventListener('online', resumeVisible)
  await nextTick(autosizeComposer)
  me.value = await fetchMe()
  authChecked.value = true
  if (me.value) {
    await Promise.all([loadSettings(), initializeConversations()])
  }
})

onBeforeUnmount(() => {
  mobileQuery?.removeEventListener('change', syncMobileLayout)
  window.removeEventListener('resize', syncMobileLayout)
  window.visualViewport?.removeEventListener('resize', syncMobileLayout)
  window.visualViewport?.removeEventListener('scroll', syncMobileLayout)
  if (elapsedTimer !== null) clearInterval(elapsedTimer)
  window.removeEventListener('paste', onPaste)
  document.removeEventListener('visibilitychange', onVisibilityChange)
  window.removeEventListener('pageshow', resumeVisible)
  window.removeEventListener('online', resumeVisible)
  reconnectRequested = false
  controller?.abort()
  releaseMessageImages()
  ++preferenceOperation
  clearDrafts()
})

async function loadSettings() {
  const username = me.value?.username
  if (!username) return
  const operation = ++preferenceOperation
  providerInitializing.value = true
  failedPreference.value = null
  try {
    const s = await fetchSettings(username)
    if (operation !== preferenceOperation) return
    if (!s) throw new Error('设置读取失败')
    settings.value = s
    level.value = s.default_level
    mode.value = s.default_mode
    if (s.account_provider_preference) {
      await restoreProviderPreference()
    } else {
      const provider = selectedProvider(browserStorage(), username, s.providers, s.default_provider)
      setProvider(provider, s.default_reasoning_effort)
    }
  } catch {
    if (operation === preferenceOperation) failedPreference.value = { kind: 'settings' }
  } finally {
    if (operation === preferenceOperation) providerInitializing.value = false
  }
}

async function restoreProviderPreference() {
  const username = me.value?.username
  const s = settings.value
  if (!username || !s?.account_provider_preference) return
  const operation = ++preferenceOperation
  providerInitializing.value = true
  failedPreference.value = null
  const available = s.account_provider_preference.available_provider_ids
  setProvider(null)
  try {
    let current = await fetchProviderPreference(username)
    if (operation !== preferenceOperation) return
    accountPreference = current
    if (current.revision === null) {
      const legacy = selectedProvider(browserStorage(), username,
        s.providers.filter(p => available.includes(p.id)), null)
      if (legacy !== null) {
        const result = await writeProviderPreference(username, legacy, null)
        if (operation !== preferenceOperation) return
        if (result.saved) clearImportedProvider(browserStorage(), username, legacy)
        current = result.preference
      }
    }
    accountPreference = current
    const provider = current.provider_id !== null && available.includes(current.provider_id)
      ? current.provider_id : s.default_provider
    setProvider(provider, s.default_reasoning_effort)
  } catch {
    if (operation === preferenceOperation) failedPreference.value = { kind: 'read' }
  } finally {
    if (operation === preferenceOperation) providerInitializing.value = false
  }
}

async function persistProvider(provider: string) {
  const username = me.value?.username
  if (!username) return
  const operation = ++preferenceOperation
  failedPreference.value = null
  try {
    if (accountPreference === undefined) {
      const current = await fetchProviderPreference(username)
      if (operation !== preferenceOperation) return
      accountPreference = current
    }
    for (let attempt = 0; attempt < 3; attempt++) {
      const result = await writeProviderPreference(username, provider, accountPreference.revision)
      if (operation !== preferenceOperation) return
      accountPreference = result.preference
      if (result.saved) return
    }
  } catch {
    if (operation !== preferenceOperation) return
    // A lost response may have followed a committed write. Refresh the revision on retry.
    accountPreference = undefined
  }
  failedPreference.value = { kind: 'write', providerId: provider }
}

function changeProvider(event: Event) {
  selectProvider((event.target as HTMLSelectElement).value)
}

function selectProvider(provider: string, nextModel?: string) {
  const username = me.value?.username
  const s = settings.value
  const selected = selectableProviders.value.find(item => item.id === provider)
  if (!username || !s || !selected || (nextModel !== undefined && !selected.models.includes(nextModel))) return
  if (provider === providerId.value) {
    if (nextModel !== undefined) setModel(nextModel)
    return
  }
  setProvider(provider, effort.value, nextModel)
  if (s.account_provider_preference === null) {
    saveProvider(browserStorage(), username, provider)
  } else {
    void persistProvider(provider)
  }
}

function retryProviderPreference() {
  const action = failedPreference.value
  if (action?.kind === 'write') void persistProvider(action.providerId)
  else if (action?.kind === 'read') void restoreProviderPreference()
  else if (action?.kind === 'settings') void loadSettings()
}

function conversationKey() {
  return 'maa.conversation.' + encodeURIComponent(me.value?.username ?? '')
}

function rememberConversation(id: string | null) {
  try {
    if (id) sessionStorage.setItem(conversationKey(), id)
    else sessionStorage.removeItem(conversationKey())
  } catch { /* optional storage */ }
}

async function refreshConversations() {
  const request = ++conversationListRequest
  const { conversations: rows, projects: nextProjects } = await listConversations()
  if (request !== conversationListRequest || !me.value) return false
  projects.value = nextProjects
  applyConversationList(rows)
  conversationListReady.value = true
  return true
}

async function reloadConversationList() {
  if (conversationLoading.value || creationState.value === 'creating') return
  conversationLoading.value = true
  conversationError.value = ''
  try {
    await refreshConversations()
  } catch (error) {
    conversationError.value = (error as Error).message
  } finally {
    conversationLoading.value = false
  }
}

async function initializeConversations() {
  if (!multipleConversations.value) return restoreHistory()
  const epoch = restoreEpoch
  conversationLoading.value = true
  conversationError.value = ''
  try {
    if (!await refreshConversations() || epoch !== restoreEpoch) return
    let saved: string | null = null
    try { saved = sessionStorage.getItem(conversationKey()) } catch { /* optional storage */ }
    const latest = conversations.value.reduce<ConversationInfo | undefined>(
      (recent, row) => !recent || row.updated_at > recent.updated_at ? row : recent,
      undefined,
    )
    const selected = conversations.value.find(row => row.id === saved) ?? latest
    if (selected) await selectConversation(selected.id)
    else rememberConversation(null)
  } catch (error) {
    if (epoch === restoreEpoch) conversationError.value = (error as Error).message
  } finally {
    conversationLoading.value = false
  }
}

function clearDrafts() {
  for (const draft of drafts.values()) {
    if (draft.image) URL.revokeObjectURL(draft.image.editedUrl)
  }
  for (const { draft } of removedDrafts.value) {
    if (draft.image) URL.revokeObjectURL(draft.image.editedUrl)
  }
  drafts.clear()
  removedDrafts.value = []
}

function currentDraft(): ConversationDraft {
  const image = pendingImage.value
  return { text: input.value, image: image?.sent ? null : image, level: level.value, mode: mode.value }
}

function applyConversationList(rows: ConversationInfo[]) {
  const present = new Set(rows.map(row => row.id))
  const active = conversationId.value
  for (const previous of conversations.value) {
    if (present.has(previous.id) || previous.id === active) continue
    const draft = drafts.get(previous.id)
    drafts.delete(previous.id)
    if (draft && (draft.text || draft.image)) removedDrafts.value.push({ ...previous, draft })
  }
  if (active && !present.has(active)) {
    const draft = currentDraft()
    if (draft.text || draft.image) {
      removedDrafts.value.push({ id: active, title: activeTitle.value ?? '原会话', draft })
      if (draft.image) pendingImage.value = null
    }
    switchView(null, false)
    conversationError.value = '原会话已删除或不可访问。'
  }
  conversations.value = rows
}

function retrieveRemovedDraft(id: string) {
  if (!canRetrieveDraft.value) return
  const index = removedDrafts.value.findIndex(item => item.id === id)
  if (index < 0) return
  const [{ draft }] = removedDrafts.value.splice(index, 1)
  input.value = draft.text
  if (draft.image) {
    discardPendingImage()
    pendingImage.value = draft.image
  }
  if (mobile.value) toggleComposer(true)
}

function switchView(id: string | null, keepDraft = true) {
  const previous = conversationId.value
  ++restoreEpoch
  if (keepDraft) {
    const draft = currentDraft()
    if (previous || draft.text || draft.image) drafts.set(previous, draft)
    if (draft.image) pendingImage.value = null
  }
  discardPendingImage()
  releaseMessageImages()
  controller?.abort()
  stopElapsedTimer()
  controller = null
  generationId = null
  stopRequested = false
  reconnectRequested = false
  sending.value = false
  accepted.value = false
  activeAssistant.value = null
  removingImage.value = false
  preset.value = null
  messages.value = []
  restoreNotice.value = ''
  historyError.value = ''
  historyLoading.value = false
  composerError.value = ''
  usageText.value = ''
  stopError.value = ''
  editorOpen.value = false
  editorSource.value = null
  composerOpen.value = false
  setStatus('')
  conversationId.value = id
  const draft = drafts.get(id)
  drafts.delete(id)
  input.value = draft?.text ?? ''
  pendingImage.value = draft?.image ?? null
  level.value = draft?.level ?? settings.value?.default_level ?? me.value?.level ?? '高中'
  mode.value = draft?.mode ?? settings.value?.default_mode ?? '互动模式'
  rememberConversation(id)
  followLatest()
}

async function selectConversation(id: string) {
  if (id === conversationId.value) {
    workspace.value?.closeDrawer()
    return
  }
  if (creationState.value === 'creating'
    || (sending.value && !accepted.value)) return
  creationState.value = 'idle'
  creationError.value = ''
  switchView(id)
  workspace.value?.closeDrawer()
  await restoreHistory()
}

function adoptConversation(row: ConversationInfo) {
  ++conversationListRequest
  conversations.value = [row, ...conversations.value.filter(item => item.id !== row.id)]
  conversationId.value = row.id
  conversationListReady.value = true
  rememberConversation(row.id)
}

async function newConversation(projectId: string | null = null) {
  if (conversationLoading.value || creationState.value === 'creating'
    || (sending.value && !accepted.value)) return
  creationProject = projectId
  creationState.value = 'creating'
  creationError.value = ''
  if (conversationId.value) switchView(null)
  workspace.value?.closeDrawer()
  const epoch = restoreEpoch
  try {
    const row = await createConversation(projectId)
    if (epoch !== restoreEpoch) return
    adoptConversation(row)
    creationState.value = 'idle'
  } catch (error) {
    if (epoch !== restoreEpoch) return
    creationError.value = (error as Error).message
    creationState.value = 'failed'
  }
}

async function updateOrganization(action: () => Promise<unknown>) {
  const username = me.value?.username
  conversationError.value = ''
  try {
    await action()
    if (username === me.value?.username) await refreshConversations()
  } catch (error) {
    if (username === me.value?.username) conversationError.value = (error as Error).message
  }
}

async function addProject(name: string) {
  const username = me.value?.username
  const project = await createProject(name)
  if (username !== me.value?.username) return
  ++conversationListRequest
  projects.value = [project, ...projects.value.filter(row => row.id !== project.id)]
  void refreshConversations().catch(() => {})
}

function updateProjectName(project: ProjectInfo) {
  const name = window.prompt('项目名称', project.name)?.trim()
  if (name && name !== project.name) void updateOrganization(() => renameProject(project.id, name))
}

function removeProject(project: ProjectInfo) {
  const count = conversations.value.filter(row => row.project_id === project.id).length
  if (window.confirm(`删除「${project.name}」？其中的 ${count} 条会话将回到「最近」，会话记录会保留。`)) {
    void updateOrganization(() => deleteProject(project.id))
  }
}

async function updateTitle(row: ConversationInfo) {
  const title = window.prompt('会话名称', row.title)?.trim()
  if (!title || title === row.title) return
  const username = me.value?.username
  try {
    await renameConversation(row.id, title)
    if (username === me.value?.username) await refreshConversations()
  } catch (error) {
    if (username === me.value?.username) conversationError.value = (error as Error).message
  }
}

async function toggleConversationPin(row: ConversationInfo) {
  const username = me.value?.username
  conversationError.value = ''
  try {
    await setConversationPinned(row.id, !row.pinned_at)
    if (username === me.value?.username) await refreshConversations()
  } catch (error) {
    if (username === me.value?.username) conversationError.value = (error as Error).message
  }
}

async function removeConversation(row: ConversationInfo) {
  if (!window.confirm('删除「' + row.title + '」？正在生成的会话须先停止或等待结束。')) return
  const username = me.value?.username
  try {
    await deleteConversation(row.id)
    if (username !== me.value?.username) return
    ++conversationListRequest
    applyConversationList(conversations.value.filter(item => item.id !== row.id))
  } catch (error) {
    if (username === me.value?.username) conversationError.value = (error as Error).message
  }
}

async function restoreHistory(resumeCurrent = true) {
  const target = conversationId.value
  if (multipleConversations.value && !target) return
  const epoch = restoreEpoch
  historyLoading.value = true
  historyError.value = ''
  try {
    releaseMessageImages()
    const data = await fetchHistory(target)
    // 恢复期间发生清空/登出（restoreEpoch 递增）时，过期结果不得覆盖最新状态
    if (epoch !== restoreEpoch) return
    preset.value = data.preset ?? null
    if (resumeCurrent) composerOpen.value = false
    const hasPersistedTurn = !!data.generation && data.history.some(m => m.turn_id === data.generation?.id)
    messages.value = (resumeCurrent && data.generation && !hasPersistedTurn ? data.history.slice(0, data.generation.history_length) : data.history).map((m) => ({
      role: m.role,
      content: m.content,
      reasoning: m.role === 'assistant' && typeof m.reasoning_text === 'string' ? m.reasoning_text : '',
      done: true,
      turnId: m.turn_id,
      turnStatus: m.role === 'assistant' ? m.status : undefined,
      retrySaveTurnId: m.retry_save_available ? m.turn_id : undefined,
    }))
    for (const preview of data.image_previews ?? []) {
      const entry = messages.value[preview.index]
      if (entry?.role === 'user') entry.imageUrl = previewUrl(preview.id)
    }
    if (data.active_preview_id && !pendingImage.value) {
      void restoreActiveImage(data.active_preview_id, epoch)
    }
    restoreNotice.value = data.notice
    if (data.notice) setStatus(data.notice, 'error')
    else if (data.image_preview_missing) setStatus('部分图片预览超过本次对话容量限制，刷新后无法显示。', 'warn')
    followLatest()
    await nextTick()
    if (epoch !== restoreEpoch) return
    scrollToBottom()
    if (data.generation && epoch === restoreEpoch) {
      if (resumeCurrent) {
        historyLoading.value = false
        void runTurn('resume', '', data.generation.id)
      } else {
        setStatus('已有另一条回答正在生成，请刷新页面查看进度。', 'warn')
      }
    }
  } catch (error) {
    if (epoch === restoreEpoch && target && error instanceof TurnHttpError && error.status === 404) {
      conversationError.value = '该会话已删除或不可访问，请刷新列表后选择会话。'
      workspace.value?.revealSidebar()
      void refreshConversations().catch(() => {})
    }
    // 读取失败绝不能伪装成空的新对话：服务端历史仍在，此时发送会造成
    // 「界面像新对话、模型带着旧上下文」的分歧——锁定发送直到恢复或显式清空
    if (epoch !== restoreEpoch) return
    messages.value = []
    historyError.value = HISTORY_LOAD_ERROR_TEXT
    followLatest()
  } finally {
    if (epoch === restoreEpoch) historyLoading.value = false
  }
}

async function submitLogin() {
  if (loggingIn.value) return
  loginError.value = ''
  loggingIn.value = true
  try {
    me.value = await apiLogin(loginName.value.trim(), loginPassword.value)
    loginPassword.value = ''
    await Promise.all([loadSettings(), initializeConversations()])
  } catch (err) {
    loginError.value = err instanceof Error ? err.message : '登录失败'
  } finally {
    loggingIn.value = false
  }
}

async function doLogout() {
  reconnectRequested = false
  controller?.abort()
  await apiLogout()
  restoreEpoch++
  ++conversationListRequest
  clearDrafts()
  conversationId.value = null
  conversations.value = []
  projects.value = []
  creationProject = null
  conversationListReady.value = false
  conversationLoading.value = false
  creationState.value = 'idle'
  creationError.value = ''
  conversationError.value = ''
  me.value = null
  preset.value = null
  releaseMessageImages()
  messages.value = []
  setStatus('')
  usageText.value = ''
  input.value = ''
  historyError.value = ''
  historyLoading.value = false
  discardPendingImage()
  composerOpen.value = false
  composerError.value = ''
  // 会话整体没了：重置跟随与「回到底部」状态，重新登录后不带残留
  followLatest()
}

// ---- 滚动跟随：用户向上阅读时不强制拉回底部 ----

/**
 * 上一次由程序贴底后的 scrollTop。
 * 滚动事件要等到下一帧才派发，用户在这之前向上翻时，光靠事件里的标记会把他的阅读位置拉回去，
 * 所以贴底前先按当前位置核对一次。
 */
let pinnedTop = -1

/** 重新开始跟随最新内容（新回合、恢复历史、清空、退出、点「回到底部」） */
function followLatest() {
  stickToBottom = true
  pinnedTop = -1
  readingAnchor = null
  showJump.value = false
}

/** 只刷新按钮显隐：不改动跟随状态，也不移动滚动位置 */
function refreshJumpState() {
  const el = chatScroll.value
  if (el) showJump.value = shouldShowJumpToBottom(el)
}

function captureThinkingAnchor(): () => void {
  const page = chatScroll.value
  if (!page || stickToBottom) return refreshJumpState
  const top = page.getBoundingClientRect().top
  const bottom = top + page.clientHeight
  // Skip the sticky header and anchor near the line the reader is following.
  const readingLine = top + Math.min(160, page.clientHeight / 3)
  const visible = [...page.querySelectorAll<HTMLElement>(
    '.thinking[open] .stream-body > *, .bubble.answer .stream-body > *, .msg.user .bubble',
  )].filter(node => {
    const rect = node.getBoundingClientRect()
    return rect.bottom > top && rect.top < bottom && rect.height > 0
  })
  const anchor = visible.find(node => node.getBoundingClientRect().bottom > readingLine) ?? visible.at(-1)
  if (!anchor) return refreshJumpState
  const position = anchor.getBoundingClientRect().top
  return () => void nextTick(() => {
    if (chatScroll.value === page && anchor.isConnected) {
      page.scrollTop += anchor.getBoundingClientRect().top - position
    }
    refreshJumpState()
  })
}

let readingAnchor: { node: HTMLElement; offset: number } | null = null

function trackReaderPosition(page: HTMLElement) {
  const top = page.getBoundingClientRect().top
  const line = top + Math.min(28, page.clientHeight / 4)
  const node = [...page.querySelectorAll<HTMLElement>(
    '.thinking[open] .stream-body > *, .bubble.answer .stream-body > *, .msg.user .bubble',
  )].find(item => {
    const rect = item.getBoundingClientRect()
    return rect.bottom > line && rect.top < top + page.clientHeight
  })
  readingAnchor = node ? { node, offset: node.getBoundingClientRect().top - top } : null
}

watch(chatScroll, (page, _, onCleanup) => {
  readingAnchor = null
  if (!page) return
  let width = page.clientWidth
  let height = page.clientHeight
  const observer = new ResizeObserver(() => {
    const widthChanged = width !== page.clientWidth
    if (!widthChanged && height === page.clientHeight) return
    width = page.clientWidth
    height = page.clientHeight
    autosizeComposer()
    if (stickToBottom) {
      page.scrollTop = page.scrollHeight
    } else if (widthChanged && readingAnchor?.node.isConnected) {
      const { node, offset } = readingAnchor
      page.scrollTop += node.getBoundingClientRect().top - page.getBoundingClientRect().top - offset
    }
    lastMobileTop = pinnedTop = page.scrollTop
    trackReaderPosition(page)
    refreshJumpState()
  })
  observer.observe(page)
  onCleanup(() => observer.disconnect())
}, { flush: 'post' })

function onScroll() {
  const el = chatScroll.value
  if (!el) return
  trackReaderPosition(el)
  if (!mobile.value) {
    followReader(el)
    return
  }
  if (el.scrollTop < lastMobileTop - 1) {
    stickToBottom = false
    readerRevision++
  } else if (el.scrollTop > lastMobileTop + 1 && distanceFromBottom(el) <= 2) {
    stickToBottom = true
  }
  lastMobileTop = el.scrollTop
  refreshJumpState()
}

async function scrollToBottom() {
  const el = chatScroll.value
  if (!el) return
  // 滚动事件要到下一帧才派发：位置已被用户改动时，先按实时几何量核对要不要继续跟随
  if (mobile.value && el.scrollTop < lastMobileTop - 1) onScroll()
  if (!mobile.value && stickToBottom && pinnedTop >= 0 && el.scrollTop < pinnedTop - 4) followReader(el)
  if (stickToBottom) {
    el.scrollTop = el.scrollHeight
    pinnedTop = el.scrollTop
    lastMobileTop = el.scrollTop
  }
  // 内容增高本身不派发滚动事件：布局完成后按实时几何量重算显隐（不把向上阅读的人拉回来）
  refreshJumpState()
}

/** 用户自己滚动了：按实时几何量决定要不要继续跟随 */
function followReader(el: HTMLElement) {
  stickToBottom = isFollowingBottom(el)
  if (stickToBottom) pinnedTop = -1
  refreshJumpState()
}

/** 回到底部：沿用同一个滚动容器，并恢复既有的自动跟随规则 */
function jumpToBottom() {
  followLatest()
  void scrollToBottom()
}

// ---- 思考区折叠：吸附标题在折叠时校正滚动，让同一条消息留在视野内 ----

/**
 * 思考区标题点击（原生 details/summary 交互保持不变）：
 * 仅折叠时先记录折叠前位置，等浏览器切换 open、新布局生效后重新测量并校正。
 * 校正赋值会触发 onScroll：不在底部时停止自动跟随（流式不把视线拉回底部），
 * 在底部时保持跟随——两种情况都符合「继续接收」的期望。
 */
function onThinkingSummaryClick(event: MouseEvent) {
  const summary = event.currentTarget as HTMLElement | null
  const details = summary?.closest('details')
  const pageEl = chatScroll.value
  if (mobile.value || !summary || !details || !pageEl || !details.open) return
  const containerTop = pageEl.getBoundingClientRect().top
  const topBefore = details.getBoundingClientRect().top - containerTop
  // 浏览器在 click 默认动作里切换 open：定时器回调时布局已折叠，读取几何量
  // 会强制同步排版。不用 rAF——部分内嵌/无头环境的帧回调不可靠，
  // setTimeout(0) 在两种环境下都确定执行
  setTimeout(() => {
    if (details.open) return // 期间又被展开：不校正
    const stickyTop = 8
    const topAfter = details.getBoundingClientRect().top - containerTop
    const delta = collapsedScrollAdjustment({
      topBefore,
      topAfter,
      stickyTop,
      viewportHeight: pageEl.clientHeight,
      blockHeightAfter: details.offsetHeight,
      bottomReserve: 24,
    })
    if (delta !== 0) pageEl.scrollTop += delta
  }, 0)
}

// ---- 发送与流式接收：普通发送与自动接回 ----

function startElapsedTimer() {
  elapsedSeconds.value = 0
  genSeconds.value = 0
  liveTokens.value = null
  firstDeltaAt = null
  elapsedTimer = setInterval(() => {
    elapsedSeconds.value += 1
    if (firstDeltaAt !== null) {
      genSeconds.value = (performance.now() - firstDeltaAt) / 1000
    }
  }, 1000)
}

function stopElapsedTimer() {
  if (elapsedTimer !== null) clearInterval(elapsedTimer)
  elapsedTimer = null
}

function stopStreaming() {
  stopRequested = true
  if (generationId) {
    const id = generationId
    stopError.value = ''
    const target = conversationId.value
    const epoch = restoreEpoch
    void stopGeneration(id, target).catch(() => {
      if (generationId !== id || restoreEpoch !== epoch) return
      stopRequested = false
      stopError.value = '停止请求失败，请重试。'
      if (!mobile.value) setStatus(stopError.value, 'error')
    })
  } else {
    controller?.abort()
  }
}

async function onCopy(msg: ChatEntry, text: string) {
  if (!(await copyText(text))) {
    setStatus('复制失败，请手动选择文本复制。', 'warn')
    return
  }
  msg.copied = true
  setTimeout(() => {
    msg.copied = false
  }, 1500)
}

function liveSummary(msg: ChatEntry): string {
  const actual = liveTokens.value
  const count = actual ?? Math.floor((msg.content.length + msg.reasoning.length) / 2)
  const label = actual === null ? '约 ' : ''
  const speed = genSeconds.value >= 1 ? ` · 平均${label}${(count / genSeconds.value).toFixed(1)} tok/s` : ''
  return `已输出${label}${count} tokens${speed}${actual === null ? '（按已收到文字估算）' : ''}`
}

interface ResolvedWebLimits {
  maxOutputTokens: number | null
  maxWaitSeconds: number | null
}

/** 发送前解析两个覆盖输入：空白=沿用服务器配置；非法值返回中文错误 */
function resolveWebLimits(): ResolvedWebLimits | { error: string } {
  const output = parseWebLimit(maxOutputTokensInput.value, OUTPUT_TOKENS_BOUNDS)
  if (!output.ok) return { error: output.message }
  const wait = parseWebLimit(maxWaitSecondsInput.value, WAIT_SECONDS_BOUNDS)
  if (!wait.ok) return { error: wait.message }
  return { maxOutputTokens: output.value, maxWaitSeconds: wait.value }
}

function currentTurnSettings(limits: ResolvedWebLimits): TurnSettings {
  return buildTurnSettings({
    hasPreset: !!preset.value,
    mode: mode.value,
    level: level.value,
    thinking: thinking.value,
    providerId: providerId.value,
    model: model.value,
    effort: effort.value,
    capability: modelCapability.value,
    maxOutputTokens: limits.maxOutputTokens,
    maxWaitSeconds: limits.maxWaitSeconds,
  })
}

async function runTurn(
  kind: 'chat' | 'resume',
  text = '',
  resumeId = '',
  { preserveDraft = false } = {},
) {
  // 历史恢复完成前（或读取失败未处理时）禁止发送：此时界面与服务端历史不一致
  if (sending.value || removingImage.value || (kind === 'chat' && newTurnBlocked.value)) return
  const pendingUnsent = kind === 'chat' && pendingImage.value && !pendingImage.value.sent
  if (kind === 'chat' && !text && !pendingUnsent) return
  // 请求开始前验证覆盖值：无效时不进入发送流程、不清空输入草稿
  let requestSettings: TurnSettings | undefined
  if (kind === 'chat') {
    const limits = resolveWebLimits()
    if ('error' in limits) {
      showComposerError(limits.error)
      return
    }
    requestSettings = currentTurnSettings(limits)
  }
  const epoch = restoreEpoch
  const current = () => epoch === restoreEpoch
  let target = conversationId.value
  composerError.value = ''
  stopError.value = ''
  accepted.value = false
  const submittedAtRevision = readerRevision
  const submittedAtTop = chatScroll.value?.scrollTop ?? 0
  setStatus('')
  const existingAssistant = kind === 'resume' ? messages.value.find(m => m.role === 'assistant' && m.turnId === resumeId) : undefined
  const assistant = existingAssistant ?? reactive<ChatEntry>({
    role: 'assistant',
    content: '',
    reasoning: '',
    done: false,
  })
  // 气泡在 start 事件后才显示：被拒时不显示任何气泡
  activeAssistant.value = assistant
  let assistantShown = !!existingAssistant
  const showBubbles = (userContent: string, imageUrl?: string) => {
    messages.value.push({
      role: 'user',
      content: userContent,
      reasoning: '',
      done: true,
      imageUrl,
    })
    messages.value.push(assistant)
    assistantShown = true
    // 不在此处重新声明跟随：若用户在请求往返期间已向上阅读，首包到达时不应把他拉回底部
    void nextTick(() => { if (current()) scrollToBottom() })
  }
  sending.value = true
  if (!mobile.value) followLatest()
  startElapsedTimer()
  controller = new AbortController()
  generationId = null
  stopRequested = false
  reconnectRequested = false

  // 图片在点击发送后才上传：选择、编辑、预览阶段不发生任何网络传输；
  // 上传阶段可停止（中止后不发聊天请求），失败保留待发送图片供重试
  let imageId: string | null = null
  if (kind === 'chat' && multipleConversations.value && !target) {
    try {
      const row = await createConversation()
      if (!current()) return
      adoptConversation(row)
      target = row.id
    } catch (error) {
      if (!current()) return
      sending.value = false
      activeAssistant.value = null
      stopElapsedTimer()
      controller = null
      showComposerError((error as Error).message)
      return
    }
  }
  if (kind === 'chat' && pendingUnsent && pendingImage.value) {
    const uploadSignal = controller.signal
    try {
      const uploaded = await uploadImage(
        pendingImage.value.editedBlob,
        'edited.jpg',
        uploadSignal,
        target,
      )
      if (!current()) return
      imageId = uploaded.image_id
    } catch (err) {
      if (!current()) return
      sending.value = false
      activeAssistant.value = null
      stopElapsedTimer()
      controller = null
      if (uploadSignal.aborted) {
        setStatus('已停止发送，未发起模型请求。图片已保留，可重试。', 'stopped')
      } else {
        showComposerError(err instanceof Error ? err.message : '图片上传失败，请重试。')
      }
      return
    }
  }

  generationId = resumeId || Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, '0')).join('')
  let turnId = resumeId || generationId
  const onDelta = (d: { answer: string; reasoning: string }) => {
    if (!current()) return
    if (firstDeltaAt === null && (d.answer || d.reasoning)) {
      firstDeltaAt = performance.now()
    }
    assistant.content += d.answer
    assistant.reasoning += d.reasoning
    void nextTick(() => { if (current()) scrollToBottom() })
  }

  let reconcileHistory = false
  let previewUnavailable = false
  try {
    const handlers = {
      signal: controller.signal,
      generationId,
      conversationId: target,
      imageId,
      onStart: (payload: StartPayload) => {
        if (!current()) return
        turnId = payload.turn_id || turnId
        assistant.turnId = turnId
        assistant.turnStatus = 'running'
        assistant.done = false
        accepted.value = true
        if (payload.preset) preset.value = payload.preset
        if (!assistantShown) {
          if (target && multipleConversations.value) void refreshConversations().catch(() => {})
          accepted.value = true
          if (kind === 'chat') {
            if (!preserveDraft) input.value = ''
            if (mobile.value) composerInput.value?.blur()
            composerOpen.value = false
          }
          if (mobile.value && kind !== 'resume'
            && readerRevision === submittedAtRevision
            && (chatScroll.value?.scrollTop ?? 0) >= submittedAtTop - 1) {
            lastMobileTop = chatScroll.value?.scrollTop ?? 0
            followLatest()
          }
          showBubbles(
            kind === 'chat' ? (text || payload.message) : payload.message,
            payload.preview_id ? previewUrl(payload.preview_id) : (imageId ? createSentImageUrl() : undefined),
          )
          // start 表示服务端已经接受本轮；拒绝或上传失败时仍保留未发送状态。
          if (kind === 'chat' && imageId && pendingImage.value) pendingImage.value.sent = true
        } else {
          assistant.content = ''
          assistant.reasoning = ''
        }
        if (kind === 'resume' && payload.preview_id && !pendingImage.value) void restoreActiveImage(payload.preview_id, restoreEpoch)
        if (payload.preview_unavailable) {
          previewUnavailable = true
          setStatus('图片预览未能保留，刷新后无法恢复这张图片。', 'warn')
        }
      },
      onDelta,
      onUsage: (tokens: number) => { if (current()) liveTokens.value = tokens },
    }
    let result
    try {
      result = requestSettings ? await streamChat(text, requestSettings, handlers)
        : await attachGeneration(generationId, handlers)
    } catch (err) {
      if (!current()) return
      if (err instanceof TurnHttpError && err.status !== 404) throw err
      if (controller.signal.aborted) {
        if (!reconnectRequested) throw err
        reconnectRequested = false
        controller = new AbortController()
        handlers.signal = controller.signal
      }
      // A lost response can follow an accepted start. Keep trying the same id.
      for (;;) {
        if (!current()) return
        if (controller.signal.aborted) {
          if (!reconnectRequested) throw err
          reconnectRequested = false
          controller = new AbortController()
          handlers.signal = controller.signal
        }
        try {
          if (err instanceof TurnHttpError && err.status === 404) throw err
          if (stopRequested) await stopGeneration(generationId, target)
          if (!current()) return
          result = await attachGeneration(generationId, handlers)
          break
        } catch (retryError) {
          if (!current()) return
          if (controller.signal.aborted) {
            if (!reconnectRequested) throw retryError
            reconnectRequested = false
            controller = new AbortController()
            handlers.signal = controller.signal
          }
          if (retryError instanceof TurnHttpError) throw retryError
          setStatus('连接中断，正在尝试恢复回答…', 'warn')
          await new Promise(resolve => setTimeout(resolve, 2000))
        }
      }
    }
    if (!current()) return
    if (result.kind === 'rejected') {
      // 被拒：移除占位的助手气泡（如有），保留提示文字；待发送图片保留供重试
      if (assistantShown && !stopRequested) {
        messages.value.splice(messages.value.indexOf(assistant), 1)
      } else if (assistantShown) {
        assistant.done = true
        if (result.payload.status === 'stopped' && (assistant.content || assistant.reasoning)) assistant.turnStatus = 'interrupted'
        if (assistant.content || assistant.reasoning) assistant.speedSummary = `未完成 · ${liveSummary(assistant)}`
      }
      if (!accepted.value && kind === 'chat' && !stopRequested) showComposerError(result.payload.message)
      else setStatus(result.payload.message, stopRequested ? 'stopped' : 'info')
    } else {
      const d = result.payload
      assistant.content = d.answer
      assistant.reasoning = d.reasoning_text
      assistant.done = true
      assistant.turnStatus = d.generation_status === 'interrupted' ? 'interrupted' : 'completed'
      if (d.save_status === 'failed' && d.turn_id) assistant.retrySaveTurnId = d.turn_id
      assistant.speedSummary = (d.error ? '未完成 · ' : '') + (formatAvgSpeed(d) || (d.completion_tokens != null ? `输出${d.tok_s_estimated ? '约 ' : ' '}${d.completion_tokens} tokens` : ''))
      // done ≠ 全部成功：状态种类由结构化字段判定（模型错误/空回答/截断/保存失败/stale/用量失败）
      setStatus([d.generation_status === 'interrupted' && d.error !== interruptedNotice ? interruptedNotice : '', composeNotice(d), previewUnavailable ? '图片预览未能保留，刷新后无法恢复这张图片。' : ''].filter(Boolean).join('\n'), (previewUnavailable || d.generation_status === 'interrupted') && classifyDone(d) === 'success' ? 'warn' : classifyDone(d))
      usageText.value = [d.cumulative_usage, composeDaily(d)]
        .filter(Boolean)
        .join('\n')
      // 普通发送后按核心的图片状态同步缩略图：保留（标记已发送）或被消费/丢弃
      if (!d.image_kept) discardPendingImage()
      else if (pendingImage.value) pendingImage.value.sent = true
      await nextTick(() => { if (current()) scrollToBottom() })
    }
  } catch (err) {
    if (!current()) return
    if (err instanceof TurnHttpError && err.status === 404) {
      try {
        let saved = await fetchTurn(turnId, target)
        if (!current()) return
        while (saved.status === 'running') {
          setStatus('正在等待原回答保存…', 'warn')
          await new Promise(resolve => setTimeout(resolve, 2000))
          if (controller?.signal.aborted && !reconnectRequested) throw new Error('已停止恢复回答。')
          if (!current()) return
          saved = await fetchTurn(turnId, target)
          if (!current()) return
        }
        const userMessage = saved.messages.find(m => m.role === 'user')
        const answerMessage = saved.messages.find(m => m.role === 'assistant')
        if (!assistantShown && userMessage) {
          showBubbles(userMessage.content, saved.preview_id ? previewUrl(saved.preview_id) : undefined)
        }
        if (answerMessage) {
          assistant.content = answerMessage.content
          assistant.reasoning = answerMessage.reasoning_text || ''
          assistant.turnId = saved.turn_id
          assistant.turnStatus = saved.status
          if (saved.retry_save_available) assistant.retrySaveTurnId = saved.turn_id
          assistant.done = true
          setStatus(saved.status === 'interrupted' ? interruptedNotice : saved.status === 'completed' ? '已恢复保存的回答。' : '已恢复本轮记录。', saved.status === 'interrupted' ? 'warn' : 'info')
        } else reconcileHistory = true
      } catch (lookupError) {
        if (!current()) return
        assistant.done = true
        setStatus(lookupError instanceof Error ? lookupError.message : '读取回答失败，请重试。', 'error')
      }
    } else {
      if (assistant.content || assistant.reasoning) assistant.speedSummary = `未完成 · ${liveSummary(assistant)}`
      assistant.done = true
      if (controller?.signal.aborted) {
        setStatus('已停止接收，请重新加载对话查看已保存内容。', 'stopped')
      } else {
        const message = err instanceof Error ? err.message : '连接中断，请稍后重试。'
        if (!accepted.value && kind === 'chat') showComposerError(message)
        else setStatus(message, 'error')
      }
    }
  } finally {
    if (current()) {
      stopElapsedTimer()
      sending.value = false
      activeAssistant.value = null
      accepted.value = false
      controller = null
      generationId = null
      void nextTick(refreshJumpState)
    }
  }
  if (current() && reconcileHistory && me.value) {
    await restoreHistory(false)
  }
}

async function retryMessageSave(msg: ChatEntry) {
  if (!msg.retrySaveTurnId || msg.retryingSave) return
  const epoch = restoreEpoch
  const turnId = msg.retrySaveTurnId
  msg.retryingSave = true
  msg.retrySaveMessage = ''
  try {
    await retrySave(turnId, conversationId.value)
    if (epoch !== restoreEpoch || !messages.value.includes(msg)) return
    msg.retrySaveTurnId = undefined
    msg.retrySaveMessage = '已保存到聊天记录。'
  } catch (err) {
    if (epoch !== restoreEpoch || !messages.value.includes(msg)) return
    if (err instanceof RetrySaveError && (err.status === 404 || err.status === 409)) {
      msg.retrySaveTurnId = undefined
    }
    msg.retrySaveMessage = err instanceof Error ? err.message : '保存失败，请稍后重试。'
  } finally {
    msg.retryingSave = false
  }
}

function send() {
  const hasPending = pendingImage.value && !pendingImage.value.sent
  if (!input.value.trim() && !hasPending) return
  runTurn('chat', input.value.trim())
}

function requestGuidance(message: '只提示一步' | '看完整解答') {
  if (canRequestGuidance.value) void runTurn('chat', message, '', { preserveDraft: true })
}

/** Enter 发送；Shift+Enter 换行；中文输入法组合输入（选词/确认候选）不触发发送 */
function onComposerKey(event: KeyboardEvent) {
  if (!shouldSendOnEnter(event)) return
  // 阻止 Enter 在 textarea 中插入换行后再发送
  event.preventDefault()
  send()
}

// ---- 新对话（二次确认，与现有界面一致） ----

async function onClearClick() {
  if (multipleConversations.value) return newConversation()
  if (sending.value) return
  if (!clearArmed.value) {
    clearArmed.value = true
    clearTimer = setTimeout(() => {
      clearArmed.value = false
    }, 5000)
    return
  }
  if (clearTimer !== null) clearTimeout(clearTimer)
  clearArmed.value = false
  // 显式清空是唯一允许覆盖恢复结果的操作：递增代次丢弃在途恢复，
  // 并解除读取失败门禁（服务端历史已清空，界面与上下文重新一致）
  const epoch = ++restoreEpoch
  const result = await clearConversation()
  if (epoch !== restoreEpoch) return
  if (result.ok) {
    workspace.value?.closeDrawer()
    historyLoading.value = true
    const username = me.value?.username
    const defaults = username ? await fetchSettings(username).catch(() => null) : null
    if (epoch !== restoreEpoch) return
    releaseMessageImages()
    messages.value = []
    preset.value = null
    if (defaults && settings.value) settings.value.default_level = defaults.default_level
    level.value = defaults?.default_level ?? settings.value?.default_level ?? me.value?.level ?? '高中'
    mode.value = settings.value?.default_mode ?? '互动模式'
    setStatus(result.message, 'success')
    usageText.value = ''
    restoreNotice.value = ''
    historyError.value = ''
    historyLoading.value = false
    discardPendingImage()
    composerOpen.value = false
    composerError.value = ''
    // 内容清空后没有「上方」可读：按钮状态与跟随一起归零
    followLatest()
  } else {
    setStatus(result.message, 'error')
  }
}
</script>

<template>
  <div class="app-shell"
    :class="{ 'mobile-conversation': mobile && hasConversation }"
    :style="{
      '--visible-bottom': visualBottom + 'px',
      '--visible-height': visualHeight + 'px',
      '--workspace-height': mobile && visualHeight ? visualHeight + 'px' : '100dvh',
      '--composer-clearance': composerClearance + 'px',
    }">
    <div v-if="authChecked && !me" class="login-page">
      <form class="login" @submit.prevent="submitLogin">
        <span class="mark large" aria-hidden="true">∑</span>
        <h1>数学学习 AI 助手</h1>
        <p class="hint">请输入访问用户名与密码</p>
        <input
          v-model="loginName"
          autocomplete="username"
          placeholder="用户名"
          aria-label="用户名"
        />
        <input
          v-model="loginPassword"
          type="password"
          autocomplete="current-password"
          placeholder="密码"
          aria-label="密码"
        />
        <button type="submit" :disabled="loggingIn || !loginName.trim() || !loginPassword">
          {{ loggingIn ? '登录中…' : '登录' }}
        </button>
        <p v-if="loginError" class="error">{{ loginError }}</p>
        <p class="foot">仅限授权用户访问 · 登录即记录用量</p>
      </form>
    </div>

    <ChatWorkspace v-else-if="me" ref="workspace" :mobile="mobile"
      :title="activeTitle || (multipleConversations ? '新对话' : '数学学习 AI 助手')"
      :new-disabled="newConversationDisabled" :clear-armed="!multipleConversations && clearArmed"
      @new="onClearClick" @scroll="onScroll">
      <template #sidebar="{ close }">
        <ConversationSidebar
          :rows="conversations" :projects="projects" :add-project="addProject" :active-id="conversationId" :account="me.display_name"
          :multiple="multipleConversations" :busy="conversationLoading || creationState === 'creating'"
          :ready="conversationListReady" :selection-disabled="creationState === 'creating' || (sending && !accepted)"
          :new-disabled="newConversationDisabled"
          :logout-disabled="sending" :clear-armed="clearArmed" :error="conversationError" :mobile="mobile"
          @close="close" @new="onClearClick" @select="selectConversation" @rename="updateTitle"
          @rename-project="updateProjectName" @delete-project="removeProject"
          @new-in-project="newConversation" @move="(id, projectId) => updateOrganization(() => moveConversation(id, projectId))"
          @delete="removeConversation" @pin="toggleConversationPin" @refresh="reloadConversationList" @settings="openSettings" @logout="doLogout"
        />
      </template>

      <p v-if="restoreNotice" class="notice">
        <svg viewBox="0 0 20 20" aria-hidden="true">
          <circle cx="10" cy="10" r="7.2" />
          <path d="M10 9v4.4M10 6.4v.2" />
        </svg>
        {{ restoreNotice }}
      </p>

      <p v-if="creationState === 'creating'" class="notice" role="status">正在创建新对话。可以先编辑待发内容。</p>
      <div v-else-if="creationState === 'failed'" class="notice" role="alert">
        新建对话失败：{{ creationError }}
        <button class="btn ghost" type="button" @click="newConversation(creationProject)">重试新建</button>
      </div>
      <div v-for="item in removedDrafts" :key="item.id" class="notice">
        已保留「{{ item.title }}」的待发内容。
        <button class="btn ghost" type="button" :disabled="!canRetrieveDraft" @click="retrieveRemovedDraft(item.id)">
          取回待发内容
        </button>
      </div>

      <main class="chat">
        <div v-if="historyLoading" class="placeholder">
          <span class="mark" aria-hidden="true">∑</span>
          <p>正在加载对话…</p>
        </div>
        <div v-else-if="historyError" class="placeholder">
          <span class="mark" aria-hidden="true">∑</span>
          <p role="alert">{{ historyError }}</p>
          <button class="btn" type="button" :disabled="historyLoading" @click="restoreHistory()">
            重试加载对话
          </button>
        </div>
        <div v-else-if="messages.length === 0" class="placeholder">
          <span class="mark" aria-hidden="true">∑</span>
          <p>输入数学问题开始提问。</p>
        </div>
        <template v-for="msg in messages" :key="messageKey(msg)">
          <div v-if="msg.role === 'user'" class="msg user">
            <button class="chip copy-chip" type="button" @click="onCopy(msg, msg.content)">
              <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M7 7V4h9v9h-3M4 7h9v9H4z" /></svg>
              {{ msg.copied ? '已复制' : '复制' }}
            </button>
            <div class="bubble">
              <a v-if="msg.imageUrl" :href="msg.imageUrl" target="_blank" rel="noopener" aria-label="打开题目图片">
                <img :src="msg.imageUrl" class="sent-image" alt="发送的题目图片" />
              </a>
              <span>{{ msg.content }}</span>
            </div>
          </div>
          <div v-else class="msg assistant">
            <details v-if="msg.reasoning" class="thinking" :class="{ streaming: !msg.done }"
              :open="msg.reasoningOpen ?? !autoTranslateThinking"
              @toggle="msg.reasoningOpen = ($event.currentTarget as HTMLDetailsElement).open">
              <summary @click="onThinkingSummaryClick">
                <svg viewBox="0 0 20 20" aria-hidden="true">
                  <path d="M10 3.2 12.2 8l5.1.5-3.8 3.4 1.1 5-4.6-2.7L5.4 16.9l1.1-5L2.7 8.5 7.8 8z" />
                </svg>
                思考过程{{ msg.done ? '' : '（进行中）' }}
                <span v-if="!msg.done" class="pulse" aria-hidden="true"></span>
              </summary>
              <ReasoningTranslation :text="msg.reasoning" :done="msg.done" :enabled="autoTranslateThinking"
                :expanded="msg.reasoningOpen === true" :max-units="settings?.reasoning_translation?.max_units ?? 2000"
                :capture-anchor="captureThinkingAnchor" />
            </details>
            <div class="bubble answer">
              <StreamMessage
                v-if="msg.content || msg.done"
                scope="ans"
                :text="msg.content"
                :done="msg.done"
              />
              <span v-else class="waiting desktop-control">
                <span class="spinner" aria-hidden="true"></span>
                正在思考… 已用时 {{ elapsedSeconds }} 秒
              </span>
            </div>
            <div v-if="mobile && sending && msg === activeAssistant" class="turn-controls">
              <div class="live-stats" role="status">
                {{ !msg.content && !msg.reasoning
                  ? '等待模型响应 · 已用时 ' + elapsedSeconds + ' 秒'
                  : (msg.content ? '正在回答' : '正在思考') + ' · ' + liveSummary(msg) }}
              </div>
              <button class="btn danger-btn" type="button" @click="stopStreaming">停止</button>
              <p v-if="stopError" class="turn-error" role="alert">{{ stopError }}</p>
            </div>
            <div v-if="msg.speedSummary" class="gen-speed">{{ msg.speedSummary }}</div>
            <div v-if="msg.turnStatus === 'interrupted'" class="gen-speed" role="status">{{ interruptedNotice }}</div>
            <div v-if="msg.retrySaveTurnId || msg.retrySaveMessage" class="msg-actions" role="status">
              <span>{{ msg.retrySaveMessage || '回答未保存到聊天记录。' }}</span>
              <button v-if="msg.retrySaveTurnId" class="chip" type="button"
                :disabled="msg.retryingSave" @click="retryMessageSave(msg)">
                {{ msg.retryingSave ? '正在保存…' : '重试保存' }}
              </button>
            </div>
            <div v-if="msg.content" class="msg-actions">
              <button class="chip copy-chip" type="button" @click="onCopy(msg, msg.content)">
                <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M7 7V4h9v9h-3M4 7h9v9H4z" /></svg>
                {{ msg.copied ? '已复制' : '复制' }}
              </button>
            </div>
          </div>
        </template>
        <div v-if="mobile && sending && !accepted && !composerVisible" class="turn-controls">
          <span role="status">正在准备回答 · 已用时 {{ elapsedSeconds }} 秒</span>
          <button class="btn danger-btn" type="button" @click="stopStreaming">停止</button>
          <p v-if="stopError" class="turn-error" role="alert">{{ stopError }}</p>
        </div>
      </main>

      <section v-if="statusText" class="status" :class="statusKind">
        <svg v-if="statusKind === 'success'" viewBox="0 0 20 20" aria-hidden="true">
          <circle cx="10" cy="10" r="7.2" />
          <path d="M6.6 10.2l2.3 2.3 4.5-4.8" />
        </svg>
        <svg v-else-if="statusKind === 'error'" viewBox="0 0 20 20" aria-hidden="true">
          <circle cx="10" cy="10" r="7.2" />
          <path d="M10 6.4v4.6M10 13.4v.2" />
        </svg>
        <svg v-else-if="statusKind === 'warn'" viewBox="0 0 20 20" aria-hidden="true">
          <path d="M10 3.4l7.1 12.4H2.9z" />
          <path d="M10 8.4v3.4M10 13.8v.2" />
        </svg>
        <svg v-else-if="statusKind === 'stopped'" viewBox="0 0 20 20" aria-hidden="true">
          <rect x="4.5" y="4.5" width="11" height="11" rx="2" />
        </svg>
        <svg v-else viewBox="0 0 20 20" aria-hidden="true">
          <circle cx="10" cy="10" r="7.2" />
          <path d="M10 9v4.4M10 6.4v.2" />
        </svg>
        {{ statusText }}
      </section>
      <section v-if="usageText" class="usage">{{ usageText }}</section>

      <div v-if="mobile && hasConversation" class="reader-clearance" aria-hidden="true"></div>

      <template #composer>
      <div class="composer-frame">
        <!-- 回到底部：只在明显离开底部时出现，浮在输入卡上方，不改用新的滚动容器 -->
        <button v-if="!mobile && showJump" class="jump-bottom" type="button" @click="jumpToBottom">
          <svg viewBox="0 0 20 20" aria-hidden="true">
            <path d="M10 4.2v9.6M6.2 10.6 10 14.4l3.8-3.8" />
          </svg>
          回到底部
        </button>
      <button
        v-if="mobile && hasConversation && !composerVisible"
        ref="followUpButton"
        class="btn follow-up"
        type="button"
        aria-controls="chat-composer"
        aria-expanded="false"
        @click="toggleComposer(true)"
      >追问</button>
      <div
        v-show="composerVisible"
        ref="composerDock"
        id="chat-composer"
        class="composer-dock"
        @keydown.esc="mobile && hasConversation && toggleComposer(false)"
      >
      <div v-if="mobile && hasConversation" class="composer-panel-header">
        <button
          ref="closeComposerButton"
          class="btn ghost"
          type="button"
          aria-controls="chat-composer"
          aria-expanded="true"
          @click="toggleComposer(false)"
        >收起</button>
      </div>
      <p v-if="providerSendNotice && !sending" class="turn-error composer-error" role="status">{{ providerSendNotice }}</p>
      <p v-if="composerError" class="turn-error composer-error" role="alert">{{ composerError }}</p>
      <p v-if="stopError && sending && (!mobile || !accepted)" class="turn-error composer-error" role="alert">{{ stopError }}</p>
      <div v-if="!preset && !historyBusy && !restoreNotice" class="teaching-setup">
        <p v-if="hasConversation">为当前对话选择学段和模式</p>
        <label>
          学段
          <select v-model="level" :disabled="sending">
            <option v-for="item in settings?.levels ?? ['小学', '初中', '高中', '大学']" :key="item" :value="item">{{ item }}</option>
          </select>
        </label>
        <label>
          模式
          <select v-model="mode" :disabled="sending">
            <option v-for="item in modes" :key="item" :value="item">{{ item }}</option>
          </select>
        </label>
      </div>
      <!-- 待发送或继续沿用的题图 -->
      <div v-if="pendingImage" class="pending-image">
        <img class="thumb" :src="pendingImage.editedUrl" alt="当前题图" />
        <div class="pending-meta">
          <span v-if="pendingImage.sent" class="pending-badge">本轮沿用上一张题图</span>
          <span v-else class="pending-size">
            {{ pendingImage.editedWidth }}×{{ pendingImage.editedHeight }}
          </span>
        </div>
        <div class="pending-actions">
          <button class="chip" type="button" :disabled="sending || removingImage" @click="reEdit">
            <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M12.8 3.6l3.6 3.6L7 16.6l-4 1 1-4z" /></svg>
            编辑
          </button>
          <button class="chip danger" type="button" :disabled="sending || removingImage" @click="removePending">
            <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M5 5l10 10M15 5L5 15" /></svg>
            移除
          </button>
        </div>
      </div>

      <div v-if="canRequestGuidance" class="guidance-actions">
        <button class="chip" type="button" :disabled="sending || removingImage || newTurnBlocked" @click="requestGuidance('只提示一步')">只提示一步</button>
        <button class="chip" type="button" :disabled="sending || removingImage || newTurnBlocked" @click="requestGuidance('看完整解答')">看完整解答</button>
      </div>
      <div v-if="sending && activeAssistant && (!mobile || !accepted)" class="live-stats" role="status">
        <template v-if="firstDeltaAt === null">等待模型响应 · 已用时 {{ elapsedSeconds }} 秒</template>
        <template v-else>{{ activeAssistant.content ? '正在回答' : '正在思考' }} · {{ liveSummary(activeAssistant) }}</template>
      </div>
      <footer class="composer">
        <input
          ref="fileInput"
          type="file"
          accept="image/jpeg,image/png,image/webp,image/bmp,image/gif"
          class="file-picker"
          @change="onFileChange"
        />
        <button
          class="icon-btn"
          type="button"
          title="添加图片（支持裁剪、旋转）"
          :disabled="sending || removingImage"
          @click="openFilePicker"
        >
          <svg viewBox="0 0 20 20" aria-hidden="true">
            <rect x="2.5" y="3.5" width="15" height="13" rx="2" />
            <circle cx="7" cy="8" r="1.4" />
            <path d="M2.5 14l4.5-4 3 3 3.5-3.5 4 4" />
          </svg>
        </button>
        <textarea
          ref="composerInput"
          v-model="input"
          class="composer-input"
          rows="1"
          :disabled="sending && (!mobile || !accepted)"
          placeholder="输入数学问题，可附图片"
          aria-label="输入数学问题，可附图片"
          @keydown="onComposerKey"
          @input="autosizeComposer"
        ></textarea>
        <ComposerModelMenu
          :model="model"
          :thinking="thinking"
          :effort="effort"
          :providers="selectableProviders"
          :provider-id="providerId"
          :capability="modelCapability"
          :disabled="sending || removingImage || providerInitializing"
          @select-model="selectProvider"
          @update:thinking="setThinking"
          @update:effort="effort = $event"
        />
        <button v-if="sending && (!mobile || !accepted)" class="btn danger-btn" @click="stopStreaming">
          <svg viewBox="0 0 20 20" aria-hidden="true">
            <rect x="5.5" y="5.5" width="9" height="9" rx="1.5" />
          </svg>
          停止
        </button>
        <button
          v-else
          class="btn primary send"
          :disabled="sending || removingImage || newTurnBlocked || (!input.trim() && !(pendingImage && !pendingImage.sent))"
          @click="send"
        >
          <svg viewBox="0 0 20 20" aria-hidden="true">
            <path d="M3.2 10.2 17 3.6l-3 12.6-4.2-4z" />
            <path d="M9.8 12.2 17 3.6" />
          </svg>
          发送
        </button>
      </footer>
      </div>

      </div>
      </template>
    </ChatWorkspace>
    <template v-if="me">
      <ChatSettingsDialog
        ref="settingsDialog"
        v-model:max-output-tokens-input="maxOutputTokensInput" v-model:max-wait-seconds-input="maxWaitSecondsInput"
        :settings="settings" :provider-id="providerId" :provider-initializing="providerInitializing"
        :failed-preference="!!failedPreference" :sending="sending"
        :auto-translate-thinking="autoTranslateThinking" :admin="!!me.local_admin"
        @provider="changeProvider" @retry="retryProviderPreference" @translation="setThinkingTranslation"
      />
      <ImageEditorDialog
        :open="editorOpen"
        :source="editorSource"
        :initial-params="editorParams"
        @cancel="editorOpen = false"
        @confirm="onEditorConfirm"
      />
    </template>
  </div>
</template>

<style scoped>
.login-page { min-height: 100dvh; display: flex; }

/* ===== 通用控件 ===== */
.btn {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  border: 1px solid var(--line);
  border-radius: var(--radius-ctl);
  font-size: 0.88rem;
  cursor: pointer;
  white-space: nowrap;
  transition: background 0.15s, border-color 0.15s, color 0.15s, box-shadow 0.15s;
}
.btn svg {
  width: 15px;
  height: 15px;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.6;
  stroke-linecap: round;
  stroke-linejoin: round;
  flex-shrink: 0;
}
.btn.ghost {
  background: transparent;
  color: var(--ink-2);
  padding: 6px 12px;
}
.btn.ghost:hover:not(:disabled) {
  border-color: var(--accent);
  color: var(--accent);
  background: var(--accent-weak);
}
.btn.primary {
  border: none;
  background: var(--accent);
  color: var(--accent-contrast);
  padding: 8px 18px;
  font-weight: 550;
}
.btn.primary:hover:not(:disabled) {
  background: var(--accent-deep);
}
.btn.primary:disabled {
  background: #2b3148;
  color: var(--ink-3);
  cursor: default;
}
.btn.danger-btn {
  border: none;
  background: var(--danger);
  color: var(--accent-contrast);
  padding: 8px 18px;
  font-weight: 550;
}
.btn.danger-btn:hover:not(:disabled) {
  background: #e78d81;
}
.btn.ghost:disabled,
.btn.ghost:disabled:hover {
  border-color: var(--line-soft);
  color: var(--ink-3);
  background: transparent;
  cursor: default;
}
.btn:disabled {
  cursor: default;
}
.icon-btn {
  border: 1px solid var(--line);
  background: var(--surface);
  color: var(--ink-2);
  width: 40px;
  height: 40px;
  border-radius: var(--radius-ctl);
  cursor: pointer;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex-shrink: 0;
  transition: border-color 0.15s, color 0.15s, background 0.15s;
}
.icon-btn svg {
  width: 19px;
  height: 19px;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.6;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.icon-btn:hover:not(:disabled) {
  border-color: var(--accent);
  color: var(--accent);
  background: var(--accent-weak);
}
.icon-btn:disabled,
.icon-btn:disabled:hover {
  border-color: var(--line-soft);
  color: var(--ink-3);
  background: var(--surface);
  cursor: default;
}
select {
  font: inherit;
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 5px 8px;
  background: var(--surface);
  font-size: 0.88rem;
  color: var(--ink);
}
.file-picker {
  display: none;
}

/* ===== 品牌标志 ===== */
.mark {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  border-radius: 9px;
  background: var(--accent);
  color: var(--accent-contrast);
  font-size: 1.05rem;
  font-family: Georgia, 'Times New Roman', serif;
  flex-shrink: 0;
}
.mark.large {
  width: 44px;
  height: 44px;
  border-radius: 12px;
  font-size: 1.5rem;
}

/* ===== 恢复提示：弱化警示条 ===== */
.notice {
  display: flex;
  align-items: center;
  gap: 6px;
  margin: 12px 0 0;
  padding: 7px 12px;
  font-size: 0.84rem;
  color: var(--warn);
  background: var(--warn-bg);
  border: 1px solid var(--warn-line);
  border-radius: var(--radius-ctl);
}
.notice svg {
  width: 14px;
  height: 14px;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.6;
  stroke-linecap: round;
  flex-shrink: 0;
}

/* ===== 状态与用量：弱化紧凑文字行，图标区分种类（不只靠颜色） ===== */
.status {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  margin: 12px 0 0;
  padding: 0 2px;
  font-size: 0.82rem;
  color: var(--ink-2);
  white-space: pre-wrap;
  overflow-wrap: break-word;
}
.status svg {
  width: 13px;
  height: 13px;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.6;
  stroke-linecap: round;
  stroke-linejoin: round;
  flex-shrink: 0;
  margin-top: 2px;
}
.status.success svg {
  stroke: var(--ok);
}
.status.warn svg {
  stroke: var(--warn);
}
.status.error {
  color: var(--danger);
}
.status.stopped svg {
  stroke: var(--ink-2);
}
.usage {
  margin: 6px 0 0;
  padding: 0 2px;
  font-size: 0.78rem;
  color: var(--ink-3);
  white-space: pre-wrap;
  font-variant-numeric: tabular-nums;
}

/* ===== 聊天区：回答直接呈现在页面背景上，无卡片 ===== */
.chat {
  display: flex;
  flex-direction: column;
  gap: 22px;
  padding: 20px 0;
  min-width: 0;
}
.placeholder {
  margin: 48px auto 0;
  text-align: center;
  color: var(--ink-3);
}
.placeholder .mark {
  opacity: 0.45;
  margin-bottom: 10px;
}
.placeholder p {
  margin: 0;
  font-size: 0.9rem;
}
.msg {
  min-width: 0;
  display: flex;
}
.msg.user {
  justify-content: flex-end;
}
.msg.user .bubble {
  background: var(--user-bubble);
  color: var(--ink);
  border-radius: 16px 16px 4px 16px;
  padding: 9px 14px;
  min-width: 0;
  max-width: 78%;
  white-space: pre-wrap;
  overflow-wrap: break-word;
  line-height: 1.65;
  font-size: 0.95rem;
}
.msg.assistant {
  flex-direction: column;
}
.msg.assistant .bubble.answer {
  max-width: 100%;
  font-size: 0.95rem;
  line-height: 1.8;
  color: var(--ink);
}
.msg.user .copy-chip {
  align-self: center;
  flex: none;
  margin-right: 6px;
}
.msg-actions {
  margin-top: 4px;
}
.gen-speed {
  margin-top: 2px;
  font-size: 0.78rem;
  color: var(--ink-3);
  font-variant-numeric: tabular-nums;
}
.sent-image {
  display: block;
  max-width: min(240px, 100%);
  max-height: 170px;
  border-radius: 10px;
  border: 1px solid var(--line);
  margin-bottom: 8px;
  background: #fff;
}

/* 思考区：左侧细线 + 弱化内容，不抢回答的视觉中心 */
.thinking {
  border: none;
  border-left: 2px solid var(--line);
  border-radius: 0;
  padding: 1px 0 1px 12px;
  margin-bottom: 10px;
  background: transparent;
  font-size: 0.9em;
  color: var(--ink-2);
  max-width: 100%;
}
.thinking[open] {
  padding-bottom: 2px;
}
.thinking.streaming {
  border-left-color: var(--accent);
}
.thinking summary {
  cursor: pointer;
  user-select: none;
  display: flex;
  align-items: center;
  gap: 6px;
  list-style: none;
  color: var(--ink-2);
  font-size: 0.82rem;
}
.thinking summary::after {
  content: '';
  margin-left: auto;
  width: 7px;
  height: 7px;
  border-right: 1.5px solid var(--ink-3);
  border-bottom: 1.5px solid var(--ink-3);
  transform: rotate(45deg);
  transition: transform 0.15s;
}
.thinking[open] summary::after {
  transform: rotate(225deg);
}
.thinking summary::-webkit-details-marker {
  display: none;
}
.thinking summary svg {
  width: 13px;
  height: 13px;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.5;
  stroke-linejoin: round;
}
.thinking summary:hover {
  color: var(--ink);
}
/* 思考标题在自己的回答范围内吸附。 */
.thinking[open] > summary {
  position: sticky;
  top: 8px;
  z-index: 15;
  background: var(--bg);
  padding: 6px 0;
}
.thinking :deep(.stream-body) {
  color: var(--ink-2);
  font-size: 0.92em;
}
.pulse {
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--accent);
  margin-left: 2px;
  animation: pulse 1.2s ease-in-out infinite;
}
@keyframes pulse {
  0%,
  100% {
    opacity: 0.25;
  }
  50% {
    opacity: 1;
  }
}
.waiting {
  color: var(--ink-3);
  font-size: 0.9em;
  display: inline-flex;
  align-items: center;
  gap: 8px;
}
.spinner {
  width: 14px;
  height: 14px;
  border-radius: 50%;
  border: 2px solid var(--accent-line);
  border-top-color: var(--accent);
  animation: spin 0.8s linear infinite;
  flex-shrink: 0;
}
@keyframes spin {
  to {
    transform: rotate(360deg);
  }
}

/* ===== 待发送图片缩略图条 ===== */
.pending-image {
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 12px 0 0;
  padding: 6px 8px;
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  background: var(--surface);
  box-shadow: var(--shadow-card);
}
.pending-image .thumb {
  width: 52px;
  height: 52px;
  object-fit: cover;
  border-radius: 8px;
  border: 1px solid var(--line-soft);
  background: #fff;
}
.pending-meta {
  display: flex;
  flex-direction: column;
  gap: 3px;
  flex: 1;
  min-width: 0;
}
.pending-size {
  font-size: 0.78rem;
  color: var(--ink-3);
  font-variant-numeric: tabular-nums;
}
.pending-badge {
  align-self: flex-start;
  font-size: 0.72rem;
  color: var(--accent);
  background: var(--accent-weak);
  border: 1px solid var(--accent-line);
  border-radius: 999px;
  padding: 1px 8px;
}
.pending-actions {
  display: flex;
  gap: 6px;
}
.chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: 1px solid var(--line);
  background: var(--surface);
  color: var(--ink-2);
  border-radius: 8px;
  padding: 4px 9px;
  font-size: 0.8rem;
  cursor: pointer;
}
.chip svg {
  width: 13px;
  height: 13px;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.6;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.chip:hover:not(:disabled) {
  border-color: var(--accent);
  color: var(--accent);
  background: var(--accent-weak);
}
.chip.danger:hover:not(:disabled) {
  border-color: var(--danger);
  color: var(--danger);
  background: var(--danger-bg);
}
.chip:disabled {
  border-color: var(--line-soft);
  color: var(--ink-3);
  cursor: default;
}

/* ===== 输入区：实心表面 + 细边框，专注但不厚重 ===== */
.teaching-setup {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 16px;
  margin-bottom: 8px;
}
.teaching-setup p {
  width: 100%;
  margin: 0;
}
.teaching-setup label {
  display: flex;
  align-items: center;
  gap: 8px;
}
.composer-dock {
  max-height: 48dvh;
  overflow-y: auto;
  overscroll-behavior: contain;
  padding-block: 4px max(8px, env(safe-area-inset-bottom, 0px));
}
.turn-error { color: var(--danger); overflow-wrap: anywhere; }
.guidance-actions { display: flex; flex-wrap: wrap; gap: 6px; padding-top: 6px; }
.guidance-actions .chip { min-height: 32px; }
.guidance-actions + .composer { margin-top: 6px; }
.live-stats { padding: 7px 12px; background: var(--surface, #fff); color: var(--ink-2); font-size: 0.82rem; border-radius: 8px; }
.composer {
  position: relative;
  bottom: 0;
  z-index: 20;
  display: flex;
  gap: 8px;
  align-items: flex-end;
  padding: 8px 10px;
  margin: 6px 0 0;
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: var(--radius-card);
  box-shadow: var(--shadow-pop);
}
.composer-input {
  flex: 1;
  min-width: 0;
  border: none;
  background: transparent;
  padding: 8px 4px;
  font-family: inherit;
  font-size: 0.95rem;
  line-height: 1.5;
  color: var(--ink);
  /* 多行输入：自动增高到上限后局部滚动，不撑破页面/不遮挡内容 */
  resize: none;
  max-height: 160px;
  overflow-y: auto;
}
.composer-input::placeholder {
  color: var(--ink-3);
}
.composer-input:focus-visible {
  box-shadow: none;
}
.composer:focus-within {
  border-color: var(--accent);
  box-shadow: var(--focus-ring);
}
.send,
.composer .danger-btn {
  flex-shrink: 0;
  height: 38px;
  white-space: nowrap;
}
.send {
  padding: 0 18px;
}
.send svg {
  width: 15px;
  height: 15px;
}

.composer-frame { position: relative; }
.jump-bottom {
  position: absolute;
  right: 10px;
  bottom: calc(100% + 6px);
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 5px 11px;
  border: 1px solid var(--line);
  border-radius: 999px;
  background: var(--surface-2);
  color: var(--ink-2);
  font-size: 0.78rem;
  cursor: pointer;
  box-shadow: var(--shadow-card);
}
.jump-bottom:hover {
  border-color: var(--accent);
  color: var(--accent);
}
.jump-bottom svg {
  width: 13px;
  height: 13px;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.7;
  stroke-linecap: round;
  stroke-linejoin: round;
}

/* ===== 登录页：同配色同控件，简洁无装饰 ===== */
.login {
  margin: auto;
  display: flex;
  flex-direction: column;
  gap: 12px;
  width: min(360px, 92%);
  background: var(--surface);
  border: 1px solid var(--line);
  border-radius: 16px;
  box-shadow: var(--shadow-pop);
  padding: 34px 30px 26px;
  text-align: center;
}
.login .mark.large {
  align-self: center;
  margin-bottom: 2px;
}
.login h1 {
  font-size: 1.25rem;
  margin: 0;
  font-weight: 650;
}
.login .hint {
  margin: 0 0 10px;
  color: var(--ink-3);
  font-size: 0.86rem;
}
.login input {
  border: 1px solid var(--line);
  border-radius: var(--radius-ctl);
  padding: 10px 12px;
  font-size: 0.95rem;
  background: var(--surface);
  color: var(--ink);
  transition: border-color 0.15s, box-shadow 0.15s;
}
.login input:focus-visible {
  border-color: var(--accent);
}
.login button[type='submit'] {
  border: none;
  background: var(--accent);
  color: var(--accent-contrast);
  border-radius: var(--radius-ctl);
  padding: 11px 0;
  font-size: 0.95rem;
  font-weight: 550;
  letter-spacing: 0.3em;
  text-indent: 0.3em;
  cursor: pointer;
  margin-top: 6px;
}
.login button[type='submit']:hover:not(:disabled) {
  background: var(--accent-deep);
}
.login button:disabled {
  background: #2b3148;
  color: var(--ink-3);
  cursor: default;
}
.login .error {
  color: var(--danger);
  font-size: 0.88rem;
  margin: 0;
}
.login .foot {
  margin: 12px 0 0;
  font-size: 0.76rem;
  color: var(--ink-3);
}

/* ===== 手机视口 ===== */
@media (max-width: 560px) {
  .app-shell {
    --dock-bottom: calc(var(--visible-bottom, 0px) + max(8px, env(safe-area-inset-bottom, 0px)));
  }
  .thinking[open] > summary { position: static; }
  .msg.user .bubble,
  .msg.assistant .bubble.answer {
    max-width: 94%;
  }
  .thinking {
    max-width: 96%;
  }
  .chat {
    /* 内容不足一屏时也把输入区顶到屏幕底部，避免下方留出大片空白 */
    flex: 1;
    gap: 16px;
    padding: 14px 0;
  }
  .desktop-control { display: none; }
  .msg-actions { display: flex; flex-wrap: wrap; gap: 6px; }
  .turn-controls {
    display: flex;
    align-items: center;
    flex-wrap: wrap;
    gap: 8px;
    color: var(--ink-2);
    font-size: 0.82rem;
  }
  .turn-controls .live-stats { padding: 0; background: transparent; }
  .turn-controls button,
  .msg-actions button { min-height: 40px; }
  .turn-error {
    flex-basis: 100%;
    margin: 0;
    color: var(--danger);
    overflow-wrap: anywhere;
  }
  .composer-error { padding: 6px 4px; }
  .follow-up {
    position: fixed;
    z-index: 20;
    right: max(8px, env(safe-area-inset-right, 0px));
    bottom: var(--dock-bottom);
    min-height: 40px;
    padding: 0 10px;
    border-radius: 999px;
    background: var(--surface);
    box-shadow: var(--shadow-card);
  }
  .reader-clearance { height: max(48px, var(--composer-clearance, 0px)); }
  .mobile-conversation .composer-dock {
    position: fixed;
    z-index: 20;
    background: var(--surface);
    left: max(8px, env(safe-area-inset-left, 0px));
    right: max(8px, env(safe-area-inset-right, 0px));
    bottom: var(--dock-bottom);
    max-height: min(calc(var(--visible-height, 100dvh) - 16px), max(220px, var(--visible-height, 100dvh) / 2));
    overflow-y: auto;
    overscroll-behavior: contain;
    padding: 6px 8px 2px;
    border: 1px solid var(--line);
    border-radius: var(--radius-card);
    box-shadow: var(--shadow-pop);
  }
  .composer-panel-header {
    display: flex;
    justify-content: flex-end;
    position: sticky;
    top: 0;
    z-index: 21;
    background: var(--surface);
  }
  .composer-panel-header button { min-height: 40px; }
  /* 第一行输入文字，第二行放附件与发送操作 */
  .composer {
    display: grid;
    grid-template-columns: auto minmax(0, 1fr) auto;
    gap: 6px 8px;
    align-items: center;
    margin: 10px 0 8px;
  }
  .composer .composer-input {
    grid-column: 1 / -1;
    grid-row: 1;
    font-size: 16px;
    max-height: 120px;
  }
  .composer .icon-btn {
    grid-column: 1;
    grid-row: 2;
    width: 44px;
    height: 44px;
  }
  .composer :deep(.composer-model-trigger) {
    grid-column: 2;
    grid-row: 2;
    justify-self: end;
    max-width: 100%;
  }
  .composer .send,
  .composer .danger-btn {
    grid-column: 3;
    grid-row: 2;
    /* 普通长度即取自然宽度，靠右对齐，不铺满整行 */
    justify-self: end;
    height: 44px;
  }
}

@media (max-width: 380px) {
  .composer {
    gap: 6px;
  }
  .composer .send,
  .composer .danger-btn {
    padding: 0 12px;
  }
}

/* 软键盘占用半屏（布局视口随之变矮）：压缩悬浮层留白与输入增高上限，保住正文可读高度 */
@media (max-width: 560px) and (max-height: 560px) {
  .chat {
    padding: 8px 2px;
  }
  .composer {
    padding: 6px 8px;
    margin: 6px 0 4px;
  }
  .composer .composer-input {
    max-height: 88px;
  }
}
</style>
