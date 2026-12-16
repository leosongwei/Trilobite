<template>
  <div class="drawer-overlay" @click.self="emit('close')">
    <aside class="drawer" :style="{ width: `${width}px` }">
      <div class="drawer-grip" title="Drag to resize" @pointerdown="startResize"></div>
      <header class="drawer-head">
        <div class="head-title">
          <button
            v-if="parentWi"
            class="hbtn head-up"
            :title="`Go to parent WI ${formatWi(parentWi)}`"
            @click="emit('select', parentWi)"
          >
            <span class="ms ms-up"></span>
          </button>
          <span class="head-wi mono">{{ wi?.display }}</span>
          <span class="head-sep">·</span>
          <span
            class="head-name"
            :title="wi ? `${wi.name} (double-click to edit)` : ''"
            @dblclick="startEdit"
          >{{ wi?.name }}</span>
        </div>
        <WbsStatusBadge
          v-if="wi"
          :status="wi.status"
          :review-result="wi.review_result"
          :attention="wi.attention"
        />
        <div class="head-actions">
          <button class="hbtn" :disabled="busy || !detail" title="Edit name/description" @click="startEdit">
            <span class="ms ms-edit-square"></span>
          </button>
          <button
            class="hbtn danger"
            :disabled="busy || !detail || hasRunning"
            :title="hasRunning ? 'The subtree has running tasks; cancel them or wait for them to finish' : 'Recursively delete the whole subtree (including completed items)'"
            @click="removeItem"
          >
            Delete
          </button>
          <button class="hbtn" title="Close" @click="emit('close')"><span class="ms ms-close"></span></button>
        </div>
      </header>

      <div v-if="error" class="drawer-error">{{ error }}</div>
      <div v-if="!detail" class="drawer-empty">loading&#8230;</div>
      <div v-else class="drawer-body">
        <!-- fields -->
        <section class="block">
          <div class="fields">
            <div class="field"><label>Role</label><span>{{ detail.role || '-' }}</span></div>
            <div class="field">
              <label>Seq</label>
              <input
                v-if="editingField === 'seq'"
                ref="fieldEditor"
                v-model="draft"
                class="edit-input tiny"
                type="number"
                min="1"
                @keydown.enter.prevent="commitField"
                @keydown.esc.prevent="cancelField"
                @blur="commitField"
              />
              <span
                v-else
                class="mono"
                :class="{ 'field-edit': canEditSeq }"
                :title="seqTitle"
                @dblclick="canEditSeq && startField('seq', String(detail.sequence_num))"
              >{{ detail.sequence_num ?? '-' }}</span>
            </div>
            <div class="field">
              <label>Project</label>
              <select
                v-if="editingField === 'project'"
                ref="fieldEditor"
                v-model="draft"
                class="edit-input"
                @change="commitField"
                @keydown.esc.prevent="cancelField"
                @blur="cancelField"
              >
                <option value="" disabled>Select project</option>
                <option v-for="p in state.wbs.projects" :key="p.id" :value="p.id">{{ p.name }}</option>
              </select>
              <span
                v-else
                :class="{ 'field-edit': canEditProject }"
                :title="canEditProject ? 'Double-click to move the tree to another project' : ''"
                @dblclick="canEditProject && startField('project', detail.project_id ?? '')"
              >{{ detail.project_name || '-' }}</span>
            </div>
            <div class="field"><label>Created</label><span class="mono">{{ fmtTime(detail.create_time) }}</span></div>
            <div class="field"><label>Started</label><span class="mono">{{ fmtTime(detail.start_time) }}</span></div>
            <div class="field"><label>Complete</label><span class="mono">{{ fmtTime(detail.complete_time) }}</span></div>
            <div class="field"><label>Attempts</label><span class="mono">{{ detail.attempts }}</span></div>
            <div class="field">
              <label>Iterations</label><span class="mono">{{ detail.iteration }}</span>
            </div>
            <div class="field">
              <label>From WI</label>
              <span>
                <button v-if="detail.iteration_of" class="link" @click="emit('select', detail.iteration_of!)">
                  {{ formatWi(detail.iteration_of) }}
                </button>
                <span v-else>-</span>
              </span>
            </div>
            <div class="field">
              <label>Session</label>
              <span>
                <button
                  v-if="detail.session?.state === 'created'"
                  class="link"
                  :title="`Jump to session ${detail.session.session_id}`"
                  @click="emit('openSession', detail.session.session_id!)"
                >created</button>
                <span
                  v-else-if="detail.session?.state === 'removed'"
                  class="session-gone"
                  :title="`Session ${detail.session.session_id} was deleted`"
                >removed</span>
                <span v-else>none</span>
              </span>
            </div>
            <div class="field"><label>Atomic</label><span>{{ detail.is_atomic ? 'Yes' : 'No' }}</span></div>
            <div class="field">
              <label>Review WI</label>
              <select
                v-if="editingField === 'review'"
                ref="fieldEditor"
                v-model="draft"
                class="edit-input"
                @change="commitField"
                @keydown.esc.prevent="cancelField"
                @blur="cancelField"
              >
                <option value="yes">Yes</option>
                <option value="no">No</option>
              </select>
              <span
                v-else
                :class="{ 'field-edit': canEditReview }"
                :title="canEditReview ? 'Double-click to make this a review WI (or a plain task)' : ''"
                @dblclick="canEditReview && startField('review', detail.is_review_wi ? 'yes' : 'no')"
              >{{ detail.is_review_wi ? `Yes${detail.review_result ? ` (${detail.review_result})` : ''}` : 'No' }}</span>
            </div>
          </div>
          <div v-if="detail.last_error" class="last-error">{{ detail.last_error }}</div>
        </section>

        <!-- title / description: the labels stay put in both modes, and one
             double-click turns both values into inputs -->
        <section class="block">
          <div class="prose-row">
            <span class="prose-label">Title:</span>
            <input
              v-if="editing"
              ref="nameInput"
              v-model="form.name"
              class="edit-input"
              maxlength="200"
              placeholder="Title"
              @keydown.esc.prevent="editing = false"
            />
            <span
              v-else
              class="prose-title editable"
              title="Double-click to edit"
              @dblclick="startEdit"
            >{{ detail.name }}</span>
          </div>
          <div class="prose-row">
            <span class="prose-label">Description:</span>
          </div>
          <template v-if="editing">
            <WbsDescriptionEditor
              v-model="form.description"
              v-model:images="form.images"
              :rows="4"
              placeholder="Description"
            />
            <!-- Name and description are always editable; role is structure,
                 which only a pending item may change. -->
            <div v-if="canEditRole" class="edit-row">
              <input v-model="form.role" class="edit-input small" placeholder="Role" />
            </div>
            <div class="edit-row actions">
              <button class="act primary" :disabled="busy" @click="saveEdit">Save</button>
              <button class="act" :disabled="busy" @click="editing = false">Cancel</button>
            </div>
          </template>
          <template v-else>
            <!-- Read-only: the description is text, with each attached
                 image's snippet shown as the picture it points at. The editor
                 keeps the snippet itself as text. -->
            <div
              class="description editable"
              title="Double-click to edit"
              @dblclick="startEdit"
            >
              <template v-for="(seg, idx) in descriptionSegments" :key="idx">
                <img
                  v-if="seg.kind === 'image'"
                  class="description-img"
                  :src="wbsFileUrl(seg.filename)"
                  :alt="seg.caption"
                  :title="seg.caption || seg.filename"
                  @click.stop="viewLightbox = wbsFileUrl(seg.filename)"
                  @dblclick.stop
                />
                <template v-else>{{ seg.text }}</template>
              </template>
              <span v-if="!detail.description" class="block-hint">(no description)</span>
            </div>
            <div v-if="detailImages.length" class="description-images">
              <button
                v-for="img in detailImages"
                :key="img.filename"
                class="description-image"
                :title="`${img.filename} — click to enlarge`"
                @click="viewLightbox = wbsFileUrl(img.filename)"
              >
                <img :src="wbsFileUrl(img.filename)" :alt="img.name" />
                <span class="description-image-name">{{ img.name || img.filename }}</span>
              </button>
            </div>
          </template>
        </section>

        <!-- prerequisites: a DAG on top of the tree -->
        <section class="block">
          <div class="block-head">
            <span class="block-title">Prerequisites</span>
            <span v-if="pendingDeps.length" class="block-hint">
              Waiting for {{ pendingDeps.map((d) => `WI${String(d).padStart(5, '0')}`).join(', ') }} to complete
            </span>
          </div>
          <WbsDepEditor
            :key="detail.wi_number"
            :model-value="detail.depends_on ?? []"
            :items="state.wbs.items"
            :self="detail.wi_number"
            :busy="busy"
            save-label="Save prerequisites"
            @save="saveDeps"
          />
        </section>

        <!-- actions -->
        <section v-if="hasActions" class="block">
          <div class="block-head"><span class="block-title">Actions</span></div>
          <div class="action-row">
            <template v-if="isUserTodo">
              <template v-if="detail.is_review_wi">
                <button class="act primary" :disabled="busy" @click="approve">Approve</button>
                <button class="act danger" :disabled="busy" @click="reject">Reject</button>
              </template>
              <template v-else>
                <button class="act primary" :disabled="busy" @click="complete">Complete</button>
              </template>
            </template>
            <!-- Soft cancel lives here for every non-terminal item (the header
                 used to carry a second, easily confused × for it). -->
            <button
              v-if="detail.status !== 'CAN' && detail.status !== 'CLS'"
              class="act"
              :disabled="busy"
              @click="cancelItem"
            >
              Cancel
            </button>
            <button v-if="detail.attention" class="act" :disabled="busy" @click="retry">Retry</button>
            <button
              v-if="detail.status === 'WRK' || detail.status === 'ASN'"
              class="act"
              :disabled="busy"
              @click="forceComplete"
            >
              Force complete
            </button>
            <button
              v-if="detail.status !== 'CAN' && detail.status !== 'CLS'"
              class="act danger"
              :disabled="busy"
              @click="forceCancel"
            >
              Force cancel
            </button>
          </div>
        </section>

        <!-- children: same editor as the create dialog, existing items inline -->
        <section class="block">
          <WbsChildTable
            v-model="newChildren"
            :existing="detail.children ?? []"
            :busy="busy"
            :title="`Subtasks ${(detail.children ?? []).length + newChildren.length}`"
            save-label="Save"
            detailed-label="Add subtask (detailed)"
            @select="emit('select', $event)"
            @open-session="emit('openSession', $event)"
            @move="startMove"
            @save="saveChildren"
            @add-detailed="emit('addDetailed', detail.wi_number)"
          />
          <div v-if="moving" class="move-bar">
            <span>Move <span class="mono">{{ formatWi(moving) }}</span> to</span>
            <div class="move-picker">
              <input
                ref="moveInput"
                class="move-input"
                :value="moveQuery"
                placeholder="Search WI number or name"
                @input="onMoveInput"
                @keydown.esc="cancelMove"
              />
              <div v-if="moveResults.length" class="move-results">
                <button
                  v-for="t in moveResults"
                  :key="t.wi_number"
                  class="move-row"
                  :title="t.name"
                  @mousedown.prevent="pickMoveTarget(t)"
                >
                  <span class="mono move-wi">{{ t.display }}</span>
                  <span class="move-name">{{ t.name }}</span>
                  <WbsStatusBadge
                    :status="t.status"
                    :review-result="t.review_result"
                    :attention="t.attention"
                  />
                </button>
              </div>
              <div v-else-if="moveQuery.trim() && !moveSearching" class="move-empty">
                No matching WorkItem
              </div>
            </div>
            <span v-if="movePicked" class="move-picked">{{ movePicked.display }} {{ movePicked.name }}</span>
            <button class="act primary" :disabled="busy || !moveTarget" @click="confirmMove">Confirm</button>
            <button class="act" @click="cancelMove">Cancel</button>
          </div>
        </section>

        <!-- notes -->
        <section class="block">
          <div class="block-head">
            <span class="block-title">Notes</span>
            <span class="block-hint">{{ sortedNotes.length }} notes</span>
          </div>
          <div class="notes">
            <div v-if="!sortedNotes.length" class="block-hint">No notes yet</div>
            <div v-for="note in sortedNotes" :key="note.id" class="note">
              <div class="note-meta">
                <span class="note-author" :class="{ user: note.author === 'user' }">
                  {{ note.author === 'user' ? 'you' : note.author }}
                </span>
                <span class="note-kind">{{ note.kind }}</span>
                <span class="note-time mono">{{ fmtTime(note.created_at) }}</span>
              </div>
              <div class="note-text">{{ note.text }}</div>
            </div>
          </div>
          <div class="note-add">
            <textarea
              v-model="comment"
              class="edit-area"
              rows="2"
              maxlength="2000"
              placeholder="Add a comment (does not change WI status; role sessions read it)"
            ></textarea>
            <button class="act primary" :disabled="busy || !comment.trim()" @click="addComment">Comment</button>
          </div>
        </section>

        <!-- lineage -->
        <section v-if="detail.iteration > 0 && (detail.lineage ?? []).length" class="block">
          <div class="block-head"><span class="block-title">Iteration history</span></div>
          <div class="lineage">
            <template v-for="(node, i) in lineageNodes" :key="node.wi_number">
              <span v-if="i > 0" class="lineage-arrow">→</span>
              <button class="link lineage-node" :class="{ current: node.wi_number === detail.wi_number }" @click="emit('select', node.wi_number)">
                {{ node.display }}
                <span v-if="node.iteration > 0" class="mono">-iter {{ node.iteration }}</span>
              </button>
            </template>
          </div>
        </section>
      </div>
    </aside>
    <WbsLightbox :src="viewLightbox" @close="viewLightbox = null" />
  </div>
