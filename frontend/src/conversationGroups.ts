import type { ConversationInfo } from './api'

const labels = ['置顶', '今天', '昨天', '近 7 天', '7 天以前']
const DAY_MS = 86_400_000

function localDay(date: Date) {
  return Date.UTC(date.getFullYear(), date.getMonth(), date.getDate()) / DAY_MS
}

export function groupConversations(rows: ConversationInfo[], now: Date) {
  const groups = labels.map(label => ({ label, rows: [] as ConversationInfo[] }))
  const today = localDay(now)
  // The API already orders pinned rows by pin time and other rows by update time.
  for (const row of rows) {
    const age = today - localDay(new Date(row.updated_at))
    const index = row.pinned_at ? 0 : age <= 0 ? 1 : age === 1 ? 2 : age < 7 ? 3 : 4
    groups[index].rows.push(row)
  }
  return groups.filter(group => group.rows.length)
}
