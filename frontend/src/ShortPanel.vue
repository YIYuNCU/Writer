<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import {
  Check,
  ChevronDown,
  ChevronUp,
  PenLine,
  Plus,
  Save,
  Sparkles,
  Trash2,
  X,
} from "lucide-vue-next";
import { api, ApiError, actions, stats, useWriter, type Data } from "./store";
import {
  emptyEvent,
  isWrittenEvent,
  nextIndex,
  reorder,
  selectableRange,
  statusLabel,
  toggleSelect,
  type ShortEvent,
} from "./shortStory";

const w = useWriter();
const events = ref<ShortEvent[]>([]);
const selectedIds = ref<string[]>([]);
const instruction = ref("");
const saving = ref(false);
const draftBusy = ref("");
const dirty = ref(false);
let syncedRev = -1;
let syncedChapter = "";

const shortKinds = ["event_line", "write_events"];
const activeShort = computed(() =>
  w.activeTasks.filter((task) => shortKinds.includes(task.request?.kind)),
);
const busy = computed(() => activeShort.value.length > 0);
const writtenCount = computed(() => nextIndex(events.value));
const selection = computed(() =>
  selectableRange(events.value, selectedIds.value),
);
const chapterId = computed(
  () => w.shortState.chapter_id || w.current?.id || "",
);
const shortDrafts = computed(() =>
  w.drafts.filter(
    (draft) =>
      draft.status === "pending" &&
      shortKinds.includes(draft.kind) &&
      (!draft.target || draft.target === chapterId.value),
  ),
);

function cloneEvents(list: Data[] = []): ShortEvent[] {
  return (list || []).map(
    (event): ShortEvent => ({
      ...event,
      title: event.title || "",
      characters: [...(event.characters || [])],
      paragraph_ids: [...(event.paragraph_ids || [])],
    }),
  );
}
function resetFromState() {
  const state = w.shortState || {};
  events.value = cloneEvents(state.events || []);
  syncedRev = state.rev ?? -1;
  syncedChapter = state.chapter_id || "";
  dirty.value = false;
  selectedIds.value = selectableRange(events.value, selectedIds.value);
}
watch(
  () => [w.shortState.rev, w.shortState.chapter_id, w.shortState.events] as const,
  () => {
    const state = w.shortState;
    if (
      dirty.value &&
      state.rev === syncedRev &&
      state.chapter_id === syncedChapter
    )
      return;
    resetFromState();
  },
  { deep: true, immediate: true },
);
watch(
  events,
  () => {
    const valid = selectableRange(events.value, selectedIds.value);
    if (valid.join(",") !== selectedIds.value.join(","))
      selectedIds.value = valid;
  },
  { deep: true },
);