</template>

<script setup lang="ts">
import { computed, nextTick, reactive, ref, watch } from 'vue'
import type { WbsImage, WbsItem, WbsPickItem } from '../../types'
import type { WbsUpdateBody } from '../../api'
import { wbsFileUrl } from '../../api'
import { useStore } from '../../store'
import WbsStatusBadge from './WbsStatusBadge.vue'
import WbsChildTable from './WbsChildTable.vue'
import WbsDepEditor from './WbsDepEditor.vue'
import WbsDescriptionEditor from './WbsDescriptionEditor.vue'
import WbsLightbox from './WbsLightbox.vue'
import type { ChildRow } from './childRows'
import { splitImageSnippets } from './descriptionImages'

const props = defineProps<{ wi: WbsItem | null }>()

const emit = defineEmits<{
  close: []
  changed: []
  openSession: [sessionId: string]
  select: [wi: number]
  /** Ask the view to open the full create dialog under this WI. */
  addDetailed: [wi: number]
}>()

const {
  state,
  loadWbsItem,
  searchWbsItems,
  patchWbsItem,
  moveWbsItem,
  closeWbsItem,
  cancelWbsItem,
  reviewWbsItem,
  retryWbsItem,
  commentWbsItem,
  saveWbsChildren,
  deleteWbsItem,
} = useStore()

