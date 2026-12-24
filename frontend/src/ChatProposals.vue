<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { Check, Sparkles } from "lucide-vue-next";
import { actions, stats, useWriter, type Data } from "./store";

const props = defineProps<{ draft: Data }>();
const w = useWriter();
const busy = ref(false);
const selected = ref<number[]>([]);
const proposals = computed<Data[]>(() =>
  Array.isArray(props.draft?.meta?.proposals)
    ? props.draft.meta.proposals
    : [],
);
const selectable = computed(() =>
  proposals.value
    .map((item, index) => (item?.status === "proposed" ? index : -1))
    .filter((index) => index >= 0),
);
watch(
  [() => props.draft?.id, () => selectable.value.join(",")],
  () => {
    selected.value = [...selectable.value];
  },
  { immediate: true },
);
function optionText(proposal: Data) {
  const values: string[] = [];
  if (proposal.mode) values.push("模式：" + proposal.mode);
  if (proposal.scope) values.push("范围：" + proposal.scope);
  if (proposal.level) values.push("级别：" + proposal.level);
  if (proposal.web_search) values.push("允许联网检索");
  if (proposal.target_title || proposal.target)
    values.push("目标：" + (proposal.target_title || proposal.target));
  return values.join(" · ");
}
function taskStatus(proposal: Data) {
  const ids: string[] = Array.isArray(proposal.task_ids)
    ? proposal.task_ids
    : [];
  const tasks = ids
    .map((id) => w.tasks.find((task: Data) => task.id === id))
    .filter((task): task is Data => !!task);
  if (tasks.length)
    return tasks
      .map((task: Data) => stats[task.status] || task.status)
      .join(" / ");
  return proposal.status === "proposed" ? "等待确认" : "";
}
async function run() {
  if (busy.value || !selected.value.length)
    return ElMessage.info("请选择要确认执行的功能");
  const chosen = selected.value
    .map((index) => proposals.value[index])
    .filter(Boolean);
  const summary = chosen
    .map(
      (proposal: Data) =>
        `${actions[proposal.action] || proposal.action}${proposal.instruction ? "：" + proposal.instruction : ""}`,
    )
    .join("\n");
  const confirmed = await ElMessageBox.confirm(
    `确认让 AI 执行以下 ${chosen.length} 项功能？\n\n${summary}`,
    "确认执行功能",
    {
      confirmButtonText: "确认执行",
      cancelButtonText: "暂不执行",
      type: "info",
    },
  ).then(
    () => true,
    () => false,
  );
  if (!confirmed) return;
  busy.value = true;
  try {
    await w.runChatProposals(props.draft.id, selected.value);
    ElMessage.success(`已确认并开始执行 ${chosen.length} 项功能`);
    selected.value = [];
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="chat-proposals" @click.stop>
    <p class="chat-proposals-head">
      <Sparkles />AI 建议执行以下功能（需你确认后才会执行）
    </p>
    <div
      v-for="(proposal, index) in proposals"
      :key="index"
      class="chat-proposal"
      :class="{ disabled: proposal.status !== 'proposed' }"
    >
      <label class="tick">
        <input
          v-if="proposal.status === 'proposed'"
          v-model="selected"
          type="checkbox"
          :value="index"
        />
        <Check v-else />
        <b>{{ actions[proposal.action] || proposal.action }}</b>
        <small v-if="taskStatus(proposal)" class="proposal-status">
          {{ taskStatus(proposal) }}
        </small>
      </label>
      <p v-if="proposal.target_title || proposal.target">
        <small>目标：{{ proposal.target_title || proposal.target }}</small>
      </p>
      <p v-if="optionText(proposal)"><small>{{ optionText(proposal) }}</small></p>
      <p v-if="proposal.reason"><small>理由：{{ proposal.reason }}</small></p>
      <p v-if="proposal.instruction">
        <small>执行要求：{{ proposal.instruction }}</small>
      </p>
      <p v-if="proposal.issue_indices?.length">
        <small>审校问题序号：{{ proposal.issue_indices.join("、") }}</small>
      </p>
    </div>
    <div v-if="selectable.length" class="chat-proposal-actions">
      <button
        type="button"
        class="primary"
        :disabled="busy || !selected.length"
        @click="run"
      >
        <Check />确认执行选中的 {{ selected.length }} 项功能
      </button>
    </div>
  </div>
</template>

<style scoped>
.chat-proposals {
  margin: 10px 0;
  padding: 10px;
  border: 1px solid var(--line);
  border-radius: 8px;
  background: color-mix(in srgb, var(--paper) 88%, var(--accent, #33776b) 12%);
}
.chat-proposals-head {
  margin: 0 0 8px;
  display: flex;
  align-items: center;
  gap: 6px;
  font-weight: 600;
  font-size: 12px;
}
.chat-proposals-head svg {
  width: 14px;
  height: 14px;
}
.chat-proposal {
  padding: 7px 0;
  border-top: 1px solid var(--line);
  font-size: 12px;
  line-height: 1.55;
}
.chat-proposal:first-of-type {
  border-top: 0;
}
.chat-proposal.disabled {
  opacity: 0.72;
}
.chat-proposal p {
  margin: 3px 0 0;
}
.proposal-status {
  margin-left: auto;
  color: var(--muted);
  font-weight: 400;
}
.chat-proposal-actions {
  display: flex;
  justify-content: flex-end;
  margin-top: 8px;
}
</style>
