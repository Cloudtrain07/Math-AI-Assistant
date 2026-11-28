<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { ConversationInfo, ProjectInfo } from '../api'
import { groupConversations } from '../conversationGroups'

const props = defineProps<{
  rows: ConversationInfo[]
  projects: ProjectInfo[]
  addProject: (name: string) => Promise<void>
  activeId: string | null
  account: string
  multiple: boolean
  busy: boolean
  ready: boolean
  selectionDisabled: boolean
  newDisabled: boolean
  logoutDisabled: boolean
  clearArmed: boolean
  error: string
  mobile: boolean
}>()
const emit = defineEmits<{
  close: []
  new: []
  newInProject: [id: string]
  renameProject: [project: ProjectInfo]
  deleteProject: [project: ProjectInfo]
  move: [id: string, projectId: string | null]
  select: [id: string]
  rename: [row: ConversationInfo]
  pin: [row: ConversationInfo]
  delete: [row: ConversationInfo]
  refresh: []
  settings: []
  logout: []
}>()

const date = ref(new Date())
const availableRows = computed(() => props.rows.filter(row => !row.project_id))
const pinnedGroups = computed(() => {
  const rows = availableRows.value.filter(row => row.pinned_at)
  return rows.length ? [{ label: '置顶', rows }] : []
})
const groups = computed(() => groupConversations(availableRows.value.filter(row => !row.pinned_at), date.value))
const projectsExpanded = ref(true)
const recentExpanded = ref(true)
const projectRows = computed(() => {
  const rows = new Map<string, ConversationInfo[]>()
  for (const row of props.rows) {
    if (!row.project_id) continue
    const list = rows.get(row.project_id) ?? []
    list.push(row)
    rows.set(row.project_id, list)
  }
  for (const list of rows.values()) {
    list.sort((a, b) => b.updated_at.localeCompare(a.updated_at) || b.id.localeCompare(a.id))
  }
  return rows
})
const openProjects = ref(new Set<string>())
const activeProject = computed(() => props.rows.find(row => row.id === props.activeId)?.project_id)
watch(activeProject, projectId => {
  if (projectId) openProjects.value.add(projectId)
}, { immediate: true })

function toggleProject(id: string) {
  if (openProjects.value.has(id)) openProjects.value.delete(id)
  else openProjects.value.add(id)
}
let midnightTimer: ReturnType<typeof setTimeout>

function updateDay() {
  clearTimeout(midnightTimer)
  const now = new Date()
  date.value = now
  const midnight = new Date(now.getFullYear(), now.getMonth(), now.getDate() + 1)
  midnightTimer = setTimeout(updateDay, midnight.getTime() - now.getTime())
}

const sidebar = ref<HTMLElement | null>(null)
const menu = ref<HTMLElement | null>(null)
type MenuTarget = { kind: 'conversation'; row: ConversationInfo } | { kind: 'project'; row: ProjectInfo }
const selected = ref<MenuTarget | null>(null)
const createDialog = ref<HTMLDialogElement | null>(null)
const projectName = ref('')
const projectError = ref('')
const projectSaving = ref(false)

function openCreateProject() {
  dismissMenu()
  projectName.value = ''
  projectError.value = ''
  createDialog.value?.showModal()
}

function closeCreateProject() {
  if (!projectSaving.value) createDialog.value?.close()
}

async function submitProject() {
  const name = projectName.value.trim()
  if (!name || projectSaving.value) return
  projectSaving.value = true
  projectError.value = ''
  try {
    await props.addProject(name)
    projectsExpanded.value = true
    createDialog.value?.close()
  } catch (error) {
    projectError.value = error instanceof Error ? error.message : '新建项目失败，请重试。'
  } finally {
    projectSaving.value = false
  }
}

const moveDialog = ref<HTMLDialogElement | null>(null)
const moving = ref<ConversationInfo | null>(null)
const destination = ref('')

function chooseDestination() {
  if (selected.value?.kind !== 'conversation') return
  moving.value = selected.value.row
  destination.value = moving.value.project_id ?? ''
  dismissMenu(true)
  moveDialog.value?.showModal()
}

function moveSelected() {
  if (moving.value) emit('move', moving.value.id, destination.value || null)
  moveDialog.value?.close()
}
const menuTop = ref(0)
let trigger: HTMLButtonElement | null = null

