<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { api, stages, stats, actions, useWriter, type Data } from "./store";
import { ElMessageBox } from "element-plus";
const personLabels: Record<string, string> = {
  aliases: "别名",
  gender: "性别",
  age: "年龄",
  identity: "身份",
  appearance: "外貌",
  background: "背景经历",
  personality: "性格",
  language: "语言",
  motivation: "动机",
  secrets: "秘密",
  relationships: "关系",
  growth: "成长线",
  initial: "初始状态",
  evidence: "身份依据",
  inference: "推测",
  conflicts: "待核对",
};
const props = defineProps<{ task: Data }>();
const w = useWriter();
const path = computed(() => `/tasks/${props.task.id}`);
const steps = ref<Data[]>([]),
  expanded = ref(false),
  review = ref<Data>(),
  chosen = ref<string[]>([]),
  busy = ref(false);
const drafts = computed(() =>
  w.drafts.filter((x) => x.task_id === props.task.id && x.status === "pending"),
);
const selected = computed(
  () =>
    review.value?.groups.filter((x: Data) => chosen.value.includes(x.draft)) ||
    [],
);
const warnings = computed(
  () => review.value?.groups.filter((x: Data) => x.warnings.length).length,
);
const conflicts = computed(
  () =>
    review.value?.groups.filter((x: Data) => x.card.conflicts?.trim()).length,
);
const matched = (ids: string[]) =>
  w.entries
    .filter((e) => ids.includes(e.id))
    .map((e) => e.title)
    .join("、");
