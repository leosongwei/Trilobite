/**
 * A WI description embeds its attached images with a markdown snippet:
 * `![image 1](/tmp/<hash>.<ext>)`, where the file is staged into the session's
 * `/tmp` when the scheduler dispatches the WI.
 *
 * Which images a WI has is stored structurally (the `wi_files` table in
 * `wbs.db`), never inferred from the description text -- a description may
 * quote markdown image syntax as an example, and the description itself is
 * always shown as plain text. This helper only edits text against a filename
 * that is already known to be attached: removing its snippet when the image is
 * detached. The caption is free text (the user may rename it), so only the
 * path is matched.
 */

function escapeRegExp(text: string): string {
  return text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

/** Remove the snippets pointing at *filenames*, whatever captions they carry. */
export function stripImageSnippets(text: string, filenames: Iterable<string>): string {
  const names = Array.from(filenames, escapeRegExp)
  if (!text || !names.length) return text || ''
  // The trailing newline goes with the snippet so a snippet on its own line
  // does not leave a blank line behind.
  const pattern = new RegExp(`!\\[[^\\]]*\\]\\(/tmp/(?:${names.join('|')})\\)\\n?`, 'g')
  return text.replace(pattern, '').replace(/\s+$/, '')
}
