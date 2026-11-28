import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  adminResetPassword,
  fetchAdminStats,
  fetchHistory,
  fetchTurn,
  retrySave,
  streamChat,
  uploadImage,
} from './api'

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('fetchTurn', () => {
  it('按原轮次读取保存的正文与思考，不发起模型生成', async () => {
    const saved = { turn_id: 'original', status: 'interrupted', history_length: 0, messages: [
      { role: 'user', content: '题目', turn_id: 'original' },
      { role: 'assistant', content: '', reasoning_text: '思考前缀', turn_id: 'original', status: 'interrupted' },
    ] }
    const fetchMock = vi.fn(async () => new Response(JSON.stringify(saved), { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
    await expect(fetchTurn('original')).resolves.toEqual(saved)
    expect(fetchMock).toHaveBeenCalledExactlyOnceWith('/api/chat/turn/original')
  })
})

describe('retrySave', () => {
  it('只提交轮次标识并处理已保存结果', async () => {
    const fetchMock = vi.fn(async () => new Response(JSON.stringify({ ok: true }), { status: 200 }))
    vi.stubGlobal('fetch', fetchMock)
    await retrySave('turn-1')
    expect(fetchMock).toHaveBeenCalledTimes(1)
    expect(fetchMock).toHaveBeenCalledWith('/api/chat/retry-save', expect.objectContaining({
      method: 'POST', body: JSON.stringify({ turn_id: 'turn-1' }),
    }))
  })

  it('持久化失败时保留错误，不把失败视为成功', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ detail: '数据库不可用' }), { status: 503 })))
    await expect(retrySave('turn-1')).rejects.toThrow('数据库不可用')
  })

  it('返回过期状态供界面关闭无效重试', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('', { status: 404 })))
    await expect(retrySave('turn-1')).rejects.toMatchObject({ status: 404 })
  })
})

describe('uploadImage（上传阶段停止）', () => {
  it('把 AbortSignal 原样传给 fetch，停止时中止且不解析响应', async () => {
    const fetchMock = vi.fn(
      (_url: string, init?: { signal?: AbortSignal }) =>
        new Promise<Response>((_, reject) => {
          init?.signal?.addEventListener('abort', () =>
            reject(new DOMException('This operation was aborted', 'AbortError')),
          )
        }),
    )
    vi.stubGlobal('fetch', fetchMock)

    const controller = new AbortController()
    const pending = uploadImage(new Blob(['x']), 'a.jpg', controller.signal)
    controller.abort()
    await expect(pending).rejects.toMatchObject({ name: 'AbortError' })
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/images',
      expect.objectContaining({ signal: controller.signal }),
    )
  })

  it('未中止时正常返回服务端 image_id', async () => {
    const fetchMock = vi.fn(async () =>
      new Response(JSON.stringify({ image_id: 'abc', width: 2, height: 3 }), {
        status: 200,
      }),
    )
    vi.stubGlobal('fetch', fetchMock)

    const result = await uploadImage(new Blob(['x']), 'a.jpg')
    expect(result).toEqual({ image_id: 'abc', width: 2, height: 3 })
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/images',
      expect.objectContaining({ method: 'POST' }),
    )
  })
})