function dismissMenu(restoreFocus = false) {
  selected.value = null
  if (restoreFocus) trigger?.focus({ preventScroll: true })
  trigger = null
}

async function toggleMenu(target: MenuTarget, event: MouseEvent) {
  if (target.row.id === selected.value?.row.id) return dismissMenu(true)
  const button = event.currentTarget as HTMLButtonElement
  selected.value = target
  trigger = button
  await nextTick()
  const bounds = sidebar.value?.getBoundingClientRect()
  const height = menu.value?.offsetHeight
  if (!bounds || !height) return
  const anchor = button.getBoundingClientRect()
  const top = anchor.bottom + height <= bounds.bottom - 8 ? anchor.bottom : anchor.top - height
  menuTop.value = Math.max(8, top - bounds.top)
  menu.value?.querySelector('button')?.focus({ preventScroll: true })
}

function onOutside(event: PointerEvent) {
  if (selected.value && event.target instanceof Node &&
    !menu.value?.contains(event.target) && !trigger?.contains(event.target)) dismissMenu()
}

function onEscape(event: KeyboardEvent) {
  if (event.key !== 'Escape' || !selected.value) return
  event.preventDefault()
  event.stopPropagation()
  dismissMenu(true)
}

function act(operation: 'rename' | 'delete' | 'pin') {
  if (selected.value?.kind !== 'conversation') return
  const row = selected.value.row
  dismissMenu(true)
  switch (operation) {
    case 'rename': emit('rename', row); break
    case 'pin': emit('pin', row); break
    case 'delete': emit('delete', row); break
  }
}

function actOnProject(operation: 'new' | 'rename' | 'delete') {
  if (selected.value?.kind !== 'project') return
  const project = selected.value.row
  dismissMenu(true)
  switch (operation) {
    case 'new': emit('newInProject', project.id); break
    case 'rename': emit('renameProject', project); break
    case 'delete': emit('deleteProject', project); break
  }
}

onMounted(() => {
  updateDay()
  document.addEventListener('visibilitychange', updateDay)
  document.addEventListener('pointerdown', onOutside)
})
onBeforeUnmount(() => {
  clearTimeout(midnightTimer)
  document.removeEventListener('visibilitychange', updateDay)
  document.removeEventListener('pointerdown', onOutside)
})
</script>

