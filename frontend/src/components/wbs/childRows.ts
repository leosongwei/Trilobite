/** Draft rows for the child-task table, shared by every creation path. */
export interface ChildRow {
  name: string
  description: string
  role: string
  seq: string
  review: boolean
}

/**
 * Draft rows -> the `items` payload the create / append endpoints take.
 * Both the create dialog and the detail drawer go through this, so a child
 * typed in either place produces the same WI.
 */
export function childRowsToItems(rows: ChildRow[]): Record<string, unknown>[] {
  return rows.map((row) => ({
    name: row.name.trim(),
    description: row.description.trim(),
    // An empty role means "a human does it"; the backend defaults it too, but
    // spelling it out here keeps the two entry points identical.
    role: row.role.trim() || 'user',
    seq: row.seq.trim() ? Number(row.seq) : null,
    review: row.review,
  }))
}

/** A fresh, empty row. */
export function emptyChildRow(): ChildRow {
  return { name: '', description: '', role: '', seq: '', review: false }
}
