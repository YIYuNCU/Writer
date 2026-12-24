<script setup lang="ts">
import { ref, onMounted } from "vue";
import { ElMessage } from "element-plus";
import { Plus, Trash2, Save, RotateCcw, X } from "lucide-vue-next";
import { api, useWriter, type Data } from "./store";

const w = useWriter();
const rows = ref<Data[]>([]);
const open = ref<Record<string, boolean>>({});
const saving = ref("");
const statusLabels: Record<string, string> = {
  confirmed: "已入账",
  pending: "待采纳",
  memory: "来自旧摘要",
  "": "暂无",
};

function cloneChapters(chapters: Data[]) {
  return chapters.map((chapter) => ({
    ...chapter,
    paragraphs: (chapter.paragraphs || []).map((p: Data) => ({
      index: p.index,
      id: p.id,
      preview: p.preview || "",
    })),
    events: (chapter.events || []).map((event: Data) => ({
      order: event.order || 0,
      time: event.time || "",
      relative: event.relative || "",
      elapsed: event.elapsed || "",
      location: event.location || "",
      characters: [...(event.characters || [])],
      paragraph_ids: [...(event.paragraph_ids || [])],
      event: event.event || "",
      evidence: event.evidence || "",
      confidence: event.confidence || "explicit",
    })),
  }));
}

async function load() {
  const data = await api(`/projects/${w.book.id}/timeline`);
  rows.value = cloneChapters(data.chapters || []);
  for (const row of rows.value) {
    if (row.events.length) open.value[row.chapter_id] = true;
  }
}
onMounted(load);

function addEvent(row: Data) {
  row.events.push({
    order: row.events.length + 1,
    time: "",
    relative: "",
    elapsed: "",
    location: "",
    characters: [],
    paragraph_ids: [],
    event: "",
    evidence: "",
    confidence: "explicit",
  });
  open.value[row.chapter_id] = true;
}
function removeEvent(row: Data, index: number) {
  row.events.splice(index, 1);
}
function peopleText(event: Data) {
  return (event.characters || []).join("、");
}
function setPeople(event: Data, value: string) {
  event.characters = value
    .split(/[、,，;；/|\n]/)
    .map((s) => s.trim())
    .filter(Boolean);
}
function findParagraph(row: Data, pid: string) {
  return (row.paragraphs || []).find((p: Data) => p.id === pid);
}
function availableParagraphs(row: Data, event: Data) {
  const bound = new Set<string>(event.paragraph_ids || []);
  return (row.paragraphs || []).filter((p: Data) => !bound.has(p.id));
}
function bindParagraph(row: Data, event: Data, selectEl: HTMLSelectElement) {
  const pid = selectEl.value;
  if (!pid) return;
  if (!Array.isArray(event.paragraph_ids)) event.paragraph_ids = [];
  if (!event.paragraph_ids.includes(pid)) {
    const orderById = new Map<string, number>(
      (row.paragraphs || []).map((p: Data) => [p.id, p.index]),
    );
    event.paragraph_ids.push(pid);
    event.paragraph_ids.sort(
      (a: string, b: string) =>
        (orderById.get(a) ?? 1e9) - (orderById.get(b) ?? 1e9),
    );
  }
  selectEl.value = "";
}
function unbindParagraph(event: Data, pid: string) {
  event.paragraph_ids = (event.paragraph_ids || []).filter(
    (id: string) => id !== pid,
  );
}
async function jump(chapterId: string, pid: string) {
  await w.jumpToParagraph(chapterId, pid);
}
async function save(row: Data) {
  if (saving.value) return;
  saving.value = row.chapter_id;
  try {
    const payload = row.events.map((event: Data) => ({
      order: event.order,
      time: event.time,
      relative: event.relative,
      elapsed: event.elapsed,
      location: event.location,
      characters: event.characters,
      paragraph_ids: event.paragraph_ids || [],
      event: event.event,
      evidence: event.evidence,
      confidence: event.confidence,
    }));
    await api(
      `/projects/${w.book.id}/timeline/${row.chapter_id}`,
      { events: payload },
      "PUT",
    );
    ElMessage.success("时间线已保存");
    await load();
    await w.refresh();
  } finally {
    saving.value = "";
  }
}
function restore() {
  void load();
}
</script>

