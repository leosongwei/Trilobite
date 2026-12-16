/**
 * A WI description embeds its attached images with a markdown snippet:
 * `![image 1](/tmp/<hash>.<ext>)` -- the file is staged into the session's
 * `/tmp` under that name when the scheduler dispatches the WI.
 *
 * Which images a WI has is stored structurally (the `wi_files` table in
 * `wbs.db`), never inferred from the description text -- a description may
 * quote markdown image syntax as an example. These helpers only work against
 * filenames that are already known to be attached: the editor drops a
 * snippet's text when the image is detached, and the read-only view shows the
 * picture where the snippet sits. The caption is free text (the user may
 * rename it), so only the path is matched.
 */

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

/**
 * Regex source matching an attached image's snippet, capturing the caption and
 * the file name; `null` when nothing is attached.
 */
function snippetSource(filenames: Iterable<string>): string | null {
  const names = Array.from(filenames, escapeRegExp)
  if (!names.length) return null
  return `!\\[([^\\]]*)\\]\\(/tmp/(${names.join('|')})\\)`
}

/** Remove the snippets pointing at *filenames*, whatever captions they carry. */
export function stripImageSnippets(text: string, filenames: Iterable<string>): string {
  const source = snippetSource(filenames)
  if (!text || !source) return text || ''
  // The trailing newline goes with the snippet so a snippet on its own line
  // does not leave a blank line behind.
  return text.replace(new RegExp(`${source}\\n?`, 'g'), '').replace(/\s+$/, '')
}

/** One piece of a description: plain text, or an attached image's picture. */
export type DescriptionSegment =
  | { kind: 'text'; text: string }
  | { kind: 'image'; filename: string; caption: string }

/**
 * Split a description around the snippets of its attached images, in order.
 * The read-only view renders an image segment as the picture and keeps
 * everything else as text -- a snippet naming a file that is not attached
 * stays text, so a quoted example is never shown as a broken image.
 */
export function splitImageSnippets(
  text: string,
  filenames: Iterable<string>,
): DescriptionSegment[] {
  const source = snippetSource(filenames)
  if (!text) return []
  if (!source) return [{ kind: 'text', text }]
  const segments: DescriptionSegment[] = []
  let last = 0
  for (const match of text.matchAll(new RegExp(source, 'g'))) {
    const start = match.index ?? 0
    if (start > last) segments.push({ kind: 'text', text: text.slice(last, start) })
    segments.push({ kind: 'image', filename: match[2], caption: match[1] })
    last = start + match[0].length
  }
  if (last < text.length) segments.push({ kind: 'text', text: text.slice(last) })
  return segments
}
