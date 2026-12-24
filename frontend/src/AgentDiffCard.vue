<script setup lang="ts">
import { computed, ref } from "vue";
import {
  Check,
  CheckCheck,
  X,
  ChevronRight,
  TriangleAlert,
} from "lucide-vue-next";
import { diffRows, summary as diffSummary } from "./diff";
import {
  useAgent,
  toolLabel,
  fieldLabel,
  type AgentApproval,
} from "./agentStore";
import { useWriter } from "./store";

const props = defineProps<{ approval: AgentApproval }>();
const agent = useAgent();
const w = useWriter();
const busy = ref(false);
const showReject = ref(false);
const note = ref("");

const preview = computed<Record<string, any>>(
  () => props.approval?.preview || {},
);
const args = computed<Record<string, any>>(
  () => (props.approval?.arguments as Record<string, any>) || {},
);

const toolName = computed(() => String(props.approval?.tool_name || ""));
const label = computed(() => toolLabel(toolName.value));
const field = computed(() => String(preview.value.field || args.value.field || ""));
const entryId = computed(
  () =>
    String(
      preview.value.entry_id ||
        preview.value.chapter_id ||
        args.value.entry_id ||
        args.value.chapter_id ||
        "",
    ),
);
const target = computed(() => {
  const known = w.entries.find((e) => e.id === entryId.value);
  return String(
    preview.value.title ||
      args.value.title ||
      known?.title ||
      entryId.value ||
      "",
  );
});
const reason = computed(() =>
  String(
    preview.value.summary ||
      args.value.reason ||
      props.approval?.decision_note ||
      "",
  ),
);
function previewText(value: unknown): string {
  if (typeof value === "string") return value;
  if (value === null || value === undefined) return "";
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

const hasDiff = computed(() => {
  const before = preview.value.before;
  const after = preview.value.after;
  const renderable = (value: unknown) =>
    typeof value === "string" || Array.isArray(value) || (value !== null && typeof value === "object");
  return renderable(before) || renderable(after);
});
const rows = computed(() =>
  hasDiff.value
    ? diffRows(previewText(preview.value.before), previewText(preview.value.after))
    : [],
);
const stats = computed(() => diffSummary(rows.value));
const createdText = computed(() => {
  if (toolName.value !== "create_entry") return "";
  return String(preview.value.body || preview.value.content || "");
});
const isTimeline = computed(() => toolName.value === "update_timeline");
const statusText = computed(() =>
  props.approval?.status === "approved"
    ? "已允许"
    : props.approval?.status === "rejected"
      ? "已拒绝"
      : "待审批",
);

async function decide(decision: "approve" | "reject" | "approve_all_turn") {
  if (busy.value) return;
  busy.value = true;
  try {
    await agent.decideApproval(
      props.approval.id,
      decision,
      decision === "reject" ? note.value.trim() : "",
    );
    if (decision === "reject") {
      showReject.value = false;
      note.value = "";
    }
  } catch {
    // api() already surfaced the failure message.
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <div class="agent-diff-card" :data-tool="toolName">
    <div class="agent-diff-head">
      <span class="agent-diff-badge">{{ label }}</span>
      <b v-if="target" class="agent-diff-target">{{ target }}</b>
      <small v-if="field">{{ fieldLabel(field) }}</small>
      <div class="grow" />
      <span class="agent-diff-status" :class="approval.status">{{
        statusText
      }}</span>
    </div>
    <p v-if="reason" class="agent-diff-reason">
      <TriangleAlert v-if="isTimeline" />修改理由：{{ reason }}
    </p>
    <template v-if="hasDiff">
      <div class="agent-diff-meta">
        <small
          >新增 {{ stats.added }} 行 · 删除 {{ stats.removed }} 行 · 共
          {{ rows.length }} 行对比</small
        >
      </div>
      <div class="diff agent-diff">
        <div
          v-for="(row, index) in rows"
          :key="index"
          class="diff-row"
          :class="row.type"
        >
          <span class="no">{{ row.leftNo ?? "" }}</span>
          <span class="left">{{ row.left ?? "" }}</span>
          <span class="no">{{ row.rightNo ?? "" }}</span>
          <span class="right">{{ row.right ?? "" }}</span>
        </div>
      </div>
    </template>
    <pre v-else-if="createdText" class="agent-create-preview">{{ createdText }}</pre>

    <div v-if="approval.status === 'pending'" class="agent-diff-actions">
      <button
        type="button"
        class="primary"
        :disabled="busy"
        @click="decide('approve')"
      >
        <Check />允许修改
      </button>
      <button
        type="button"
        :disabled="busy"
        @click="decide('approve_all_turn')"
      >
        <CheckCheck />本轮全部自动允许
      </button>
      <div class="grow" />
      <button
        type="button"
        class="agent-reject-toggle"
        :disabled="busy"
        :aria-expanded="showReject"
        @click="showReject = !showReject"
      >
        <ChevronRight :class="{ open: showReject }" />拒绝意见
      </button>
    </div>
    <div v-if="approval.status === 'pending' && showReject" class="agent-reject-box">
      <textarea
        v-model="note"
        rows="2"
        placeholder="可选：告诉 Agent 拒绝原因或应如何重做，它会按意见重新修改"
        aria-label="拒绝意见"
      />
      <div class="agent-reject-actions">
        <small>留空则直接拒绝本次修改</small>
        <div class="grow" />
        <button type="button" :disabled="busy" @click="showReject = false">
          取消
        </button>
        <button
          type="button"
          class="danger agent-reject-btn"
          :disabled="busy"
          @click="decide('reject')"
        >
          <X />拒绝
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.agent-diff-card {
  border: 1px solid color-mix(in srgb, var(--accent) 32%, var(--line));
  border-radius: 10px;
  padding: 11px 12px;
  background: var(--paper);
  box-shadow: 0 2px 10px #20372d0d;
  display: flex;
  flex-direction: column;
  gap: 7px;
  font-size: 13px;
  color: var(--ink2);
}
.agent-diff-head {
  display: flex;
  align-items: center;
  gap: 7px;
  min-width: 0;
}
.agent-diff-badge {
  flex: none;
  font-size: 11.5px;
  font-weight: 600;
  color: var(--accent);
  background: var(--wash);
  border-radius: 999px;
  padding: 2px 8px;
}
.agent-diff-target {
  color: var(--ink);
  font-size: 13px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.agent-diff-head small {
  flex: none;
  font-size: 11px;
  padding: 1px 6px;
  border: 1px solid var(--line);
  border-radius: 999px;
}
.agent-diff-status {
  flex: none;
  font-size: 11px;
  color: var(--muted);
}
.agent-diff-status.pending {
  color: #946117;
}
.agent-diff-status.approved {
  color: var(--accent);
}
.agent-diff-status.rejected {
  color: var(--danger);
}
:root.dark .agent-diff-status.pending {
  color: #e7b66f;
}
.agent-diff-reason {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  display: flex;
  align-items: flex-start;
  gap: 5px;
  color: var(--ink2);
  white-space: pre-wrap;
}
.agent-diff-reason svg {
  width: 14px;
  height: 14px;
  flex: none;
  margin-top: 2px;
  color: #d79845;
}
.agent-diff-meta {
  display: flex;
  align-items: center;
  gap: 8px;
}
.agent-diff-meta small {
  font-size: 11px;
}
.agent-diff {
  max-height: 260px;
  overflow: auto;
  margin: 0;
  font-size: 12.5px;
}
.agent-diff .diff-row {
  grid-template-columns: 2.7em minmax(0, 1fr) 2.7em minmax(0, 1fr);
}
.agent-diff .left,
.agent-diff .right {
  min-height: 1.55em;
  padding: 1px 7px;
}
.agent-create-preview {
  max-height: 200px;
  overflow: auto;
  margin: 0;
  padding: 8px 10px;
  border: 1px solid var(--line);
  border-radius: 6px;
  background: var(--panel);
  font-size: 12.5px;
  line-height: 1.65;
  white-space: pre-wrap;
}
.agent-diff-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 2px;
}
.agent-diff-actions button,
.agent-reject-actions button {
  font-size: 12px;
  padding: 6px 10px;
  border: 1px solid var(--line);
  border-radius: 6px;
  color: var(--ink2);
  background: var(--paper);
}
.agent-diff-actions button.primary {
  border-color: transparent;
}
.agent-diff-actions button svg,
.agent-reject-actions button svg {
  width: 14px;
  height: 14px;
}
.agent-diff-actions button svg.open {
  transform: rotate(90deg);
}
.agent-diff-actions button svg {
  transition: transform 0.15s;
}
.agent-reject-toggle {
  color: var(--danger) !important;
}
.agent-reject-box {
  border-top: 1px dashed var(--line);
  padding-top: 8px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.agent-reject-box textarea {
  width: 100%;
  resize: vertical;
  border: 1px solid var(--line);
  border-radius: 6px;
  padding: 7px 9px;
  background: var(--panel);
  color: var(--ink);
  font-size: 12.5px;
  line-height: 1.55;
}
.agent-reject-box textarea:focus {
  border-color: var(--accent);
}
.agent-reject-actions {
  display: flex;
  align-items: center;
  gap: 6px;
}
.agent-reject-actions small {
  font-size: 11px;
}
.agent-reject-btn {
  color: var(--danger) !important;
  border-color: color-mix(in srgb, var(--danger) 40%, var(--line)) !important;
}
</style>
