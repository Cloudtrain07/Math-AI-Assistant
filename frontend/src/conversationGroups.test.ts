import { expect, it } from 'vitest'
import { groupConversations } from './conversationGroups'

it('groups by local dates across a month boundary and preserves API ordering', () => {
  const now = new Date(2026, 10, 2, 0, 5)
  const row = (id: string, daysAgo: number, pinned = false) => {
    const time = new Date(2026, 10, 2 - daysAgo, 23, 45).toISOString()
    return { id, title: id, updated_at: time, project_id: null, pinned_at: pinned ? now.toISOString() : null }
  }
  const rows = [row('p2', 8, true), row('p1', 0, true), row('a', 0), row('b', 1),
    row('c', 2), row('d', 6), row('e', 7), row('f', 8)]
  expect(groupConversations(rows, now).map(group => [group.label, group.rows.map(item => item.id)])).toEqual([
    ['置顶', ['p2', 'p1']], ['今天', ['a']], ['昨天', ['b']], ['近 7 天', ['c', 'd']], ['7 天以前', ['e', 'f']],
  ])
  expect(groupConversations([row('only', 7)], now).map(group => group.label)).toEqual(['7 天以前'])
})
