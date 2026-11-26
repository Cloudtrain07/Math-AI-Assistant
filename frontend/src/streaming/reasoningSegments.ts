import { protectedStreamingRanges } from './streamSplit'

type Span = { start: number; end: number }
export type TranslationPart = Span & { text: string }
export type TranslationBatch = { key: string; parts: TranslationPart[] }

const extraProtected = /\\begin\{([^}\n]+)\}[\s\S]*?(?:\\end\{\1\}|$)|\\[a-zA-Z]+(?:\{(?:[^{}]|\{[^{}]*\})*\})*|!?\[[^\]\n]*\]\([^\n)]*\)|<[^>\n]+>|https?:\/\/[^\s]+|[\p{Script=Han}\p{Script=Hiragana}\p{Script=Katakana}]+|[，。；！？：、（）【】「」]+/gu
const sentenceEnd = /[.!?](?=(?:["')\]]*)\s)/g
const markdownPrefix = /^[ \t]{0,3}(?:>[ \t]*)*(?:(?:#{1,6}|[-+*]|\d{1,9}[.)])[ \t]+)?/gm
const latinProse = /[A-Za-z]{2,}/
const mathGroup = '\u0001'
const mathAtom = String.raw`(?:${mathGroup}+|(?:[A-Z]{2,4}|[A-Za-z\p{Script=Greek}])(?:_[A-Za-z0-9]+|[₀-₉]+)?|\d+(?:\.\d+)?)`
const mathOperator = String.raw`[=<>≤≥≠+*/×÷^−-]`
const namedAtom = String.raw`(?:${mathGroup}+|\p{L}[\p{L}\p{N}_]*|\d+(?:\.\d+)?)`
// An equality also provides math context for identifiers such as velocity or xy.
const equationSide = String.raw`[+-]?${namedAtom}(?:[ \t]*[+*/×÷^−-][ \t]*[+-]?${namedAtom})*`
const namedEquation = new RegExp(
  String.raw`(?<![\p{L}\p{N}_${mathGroup}])${equationSide}(?:[ \t]*[=≤≥≠][ \t]*${equationSide})+(?![\p{L}\p{N}_${mathGroup}])`,
  'gu',
)
const bareMath = new RegExp(
  String.raw`(?<![\p{L}\p{N}_${mathGroup}])[+-]?${mathAtom}(?:[ \t]*${mathOperator}[ \t]*[+-]?${mathAtom})+(?![\p{L}\p{N}_${mathGroup}])(?:[ \t]*${mathOperator})?`,
  'gu',
)
const incompleteMath = new RegExp(String.raw`(?<![\p{L}\p{N}_])${mathAtom}[ \t]*${mathOperator}(?=[ \t]*(?:\r?\n|$))`, 'gu')
const singleVariable = /(?<![\p{L}\p{N}_])(?:[B-HJ-Zb-z]|\p{Script=Greek})(?![\p{L}\p{N}_])/gu
// A/a and I also occur in ordinary English. Protect them only with an explicit mathematical cue.
const namedVariable = /(\b(?:let|set|take|define|denote|assume|choose|write|substitute|solve for)\s+)([aAiI])(?=\s+(?:be|is|as|into|equals|denotes|represents)\b)/gi

function hide(text: string): string {
  return '\0'.repeat(text.length)
}

/** Mark balanced groups and attached function calls as single operands. */
function markMathGroups(text: string): string {
  let depth = 0
  let start = 0
  let opening = 0
  let offset = 0
  let marked = ''
  function mark(end: number) {
    const body = text.slice(opening + 1, depth === 0 ? end - 1 : end)
    const mathCharacters = /^[\p{L}\p{N} \t_.,()+*/=^<>×÷−≤≥≠-]*$/u
    // A parenthesized aside with consecutive words is prose.
    if (!mathCharacters.test(body) || /\p{L}{2,}[ \t]+\p{L}|\p{L}[ \t]+\p{L}{2,}/u.test(body)) return
    let before = start - 1
    while (before >= 0 && /[ \t]/.test(text[before])) before--
    let after = end
    while (after < text.length && /[ \t]/.test(text[after])) after++
    const operator = /[+\-*/=^<>×÷−≤≥≠]/
    if (start === opening && !operator.test(body + (text[before] ?? '') + (text[after] ?? ''))) return
    marked += text.slice(offset, start) + mathGroup.repeat(end - start)
    offset = end
  }
  for (const match of text.matchAll(/(?<![\p{L}\p{N}_])[\p{L}][\p{L}\p{N}_]*['′]*\(|[()\r\n\0]/gu)) {
    const index = match.index!
    if (match[0].endsWith('(')) {
      if (!depth) {
        start = index
        opening = index + match[0].length - 1
      }
      depth++
    } else if (match[0] === ')') {
      if (depth && --depth === 0) mark(index + 1)
    } else if (depth) {
      mark(index)
      depth = 0
    }
  }
  if (depth) mark(text.length)
  return marked + text.slice(offset)
}

function protectBareMath(text: string): string {
  return markMathGroups(text)
    .replace(namedEquation, hide)
    .replace(bareMath, hide)
    .replace(incompleteMath, hide)
    .replace(/\u0001+/g, hide)
    .replace(namedVariable, (_, cue: string, variable: string) => cue + hide(variable))
    .replace(singleVariable, hide)
}

/** Scan prose ranges without rewriting any protected source character. */
export function reasoningBatches(source: string, done: boolean, limit: number): TranslationBatch[] {
  const protectedRanges = protectedStreamingRanges(source)
  limit = Math.max(2, limit)
  let safe = ''
  let offset = 0
  for (const range of protectedRanges) {
    safe += source.slice(offset, range.start) + hide(source.slice(range.start, range.end))
    offset = range.end
  }
  safe = protectBareMath((safe + source.slice(offset)).replace(extraProtected, hide).replace(markdownPrefix, hide))
  // Paragraph boundaries inside math and code never appear in this masked string.
  const ends = [...safe.matchAll(/\r?\n[ \t]*\r?\n/g)].map(m => m.index! + m[0].length)
  const blocks: Span[] = []
  let start = 0
  function finishBlock(end: number) {
    if (end > start) blocks.push({ start, end })
    start = end
  }
  for (const end of [...new Set([...ends, source.length])]) {
    const base = start
    for (const match of safe.slice(start, end).matchAll(sentenceEnd)) {
      const point = base + match.index! + 1
      // Preserve common abbreviations, decimal points and enumerated steps.
      if (point - start >= 480 && !/(?:(?:\b(?:e\.g|i\.e|etc|vs|mr|dr))|\b[A-Za-z0-9])\.$/i.test(safe.slice(start, point))) {
        finishBlock(point)
      }
    }
    if (end !== source.length || done || ends.includes(end)) finishBlock(end)
  }
  const partsByBlock: TranslationPart[][] = []
  for (const block of blocks) {
    const plain = safe.slice(block.start, block.end)
    const parts: TranslationPart[] = []
    for (const match of plain.matchAll(/[^\0\r\n*_`~[\]<>\\#$|]+/g)) {
      // Leading punctuation after a protected span belongs to the original sentence.
      const text = match[0].trim().replace(/^[,;:][ \t]*/, '')
      if (!latinProse.test(text) || /^[A-Z]{2,4}$/.test(text)) continue
      const absolute = block.start + match.index! + match[0].indexOf(text)
      let within = 0
      while (within < text.length) {
        let end = Math.min(within + limit, text.length)
        if (end < text.length) {
          const space = text.lastIndexOf(' ', end)
          if (space > within) end = space
          else if (/[\uD800-\uDBFF]/.test(text[end - 1])) end--
        }
        const raw = text.slice(within, end)
        const trimmed = raw.trim()
        if (trimmed) {
          const left = absolute + within + raw.indexOf(trimmed)
          parts.push({ start: left, end: left + trimmed.length, text: trimmed })
        }
        within = end
      }
    }
    partsByBlock.push(parts)
  }

  const result: TranslationBatch[] = []
  const occurrences = new Map<string, number>()
  for (const parts of partsByBlock) {
    let group: TranslationPart[] = []
    let size = 0
    function flush() {
      if (!group.length) return
      const signature = JSON.stringify(group.map(part => part.text))
      const count = occurrences.get(signature) ?? 0
      occurrences.set(signature, count + 1)
      result.push({ key: signature + ':' + count, parts: group })
      group = []
      size = 0
    }
    for (const part of parts) {
      if (size + part.text.length > limit || group.length >= 32) flush()
      group.push(part)
      size += part.text.length
    }
    flush()
  }
  return result
}

/** Service output is plain text. Preserve the model's Markdown and math delimiters. */
export function translatedReasoning(source: string, batches: TranslationBatch[], results: ReadonlyMap<string, string[]>): string {
  let output = ''
  let start = 0
  for (const batch of batches) {
    const translated = results.get(batch.key)
    if (!translated) continue
    batch.parts.forEach((part, i) => {
      const safe = translated[i].trim().replace(/\s*[\r\n]+\s*/g, ' ').replace(/([\\`*_{}\[\]<>#$|~])/g, '\\$1')
      output += source.slice(start, part.start) + safe
      start = part.end
    })
  }
  return output + source.slice(start)
}
