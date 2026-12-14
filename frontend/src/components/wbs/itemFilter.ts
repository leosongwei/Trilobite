/** One condition of the WorkItems filter bar; shared by the view and the pickers. */
export type FilterType = 'name' | 'status' | 'role' | 'project'

export interface Filter {
  type: FilterType
  value: string
  /** Keep the items that do *not* match ("status ≠ CLS" = not done yet). */
  negate: boolean
}

export const STATUSES = ['ASN', 'WRK', 'CLS', 'CAN'] as const

export const FILTER_TYPES: FilterType[] = ['name', 'status', 'role', 'project']

export const FILTER_LABELS: Record<FilterType, string> = {
  name: 'name contains',
  status: 'status',
  role: 'role',
  project: 'project',
}

/** Does `item` satisfy every condition? Multiple conditions are ANDed. */
export function matchesFilters(
  item: { name: string; status: string; role: string | null; project_id: string | null; project_name?: string | null },
  filters: Filter[],
): boolean {
  for (const f of filters) {
    const value = f.value.trim()
    if (!value) continue
    const lower = value.toLowerCase()
    let hit: boolean
    switch (f.type) {
      case 'name':
        hit = item.name.toLowerCase().includes(lower)
        break
      case 'status':
        hit = item.status === value.toUpperCase()
        break
      case 'role':
        hit = (item.role ?? '').toLowerCase() === lower
        break
      case 'project':
        hit = item.project_id === value || (item.project_name ?? '').toLowerCase() === lower
        break
      default:
        hit = true
    }
    if (f.negate ? hit : !hit) return false
  }
  return true
}

/** Chip text: `status ≠ CLS`, `name does not contain abc`, … */
export function filterLabel(f: Filter, projectName?: (id: string) => string | undefined): string {
  let value = f.value
  if (f.type === 'project') value = projectName?.(f.value) ?? f.value
  if (!f.negate) return `${FILTER_LABELS[f.type]} ${value}`
  return f.type === 'name' ? `name does not contain ${value}` : `${FILTER_LABELS[f.type]} ≠ ${value}`
}
