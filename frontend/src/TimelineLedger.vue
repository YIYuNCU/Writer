<script setup lang="ts">
import { ref, onMounted } from "vue";
import { ElMessage } from "element-plus";
import { Plus, Trash2, Save, RotateCcw } from "lucide-vue-next";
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
    events: (chapter.events || []).map((event: Data) => ({
      order: event.order || 0,
      time: event.time || "",
      relative: event.relative || "",
      elapsed: event.elapsed || "",
      location: event.location || "",
      characters: [...(event.characters || [])],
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
async function save(row: Data) {
  if (saving.value) return;
  saving.value = row.chapter_id;
  try {
    await api(
      `/projects/${w.book.id}/timeline/${row.chapter_id}`,
      { events: row.events },
      "PUT",
    );
    ElMessage.success("时间线已保存");
    await load();
  } finally {
    saving.value = "";
  }
}
function restore(row: Data) {
  void load();
}
</script>

<template>
  <div class="timeline-ledger">
    <p>
      <small>
        结构化时间线账本会串起整本书。写某一章时会自动带入前文时间线；章节审校通过后自动入账，采纳正文后确认。也可在此手动补充或修正。
      </small>
    </p>
    <p v-if="!rows.length"><small>还没有章节</small></p>
    <section v-for="row in rows" :key="row.chapter_id" class="timeline-chapter">
      <div class="line wrap">
        <button
          class="linkish"
          @click="open[row.chapter_id] = !open[row.chapter_id]"
        >
          <b>{{ row.title }}</b>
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
        <button title="重新载入" aria-label="重新载入" @click="restore(row)">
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
          <div class="two">
            <label
              >时间<input
                v-model="event.time"
                placeholder="如：第三日傍晚 / 次日清晨"
            /></label>
            <label
              >相对上一事件/章节<input
                v-model="event.relative"
                placeholder="如：紧接上一章 / 次日"
            /></label>
            <label
              >距上一事件间隔<input
                v-model="event.elapsed"
                placeholder="如：约两小时 / 一日"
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
            >原文/章纲依据<input
              v-model="event.evidence"
              placeholder="简短依据"
          /></label>
        </div>
        <p v-if="!row.events.length"><small>暂无事件，可点击「添加事件」。</small></p>
      </div>
    </section>
  </div>
</template>
