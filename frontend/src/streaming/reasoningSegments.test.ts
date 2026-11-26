import { describe, expect, it } from 'vitest'
import { reasoningBatches, translatedReasoning } from './reasoningSegments'

describe('reasoning translation fragments', () => {
  it('dispatches complete paragraphs and flushes the last unfinished sentence', () => {
    const text = 'The triangles are congruent.\n\nWe infer the opposite angles'
    const live = reasoningBatches(text, false, 2000)
    const finished = reasoningBatches(text, true, 2000)
    expect(live.map(b => b.parts.map(p => p.text))).toEqual([['The triangles are congruent.']])
    expect(finished[0].key).toBe(live[0].key)
    expect(finished[1].parts[0].text).toBe('We infer the opposite angles')
  })

  it('keeps Chinese, math, code and unfinished formula source unchanged', () => {
    const block = '$$\n  x=2\n\n + y\n$$'
    const code = String.fromCharCode(96) + 'f(x)' + String.fromCharCode(96)
    const unfinished = '$$\n\\frac{variable}{x'
    const source = 'We have $x+y$，已知中文。 Apply the:\n' + block
      + '\n\nCompare ' + code + ' now.\n\n' + '~~~js\nconst x = 1\n~~~\n\nPending ' + unfinished
    const batches = reasoningBatches(source, true, 2000)
    const sent = batches.flatMap(b => b.parts.map(p => p.text)).join(' ')
    expect(sent).not.toMatch(/中文|f\(x\)|const|variable|x\+y|x=2/)
    const translated = translatedReasoning(source, batches, new Map(
      batches.map(b => [b.key, b.parts.map(() => '译文')]),
    ))
    for (const value of ['$x+y$', '，已知中文。', code, '~~~js\nconst x = 1\n~~~', block, unfinished]) {
      expect(translated).toContain(value)
    }
  })

  it('renders out-of-order results without changing Markdown delimiters', () => {
    const source = '**First sentence.**\n\nSecond sentence.'
    const batches = reasoningBatches(source, true, 2000)
    const mapped = new Map([[batches[1].key, ['第二句。']]])
    expect(translatedReasoning(source, batches, mapped)).toBe('**First sentence.**\n\n第二句。')
    mapped.set(batches[0].key, ['第一句。'])
    expect(translatedReasoning(source, batches, mapped)).toBe('**第一句。**\n\n第二句。')
  })

  it('keeps ordered list markers and bare equations out of the request', () => {
    const source = '3. We know AB=CD.\n4. Apply the theorem.'
    const batches = reasoningBatches(source, true, 2000)
    expect(batches[0].parts.map(p => p.text)).toEqual(['We know', 'Apply the theorem.'])
    expect(translatedReasoning(source, batches, new Map([[batches[0].key, ['已知', '应用定理。']]])))
      .toBe('3. 已知 AB=CD.\n4. 应用定理。')
  })

  it.each([
    {
      source: 'Differentiate f(x)=sin(x) to obtain the derivative.',
      texts: ['Differentiate', 'to obtain the derivative.'],
      replacements: ['求导', '得到导数。'],
      display: '求导 f(x)=sin(x) 得到导数。',
    },
    {
      source: 'Since x/y=2, substitute y=3.',
      texts: ['Since', 'substitute'],
      replacements: ['因为', '代入'],
      display: '因为 x/y=2, 代入 y=3.',
    },
    {
      source: 'Let x be the radius.',
      texts: ['Let', 'be the radius.'],
      replacements: ['令', '为半径。'],
      display: '令 x 为半径。',
    },
    {
      source: 'A triangle has three sides.',
      texts: ['A triangle has three sides.'],
      replacements: ['三角形有三条边。'],
      display: '三角形有三条边。',
    },
  ])('keeps protected math in place in "$source"', ({ source, texts, replacements, display }) => {
    const batches = reasoningBatches(source, true, 2000)
    expect(batches.map(batch => batch.parts.map(part => part.text))).toEqual([texts])
    expect(translatedReasoning(source, batches, new Map([[batches[0].key, replacements]]))).toBe(display)
  })

  it('leaves a divided equation unsent until it closes across streaming updates', () => {
    const first = 'An earlier step is complete.\n\nSince x/'
    expect(reasoningBatches(first, false, 2000).flatMap(batch => batch.parts.map(part => part.text)))
      .toEqual(['An earlier step is complete.'])
    const complete = first + 'y=2, substitute y=3.\n\n'
    expect(reasoningBatches(complete, false, 2000).flatMap(batch => batch.parts.map(part => part.text)))
      .toEqual(['An earlier step is complete.', 'Since', 'substitute'])
  })

  it('protects nested, spaced and named operands along with ambiguous declared symbols', () => {
    const source = 'Let a be positive. Compute velocity = f((x + a)^2) / time, then check x / y = 2.'
    const batches = reasoningBatches(source, true, 2000)
    expect(batches.flatMap(batch => batch.parts.map(part => part.text)))
      .toEqual(['Let', 'be positive. Compute', 'then check'])
    const translated = translatedReasoning(source, batches, new Map([
      [batches[0].key, ['令', '为正。计算', '然后核对']],
    ]))
    expect(translated).toBe('令 a 为正。计算 velocity = f((x + a)^2) / time, 然后核对 x / y = 2.')
  })

  it('commits long prefixes at a sentence boundary using stable keys', () => {
    const line = 'This is a rather long demonstration of a solution. '.repeat(30)
    const live = reasoningBatches(line, false, 1000)
    const done = reasoningBatches(line + 'Final words', true, 1000)
    expect(live.length).toBeGreaterThan(1)
    expect(done.slice(0, live.length).map(b => b.key)).toEqual(live.map(b => b.key))
  })
})