const detail = ref<WbsItem | null>(null)
const busy = ref(false)
const error = ref('')
const editing = ref(false)
/** Which field of the fields grid is inline-edited right now, and its draft. */
const editingField = ref<'seq' | 'project' | 'review' | null>(null)
const draft = ref('')
const fieldEditor = ref<HTMLInputElement | HTMLSelectElement | null>(null)
const comment = ref('')
const moving = ref<number | null>(null)
const WIDTH_KEY = 'trilobite.wbs.drawer-width'
const MIN_WIDTH = 460
const width = ref(loadWidth())
/** Children being typed into the table; they become WIs on Add. */
const newChildren = ref<ChildRow[]>([])
/** Move target picked from the search hits; 0 = nothing picked yet. */
const moveTarget = ref(0)
const moveQuery = ref('')
const moveResults = ref<WbsPickItem[]>([])
const movePicked = ref<WbsPickItem | null>(null)
const moveSearching = ref(false)
const moveInput = ref<HTMLInputElement | null>(null)

const form = reactive({ name: '', description: '', images: [] as WbsImage[], role: '' })
const nameInput = ref<HTMLInputElement | null>(null)
/** Attached images (from the item, not parsed out of the description). */
const detailImages = computed(() => detail.value?.images ?? [])
/** The description as text with its attached images' pictures in place. */
const descriptionSegments = computed(() =>
  splitImageSnippets(
    detail.value?.description ?? '',
    detailImages.value.map((img) => img.filename),
  ),
)
const viewLightbox = ref<string | null>(null)