<template>
  <aside ref="sidebar" class="conversation-sidebar" aria-label="会话侧栏" @keydown="onEscape">
    <div class="sidebar-top">
      <div class="sidebar-brand"><span aria-hidden="true">∑</span> 数学学习 AI 助手</div>
      <button type="button" class="sidebar-toggle" :aria-label="mobile ? '关闭会话抽屉' : '收起侧栏'"
        @click="dismissMenu(); emit('close')">
        <svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="5" width="18" height="14" rx="2" /><path d="M9 5v14" /></svg>
      </button>
    </div>
    <button v-if="!mobile" type="button" class="new-conversation" :disabled="newDisabled" @click="dismissMenu(); emit('new')">
      <span aria-hidden="true">＋</span> {{ !multiple && clearArmed ? '再点一次确认清空' : '新对话' }}
    </button>

    <p v-if="error" class="sidebar-error" role="alert">{{ error }}</p>
    <div class="history-scroll" @scroll="dismissMenu()">
      <template v-if="multiple">
        <template v-for="area in ['pinned', 'recent']" :key="area">
          <template v-if="area === 'recent'">
            <div class="history-heading section-heading projects-heading">
              <h2><button type="button" class="section-toggle" :aria-expanded="projectsExpanded" aria-controls="sidebar-projects"
                @click="dismissMenu(); projectsExpanded = !projectsExpanded">
                项目<span class="disclosure-indicator" aria-hidden="true"></span>
              </button></h2>
              <button type="button" class="project-add" aria-label="新建项目" @click="openCreateProject">＋</button>
            </div>
            <div v-show="projectsExpanded" id="sidebar-projects">
                <section v-for="project in projects" :key="project.id" class="project">
                  <div class="project-row" :class="{ 'active-project': project.id === activeProject }">
                    <button type="button" class="project-title conversation-title" :title="project.name"
                      :aria-expanded="openProjects.has(project.id)" @click="toggleProject(project.id)">
                      <svg class="project-folder" viewBox="0 0 20 20" fill="none" aria-hidden="true">
                        <path d="M2.5 7.6V6A1.5 1.5 0 0 1 4 4.5h3.2l1.6 1.6H16a1.5 1.5 0 0 1 1.5 1.5v6.8A1.5 1.5 0 0 1 16 15.9H4a1.5 1.5 0 0 1-1.5-1.5V7.6Zm0 1h15" />
                      </svg>
                      <span class="project-name">{{ project.name }}</span>
                      <span class="disclosure-indicator" aria-hidden="true"></span>
                    </button>
                    <button type="button" class="row-menu" :aria-label="'项目操作：' + project.name"
                      :aria-expanded="selected?.row.id === project.id"
                      @click="toggleMenu({ kind: 'project', row: project }, $event)">…</button>
                  </div>
                  <template v-if="openProjects.has(project.id)">
                    <ul v-if="projectRows.get(project.id)?.length" class="project-contents" :aria-label="project.name">
                      <li v-for="row in projectRows.get(project.id)" :key="row.id" :class="{ active: row.id === activeId }">
                        <button type="button" class="conversation-title" :title="row.title"
                          :aria-current="row.id === activeId ? 'true' : undefined" :disabled="selectionDisabled"
                          @click="dismissMenu(); emit('select', row.id)">
                          {{ row.title }}
                        </button>
                        <button type="button" class="row-menu" :aria-expanded="selected?.row.id === row.id"
                          :aria-label="'操作：' + row.title" @click="toggleMenu({ kind: 'conversation', row }, $event)">…</button>
                      </li>
                    </ul>
                    <p v-else class="sidebar-empty project-empty">暂无会话</p>
                  </template>
                </section>
            </div>
            <div class="history-heading section-heading recent-heading">
              <h2><button type="button" class="section-toggle" :aria-expanded="recentExpanded" aria-controls="sidebar-recent"
                @click="dismissMenu(); recentExpanded = !recentExpanded">
                最近<span class="disclosure-indicator" aria-hidden="true"></span>
              </button></h2>
              <button type="button" :disabled="busy" @click="emit('refresh')">刷新</button>
            </div>
          </template>
          <div v-show="area === 'pinned' || recentExpanded" :id="area === 'recent' ? 'sidebar-recent' : undefined">
            <p v-if="area === 'recent' && ready && !groups.length" class="sidebar-empty">暂无未归入项目的会话</p>
            <section v-for="group in area === 'pinned' ? pinnedGroups : groups" :key="group.label" :aria-label="group.label" class="conversation-group">
              <h2>{{ group.label }}</h2>
              <ul :aria-label="group.label">
                <li v-for="row in group.rows" :key="row.id" :class="{ active: row.id === activeId }">
                  <button type="button" class="conversation-title" :title="row.title"
                    :aria-current="row.id === activeId ? 'true' : undefined"
                    :disabled="selectionDisabled" @click="dismissMenu(); emit('select', row.id)">{{ row.title }}</button>
                  <button type="button" class="row-menu" aria-controls="conversation-actions"
                    :aria-expanded="selected?.row.id === row.id" :aria-label="'操作：' + row.title"
                    @click="toggleMenu({ kind: 'conversation', row }, $event)">…</button>
                </li>
              </ul>
            </section>
          </div>
        </template>
      </template>
    </div>
    <div v-if="selected" id="conversation-actions" ref="menu" class="row-actions" :style="{ top: menuTop + 'px' }"
      role="group" :aria-label="selected.kind === 'project' ? '管理项目' : '管理会话'"
      @focusout="(event) => { if (event.relatedTarget && !menu?.contains(event.relatedTarget as Node)) dismissMenu() }">
      <template v-if="selected.kind === 'conversation'">
        <button v-if="!selected.row.project_id" type="button" @click="act('pin')">{{ selected.row.pinned_at ? '取消置顶' : '置顶' }}</button>
        <button type="button" @click="chooseDestination">移动到</button>
        <button type="button" @click="act('rename')">重命名</button>
        <button type="button" class="delete" @click="act('delete')">删除</button>
      </template>
      <template v-else>
        <button type="button" :disabled="newDisabled" @click="actOnProject('new')">在项目中新建对话</button>
        <button type="button" @click="actOnProject('rename')">重命名项目</button>
        <button type="button" class="delete" @click="actOnProject('delete')">删除项目</button>
      </template>
    </div>
    <dialog ref="createDialog" class="move-dialog" aria-labelledby="create-project-title"
      @click.self="closeCreateProject" @cancel="projectSaving && $event.preventDefault()">
      <form @submit.prevent="submitProject">
        <h2 id="create-project-title">新建项目</h2>
        <label for="project-name">项目名称</label>
        <input id="project-name" v-model="projectName" maxlength="100" required autofocus
          :disabled="projectSaving" :aria-invalid="!!projectError"
          :aria-describedby="projectError ? 'project-create-error' : undefined" />
        <p v-if="projectError" id="project-create-error" class="project-error" role="alert">{{ projectError }}</p>
        <div class="move-actions">
          <button type="button" :disabled="projectSaving" @click="closeCreateProject">取消</button>
          <button type="submit" :disabled="projectSaving || !projectName.trim()">{{ projectSaving ? '正在创建…' : '创建' }}</button>
        </div>
      </form>
    </dialog>
    <dialog ref="moveDialog" class="move-dialog" aria-labelledby="move-title"
      @click.self="moveDialog?.close()" @close="moving = null">
      <form @submit.prevent="moveSelected">
        <h2 id="move-title">移动会话</h2>
        <label for="move-destination">移动到</label>
        <select id="move-destination" v-model="destination" autofocus>
          <option value="">最近</option>
          <option v-for="project in projects" :key="project.id" :value="project.id">{{ project.name }}</option>
        </select>
        <div class="move-actions">
          <button type="button" @click="moveDialog?.close()">取消</button>
          <button type="submit" :disabled="destination === (moving?.project_id ?? '')">移动</button>
        </div>
      </form>
    </dialog>
    <div class="sidebar-footer">
      <div class="sidebar-account" :title="account">{{ account }}</div>
      <div class="sidebar-footer-actions">
        <button type="button" @click="emit('settings')">设置</button>
        <button type="button" :disabled="logoutDisabled" @click="emit('logout')">退出</button>
      </div>
    </div>
  </aside>