<template>
  <div class="timeline-ledger">
    <p>
      <small>
        结构化时间线账本在后台记录全书客观事件顺序，并将每条事件直接绑定到正文中的一段或几段话。行文无需刻意报时，可自然使用模糊时长或主观感官时间表达；章节审校通过后自动入账，也可在此手动补充或调整段落绑定。
      </small>
    </p>
    <p v-if="!rows.length"><small>还没有章节</small></p>
    <section v-for="row in rows" :key="row.chapter_id" class="timeline-chapter">
      <div class="line wrap">
        <button
          class="linkish"
          @click="open[row.chapter_id] = !open[row.chapter_id]"
        >
          <b>{{ row.title }}</b
        ><small v-if="row.branch">分支：{{ row.branch }}</small>
        </button>
        <small>
          {{ statusLabels[row.status] || row.status || "暂无" }}
          · {{ row.events.length }} 个事件
        </small>
        <div class="grow" />
        <button @click="addEvent(row)"><Plus />添加事件</button>
        <button
          :disabled="!!saving"
          @click="save(row)"
        >
          <Save />保存
        </button>
        <button title="重新载入" aria-label="重新载入" @click="restore()">
          <RotateCcw />
        </button>
      </div>
      <div v-if="open[row.chapter_id]" class="timeline-events">
        <div
          v-for="(event, index) in row.events"
          :key="index"
          class="timeline-event"
        >
          <div class="line wrap">
            <b>事件 {{ Number(index) + 1 }}</b>
            <div class="grow" />
            <button
              title="删除事件"
              aria-label="删除事件"
              @click="removeEvent(row, Number(index))"
            >
              <Trash2 />
            </button>
          </div>
          <div class="timeline-paras">
            <span class="timeline-paras-label">绑定段落</span>
            <div class="timeline-para-chips">
              <span
                v-for="pid in event.paragraph_ids"
                :key="pid"
                class="timeline-para-chip"
                :class="{ missing: !findParagraph(row, pid) }"
              >
                <button
                  v-if="findParagraph(row, pid)"
                  type="button"
                  class="chip-jump"
                  :title="findParagraph(row, pid).preview || '空段'"
                  @click="jump(row.chapter_id, pid)"
                >
                  第 {{ findParagraph(row, pid).index }} 段
                </button>
                <span v-else class="chip-missing" :title="pid">
                  已删段落
                </span>
                <button
                  type="button"
                  class="chip-remove"
                  title="解除绑定"
                  aria-label="解除绑定"
                  @click="unbindParagraph(event, pid)"
                >
                  <X />
                </button>
              </span>
              <select
                v-if="availableParagraphs(row, event).length"
                class="timeline-para-select"
                aria-label="绑定段落"
                @change="
                  bindParagraph(
                    row,
                    event,
                    $event.target as HTMLSelectElement,
                  )
                "
              >
                <option value="">+ 绑定段落…</option>
                <option
                  v-for="p in availableParagraphs(row, event)"
                  :key="p.id"
                  :value="p.id"
                >
                  第 {{ p.index }} 段 · {{ p.preview || "（空段）" }}
                </option>
              </select>
              <small v-else-if="!event.paragraph_ids.length && !row.paragraphs.length">
                本章暂无正文段落
              </small>
            </div>
          </div>
          <div class="two">
            <label
              >账本时间<input
                v-model="event.time"
                placeholder="客观时间锚点（可留空）"
            /></label>
            <label
              >相对上一事件/章节<input
                v-model="event.relative"
                placeholder="与前文的相对顺序或时间关系"
            /></label>
            <label
              >客观间隔时长<input
                v-model="event.elapsed"
                placeholder="距上一事件的客观跨度"
            /></label>
            <label>地点<input v-model="event.location" /></label>
            <label
              >人物<input
                :value="peopleText(event)"
                placeholder="用顿号或逗号分隔"
                @input="
                  setPeople(event, ($event.target as HTMLInputElement).value)
                "
            /></label>
            <label
              >置信度<select v-model="event.confidence">
                <option value="explicit">明确</option>
                <option value="inferred">推断</option>
                <option value="uncertain">不确定</option>
              </select></label
            >
          </div>
          <label
            >事件<textarea
              v-model="event.event"
              rows="2"
              placeholder="发生了什么"
          /></label>
          <label
            >事件备注/依据<input
              v-model="event.evidence"
              placeholder="可选：简短剧情依据（无需摘录报时句）"
          /></label>
        </div>
        <p v-if="!row.events.length"><small>暂无事件，可点击「添加事件」。</small></p>
      </div>
    </section>
  </div>
</template>