function loadWidth(): number {
  const raw = Number(localStorage.getItem(WIDTH_KEY))
  return Number.isFinite(raw) && raw >= MIN_WIDTH ? raw : 640
}

/** Drag the left edge: the drawer is right-aligned, so leftward drag widens it. */
function startResize(event: PointerEvent) {
  if (event.button !== 0) return
  event.preventDefault()
  const startX = event.clientX
  const startWidth = width.value
  const max = () => Math.min(window.innerWidth - 80, 1600)

  const onMove = (e: PointerEvent) => {
    const next = Math.round(startWidth + (startX - e.clientX))
    width.value = Math.max(MIN_WIDTH, Math.min(max(), next))
  }
  const onUp = () => {
    window.removeEventListener('pointermove', onMove)
    window.removeEventListener('pointerup', onUp)
    localStorage.setItem(WIDTH_KEY, String(width.value))
  }
  window.addEventListener('pointermove', onMove)
  window.addEventListener('pointerup', onUp)
}

function msg(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}

function formatWi(n: number): string {
  return `WI${String(n).padStart(5, '0')}`
}

function pad(n: number): string {
  return String(n).padStart(2, '0')
}

function fmtTime(ts: number | null | undefined): string {
  if (!ts) return '-'
  const d = new Date(ts * 1000)
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}

// The list row is a summary; the drawer needs children/notes/lineage, so it
// pulls the detail whenever the prop lacks them.
watch(
  () => props.wi,
  async (wi) => {
    const previous = detail.value?.wi_number
    detail.value = wi
    // Only a switch of subject resets the local editing state; a refresh of
    // the same item must not wipe a half-typed comment.
    if (previous !== wi?.wi_number) {
      editing.value = false
      editingField.value = null
      moving.value = null
      error.value = ''
      comment.value = ''
      newChildren.value = []
    }
    if (wi && wi.children === undefined) await refresh()
  },
  { immediate: true },
)

async function refresh() {
  if (!detail.value) return
  try {
    detail.value = await loadWbsItem(detail.value.wi_number)
  } catch (e) {
    error.value = msg(e)
  }
}

// Mutations end with `changed`: the parent reloads the store slice (every
// write does) and feeds the fresh item back in through the `wi` prop.
async function run(fn: () => Promise<unknown>): Promise<boolean> {
  if (!detail.value || busy.value) return false
  busy.value = true
  error.value = ''
  try {
    await fn()
    emit('changed')
    return true
  } catch (e) {
    error.value = msg(e)
    return false
  } finally {
    busy.value = false
  }
}

