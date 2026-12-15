/** One condition of the WorkItems filter bar; shared by the view and the pickers. */
export type FilterType = 'name' | 'status' | 'role' | 'project' | 'activity'

export interface Filter {
  type: FilterType
  value: string
  /** Keep the items that do *not* match ("status ≠ CLS" = not done yet). */
  negate: boolean
}

export const STATUSES = ['ASN', 'WRK', 'CLS', 'CAN'] as const

export const FILTER_TYPES: FilterType[] = ['name', 'status', 'role', 'project', 'activity']

export const FILTER_LABELS: Record<FilterType, string> = {
  name: 'name contains',
  status: 'status',
  role: 'role',
  project: 'project',
  activity: 'last activity',
}

/** Units of the "last activity" duration; the value is stored as `<number><unit>` ("30m"). */
export const ACTIVITY_UNITS = [
  { value: 'm', label: 'minutes', ms: 60_000 },
  { value: 'h', label: 'hours', ms: 3_600_000 },
  { value: 'd', label: 'days', ms: 86_400_000 },
] as const

export type ActivityUnit = (typeof ACTIVITY_UNITS)[number]['value']

/** `"30m"` -> 1800000; `null` when the value is not a positive `<number><unit>` duration. */
export function parseActivityDuration(value: string): number | null {
  const m = /^(\d+(?:\.\d+)?)\s*([mhd])$/i.exec(value.trim())
  if (!m) return null
  const amount = Number(m[1])
  const unit = ACTIVITY_UNITS.find((u) => u.value === m[2].toLowerCase())
  if (!unit || !(amount > 0)) return null
  return amount * unit.ms
}

/** Does `item` satisfy every condition? Multiple conditions are ANDed. */
export function matchesFilters(
  item: {
    name: string
    status: string
    role: string | null
    project_id: string | null
    project_name?: string | null
    updated_at?: number | null
  },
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
      case 'activity': {
        const ms = parseActivityDuration(value)
        if (ms === null) continue
        // `updated_at` is epoch seconds (like every WBS timestamp).
        hit = !!item.updated_at && Date.now() - item.updated_at * 1000 < ms
        break
      }
      default:
        hit = true
    }
    if (f.negate ? hit : !hit) return false
  }
  return true
}

/** Chip text: `status ≠ CLS`, `name does not contain abc`, `last activity < 30m`, … */
export function filterLabel(f: Filter, projectName?: (id: string) => string | undefined): string {
  let value = f.value
  if (f.type === 'project') value = projectName?.(f.value) ?? f.value
  if (f.type === 'activity') return `${FILTER_LABELS.activity} ${f.negate ? '>' : '<'} ${value}`
  if (!f.negate) return `${FILTER_LABELS[f.type]} ${value}`
  return f.type === 'name' ? `name does not contain ${value}` : `${FILTER_LABELS[f.type]} ≠ ${value}`
}