</template>

<style scoped>
.conversation-sidebar {
  position: relative;
  height: 100%;
  display: flex;
  flex-direction: column;
  min-height: 0;
  padding: calc(10px + env(safe-area-inset-top, 0px)) 12px calc(10px + env(safe-area-inset-bottom, 0px));
  background: var(--surface);
  border-right: 1px solid var(--line-soft);
  font-size: .875rem;
}
button { color: inherit; font: inherit; cursor: pointer; background: transparent; border: 0; border-radius: var(--radius-ctl); }
button:disabled { opacity: .55; cursor: default; }
button:hover:not(:disabled) { background: var(--surface-2); }
.sidebar-top { display: flex; justify-content: space-between; align-items: center; gap: 4px; }
.sidebar-brand { display: flex; align-items: center; gap: 8px; white-space: nowrap; font-weight: 650; }
.sidebar-brand span { display: grid; place-items: center; width: 28px; height: 28px; border-radius: 8px; background: var(--accent-weak); color: var(--accent); font-size: 1.1rem; }
.sidebar-toggle { display: grid; place-items: center; flex: none; width: 36px; height: 40px; color: var(--ink-2); }
.sidebar-toggle svg { width: 20px; fill: none; stroke: currentColor; stroke-width: 1.6; }
.new-conversation { min-height: 40px; margin-block: 12px 14px; text-align: left; padding-inline: 10px; background: var(--accent-weak); color: var(--accent-deep); border: 1px solid var(--accent-line); font-weight: 600; }
.new-conversation:hover:not(:disabled) { background: var(--accent-line); color: var(--ink); }
.new-conversation span { margin-right: 4px; }
.history-heading { display: flex; align-items: center; justify-content: space-between; padding-inline: 8px 3px; color: var(--ink-2); font-size: .78rem; }
.history-heading button { min-height: 32px; padding-inline: 8px; }
.history-scroll { flex: 1; min-height: 0; overflow: auto; overscroll-behavior: contain; padding: 4px; }
.conversation-group + .conversation-group { margin-top: 12px; }
.conversation-group h2 { margin: 8px 4px 4px; color: var(--ink-2); font-size: .78rem; font-weight: 600; }
.section-heading { padding-left: 4px; }
.section-heading h2 { margin: 0; font-size: .85rem; color: var(--ink-2); }
.project-add { font-size: 1rem; }
.recent-heading { margin-top: 12px; }
.project-row { display: flex; align-items: center; border-radius: var(--radius-ctl); }
.active-project { color: var(--accent-deep); }
.conversation-title.project-title {
  display: flex;
  align-items: center;
  gap: 7px;
  font-weight: 550;
}
.project-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.project-folder { width: 16px; height: 16px; flex: none; stroke: currentColor; stroke-width: 1.4; stroke-linejoin: round; }
.disclosure-indicator { display: none; }
@media (min-width: 561px) and (hover: hover) and (pointer: fine) {
  .disclosure-indicator {
    display: inline-block;
    flex: none;
    width: 6px;
    height: 6px;
    border: solid currentColor;
    border-width: 0 1px 1px 0;
    color: var(--ink-2);
    opacity: 0;
    transform: rotate(-45deg);
  }
  [aria-expanded="true"] > .disclosure-indicator { transform: translateY(-2px) rotate(45deg); }
  .section-heading:hover .disclosure-indicator,
  .project-row:hover .disclosure-indicator,
  :focus-visible > .disclosure-indicator { opacity: 1; }
}
.history-scroll .project-contents { margin-left: 12px; padding-left: 6px; border-left: 1px solid var(--line); }
.history-heading .section-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding-inline: 0 10px;
  font-weight: 600;
}
.section-heading .section-toggle:hover { color: var(--ink); background: transparent; }
.projects-heading { margin-top: 6px; }
.project-error { margin: 0; color: var(--danger); overflow-wrap: anywhere; }
.project-empty { margin-inline-start: 22px; }
.move-dialog { width: min(340px, calc(100% - 24px)); padding: 0; color: var(--ink); background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius-card); }
.move-dialog::backdrop { background: rgb(0 0 0 / .58); }
.move-dialog form { display: grid; gap: 10px; padding: 16px; }
.move-dialog h2 { margin: 0; font-size: 1.05rem; }
.move-dialog select, .move-dialog input { width: 100%; padding-inline: 8px; min-height: 40px; color: var(--ink); background: var(--surface-2); border: 1px solid var(--line); border-radius: var(--radius-ctl); }
.move-actions { display: flex; justify-content: flex-end; gap: 8px; }
.move-actions button { min-height: 38px; padding: 0 12px; border: 1px solid var(--line); }
.move-actions button[type=submit]:enabled { background: var(--accent-weak); color: var(--accent-deep); }
.history-scroll ul { list-style: none; margin: 0; padding: 0; }
.history-scroll li { display: flex; align-items: center; margin-bottom: 2px; border-radius: var(--radius-ctl); }
.history-scroll li.active { background: var(--accent-weak); color: var(--accent-deep); }
.conversation-title { display: block; flex: 1; min-width: 0; text-overflow: ellipsis; overflow: hidden; white-space: nowrap; text-align: left; min-height: 38px; padding-inline: 8px; }
.active .conversation-title { font-weight: 650; }
.row-menu { flex: none; width: 34px; height: 34px; font-size: 1.1rem; color: var(--ink-2); }
.row-actions { position: absolute; z-index: 2; right: 13px; width: 126px; padding: 4px; border: 1px solid var(--line); border-radius: var(--radius-ctl); background: var(--surface); box-shadow: var(--shadow-pop); }
.row-actions button { display: block; width: 100%; padding: 8px; text-align: left; }
.row-actions .delete, .sidebar-error { color: var(--danger); }
.sidebar-error, .sidebar-empty { margin: 6px 8px; overflow-wrap: anywhere; }
.sidebar-empty { color: var(--ink-2); }
.sidebar-footer { padding-top: 8px; border-top: 1px solid var(--line); }
.sidebar-account { padding: 3px 8px; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.sidebar-footer-actions { display: flex; justify-content: space-between; color: var(--ink-2); }
.sidebar-footer-actions button { min-height: 36px; padding-inline: 8px; }
@media (max-width: 560px) {
  .conversation-title, .sidebar-footer-actions button, .row-menu, .history-heading button { min-height: 44px; }
}
</style>