// The grade, the project and the review flag are bookkeeping anyone may fix at
// any status; role only makes sense for an atomic pending WI and who runs the
// item is frozen once it starts. Prose can always be fixed too.
const canEditRole = computed(() => !!detail.value?.is_atomic && detail.value?.status === 'ASN')
/** Top-level WIs have no parent to jump to. */
const parentWi = computed(() => detail.value?.parent_wi ?? null)
// Only the children of a WI are ordered: a top-level WI has no sequence number.
const canEditSeq = computed(() => !!detail.value && detail.value.parent_wi !== null)
const seqTitle = computed(() => {
  if (canEditSeq.value) return 'Double-click to change the sequence number'
  return detail.value?.parent_wi === null ? 'Top-level WIs are not ordered' : ''
})
const canEditProject = computed(() => detail.value?.parent_wi === null)
const canEditReview = computed(() => !!detail.value?.is_atomic)

// One field at a time is inline-edited in the fields grid: double-click opens
// the editor, Enter (or the select's change) writes it, Esc drops it.
function startField(field: 'seq' | 'project' | 'review', value: string) {
  draft.value = value
  editingField.value = field
  nextTick(() => fieldEditor.value?.focus())
}

function cancelField() {
  editingField.value = null
}

async function commitField() {
  const d = detail.value
  const field = editingField.value
  if (!d || !field) return
  const body: WbsUpdateBody = {}
  if (field === 'seq') {
    const value = Math.round(Number(draft.value))
    if (!Number.isFinite(value) || value <= 0) {
      error.value = 'Seq must be a positive number'
      return
    }
    if (value !== d.sequence_num) body.sequence_num = value
  } else if (field === 'project') {
    if (!draft.value || draft.value === d.project_id) {
      cancelField()
      return
    }
    body.project_id = draft.value
  } else {
    const review = draft.value === 'yes'
    if (review !== d.is_review_wi) body.review = review
  }
  editingField.value = null
  if (!Object.keys(body).length) return
  if (await run(() => patchWbsItem(d.wi_number, body))) await refresh()
}

const isUserTodo = computed(
  () => detail.value?.role === 'user' && detail.value?.status === 'ASN',
)

const hasActions = computed(() => {
  const d = detail.value
  if (!d) return false
  return isUserTodo.value || !!d.attention || d.status === 'WRK' || d.status === 'ASN'
})

function startEdit() {
  const d = detail.value
  if (!d || editing.value) return
  form.name = d.name
  form.description = d.description
  form.images = (d.images ?? []).map((img) => ({ ...img }))
  form.role = d.role ?? ''
  editing.value = true
  nextTick(() => nameInput.value?.focus())
}

async function saveEdit() {
  const d = detail.value
  if (!d) return
  if (!form.name.trim()) {
    error.value = 'Name cannot be empty'
    return
  }
  const body: WbsUpdateBody = {
    name: form.name.trim(),
    description: form.description,
    images: form.images,
  }
  if (canEditRole.value) body.role = form.role.trim()
  if (await run(() => patchWbsItem(d.wi_number, body))) editing.value = false
}

async function complete() {
  const d = detail.value
  if (!d) return
  await run(() => closeWbsItem(d.wi_number))
}

async function cancelItem() {
  const d = detail.value
  if (!d) return
  if (!confirm(`Cancel ${d.display} "${d.name}"? Its unfinished subtasks are cancelled too.`)) return
  await run(() => cancelWbsItem(d.wi_number))
}

async function forceComplete() {
  const d = detail.value
  if (!d) return
  if (!confirm(`Force complete ${d.display}? A running session is not interrupted.`)) return
  const notes = prompt('Notes (optional)')
  if (notes === null) return
  await run(() => closeWbsItem(d.wi_number, notes || undefined))
}

async function forceCancel() {
  const d = detail.value
  if (!d) return
  if (!confirm(`Force cancel ${d.display} and its unfinished subtasks?`)) return
  const notes = prompt('Notes (optional)')
  if (notes === null) return
  await run(() => cancelWbsItem(d.wi_number, notes || undefined))
}

async function approve() {
  const d = detail.value
  if (!d) return
  const notes = prompt('Approval notes (optional)')
  if (notes === null) return
  await run(() => reviewWbsItem(d.wi_number, true, notes || undefined))
}

async function reject() {
  const d = detail.value
  if (!d) return
  const notes = prompt('Reason for rejection (required): tasks after the previous review are copied as the next iteration')
  if (notes === null) return
  if (!notes.trim()) {
    error.value = 'A rejection needs a reason'
    return
  }
  await run(() => reviewWbsItem(d.wi_number, false, notes.trim()))
}

async function retry() {
  const d = detail.value
  if (!d) return
  await run(() => retryWbsItem(d.wi_number))
}

function countSubtree(item: WbsItem): number {
  return 1 + (item.children || []).reduce((sum, child) => sum + countSubtree(child), 0)
}

/** A running atomic task anywhere below (or on) this item blocks deletion. */
const hasRunning = computed(() => {
  const walk = (item: WbsItem): boolean => {
    if (item.status === 'WRK' && !(item.children && item.children.length)) return true
    return (item.children || []).some(walk)
  }
  return detail.value ? walk(detail.value) : false
})