function touch() {
  dirty.value = true;
}
function isSelected(event: ShortEvent) {
  return !!event.id && selection.value.includes(event.id);
}
function onToggle(event: ShortEvent) {
  if (!event.id || isWrittenEvent(event)) return;
  selectedIds.value = toggleSelect(
    events.value,
    selectedIds.value,
    event.id,
  );
}
function peopleText(event: ShortEvent) {
  return (event.characters || []).join("、");
}
function setPeople(event: ShortEvent, value: string) {
  event.characters = value
    .split(/[、,，;；/|\n]/)
    .map((item) => item.trim())
    .filter(Boolean);
  touch();
}
function addEvent() {
  if (busy.value || saving.value || events.value.length >= 80) return;
  events.value.push(emptyEvent());
  touch();
}
function removeEvent(index: number) {
  const event = events.value[index];
  if (!event || isWrittenEvent(event) || busy.value || saving.value) return;
  events.value.splice(index, 1);
  selectedIds.value = selectableRange(events.value, selectedIds.value);
  touch();
}
function moveEvent(index: number, delta: number) {
  if (busy.value || saving.value) return;
  const next = reorder(events.value, index, index + delta);
  if (next === events.value) return;
  events.value = next;
  selectedIds.value = selectableRange(events.value, selectedIds.value);
  touch();
}
function payloadEvents() {
  return events.value.map((event) => {
    const payload: Data = {
      title: event.title || "",
      summary: event.summary || "",
      time: event.time || "",
      location: event.location || "",
      characters: [...(event.characters || [])],
      beat: event.beat || "",
      target_words: Number(event.target_words) || 0,
    };
    if (event.id) payload.id = event.id;
    return payload;
  });
}
async function save() {
  if (saving.value || busy.value) return false;
  saving.value = true;
  try {
    await w.saveEvents(payloadEvents());
    dirty.value = false;
    ElMessage.success("事件线已保存");
    return true;
  } catch (error) {
    if (error instanceof ApiError && error.status === 409) resetFromState();
    return false;
  } finally {
    saving.value = false;
  }
}
async function designEventLine() {
  if (busy.value || saving.value) return;
  if (!w.model) {
    w.show("设置");
    return;
  }
  if (dirty.value && !(await save())) return;
  try {
    await w.runEventLine(instruction.value.trim());
    ElMessage.success("已提交事件线设计任务");
  } catch {
    // Error toast is already shown by api().
  }
}
async function writeSelected() {
  if (busy.value || saving.value || !selection.value.length) return;
  if (!w.model) {
    w.show("设置");
    return;
  }
  if (dirty.value && !(await save())) return;
  const ids = selection.value;
  if (!ids.length) return;
  try {
    await w.runWriteEvents(ids, instruction.value.trim());
    selectedIds.value = [];
    ElMessage.success(`已提交 ${ids.length} 个事件的写作任务`);
  } catch {
    // Error toast is already shown by api().
  }
}
function draftEvents(draft: Data): Data[] {
  return Array.isArray(draft.meta?.events) ? draft.meta.events : [];
}
async function acceptDraft(draft: Data) {
  if (busy.value || draftBusy.value) return;
  await w.flush();
  draftBusy.value = draft.id;
  try {
    const mode = draft.kind === "write_events" ? "append" : "replace";
    await api(`/drafts/${draft.id}/accept`, { mode });
    await w.refresh();
    await w.loadShort();
    ElMessage.success(
      draft.kind === "write_events"
        ? "已采纳正文并追加到章末"
        : "已采纳事件线",
    );
  } catch (error) {
    if (error instanceof ApiError && error.status === 409) {
      ElMessage.warning("事件线已变化，已重新加载最新版本");
      await w.refresh().catch(() => {});
      await w.loadShort().catch(() => {});
    }
  } finally {
    draftBusy.value = "";
  }
}
async function discardDraft(draft: Data) {
  if (busy.value || draftBusy.value) return;
  const ok = await ElMessageBox.confirm(
    "放弃后该草稿不再出现在待处理列表，确认放弃？",
    "放弃草稿",
    { confirmButtonText: "放弃", cancelButtonText: "取消" },
  ).then(
    () => true,
    () => false,
  );
  if (!ok) return;
  draftBusy.value = draft.id;
  try {
    await api(`/drafts/${draft.id}/accept`, { mode: "discard" });
    await w.refresh();
    await w.loadShort();
    ElMessage.success("已放弃草稿");
  } catch {
    // Error toast is already shown by api().
  } finally {
    draftBusy.value = "";
  }
}
</script>
<template>
  <div class="short-panel">
    <section class="short-toolbar">
      <label class="short-instruction"
        >AI 要求<input
          v-model="instruction"
          aria-label="AI 要求"
          placeholder="可选：事件数量、节奏、人物或冲突要求…"
      /></label>
      <div class="line wrap">
        <button
          class="primary"
          :disabled="busy || saving"
          @click="designEventLine"
        >
          <Sparkles />AI 设计事件线
        </button>
        <button
          class="primary"
          :disabled="busy || saving || !selection.length"
          @click="writeSelected"
        >
          <PenLine />写作选中事件
        </button>
        <span class="short-selection-count"
          >将写 {{ selection.length }} 个事件</span
        >
        <div class="grow" />
        <small v-if="events.length"
          >已写 {{ writtenCount }} / {{ events.length }} 个事件<template
            v-if="w.shortState.words"
          >
            · 正文 {{ w.shortState.words }} 字</template
          ></small
        >
        <button
          :disabled="busy || saving || !dirty"
          @click="save"
        >
          <Save />保存事件线
        </button>
        <button
          :disabled="busy || saving || events.length >= 80"
          @click="addEvent"
        >
          <Plus />新增事件
        </button>
      </div>
    </section>

    <section v-if="activeShort.length" class="short-progress">
      <div
        v-for="task in activeShort"
        :key="task.id"
        class="short-task"
      >
        <div class="line wrap">
          <b>{{ actions[task.request.kind] || task.request.kind }}</b>
          <small>{{ stats[task.status] }}</small>
          <div class="grow" />
          <small
            >{{ task.progress?.done ?? task.cursor }} / {{ task.total }}</small
          >
        </div>
        <progress
          :max="task.total || 1"
          :value="task.progress?.done ?? task.cursor"
        />
        <pre v-if="task.partial" class="short-task-preview">{{
          task.partial
        }}</pre>
      </div>
    </section>

    <section class="short-events">
      <div class="line caption">
        <span>事件线</span>
        <div class="grow" />
        <small v-if="events.length"
          >共 {{ events.length }} 个事件</small
        >
      </div>
      <p v-if="!events.length" class="short-empty">
        <small
          >还没有事件，可手动新增，或填写要求后让 AI 设计事件线。</small
        >
      </p>
      <div
        v-for="(event, index) in events"
        :key="event.id || 'new-' + index"
        class="short-event"
        :class="event.status || 'planned'"
      >
        <div class="line wrap short-event-head">
          <label class="tick short-check" title="选择要写作的事件">
            <input
              type="checkbox"
              :checked="isSelected(event)"
              :disabled="isWrittenEvent(event) || !event.id || busy"
              @change="onToggle(event)"
            />
          </label>
          <b class="short-no">{{ index + 1 }}</b>
          <span class="short-status" :class="event.status || 'planned'">{{
            statusLabel(event.status || "planned")
          }}</span>
          <div class="grow" />
          <template v-if="!isWrittenEvent(event)">
            <button
              title="上移"
              aria-label="上移"
              :disabled="busy || saving || index <= writtenCount"
              @click="moveEvent(index, -1)"
            >
              <ChevronUp />
            </button>
            <button
              title="下移"
              aria-label="下移"
              :disabled="busy || saving || index >= events.length - 1"
              @click="moveEvent(index, 1)"
            >
              <ChevronDown />
            </button>
            <button
              title="删除"
              aria-label="删除"
              class="danger"
              :disabled="busy || saving"
              @click="removeEvent(index)"
            >
              <Trash2 />
            </button>
          </template>
        </div>
        <label
          >标题<input
            v-model="event.title"
            maxlength="80"
            :readonly="busy"
            @input="touch"
        /></label>
        <label
          >摘要<textarea
            v-model="event.summary"
            rows="2"
            maxlength="1000"
            :readonly="busy"
            @input="touch"
        /></label>
        <div class="two">
          <label
            >时间<input
              v-model="event.time"
              :readonly="busy"
              @input="touch"
          /></label>
          <label
            >地点<input
              v-model="event.location"
              :readonly="busy"
              @input="touch"
          /></label>
        </div>
        <div class="two">
          <label
            >人物<input
              :value="peopleText(event)"
              :readonly="busy"
              @input="
                setPeople(event, ($event.target as HTMLInputElement).value)
              "
          /></label>
          <label
            >目标字数<input
              v-model.number="event.target_words"
              type="number"
              min="0"
              :readonly="busy || isWrittenEvent(event)"
              @input="touch"
          /></label>
        </div>
        <label
          >叙事作用<input
            v-model="event.beat"
            :readonly="busy"
            @input="touch"
        /></label>
        <p v-if="event.paragraph_ids?.length" class="short-paras">
          <small>已绑定 {{ event.paragraph_ids.length }} 个正文段落</small>
        </p>
      </div>
    </section>

    <section class="short-drafts">
      <div class="line caption">
        <span>待处理草稿</span>
        <div class="grow" />
        <small v-if="shortDrafts.length">{{ shortDrafts.length }} 条</small>
      </div>
      <p v-if="!shortDrafts.length" class="short-empty">
        <small>暂无待处理草稿。</small>
      </p>
      <div v-for="draft in shortDrafts" :key="draft.id" class="short-draft">
        <div class="line wrap">
          <b>{{ actions[draft.kind] || draft.kind }}</b>
          <small v-if="draft.stale" class="error">前文已变化，请复核</small>
          <div class="grow" />
          <button
            class="primary"
            :disabled="busy || !!draftBusy"
            @click="acceptDraft(draft)"
          >
            <Check />采纳
          </button>
          <button
            :disabled="busy || !!draftBusy"
            @click="discardDraft(draft)"
          >
            <X />放弃
          </button>
        </div>
        <pre class="short-draft-content">{{ draft.content }}</pre>
        <details v-if="draftEvents(draft).length">
          <summary>事件列表（{{ draftEvents(draft).length }}）</summary>
          <p
            v-for="(event, index) in draftEvents(draft)"
            :key="index"
            class="short-draft-event"
          >
            <b>{{ index + 1 }}. {{ event.title }}</b
            ><span v-if="event.summary"> · {{ event.summary }}</span>
          </p>
        </details>
      </div>
    </section>
  </div>