describe('管理员接口', () => {
  it('fetchAdminStats：非 2xx 时抛出后端 detail（含 503 读取失败）', async () => {
    const fetchMock = vi.fn(async () =>
      new Response(
        JSON.stringify({ detail: '今日用量读取失败，请稍后重试（模拟损坏）' }),
        { status: 503 },
      ),
    )
    vi.stubGlobal('fetch', fetchMock)

    await expect(fetchAdminStats()).rejects.toThrow('今日用量读取失败')
    expect(fetchMock).toHaveBeenCalledWith('/api/admin/stats')
  })

  it('fetchAdminStats：正常返回结构化统计', async () => {
    const payload = {
      date: '2026-10-05',
      global_used: 1234,
      global_daily_limit: 3000000,
      logins: 2,
      questions: 5,
      accounts: [
        { username: 'alice', display_name: '小明', enabled: true, used: 1234 },
      ],
    }
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response(JSON.stringify(payload), { status: 200 })),
    )

    const stats = await fetchAdminStats()
    expect(stats).toEqual(payload)
    expect(stats.accounts[0]).not.toHaveProperty('password')
  })

  it('adminResetPassword：按 snake_case 提交用户名与新密码', async () => {
    const fetchMock = vi.fn(async () =>
      new Response(JSON.stringify({ ok: true }), { status: 200 }),
    )
    vi.stubGlobal('fetch', fetchMock)

    const result = await adminResetPassword('bob', 'new-pw')
    expect(result).toEqual({ ok: true })
    expect(fetchMock).toHaveBeenCalledWith(
      '/api/admin/reset-password',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({ username: 'bob', new_password: 'new-pw' }),
      }),
    )
  })

  it('adminResetPassword：失败时抛出后端 detail', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(JSON.stringify({ detail: '新密码不能为空' }), { status: 400 }),
      ),
    )
    await expect(adminResetPassword('bob', ' ')).rejects.toThrow('新密码不能为空')
  })
})

describe('聊天请求的 HTTP 400 提示', () => {
  const settings = {
    mode: '互动模式',
    level: '高中',
    thinking: false,
    provider_id: null,
    model: 'deepseek-v4-flash',
    reasoning_effort: null,
    max_output_tokens: null,
    max_wait_seconds: null,
  }

  it('streamChat：400 的字符串 detail 直接展示（设置校验中文提示可见）', async () => {
    const fetchMock = vi.fn(async () =>
      new Response(JSON.stringify({ detail: '最大输出 token必须是整数，不接受 true/false' }), {
        status: 400,
      }),
    )
    vi.stubGlobal('fetch', fetchMock)

    await expect(
      streamChat('1+1=?', settings, {}),
    ).rejects.toThrow('最大输出 token必须是整数，不接受 true/false')
  })

  it('streamChat：400 的字符串 detail 直接展示', async () => {
    const fetchMock = vi.fn(async () =>
      new Response(JSON.stringify({ detail: '最大等待时间需在 15–7200 之间，请修改后重试' }), {
        status: 400,
      }),
    )
    vi.stubGlobal('fetch', fetchMock)

    await expect(streamChat('把上一步讲完', settings, {})).rejects.toThrow('最大等待时间需在 15–7200 之间')
  })

  it('没有可读 detail 时保留通用错误；401 仍提示重新登录', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () =>
        new Response(JSON.stringify({ detail: [{ msg: 'pydantic' }] }), { status: 422 }),
      ),
    )
    await expect(streamChat('1+1=?', settings, {})).rejects.toThrow('请求失败（HTTP 422）')

    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response('未登录', { status: 401 })),
    )
    await expect(streamChat('1+1=?', settings, {})).rejects.toThrow('登录已过期，请重新登录')
  })
})

describe('fetchHistory（刷新恢复的契约）', () => {
  it('200 时原样返回服务端历史与通知', async () => {
    const payload = {
      history: [
        { role: 'user', content: '第一轮问题' },
        { role: 'assistant', content: '（假模型 · 第 1 轮）' },
      ],
      notice: '',
    }
    const fetchMock = vi.fn(async () =>
      new Response(JSON.stringify(payload), { status: 200 }),
    )
    vi.stubGlobal('fetch', fetchMock)

    await expect(fetchHistory()).resolves.toEqual(payload)
    expect(fetchMock).toHaveBeenCalledWith('/api/history', { cache: 'no-store' })
  })

  it('非 2xx 时必须抛错而不是静默降级为空历史（防「界面空对话、模型旧上下文」）', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => new Response('读取失败', { status: 500 })),
    )
    await expect(fetchHistory()).rejects.toThrow('读取聊天记录失败（HTTP 500）')
  })

  it('网络层失败（fetch 直接 reject）同样向上抛出', async () => {
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => {
        throw new TypeError('Failed to fetch')
      }),
    )
    await expect(fetchHistory()).rejects.toThrow('Failed to fetch')
  })
})