async function removeItem() {
  const d = detail.value
  if (!d) return
  const count = countSubtree(d)
  const scope = count > 1 ? ` and its ${count - 1} subtasks` : ''
  if (
    !confirm(
      `Recursively delete ${d.display} "${d.name}"${scope}?\nCompleted tasks are deleted too, along with the item history.`,
    )
  )
    return
  busy.value = true
  error.value = ''
  try {
    await deleteWbsItem(d.wi_number)
    emit('changed')
    emit('close')
  } catch (e) {
    error.value = msg(e)
  } finally {
    busy.value = false
  }
}

async function addComment() {
  const d = detail.value
  const text = comment.value.trim()
  if (!d || !text) return
  if (await run(() => commentWbsItem(d.wi_number, text))) comment.value = ''
}

// Reordering swaps the sequence numbers of two siblings; items sharing a
// sequence number form a parallel grade and cannot be ordered against each
// other, so the button does nothing there.
const pendingDeps = computed(() => detail.value?.pending_deps ?? [])

/** Prerequisites are staged in the editor and written here. */
async function saveDeps(deps: number[]) {
  const d = detail.value
  if (!d) return
  if (await run(() => patchWbsItem(d.wi_number, { depends_on: deps }))) await refresh()
}

/**
 * Push the whole child table in one request: field edits, the new order and any
 * new rows. One transaction on the server, so the scheduler never sees a
 * half-applied reorder.
 */
async function saveChildren(items: Record<string, unknown>[]) {
  const d = detail.value
  if (!d || !items.length) return
  if (await run(() => saveWbsChildren(d.wi_number, { items }))) {
    newChildren.value = []
    await refresh()
  }
}

function startMove(child: WbsItem) {
  moving.value = child.wi_number
  moveTarget.value = 0
  moveQuery.value = ''
  moveResults.value = []
  movePicked.value = null
  nextTick(() => moveInput.value?.focus())
}

function cancelMove() {
  moving.value = null
  stopMoveSearch()
  moveQuery.value = ''
  moveResults.value = []
  movePicked.value = null
}

let moveSearchTimer: ReturnType<typeof setTimeout> | null = null
let moveSearchSeq = 0

function stopMoveSearch() {
  if (moveSearchTimer !== null) clearTimeout(moveSearchTimer)
  moveSearchTimer = null
  moveSearchSeq++
  moveSearching.value = false
}

// Typing only re-runs the search: the query goes to the server, which matches
// the WI number or name and sends back at most 10 hits.
function onMoveInput(event: Event) {
  moveQuery.value = (event.target as HTMLInputElement).value
  moveTarget.value = 0
  movePicked.value = null
  moveResults.value = []
  stopMoveSearch()
  const q = moveQuery.value.trim()
  if (!q) return
  const seq = moveSearchSeq
  moveSearching.value = true
  moveSearchTimer = setTimeout(async () => {
    try {
      // The moved WI and its subtree are not valid destinations.
      const hits = await searchWbsItems(q, moving.value ?? undefined)
      if (seq !== moveSearchSeq) return
      moveResults.value = hits
    } catch (e) {
      if (seq !== moveSearchSeq) return
      error.value = msg(e)
    } finally {
      if (seq === moveSearchSeq) moveSearching.value = false
    }
  }, 250)
}

function pickMoveTarget(item: WbsPickItem) {
  moveTarget.value = item.wi_number
  movePicked.value = item
  moveQuery.value = item.display
  moveResults.value = []
  stopMoveSearch()
}

async function confirmMove() {
  const from = moving.value
  if (!from || !moveTarget.value) return
  if (await run(() => moveWbsItem(from, { move_to: moveTarget.value, place: 'end' }))) {
    cancelMove()
  }
}

const sortedNotes = computed(() => {
  const notes = detail.value?.notes ?? []
  return [...notes].sort((a, b) => a.created_at - b.created_at || a.id - b.id)
})

// Lineage is the ancestor chain of the iteration family; the current item is
// appended so the chain reads "origin → … → this".
const lineageNodes = computed<WbsItem[]>(() => {
  const d = detail.value
  if (!d) return []
  return [...(d.lineage ?? []), d]
})
</script>