</template>
<style scoped>
.short-panel {
  display: grid;
  gap: 16px;
}
.short-toolbar,
.short-progress,
.short-events,
.short-drafts {
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 12px;
  margin: 0;
  background: var(--panel);
}
.short-toolbar {
  display: grid;
  gap: 8px;
}
.short-instruction {
  display: flex !important;
  align-items: center;
  gap: 10px;
  margin: 0 !important;
  font-size: 13px;
  color: var(--ink2);
}
.short-instruction input {
  flex: 1;
  border: 1px solid var(--line);
  border-radius: 5px;
  padding: 7px 9px;
  background: var(--paper);
}
.short-selection-count {
  font-size: 12px;
  color: var(--muted);
}
.short-task + .short-task {
  border-top: 1px dashed var(--line);
  margin-top: 8px;
  padding-top: 8px;
}
.short-task progress {
  width: 100%;
  height: 5px;
}
.short-task-preview {
  max-height: 140px;
  overflow: auto;
  font-size: 12px;
}
.short-empty {
  margin: 6px 0;
}
.short-event,
.short-draft {
  border: 1px solid var(--line);
  border-radius: 6px;
  padding: 10px;
  margin: 8px 0;
  background: var(--paper);
}
.short-event.written {
  border-left: 3px solid var(--accent);
}
.short-event.stale {
  border-left: 3px solid #d79845;
}
.short-event-head {
  margin-bottom: 4px;
}
.short-check {
  padding: 0;
}
.short-no {
  color: var(--muted);
  font-size: 12px;
}
.short-status {
  font-size: 11px;
  font-weight: 600;
  border-radius: 999px;
  padding: 1px 8px;
  background: var(--wash);
  color: var(--accent);
}
.short-status.stale {
  background: #fff1c7;
  color: #8a5d00;
}
:root.dark .short-status.stale {
  background: #4a3d1e;
  color: #ffe2a1;
}
.short-event label {
  margin: 5px 0;
  font-size: 12px;
  color: var(--ink2);
}
.short-event :is(input, textarea) {
  border: 1px solid var(--line);
  border-radius: 5px;
  padding: 6px 8px;
  background: var(--panel);
  width: 100%;
  margin: 3px 0;
}
.short-paras {
  margin: 4px 0 0;
}
.short-draft-content {
  max-height: 220px;
  overflow: auto;
  padding: 8px;
  border-radius: 6px;
  background: var(--panel);
  font-size: 13px;
  margin: 6px 0;
}
.short-draft-event {
  margin: 4px 0;
  font-size: 12px;
}
</style>