const chunkList = (chunks: number[]) => chunks.map((n) => n + 1).join("、");
async function refreshSteps() {
  if (expanded.value) steps.value = await api(path.value + "/steps");
}
watch(
  () => [
    props.task.status,
    props.task.progress?.done,
    props.task.progress?.running,
    expanded.value,
  ],
  refreshSteps,
);
async function load() {
  chosen.value = [];
  review.value = await api(path.value + "/character-groups");
}
async function run(action: string) {
  if (busy.value) return;
  if (action === "organize-characters" || action === "undo-organization") {
    const text =
      action === "organize-characters"
        ? `将整理 ${drafts.value.length} 条待采纳人物候选。会将候选资料发送给当前分纲与人物服务，可能计费；不重新发送原文。`
        : "撤销本次整理，恢复原始待采纳候选？";
    if (
      !(await ElMessageBox.confirm(text, "人物整理", {
        confirmButtonText: "确认",
        cancelButtonText: "取消",
      }).then(
        () => true,
        () => false,
      ))
    )
      return;
  }
  busy.value = true;
  try {
    if (["merge", "split"].includes(action)) {
      await api(
        path.value + "/character-groups",
        { version: review.value!.version, action, drafts: chosen.value },
        "PATCH",
      );
      await load();
    } else {
      await api(path.value + "/" + action, {});
      review.value = undefined;
    }
    await w.refresh(true);
  } finally {
    busy.value = false;
  }
}
function inspect(id: string) {
  const d = drafts.value.find((d) => d.id === id);
  if (d) w.inspect(d);
}
</script>
<template>
  <div class="job-summary" v-if="task.progress?.done !== undefined">
    <progress :value="task.progress.done" :max="task.total || 1" />
    <small
      >{{
        stages[task.progress.stage] || actions[task.request.kind]
      }}
      · 运行 {{ task.progress.running }} · 等待
      {{ task.progress.queued }} · 失败 {{ task.progress.failed }}</small
    >
    <details @toggle="expanded = ($event.target as HTMLDetailsElement).open">
      <summary>执行明细</summary>
      <div class="blocks">
        <div v-for="s in steps" :key="s.id">
          #{{ s.position + 1 }} {{ stages[s.stage] || actions[s.kind] }}
          {{ chunkList(s.chunks) }} · {{ stats[s.status] }} ·
          {{ s.attempts }} 次
          <span v-if="s.error" class="error">{{ s.error }}</span>
          <pre v-if="s.partial">{{ s.partial }}</pre>
        </div>
      </div>
    </details>
  </div>
  <details
    v-if="task.timeline_plan && Object.keys(task.timeline_plan).length"
    class="timeline-plan"
  >
    <summary>批次预定时间线</summary>
    <div v-for="(events, cid) in task.timeline_plan" :key="cid" class="plan-chapter">
      <b>{{ w.entries.find((e) => e.id === cid)?.title || "章节" }}</b>
      <p v-for="(ev, i) in events" :key="i">
        <small>{{ Number(i) + 1 }}. {{ ev.time || ev.relative || "时间未注明" }}</small>
        · {{ ev.event }}
        <span v-if="ev.location">（{{ ev.location }}）</span>
      </p>
    </div>
  </details>
  <template v-if="task.organization?.undone"
    ><small>整理已撤销</small></template
  >
  <template v-else-if="task.organization?.organized">
    <div class="line wrap">
      <b
        >{{ task.organization.originals }} 条记录 →
        {{ task.organization.groups }} 个人物</b
      >
      <button @click="review ? (review = undefined) : load()">
        {{ review ? "收起审核" : "人物归并审核" }}
      </button>
      <button
        v-if="task.organization.origin"
        :disabled="
          busy ||
          w.drafts.some((d) => d.task_id === task.id && d.status === 'accepted')
        "
        @click="run('undo-organization')"
      >
        撤销整理
      </button>
    </div>
    <div v-if="review" class="review">
      <div class="line wrap">
        <small>待核对 {{ warnings }} · 资料冲突 {{ conflicts }}</small>
        <button :disabled="busy || chosen.length < 2" @click="run('merge')">
          合并所选
        </button>
        <button
          :disabled="
            busy || chosen.length !== 1 || selected[0]?.members.length < 2
          "
          @click="run('split')"
        >
          拆回原记录
        </button>
      </div>
      <div v-for="g in review.groups" :key="g.draft" class="identity">
        <div class="line wrap">
          <label class="tick"
            ><input
              type="checkbox"
              :disabled="g.status !== 'pending'"
              :value="g.draft"
              v-model="chosen"
            />{{ g.card.name }} · {{ g.members.length }} 条</label
          >
          <small>{{ g.card.aliases.join("、") }}</small><button
            v-if="g.status === 'pending'"
            class="primary"
            @click="inspect(g.draft)"
          >
            核对与采纳</button
          ><small v-else>{{
            g.status === "accepted" ? "已采纳" : "已忽略"
          }}</small>
        </div>
        <p v-if="g.matches.length">已有档案：{{ matched(g.matches) }}</p>
        <p class="error" v-for="reason in g.warnings">{{ reason }}</p>
        <details>
          <summary>原始记录与依据</summary>
          <p v-for="reason in g.reasons">{{ reason }}</p>
          <div v-for="n in g.members" :key="n">
            <b>{{ review.people[n].person.name }}</b> ·
            {{ review.people[n].title }} 片段
            {{ chunkList(review.people[n].chunks) }}
            <pre>{{ review.people[n].person.content }}</pre>
            <p v-for="(v, k) in review.people[n].person">
              <template
                v-if="
                  v && String(v) && !['content', 'name'].includes(String(k))
                "
                >{{ personLabels[k] || k }}：{{
                  Array.isArray(v) ? v.join("、") : v
                }}</template
              >
            </p>
          </div>
        </details>
      </div>
    </div>
  </template>
  <button
    v-else-if="
      task.request.kind === 'character' &&
      ['done', 'failed', 'cancelled'].includes(task.status) &&
      drafts.length
    "
    :disabled="busy"
    @click="run('organize-characters')"
  >
    智能整理人物 · {{ drafts.length }} 条
  </button>
  <div v-if="!review" class="line wrap">
    <button v-for="d in drafts" :key="d.id" @click="w.inspect(d)">
      {{ d.meta.title || w.entries.find((e) => e.id === d.target)?.title }} ·
      查看草稿
    </button>
  </div>
</template>
<style scoped>
progress {
  width: 100%;
  height: 6px;
  accent-color: var(--accent, #33776b);
}
.identity {
  padding: 10px 0;
  border-top: 1px solid #8883;
  overflow-wrap: anywhere;
}
.review {
  max-height: 54vh;
  overflow: auto;
  padding: 0 8px;
}
.review > .line {
  position: sticky;
  top: 0;
  background: var(--paper);
  z-index: 1;
}
.identity p:empty {
  display: none;
}
</style>