<style scoped>
.drawer-overlay {
  position: fixed;
  inset: 0;
  background: var(--overlay);
  z-index: 900;
  display: flex;
  justify-content: flex-end;
}
.drawer {
  position: relative;
  width: 640px;
  max-width: 96vw;
  height: 100%;
  background: var(--bg-panel);
  border-left: 1px solid var(--border);
  display: flex;
  flex-direction: column;
  box-shadow: -8px 0 32px rgba(0, 0, 0, 0.45);
}
.drawer-grip {
  position: absolute;
  top: 0;
  left: -3px;
  width: 7px;
  height: 100%;
  cursor: col-resize;
  z-index: 2;
}
.drawer-grip:hover {
  background: var(--accent-focus, #4a7dff);
  opacity: 0.5;
}
.drawer-head {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  border-bottom: 1px solid var(--border);
  flex-shrink: 0;
}
.head-title {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
  flex: 1;
}
.head-wi {
  color: var(--accent-text);
  font-size: 12px;
}
/* Icon-only button sitting right before the WI number. */
.head-up {
  padding: 2px 4px;
  font-size: 13px;
  line-height: 1;
  flex-shrink: 0;
}
.head-sep {
  color: var(--text-ghost);
}
.head-name {
  font-size: 13px;
  font-weight: 600;
  color: var(--text-bright);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  cursor: text;
  border-bottom: 1px dashed transparent;
}
.head-name:hover {
  border-bottom-color: var(--border-strong);
}
.head-actions {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-shrink: 0;
}
.hbtn {
  background: var(--bg-widget);
  border: 1px solid var(--border-widget);
  color: var(--text);
  border-radius: 3px;
  padding: 3px 8px;
  font-size: 11px;
  font-family: inherit;
  cursor: pointer;
}
.hbtn:hover:not(:disabled) {
  background: var(--bg-widget-hover);
}
.hbtn.danger:hover:not(:disabled) {
  background: var(--red-btn-bg);
  color: var(--text-contrast);
  border-color: var(--red-btn-bg);
}
.hbtn:disabled {
  opacity: 0.45;
  cursor: default;
}
.drawer-error {
  padding: 6px 12px;
  background: var(--danger-wash);
  color: var(--danger-text);
  border-bottom: 1px solid var(--danger-border);
  font-size: 12px;
}
.drawer-empty {
  padding: 20px;
  color: var(--text-ghost);
  font-size: 12px;
}
.drawer-body {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 4px 0 24px;
}
.block {
  padding: 10px 14px;
  border-bottom: 1px solid var(--border-faint);
}
.block-head {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 6px;
}
.block-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--text-bright);
}
.block-hint {
  font-size: 11px;
  color: var(--text-ghost);
}
.fields {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(190px, 1fr));
  gap: 4px 14px;
}
.field {
  display: flex;
  gap: 8px;
  font-size: 12px;
  align-items: baseline;
}
.field label {
  color: var(--text-muted);
  font-size: 11px;
  min-width: 58px;
  flex-shrink: 0;
}
.field span {
  color: var(--text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
/* Double-click to change: the dashed underline is the only affordance, so the
   grid of timestamps stays quiet. */
.field span.field-edit {
  cursor: text;
  border-bottom: 1px dashed var(--border-strong);
}
.field span.field-edit:hover {
  color: var(--text-bright);
  border-bottom-color: var(--accent-soft);
}
.last-error {
  margin-top: 8px;
  padding: 6px 8px;
  background: var(--danger-wash);
  border: 1px solid var(--danger-border);
  border-radius: 3px;
  color: var(--danger-text);
  font-size: 11px;
  white-space: pre-wrap;
  word-break: break-word;
}
.prose-row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 4px;
}
.prose-label {
  color: var(--text-muted);
  font-size: 11px;
  flex-shrink: 0;
}
.prose-title {
  color: var(--text-bright);
  font-size: 13px;
  font-weight: 600;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  cursor: text;
  border-bottom: 1px dashed transparent;
}
.prose-title:hover {
  border-bottom-color: var(--border-strong);
}
.description.editable {
  cursor: text;
  border: 1px dashed transparent;
  border-radius: 4px;
  padding: 2px 4px;
  margin-left: -4px;
}
.description.editable:hover {
  border-color: var(--border);
}
.description {
  font-size: 12px;
  color: var(--text);
  white-space: pre-wrap;
  line-height: 1.6;
}
/* Capped to half the description box's width and half its height (aspect ratio
   kept), so a two-screen-tall screenshot becomes half a box tall instead of
   swallowing the drawer; click to enlarge. */
.description-img {
  max-width: 50%;
  max-height: 50vh;
  border-radius: 4px;
  vertical-align: middle;
  cursor: zoom-in;
}
.description-images {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 6px;
}
.description-image {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  background: var(--bg-widget);
  border: 1px solid var(--border-widget);
  border-radius: 3px;
  padding: 2px 4px;
  max-width: 240px;
  cursor: zoom-in;
  font-family: inherit;
}
.description-image:hover {
  background: var(--bg-widget-hover);
}
.description-image img {
  width: 22px;
  height: 22px;
  object-fit: cover;
  border-radius: 2px;
  flex: none;
}
.description-image-name {
  font-size: 11px;
  color: var(--text);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.edit-row {
  display: flex;
  gap: 6px;
  margin-bottom: 6px;
}
.edit-row.actions {
  margin-top: 8px;
  margin-bottom: 0;
}
.edit-input {
  flex: 1;
  background: var(--bg-input);
  border: 1px solid var(--border-strong);
  color: var(--text-bright);
  border-radius: 3px;
  padding: 4px 8px;
  font-size: 12px;
  font-family: inherit;
}
.edit-input.small {
  flex: 1;
}
.edit-input.tiny {
  width: 90px;
  flex: none;
}
.edit-input:focus,
.edit-area:focus {
  outline: none;
  border-color: var(--accent-focus);
}
.edit-area {
  width: 100%;
  box-sizing: border-box;
  background: var(--bg-input);
  border: 1px solid var(--border-strong);
  color: var(--text-bright);
  border-radius: 3px;
  padding: 6px 8px;
  font-size: 12px;
  font-family: inherit;
  resize: vertical;
}
.action-row {
  display: flex;
  gap: 6px;
  flex-wrap: wrap;
}
.act {
  background: var(--bg-widget);
  border: 1px solid var(--border-widget);
  color: var(--text);
  border-radius: 3px;
  padding: 3px 10px;
  font-size: 11px;
  font-family: inherit;
  cursor: pointer;
}
.act:hover:not(:disabled) {
  background: var(--bg-widget-hover);
}
.act.primary {
  background: var(--accent);
  border-color: var(--accent);
  color: var(--text-contrast);
}
.act.primary:hover:not(:disabled) {
  background: var(--accent-hover);
}
.act.danger:hover:not(:disabled) {
  background: var(--red-btn-bg);
  color: var(--text-contrast);
  border-color: var(--red-btn-bg);
}
.act:disabled {
  opacity: 0.45;
  cursor: default;
}
.move-bar {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-top: 6px;
  padding: 6px 8px;
  background: var(--bg-inset);
  border-radius: 3px;
  font-size: 11px;
  color: var(--text-faint);
  flex-wrap: wrap;
}
.move-picker {
  position: relative;
  flex: 1;
  min-width: 180px;
}
.move-input {
  width: 100%;
  background: var(--bg-input);
  color: var(--text);
  border: 1px solid var(--border-strong);
  border-radius: 3px;
  padding: 3px 6px;
  font-size: 11px;
  font-family: inherit;
}
.move-results {
  position: absolute;
  top: 100%;
  left: 0;
  right: 0;
  z-index: 20;
  margin-top: 2px;
  max-height: 220px;
  overflow-y: auto;
  background: var(--bg-panel);
  border: 1px solid var(--border);
  border-radius: 4px;
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45);
}
.move-row {
  display: flex;
  align-items: center;
  gap: 8px;
  width: 100%;
  background: none;
  border: none;
  border-bottom: 1px solid var(--border-faint);
  color: var(--text);
  font-size: 11px;
  font-family: inherit;
  text-align: left;
  padding: 5px 8px;
  cursor: pointer;
}
.move-row:last-child {
  border-bottom: none;
}
.move-row:hover {
  background: var(--bg-hover);
}
.move-wi {
  color: var(--accent-text);
  flex-shrink: 0;
}
.move-name {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: var(--text-bright);
}
.move-empty {
  position: absolute;
  top: 100%;
  left: 0;
  right: 0;
  z-index: 20;
  margin-top: 2px;
  padding: 6px 8px;
  font-size: 11px;
  color: var(--text-ghost);
  background: var(--bg-panel);
  border: 1px solid var(--border);
  border-radius: 4px;
}
.move-picked {
  color: var(--text-bright);
  max-width: 220px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.notes {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 260px;
  overflow-y: auto;
}
.note {
  padding: 5px 8px;
  background: var(--bg-inset);
  border-radius: 3px;
}
.note-meta {
  display: flex;
  gap: 6px;
  font-size: 10px;
  color: var(--text-muted);
  margin-bottom: 2px;
}
.note-author {
  color: var(--accent-soft);
  font-weight: 600;
}
.note-author.user {
  color: var(--amber);
}
.note-kind {
  color: var(--text-ghost);
}
.note-text {
  font-size: 12px;
  color: var(--text);
  white-space: pre-wrap;
  word-break: break-word;
}
.note-add {
  display: flex;
  gap: 6px;
  align-items: flex-end;
  margin-top: 8px;
}
.lineage {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px;
  font-size: 11px;
}
.lineage-arrow {
  color: var(--text-ghost);
}
.link {
  background: none;
  border: none;
  padding: 0;
  color: var(--accent-link);
  cursor: pointer;
  font-size: 11px;
  font-family: inherit;
}
.link:hover {
  text-decoration: underline;
}
/* A WI whose session was deleted: the state is worth showing, not clicking. */
.session-gone {
  color: var(--text-muted);
  cursor: help;
}
.lineage-node.current {
  color: var(--text-bright);
  font-weight: 600;
}
.mono {
  font-family: ui-monospace, 'Cascadia Code', monospace;
}
.muted {
  color: var(--text-ghost);
}
@media (max-width: 768px) {
  .drawer {
    width: 100%;
  }
}
</style>
