/**
 * The markdown image snippets a WI description embeds:
 * `![caption](/tmp/<hash>.<ext>)`. The file lives in the server's central
 * `wi_files` directory and is staged into the session's `/tmp` when the
 * scheduler dispatches the WI; the caption is free text (the user may rename
 * it), so only the path identifies the image.
 */
export interface DescriptionImage {
  caption: string
  filename: string
}

/** Global form; `String.matchAll` clones it, so sharing is safe. */
export const DESCRIPTION_IMAGE_RE = /!\[([^\]]*)\]\(\/tmp\/([A-Za-z0-9][A-Za-z0-9._-]*)\)/g

/** The images a description references, in order, without duplicates. */
export function parseDescriptionImages(text: string): DescriptionImage[] {
  const out: DescriptionImage[] = []
  const seen = new Set<string>()
  for (const match of (text || '').matchAll(DESCRIPTION_IMAGE_RE)) {
    const filename = match[2]
    if (seen.has(filename)) continue
    seen.add(filename)
    out.push({ caption: match[1], filename })
  }
  return out
}

/** The description with the image snippets removed (what the view shows). */
export function stripDescriptionImages(text: string): string {
  return (text || '')
    .replace(DESCRIPTION_IMAGE_RE, '')
    .replace(/\n{3,}/g, '\n\n')
    .replace(/\s+$/, '')
}
