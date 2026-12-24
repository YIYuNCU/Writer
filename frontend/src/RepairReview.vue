<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { ElMessage } from "element-plus";
import { Eye, WandSparkles } from "lucide-vue-next";
import { api, useWriter, reviewCurrent, type Data } from "./store";

const w = useWriter();
const request = w.repairRequest;
const review = w.memory.find((m) => m.id === request.review_id);
const chapter = w.entries.find((e) => e.id === review?.target);
const draft = review?.draft_id
  ? w.drafts.find((d) => d.id === review.draft_id && d.status === "pending")
  : undefined;
const items = computed(() =>
  (review?.issues || [])
    .map((issue: Data, index: number) => ({ issue, index }))
    .filter(
      (item: { issue: Data }) => !item.issue?.resolved && !item.issue?.cleared,
    ),
);
const selected = ref<number[]>(
  (request.issue_indices?.filter(
    (index: number) =>
      items.value.some((item: { index: number }) => item.index === index),
  ) ?? items.value.map((item: { index: number }) => item.index)).slice(),
);
const instruction = ref<string>(request.instruction);
const preview = ref(""),
  busy = ref(false);
const valid = computed(() => !!review && reviewCurrent(review, chapter));
const ready = computed(
  () =>
    !!chapter &&
    !!review &&
    valid.value &&
    selected.value.length > 0 &&
    !busy.value,
);
watch([instruction, selected], () => (preview.value = ""));
async function submit(look = false) {
  if (!ready.value || !review || !chapter) return;
  busy.value = true;
  try {
    await w.flush();
    const params = {
      project_id: review.project_id,
      kind: "repair",
      target: chapter.id,
      review_id: review.id,
      issue_indices: selected.value,
      instruction: instruction.value,
    };
    if (look) {
      const result = await api("/generations/preview", params);
      preview.value = `${result.model}\n\n${result.prompt}`;
      return;
    }
    const task = await api("/generations", params);
    w.repairContext = {
      target: chapter.id,
      sourceTaskId: request.source_task || "",
      auto: !!request.auto,
    };
    w.activeId = task.id;
    w.side = "AI 助手";
    w.show("");
    ElMessage.success("已提交修复，采纳前不会改动正文");
    await w.refresh(true);
  } finally {
    busy.value = false;
  }
}
</script>
<template>
  <template v-if="chapter && review">
    <b
      >{{ chapter.title }} · {{ draft ? "待采纳草稿" : "已保存正文" }} · v{{
        review.rev
      }}</b
    >
    <p v-if="!valid" class="error" role="alert">
      审校记录已过期，请先重新审校当前{{ draft ? "待采纳草稿" : "正文" }}。
    </p>
    <p v-else-if="review.rev !== chapter.rev">
      当前为 v{{ chapter.rev }}，已核对正文和章纲与审校时一致。
    </p>
    <p v-if="request.auto" class="error" role="alert">
      一致性审校发现严重问题，已自动选中严重冲突项。建议生成修复稿，采纳后将自动重新审校并继续原任务。
    </p>
    <p>勾选要处理的问题。AI 将参考审校摘要和对应文本，生成一份完整的修复稿。</p>
    <details>
      <summary>核对审校来源</summary>
      <p>{{ review.details.summary }}</p>
      <pre>{{ draft?.content ?? chapter.body }}</pre>
    </details>
    <p v-if="!items.length" class="error" role="alert">
      该审校记录的问题已全部人工修复。
    </p>
    <label class="tick issue" v-for="item in items" :key="item.index">
      <input v-model="selected" type="checkbox" :value="item.index" :disabled="busy" />
      <span
        ><b
          >{{
            item.issue.severity === "major" ? "严重" : "提示"
          }}：</b
        >{{ item.issue.evidence }}<br />建议：{{ item.issue.suggestion }}</span
      >
    </label>
    <label
      >补充要求（可选）<textarea
        v-model="instruction"
        :disabled="busy"
        rows="3"
        placeholder="例如：尽量保留原有对话，只调整时间线。"
      />
    </label>
    <div class="line wrap">
      <small>已选 {{ selected.length }} / {{ items.length }} 项</small>
      <div class="grow" />
      <button @click="w.show('')">暂不修复</button>
      <button @click="submit(true)" :disabled="!ready"><Eye />预览请求</button>
      <button class="primary" @click="submit()" :disabled="!ready">
        <WandSparkles />生成修复稿
      </button>
    </div>
    <pre v-if="preview">{{ preview }}</pre>
  </template>
  <p v-else>找不到对应的审校记录，请重新审校。</p>
</template>
<style scoped>
.issue {
  align-items: baseline;
  margin: 12px 0;
  line-height: 1.7;
  overflow-wrap: anywhere;
}
pre {
  max-height: 32vh;
  overflow: auto;
}
</style>
