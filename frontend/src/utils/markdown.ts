import { marked, Tokenizer, type Renderer } from 'marked'

/** Rewrites a markdown image target; `null` keeps the one that was written. */
export type ImageSrcResolver = (src: string) => string | null

export interface MarkdownOptions {
  /**
   * Resolves image targets that mean nothing to the browser (`/tmp/chart.png`
   * or `docs/chart.png` in a reply, `/tmp/<hash>.png` in a WI description) to a
   * URL the page can load. Without it, targets are rendered as written.
   */
  imageSrc?: ImageSrcResolver
}

// Code and inline code get a language class / escaping; an optional resolver
// rewrites image targets.
function buildRenderer(imageSrc?: ImageSrcResolver): Renderer<string, string> {
  const renderer = new marked.Renderer<string, string>()

  renderer.code = ({ text, lang }) => {
    const langClass = lang ? ` class="language-${lang}"` : ''
    return `<pre><code${langClass}>${escapeHtml(text)}</code></pre>\n`
  }

  renderer.codespan = ({ text }) => `<code>${escapeHtml(text)}</code>`

  if (imageSrc) {
    const fallback = renderer.image
    renderer.image = (token) => {
      const src = imageSrc(token.href)
      if (src === null) return fallback.call(renderer, token)
      const title = token.title ? ` title="${escapeHtml(token.title)}"` : ''
      return `<img src="${escapeHtml(src)}" alt="${escapeHtml(token.text || '')}"${title}>`
    }
  }
  return renderer
}

function escapeHtml(text: string): string {
  return text
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
}

marked.setOptions({
  renderer: buildRenderer(),
  breaks: true,
  gfm: true,
})

// GFM also lets a lone `~` delimit strikethrough, so ordinary prose with the
// tilde used as `~` in ranges or paths ("3~5 个……1~2 秒", "在~/.config 和
// ~/dev 下") gets struck through from one `~` to the next, spanning a long
// stretch of text. Only `~~` opens strikethrough here; a lone `~` stays text.
marked.use({
  tokenizer: {
    del(src, maskedSrc, prevChar = '') {
      if (!src.startsWith('~~')) return undefined
      return Tokenizer.prototype.del.call(this, src, maskedSrc, prevChar)
    },
  },
})

// LaTeX protection: replace math blocks with placeholders before markdown,
// then restore them after. This prevents marked from mangling LaTeX.
let mathBlocks: string[] = []

// Code fences and inline code spans are excluded from math protection: `$`
// inside code is literal, and MathJax skips <pre>/<code> natively, so a
// mangled \(...\) there would be displayed verbatim.
const CODE_RE = /(`{3,})[^\n`]*\n[\s\S]*?\n\1[ \t]*|`{2,}[^`\n]*`{2,}|`[^`\n]*`/g

function protectMathIn(text: string): string {
  // Block math: $$...$$
  text = text.replace(/\$\$([\s\S]*?)\$\$/g, (_: string, math: string) => {
    mathBlocks.push(`\\[${math.trim()}\\]`)
    return `@@MATHBLOCK${mathBlocks.length - 1}@@`
  })
  // Inline math: $...$ (but not $$)
  text = text.replace(/(?<!\$)\$(?!\$)([^\$\n]+?)\$(?!\$)/g, (_: string, math: string) => {
    mathBlocks.push(`\\(${math.trim()}\\)`)
    return `@@MATHBLOCK${mathBlocks.length - 1}@@`
  })
  return text
}

function protectLatex(text: string): string {
  mathBlocks = []
  let out = ''
  let last = 0
  for (const m of text.matchAll(CODE_RE)) {
    out += protectMathIn(text.slice(last, m.index))
    out += m[0] // code region: $ stays literal
    last = m.index + m[0].length
  }
  return out + protectMathIn(text.slice(last))
}

function restoreLatex(html: string): string {
  for (let i = 0; i < mathBlocks.length; i++) {
    html = html.replace(`@@MATHBLOCK${i}@@`, mathBlocks[i])
  }
  return html
}

export function renderMarkdown(text: string, options: MarkdownOptions = {}): string {
  if (!text) return ''
  const protected_ = protectLatex(text)
  // A per-call renderer only when a resolver is given: the shared one in
  // marked's options stays in place for every other call.
  const renderer = options.imageSrc ? buildRenderer(options.imageSrc) : undefined
  let html = marked.parse(protected_, renderer ? { renderer } : null) as string
  html = restoreLatex(html)
  return html
}
