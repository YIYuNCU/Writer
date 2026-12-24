<script setup lang="ts">
import {
  computed,
  nextTick,
  onBeforeUnmount,
  onMounted,
  ref,
  watch,
} from "vue";
import { ElMessage, ElMessageBox, ElDialog } from "element-plus";
import {
  ArrowUp,
  Brain,
  Check,
  ChevronRight,
  Gauge,
  ListChecks,
  Loader2,
  Minimize2,
  Plus,
  RotateCcw,
  Settings2,
  ShieldCheck,
  Sparkles,
  Square,
  Trash2,
  TriangleAlert,
  X,
} from "lucide-vue-next";
import { useWriter, type Data } from "./store";
import AgentDiffCard from "./AgentDiffCard.vue";
import {
  useAgent,
  toolLabel,
  summarizeToolArgs,
  formatCompactTokens,
  formatPercent,
  formatOutputRate,
  REASONING_EFFORT_OPTIONS,
  CONTEXT_LIMIT_PRESETS,
  DEFAULT_COMPACT_RATIO,
  parseContextLimitInput,
  type AgentCheckpoint,
  type AgentMessage,
  type AgentMode,
  type AgentReasoningEffort,
} from "./agentStore";

const w = useWriter();
const agent = useAgent();

const modes: { value: AgentMode; label: string; title: string }[] = [
  { value: "plan", label: "规划 (Plan)", title: "只读调研并提交执行计划" },
  { value: "ask", label: "审阅 (Ask)", title: "每次修改前请求审批与 Diff 确认" },
  { value: "auto", label: "全自动 (Auto)", title: "自动执行读写与检查" },
];
const statusLabels: Record<string, string> = {
  idle: "空闲",
  running: "运行中",
  awaiting_approval: "待审批",
  paused: "已暂停",
  failed: "失败",
  cancelled: "已取消",
};
const examples = [
  "排查当前章节与前文设定/时间线的矛盾并修复",
  "检查本章 AI 味与重复表达并润色",
  "规划下一章大纲并起草正文",
];

const prompt = ref("");
const composing = ref(false);
const follow = ref(true);
const showCompacted = ref(false);
const compacting = ref(false);
const bodyEl = ref<HTMLElement | null>(null);
const inputEl = ref<HTMLTextAreaElement | null>(null);
const rulesOpen = ref(false);
const rulesText = ref("");

const currentMode = computed<AgentMode>(() => agent.session?.mode || "ask");
const currentEffort = computed<AgentReasoningEffort>(() => {
  const raw =
    agent.session?.reasoning_effort ??
    (agent.session?.meta?.reasoning_effort as AgentReasoningEffort | undefined) ??
    agent.preferredEffort;
  return (raw || "") as AgentReasoningEffort;
});
const currentEffortTitle = computed(() => {
  const opt = REASONING_EFFORT_OPTIONS.find(
    (item) => item.value === currentEffort.value,
  );
  return `思考强度：${opt ? `${opt.label}（${opt.title}）` : "默认"}`;
});
const isRunning = computed(
  () => agent.sending || agent.session?.status === "running",
);
const busy = computed(() => agent.loading || isRunning.value);
const hasSelection = computed(() => !!w.sel?.selection);
const selectionPreview = computed(() =>
  shortText(String(w.sel?.selection || ""), 86),
);

const modelContextLimit = computed(() => {
  const profileId =
    agent.session?.profile_id ||
    w.book?.info?.routes?.chat ||
    w.book?.info?.default;
  const profile = w.profiles.find((p) => p.id === profileId);
  return Number(profile?.settings?.context || 32768);
});
const configuredContextLimit = computed(() => {
  const raw =
    agent.session?.context_limit ??
    (agent.session?.meta?.context_limit as number | undefined) ??
    agent.preferredContextLimit;
  const n = Number(raw || 0);
  return Number.isFinite(n) && n >= 1024 ? Math.round(n) : 0;
});
const contextLimitOptions = computed(() => {
  const base = CONTEXT_LIMIT_PRESETS.map((item) =>
    item.value === 0
      ? {
          value: 0,
          label: `模型默认 (${formatCompactTokens(modelContextLimit.value)})`,
        }
      : item,
  );
  const current = configuredContextLimit.value;
  if (current >= 1024 && !base.some((item) => item.value === current)) {
    base.push({
      value: current,
      label: `自定义 (${formatCompactTokens(current)})`,
    });
  }
  return base;
});
const contextLimit = computed(() => {
  if (configuredContextLimit.value >= 1024) return configuredContextLimit.value;
  if (agent.stats?.context_limit) return agent.stats.context_limit;
  return modelContextLimit.value;
});
const compactRatio = computed(() => {
  const raw =
    agent.session?.compact_ratio ??
    agent.stats?.compact_ratio ??
    DEFAULT_COMPACT_RATIO;
  const n = Number(raw);
  return Number.isFinite(n) && n >= 0.5 && n <= 0.95 ? n : DEFAULT_COMPACT_RATIO;
});
const compactPercent = computed(() => Math.round(compactRatio.value * 100));
const compactThreshold = computed(
  () =>
    agent.stats?.compact_threshold ||
    Math.floor(contextLimit.value * compactRatio.value),
);
const contextConfigTitle = computed(
  () =>
    `模型上下文上限：${contextLimit.value.toLocaleString()} tokens（默认 ${compactPercent.value}% 即 ${compactThreshold.value.toLocaleString()} tokens 自动压缩）`,
);
const contextTokens = computed(() => agent.stats?.context_tokens ?? 0);
const contextRatio = computed(() => {
  if (
    agent.stats &&
    agent.stats.context_limit === contextLimit.value
  ) {
    return agent.stats.context_ratio;
  }
  return contextLimit.value > 0
    ? Math.round((contextTokens.value * 1000) / contextLimit.value) / 10
    : 0;
});
const contextLevel = computed(() => {
  if (contextRatio.value >= compactPercent.value) return "danger";
  if (contextRatio.value >= Math.max(50, compactPercent.value - 15)) return "warn";
  return "";
});
const contextText = computed(() => {
  if (!agent.stats) return `0 / ${formatCompactTokens(contextLimit.value)}`;
  return `${formatCompactTokens(contextTokens.value)} / ${formatCompactTokens(
    contextLimit.value,
  )} (${formatPercent(contextRatio.value)})`;
});
const contextTitle = computed(
  () =>
    `当前上下文长度：${contextTokens.value.toLocaleString()} / ${contextLimit.value.toLocaleString()} tokens（占比 ${formatPercent(
      contextRatio.value,
    )}，自动压缩线 ${compactPercent.value}% / ${compactThreshold.value.toLocaleString()} tokens）`,
);
const cacheHitText = computed(() =>
  formatPercent(agent.stats?.cache_hit_rate ?? null),
);
const cacheHitTitle = computed(() => {
  const s = agent.stats;
  if (!s || !s.input_tokens) return "缓存命中率：暂无输入统计";
  const last =
    s.last_cache_hit_rate !== null && s.last_cache_hit_rate !== undefined
      ? `；最近一步 ${formatPercent(s.last_cache_hit_rate)}（${s.last_cache_read_tokens.toLocaleString()} / ${s.last_input_tokens.toLocaleString()}）`
      : "";
  return `累计缓存命中率：${formatPercent(s.cache_hit_rate)}（缓存读 ${s.cache_read_tokens.toLocaleString()} / 输入 ${s.input_tokens.toLocaleString()} tokens）${last}`;
});
const effectiveOutputRate = computed(() => {
  if (isRunning.value && agent.liveOutputRate) return agent.liveOutputRate;
  return agent.stats?.output_rate ?? agent.stats?.avg_output_rate ?? null;
});
const outputRateText = computed(() =>
  formatOutputRate(effectiveOutputRate.value),
);
const outputRateTitle = computed(() => {
  const s = agent.stats;
  if (isRunning.value && agent.liveOutputRate) {
    return `实时输出速率：约 ${formatOutputRate(agent.liveOutputRate)}`;
  }
  if (!s || !s.output_tokens) return "输出率：暂无输出统计";
  const parts = [
    `最近输出速率：${formatOutputRate(s.output_rate)}`,
    `会话平均：${formatOutputRate(s.avg_output_rate)}`,
    `累计输出：${s.output_tokens.toLocaleString()} tokens`,
  ];
  if (s.output_ratio !== null && s.output_ratio !== undefined) {
    parts.push(`输出占比：${formatPercent(s.output_ratio)}`);
  }
  return parts.join(" · ");
});

const visibleMessages = computed(() =>
  agent.messages.filter((m) => {
    if (m.role === "system_summary") return true;
    return showCompacted.value || !m.compacted;
  }),
);
const compactedCount = computed(
  () => agent.messages.filter((m) => m.compacted).length,
);
const hasSummaryMessage = computed(() =>
  agent.messages.some((m) => m.role === "system_summary"),
);
const linkedToolIds = computed(() => {
  const ids = new Set<string>();
  for (const m of agent.messages) {
    if (m.role !== "assistant") continue;
    for (const call of assistantCalls(m)) {
      if (call?.id) ids.add(String(call.id));
    }
  }
  return ids;
});
const toolResults = computed(() => {
  const map = new Map<string, ToolOutcome>();
  for (const m of agent.messages) {
    if (m.role !== "tool") continue;
    const id = String(m.tool_call_id || "");
    if (id) map.set(id, parseToolContent(m.content, m));
  }
  return map;
});
const lastVisibleIdByTurn = computed(() => {
  const map = new Map<string, string>();
  for (const m of visibleMessages.value) {
    if (m.turn_id) map.set(m.turn_id, m.id);
  }
  return map;
});
const cpByTurn = computed(() => {
  const map = new Map<string, AgentCheckpoint>();
  for (const cp of agent.checkpoints) {
    if (!cp.restored && cp.turn_id) map.set(cp.turn_id, cp);
  }
  return map;
});
const visibleTurns = computed(() => {
  const turns = new Set<string>();
  for (const m of visibleMessages.value) if (m.turn_id) turns.add(m.turn_id);
  return turns;
});
const orphanCheckpoints = computed(() =>
  agent.checkpoints.filter(
    (cp) => !cp.restored && cp.turn_id && !visibleTurns.value.has(cp.turn_id),
  ),
);
const empty = computed(
  () =>
    !agent.loading &&
    !visibleMessages.value.length &&
    !agent.pendingApprovals.length &&
    !agent.streamingText &&
    !agent.streamingReasoning &&
    !agent.runningTools.length &&
    !agent.sending,
);

interface ToolOutcome {
  ok: boolean;
  summary: string;
  error: string;
  hint: string;
  content: string;
}

function shortText(value: string, max = 40): string {
  const text = String(value || "").replace(/\s+/g, " ").trim();
  const chars = [...text];
  return chars.length > max ? chars.slice(0, max).join("") + "…" : text;
}

function sessionLabel(s: Data): string {
  return `${s.title || "新会话"} · ${statusLabels[s.status] || s.status || "空闲"}`;
}

function entryTitle(id: string): string {
  return w.entries.find((e) => e.id === id)?.title || id;
}

function assistantCalls(m: AgentMessage): Data[] {
  return Array.isArray(m.tool_calls) ? (m.tool_calls as Data[]) : [];
}

function parseToolContent(content: string, m?: AgentMessage): ToolOutcome {
  let parsed: Data = {};
  try {
    const value = JSON.parse(content);
    parsed = value && typeof value === "object" ? value : { summary: String(value) };
  } catch {
    parsed = { summary: String(content || "") };
  }
  const metaOk = m?.meta?.ok;
  const ok =
    typeof parsed.ok === "boolean"
      ? parsed.ok
      : typeof metaOk === "boolean"
        ? metaOk
        : true;
  return {
    ok,
    summary: String(parsed.summary || ""),
    error: String(parsed.error || ""),
    hint: String(parsed.hint || ""),
    content: String(content || ""),
  };
}

function toolResult(callId: string): ToolOutcome | undefined {
  return callId ? toolResults.value.get(callId) : undefined;
}

function standaloneTool(m: AgentMessage): ToolOutcome {
  return parseToolContent(m.content, m);
}

function prettyContent(content: string): string {
  try {
    return JSON.stringify(JSON.parse(content), null, 2);
  } catch {
    return content || "";
  }
}

function prettyJson(value: unknown): string {
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value ?? "");
  }
}

function selectionOf(m: AgentMessage): string {
  const meta = m.meta || {};
  const value =
    meta.selection ||
    meta.selection_text ||
    meta.selected_text ||
    meta.quote ||
    "";
  return typeof value === "string" ? value : "";
}

function planOf(m: AgentMessage): Data {
  const plan = m.meta?.plan;
  return plan && typeof plan === "object" ? (plan as Data) : {};
}

function planSummaryOf(m: AgentMessage): string {
  return String(planOf(m).summary || "");
}

function planStepTexts(m: AgentMessage): string[] {
  const steps = planOf(m).steps;
  if (!Array.isArray(steps)) return [];
  return steps.map((step: unknown) => {
    if (typeof step === "string") return step;
    if (step && typeof step === "object") {
      const item = step as Data;
      return String(
        item.title ||
          item.step ||
          item.description ||
          item.action ||
          JSON.stringify(item),
      );
    }
    return String(step ?? "");
  });
}

function planTargetsOf(m: AgentMessage): { id: string; title: string }[] {
  const targets = planOf(m).target_entry_ids;
  if (!Array.isArray(targets)) return [];
  return targets
    .filter((id: unknown) => !!id)
    .map((id: unknown) => {
      const value = String(id);
      return { id: value, title: entryTitle(value) };
    });
}

function changeCount(cp: AgentCheckpoint | undefined): number {
  if (!cp) return 0;
  return Math.max(
    1,
    (Array.isArray(cp.snapshots) ? cp.snapshots.length : 0) +
      (Array.isArray(cp.timeline_snapshots)
        ? cp.timeline_snapshots.length
        : 0),
  );
}

function isTurnEnd(m: AgentMessage): boolean {
  return !!m.turn_id && lastVisibleIdByTurn.value.get(m.turn_id) === m.id;
}

function turnChangeCount(m: AgentMessage): number {
  return m.turn_id ? changeCount(cpByTurn.value.get(m.turn_id)) : 0;
}

function turnRewind(m: AgentMessage) {
  const cp = m.turn_id ? cpByTurn.value.get(m.turn_id) : undefined;
  if (cp) void rewind(cp);
}

function escapeHtml(text: string): string {
  return String(text || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function inlineMarkdown(text: string): string {
  return escapeHtml(text)
    .replace(/`([^`]+)`/g, "<code>$1</code>")
    .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
    .replace(
      /\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
      '<a href="$2" target="_blank" rel="noopener">$1</a>',
    );
}

function renderMarkdown(source: string): string {
  const text = String(source || "").replace(/\r\n/g, "\n");
  if (!text) return "";
  const chunks = text.split(/```/);
  return chunks
    .map((chunk, index) => {
      if (index % 2 === 1) {
        const breakIndex = chunk.indexOf("\n");
        const lang =
          breakIndex >= 0 ? chunk.slice(0, breakIndex).trim() : "";
        const code = breakIndex >= 0 ? chunk.slice(breakIndex + 1) : chunk;
        return `<pre${
          lang ? ` data-lang="${escapeHtml(lang)}"` : ""
        }><code>${escapeHtml(code)}</code></pre>`;
      }
      return chunk
        .split("\n")
        .map((line) => {
          const heading = line.match(/^(#{1,4})\s+(.*)$/);
          if (heading)
            return `<div class="md-h md-h${heading[1].length}">${inlineMarkdown(
              heading[2],
            )}</div>`;
          const bullet = line.match(/^\s*[-*]\s+(.*)$/);
          if (bullet)
            return `<div class="md-li">• ${inlineMarkdown(bullet[1])}</div>`;
          if (!line.trim()) return "<br>";
          return `<div class="md-p">${inlineMarkdown(line)}</div>`;
        })
        .join("");
    })
    .join("");
}

function onScroll() {
  const el = bodyEl.value;
  if (!el) return;
  follow.value = el.scrollHeight - el.scrollTop - el.clientHeight < 64;
}

function scrollBottom() {
  follow.value = true;
  void nextTick(() => {
    const el = bodyEl.value;
    if (el) el.scrollTop = el.scrollHeight;
  });
}

function useExample(text: string) {
  prompt.value = text;
  void nextTick(() => inputEl.value?.focus());
}

function onCompositionStart() {
  composing.value = true;
}

function onCompositionEnd() {
  composing.value = false;
}

function onKeydown(event: KeyboardEvent) {
  if (event.key !== "Enter" || event.shiftKey) return;
  if (
    composing.value ||
    event.isComposing ||
    (event as KeyboardEvent & { keyCode?: number }).keyCode === 229
  )
    return;
  event.preventDefault();
  void send();
}

function clearSelection() {
  w.sel.selection = "";
}

async function send() {
  const text = prompt.value.trim();
  if (!text || busy.value) return;
  if (!w.model) {
    ElMessage.info("请先在设置中配置默认模型");
    w.show("设置");
    return;
  }
  const original = prompt.value;
  prompt.value = "";
  try {
    await agent.sendPrompt(text);
    scrollBottom();
  } catch {
    if (!prompt.value) prompt.value = original;
  }
}

async function stop() {
  try {
    await agent.stop();
  } catch {
    // api() already surfaced the failure message.
  }
}

async function continueTurn() {
  try {
    await agent.continueTurn(10);
    scrollBottom();
  } catch {
    // api() already surfaced the failure message.
  }
}

async function compact() {
  if (!agent.currentId || compacting.value) return;
  compacting.value = true;
  try {
    const result = await agent.compact();
    if (result?.skipped) ElMessage.info("当前上下文无需压缩");
    else if (result?.saved_tokens)
      ElMessage.success(`上下文已压缩，节省约 ${result.saved_tokens} tokens`);
    else ElMessage.success("上下文已压缩");
    scrollBottom();
  } catch {
    // api() already surfaced the failure message.
  } finally {
    compacting.value = false;
  }
}

async function onSelectSession(event: Event) {
  const id = (event.target as HTMLSelectElement).value;
  if (!id || id === agent.currentId) return;
  try {
    await agent.selectSession(id);
    scrollBottom();
  } catch {
    // api() already surfaced the failure message.
  }
}

async function newSession() {
  try {
    await agent.createSession(w.book.id, currentMode.value);
    ElMessage.success("已新建会话");
    scrollBottom();
  } catch {
    // api() already surfaced the failure message.
  }
}

async function removeSession() {
  if (!agent.currentId) return;
  const name = agent.session?.title || "当前会话";
  const ok = await ElMessageBox.confirm(
    `删除会话「${name}」及其消息记录？此操作不可撤销。`,
    "删除会话",
    { confirmButtonText: "删除会话", cancelButtonText: "取消" },
  ).then(
    () => true,
    () => false,
  );
  if (!ok) return;
  try {
    await agent.deleteSession(agent.currentId);
    ElMessage.success("会话已删除");
  } catch {
    // api() already surfaced the failure message.
  }
}

async function switchMode(mode: AgentMode) {
  if (agent.loading) return;
  if (!agent.currentId && !w.book.id) return;
  try {
    await agent.switchMode(mode, w.book.id);
  } catch {
    // api() already surfaced the failure message.
  }
}

async function onChangeEffort(event: Event) {
  const effort = (event.target as HTMLSelectElement)
    .value as AgentReasoningEffort;
  if (agent.loading) return;
  try {
    await agent.updateReasoningEffort(effort);
  } catch {
    // api() already surfaced the failure message.
  }
}

async function onChangeContextLimit(event: Event) {
  const select = event.target as HTMLSelectElement;
  const raw = select.value;
  if (agent.loading) return;
  if (raw === "custom") {
    select.value = String(configuredContextLimit.value);
    const result = await ElMessageBox.prompt(
      "输入模型上下文上限（tokens），支持如 64k、128000、1m；达到 80% 时自动压缩上下文。",
      "自定义模型上下文",
      {
        confirmButtonText: "确定",
        cancelButtonText: "取消",
        inputValue: String(contextLimit.value),
        inputValidator: (value) =>
          parseContextLimitInput(value) !== null ||
          "请输入 1024 ～ 2,000,000 之间的数字（支持 k/m 后缀）",
      },
    ).then(
      (res) => parseContextLimitInput(res.value),
      () => null,
    );
    if (result === null) return;
    try {
      await agent.updateContextLimit(result);
    } catch {
      // api() already surfaced the failure message.
    }
    return;
  }
  const next = Number(raw || 0);
  try {
    await agent.updateContextLimit(Number.isFinite(next) ? next : 0);
  } catch {
    // api() already surfaced the failure message.
  }
}

async function approvePlan(mode: "ask" | "auto") {
  if (busy.value) return;
  try {
    await agent.approvePlan(mode);
    ElMessage.success(
      mode === "auto"
        ? "已批准计划，Agent 将自动执行"
        : "已批准计划，Agent 将逐项请求确认",
    );
    scrollBottom();
  } catch {
    // api() already surfaced the failure message.
  }
}

async function rewind(cp: AgentCheckpoint) {
  if (agent.sending) return;
  const count = changeCount(cp);
  const ok = await ElMessageBox.confirm(
    `确认将本轮修改的 ${count} 处内容回滚到 Agent 执行前的状态？${
      w.dirty ? "当前编辑器有未保存修改，请先保存或处理。" : ""
    }`,
    "回滚本轮修改",
    { confirmButtonText: "确认回滚", cancelButtonText: "取消" },
  ).then(
    () => true,
    () => false,
  );
  if (!ok) return;
  try {
    await agent.rewind(cp.id);
    ElMessage.success("已回滚本轮修改");
    scrollBottom();
  } catch {
    // api() already surfaced the failure message.
  }
}

function openRules() {
  rulesText.value = String(w.book?.info?.agent_rules || "");
  rulesOpen.value = true;
}

async function saveRules() {
  try {
    await w.flush();
    const info = { ...(w.book.info || {}), agent_rules: rulesText.value.trim() };
    await w.saveBook({ ...w.book, info });
    ElMessage.success("创作规则已保存");
    rulesOpen.value = false;
  } catch {
    // api() already surfaced the failure message.
  }
}

watch(
  () => agent.currentId,
  () => {
    follow.value = true;
    scrollBottom();
  },
);
watch(
  () => [
    agent.messages.length,
    agent.messages[agent.messages.length - 1]?.id,
    agent.messages[agent.messages.length - 1]?.content,
    agent.streamingText,
    agent.streamingReasoning,
    agent.runningTools.length,
    agent.pendingApprovals.length,
    agent.checkpoints.length,
    agent.session?.status,
    agent.sending,
  ],
  () => {
    if (!follow.value) return;
    void nextTick(() => {
      const el = bodyEl.value;
      if (el) el.scrollTop = el.scrollHeight;
    });
  },
);
watch(
  () => w.book.id,
  (id, old) => {
    if (!id || id === old) return;
    agent.disconnect();
    follow.value = true;
    showCompacted.value = false;
    void agent.loadSessions(id).catch(() => {});
  },
);

onMounted(() => {
  if (w.book.id) void agent.loadSessions(w.book.id).catch(() => {});
});
onBeforeUnmount(() => {
  agent.disconnect();
});
</script>

<template>
  <div class="agent-panel" :class="{ expanded: w.agentExpanded }">
    <div class="agent-toolbar">
      <div class="agent-row">
        <select
          class="agent-session"
          :value="agent.currentId"
          title="切换会话"
          aria-label="切换会话"
          @change="onSelectSession"
        >
          <option value="" disabled>
            {{ agent.sessions.length ? "选择会话" : "暂无会话" }}
          </option>
          <option v-for="s in agent.sessions" :key="s.id" :value="s.id">
            {{ sessionLabel(s) }}
          </option>
        </select>
        <button
          type="button"
          class="agent-icon-btn"
          title="新建会话"
          aria-label="新建会话"
          :disabled="agent.loading || !w.book.id"
          @click="newSession"
        >
          <Plus />
        </button>
        <button
          type="button"
          class="agent-icon-btn"
          title="删除会话"
          aria-label="删除会话"
          :disabled="!agent.currentId || agent.loading"
          @click="removeSession"
        >
          <Trash2 />
        </button>
      </div>
      <div class="agent-modes" role="group" aria-label="Agent 模式">
        <button
          v-for="m in modes"
          :key="m.value"
          type="button"
          :class="{ active: currentMode === m.value }"
          :aria-pressed="currentMode === m.value"
          :title="m.title"
          :disabled="agent.loading || (!agent.currentId && !w.book.id)"
          @click="switchMode(m.value)"
        >
          {{ m.label }}
        </button>
      </div>
      <div class="agent-row agent-meta">
        <label class="agent-effort" :title="currentEffortTitle">
          <Brain />
          <span>思考</span>
          <select
            :value="currentEffort"
            aria-label="思考强度"
            :disabled="agent.loading"
            @change="onChangeEffort"
          >
            <option
              v-for="opt in REASONING_EFFORT_OPTIONS"
              :key="opt.value || 'default'"
              :value="opt.value"
            >
              {{ opt.label }}
            </option>
          </select>
        </label>
        <label class="agent-effort agent-context-select" :title="contextConfigTitle">
          <Gauge />
          <span>上下文</span>
          <select
            :value="String(configuredContextLimit)"
            aria-label="模型上下文"
            :disabled="agent.loading"
            @change="onChangeContextLimit"
          >
            <option
              v-for="opt in contextLimitOptions"
              :key="opt.value"
              :value="String(opt.value)"
            >
              {{ opt.label }}
            </option>
            <option value="custom">自定义…</option>
          </select>
        </label>
        <button
          type="button"
          class="agent-mini-btn"
          title="压缩上下文 (/compact)"
          :disabled="!agent.currentId || compacting || busy"
          @click="compact"
        >
          <Minimize2 />压缩上下文
        </button>
        <small class="agent-tokens" title="当前会话累计消耗 tokens">
          已用 {{ (agent.session?.total_tokens || 0).toLocaleString() }} tokens
        </small>
        <div class="grow" />
        <button
          type="button"
          class="agent-mini-btn"
          title="作品创作规则"
          @click="openRules"
        >
          <Settings2 />创作规则
        </button>
      </div>
    </div>

    <div class="agent-body scroll" ref="bodyEl" @scroll.passive="onScroll">
      <div v-if="agent.loading && !agent.messages.length" class="agent-loading">
        <Loader2 class="spin" /><small>正在加载会话…</small>
      </div>

      <div v-if="empty" class="agent-empty">
        <div class="agent-empty-head"><Sparkles /><b>写作 Agent</b></div>
        <p>
          阅读大纲、正文、资料与时间线，按你的授权修改条目、审校一致性并规划章节。先描述目标，再选择「规划 / 审阅 / 全自动」模式。
        </p>
        <div class="agent-examples">
          <button
            v-for="example in examples"
            :key="example"
            type="button"
            @click="useExample(example)"
          >
            {{ example }}
          </button>
        </div>
      </div>

      <div
        v-if="compactedCount && !hasSummaryMessage"
        class="agent-summary agent-summary-top"
      >
        <button
          type="button"
          class="agent-history-toggle"
          @click="showCompacted = !showCompacted"
        >
          {{
            showCompacted
              ? "折叠已压缩历史"
              : `展开已压缩历史（${compactedCount} 条）`
          }}
        </button>
      </div>

      <template v-for="m in visibleMessages" :key="m.id">
        <div v-if="m.role === 'user'" class="agent-msg user">
          <div v-if="selectionOf(m)" class="agent-quote">
            <small>引用选区</small>「{{ shortText(selectionOf(m), 120) }}」
          </div>
          <div class="agent-bubble user">{{ m.content }}</div>
        </div>

        <div
          v-else-if="m.role === 'assistant'"
          class="agent-msg assistant"
        >
          <details v-if="m.reasoning" class="agent-reasoning">
            <summary>思考过程</summary>
            <pre>{{ m.reasoning }}</pre>
          </details>
          <div
            v-if="m.content"
            class="agent-bubble assistant agent-markdown"
            v-html="renderMarkdown(m.content)"
          ></div>
          <div v-if="assistantCalls(m).length" class="agent-tools">
            <details
              v-for="(call, ci) in assistantCalls(m)"
              :key="call.id || ci"
              class="agent-tool"
              :class="{
                failed: toolResult(call.id) && toolResult(call.id)?.ok === false,
              }"
            >
              <summary>
                <ChevronRight class="agent-chev" />
                <span class="agent-tool-icon">
                  <Loader2 v-if="!toolResult(call.id)" class="spin" />
                  <Check v-else-if="toolResult(call.id)?.ok !== false" />
                  <X v-else />
                </span>
                <b>{{ toolLabel(String(call.name || "")) }}</b>
                <span class="agent-tool-args">{{
                  summarizeToolArgs(String(call.name || ""), call.arguments)
                }}</span>
              </summary>
              <div class="agent-tool-body">
                <template
                  v-if="
                    call.arguments &&
                    typeof call.arguments === 'object' &&
                    Object.keys(call.arguments).length
                  "
                >
                  <small>参数</small>
                  <pre>{{ prettyJson(call.arguments) }}</pre>
                </template>
                <template v-if="toolResult(call.id)">
                  <p v-if="toolResult(call.id)?.summary" class="agent-tool-summary">
                    <small>{{ toolResult(call.id)?.summary }}</small>
                  </p>
                  <p v-if="toolResult(call.id)?.error" class="error">
                    <small>{{ toolResult(call.id)?.error }}</small>
                  </p>
                  <p v-if="toolResult(call.id)?.hint">
                    <small>{{ toolResult(call.id)?.hint }}</small>
                  </p>
                </template>
              </div>
            </details>
          </div>
        </div>

        <div v-else-if="m.role === 'plan'" class="agent-plan">
          <div class="agent-plan-head"><ListChecks /><b>执行计划</b></div>
          <p v-if="planSummaryOf(m)" class="agent-plan-summary">
            {{ planSummaryOf(m) }}
          </p>
          <ol v-if="planStepTexts(m).length" class="agent-plan-steps">
            <li v-for="(step, si) in planStepTexts(m)" :key="si">
              {{ step }}
            </li>
          </ol>
          <p v-else-if="!planSummaryOf(m)" class="agent-plan-summary">
            {{ m.content }}
          </p>
          <div v-if="planTargetsOf(m).length" class="agent-plan-targets">
            <small>涉及条目：</small>
            <span
              v-for="t in planTargetsOf(m)"
              :key="t.id"
              class="agent-plan-target"
              >{{ t.title }}</span
            >
          </div>
          <div class="agent-plan-actions">
            <button
              type="button"
              class="primary"
              :disabled="busy || !agent.currentId"
              @click="approvePlan('auto')"
            >
              <Check />批准并自动执行 (Auto)
            </button>
            <button
              type="button"
              :disabled="busy || !agent.currentId"
              @click="approvePlan('ask')"
            >
              <ShieldCheck />批准并逐项审阅 (Ask)
            </button>
          </div>
        </div>

        <div
          v-else-if="m.role === 'system_summary'"
          class="agent-summary"
        >
          <div class="agent-summary-line">
            <span>上下文压缩分界线</span>
          </div>
          <p class="agent-summary-text">{{ m.content }}</p>
          <button
            v-if="compactedCount"
            type="button"
            class="agent-history-toggle"
            @click="showCompacted = !showCompacted"
          >
            {{
              showCompacted
                ? "折叠已压缩历史"
                : `展开已压缩历史（${compactedCount} 条）`
            }}
          </button>
        </div>

        <details
          v-else-if="
            m.role === 'tool' && !linkedToolIds.has(m.tool_call_id || '')
          "
          class="agent-tool standalone"
          :class="{ failed: !standaloneTool(m).ok }"
        >
          <summary>
            <ChevronRight class="agent-chev" />
            <span class="agent-tool-icon">
              <Check v-if="standaloneTool(m).ok" />
              <X v-else />
            </span>
            <b>{{ toolLabel(m.tool_name || "") }}</b>
            <span class="agent-tool-args">{{
              standaloneTool(m).summary || standaloneTool(m).error
            }}</span>
          </summary>
          <div class="agent-tool-body">
            <pre>{{ prettyContent(m.content) }}</pre>
          </div>
        </details>

        <div v-if="isTurnEnd(m) && turnChangeCount(m)" class="agent-checkpoint">
          <span>本轮改动了 {{ turnChangeCount(m) }} 处</span>
          <button
            type="button"
            class="agent-rewind"
            :disabled="agent.sending"
            @click="turnRewind(m)"
          >
            <RotateCcw />回滚本轮
          </button>
        </div>
      </template>

      <div
        v-for="cp in orphanCheckpoints"
        :key="'cp-' + cp.id"
        class="agent-checkpoint"
      >
        <span>本轮改动了 {{ changeCount(cp) }} 处</span>
        <button
          type="button"
          class="agent-rewind"
          :disabled="agent.sending"
          @click="rewind(cp)"
        >
          <RotateCcw />回滚本轮
        </button>
      </div>

      <div
        v-if="
          agent.streamingReasoning ||
          agent.streamingText ||
          agent.runningTools.length ||
          ((agent.sending || agent.session?.status === 'running') &&
            !agent.pendingApprovals.length)
        "
        class="agent-stream"
      >
        <details v-if="agent.streamingReasoning" class="agent-reasoning" open>
          <summary>思考过程</summary>
          <pre>{{ agent.streamingReasoning }}</pre>
        </details>
        <div
          v-if="agent.streamingText"
          class="agent-bubble assistant agent-markdown"
          v-html="renderMarkdown(agent.streamingText)"
        ></div>
        <div v-if="agent.runningTools.length" class="agent-running-tools">
          <div
            v-for="tool in agent.runningTools"
            :key="tool.id"
            class="agent-running-tool"
          >
            <Loader2 class="spin" />
            <b>{{ toolLabel(tool.name) }}</b>
            <small>{{ tool.args }}</small>
          </div>
        </div>
        <div
          v-if="
            !agent.streamingText &&
            !agent.streamingReasoning &&
            !agent.runningTools.length &&
            (agent.sending || agent.session?.status === 'running')
          "
          class="agent-thinking"
        >
          <Loader2 class="spin" /><small>Agent 正在思考…</small>
        </div>
      </div>

      <div v-if="agent.pendingApprovals.length" class="agent-approvals">
        <div class="agent-section-title">
          待审批修改（{{ agent.pendingApprovals.length }}）
        </div>
        <AgentDiffCard
          v-for="a in agent.pendingApprovals"
          :key="a.id"
          :approval="a"
        />
      </div>

      <div v-if="agent.session?.status === 'paused'" class="agent-paused">
        <TriangleAlert />
        <span>已达本轮步数上限</span>
        <div class="grow" />
        <button
          type="button"
          class="primary"
          :disabled="agent.sending"
          @click="continueTurn"
        >
          <ChevronRight />继续执行 (+10 步)
        </button>
      </div>

      <button
        v-if="!follow"
        type="button"
        class="agent-follow"
        @click="scrollBottom"
      >
        <ArrowUp />回到底部
      </button>
    </div>

    <div class="agent-composer">
      <div v-if="hasSelection" class="agent-selection-badge">
        <span>引用选区「{{ selectionPreview }}」</span>
        <button
          type="button"
          title="移除选区引用"
          aria-label="移除选区引用"
          @click="clearSelection"
        >
          <X />
        </button>
      </div>
      <textarea
        ref="inputEl"
        v-model="prompt"
        rows="3"
        placeholder="描述你想让 Agent 完成的任务… Enter 发送 · Shift+Enter 换行"
        aria-label="Agent 指令"
        @keydown="onKeydown"
        @compositionstart="onCompositionStart"
        @compositionend="onCompositionEnd"
      />
      <div class="agent-composer-actions">
        <small v-if="isRunning" class="agent-running-hint">Agent 运行中…</small>
        <small v-else>Enter 发送 · Shift+Enter 换行</small>
        <div class="grow" />
        <button
          v-if="isRunning"
          type="button"
          class="danger agent-stop"
          title="停止"
          @click="stop"
        >
          <Square />停止
        </button>
        <button
          v-else
          type="button"
          class="primary agent-send"
          title="发送"
          :disabled="!prompt.trim() || agent.loading || !w.book.id"
          @click="send"
        >
          <ArrowUp />发送
        </button>
      </div>
      <div class="agent-stats-bar" aria-label="Agent 运行统计">
        <span
          class="agent-stat"
          data-stat="context"
          :class="contextLevel"
          :title="contextTitle"
        >
          <span class="agent-stat-label">上下文</span>
          <b>{{ contextText }}</b>
        </span>
        <span
          class="agent-stat"
          data-stat="cache"
          :title="cacheHitTitle"
        >
          <span class="agent-stat-label">缓存命中</span>
          <b>{{ cacheHitText }}</b>
        </span>
        <span
          class="agent-stat"
          data-stat="output-rate"
          :class="{ live: isRunning && !!agent.liveOutputRate }"
          :title="outputRateTitle"
        >
          <span class="agent-stat-label">输出率</span>
          <b>{{ outputRateText }}</b>
        </span>
      </div>
    </div>

    <ElDialog
      :model-value="rulesOpen"
      title="作品创作规则"
      width="min(520px, 92vw)"
      append-to-body
      @close="rulesOpen = false"
    >
      <div class="agent-rules">
        <p>
          <small
            >这里填写的长期创作规则会随作品保存，并在每次 Agent
            会话自动注入系统提示；建议用简短条目描述文风、禁忌与一致性要求。</small
          >
        </p>
        <textarea
          v-model="rulesText"
          rows="8"
          placeholder="例如：\n- 保持克制冷静的叙事风格，避免网络流行语\n- 修改正文前先核对时间线与人物设定\n- 禁止改动受保护原稿段落"
        />
        <div class="agent-rules-actions">
          <button type="button" @click="rulesOpen = false">取消</button>
          <button type="button" class="primary" @click="saveRules">
            <Check />保存规则
          </button>
        </div>
      </div>
    </ElDialog>
  </div>
</template>

<style scoped>
.agent-panel {
  flex: 1;
  min-height: 0;
  min-width: 0;
  display: flex;
  flex-direction: column;
  color: var(--ink2);
  font-size: 13px;
}
.agent-toolbar {
  flex: none;
  padding: 9px 12px 8px;
  border-bottom: 1px solid var(--line);
  display: flex;
  flex-direction: column;
  gap: 7px;
  background: var(--panel);
}
.agent-row {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}
.agent-session {
  flex: 1;
  min-width: 0;
  height: 30px;
  border: 1px solid var(--line);
  border-radius: 6px;
  padding: 4px 7px;
  background: var(--paper);
  color: var(--ink);
  font-size: 12.5px;
  overflow: hidden;
  text-overflow: ellipsis;
}
.agent-session:focus {
  border-color: var(--accent);
}
.agent-icon-btn {
  flex: none;
  border: 1px solid var(--line);
  background: var(--paper);
  border-radius: 6px;
  padding: 6px;
  color: var(--ink2);
}
.agent-icon-btn svg {
  width: 15px;
  height: 15px;
}
.agent-modes {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 2px;
  padding: 2px;
  border: 1px solid var(--line);
  border-radius: 7px;
  background: var(--paper);
}
.agent-modes button {
  padding: 5px 3px;
  border-radius: 5px;
  font-size: 11.5px;
  color: var(--ink2);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.agent-modes button.active {
  background: var(--accent);
  color: var(--paper);
  font-weight: 600;
}
.agent-modes button.active:hover {
  background: var(--accent);
  color: var(--paper);
}
.agent-meta {
  gap: 6px;
  flex-wrap: wrap;
}
.agent-effort {
  display: inline-flex !important;
  align-items: center;
  gap: 4px;
  margin: 0 !important;
  border: 1px solid var(--line);
  background: var(--paper);
  border-radius: 6px;
  padding: 2px 6px;
  font-size: 11.5px;
  line-height: 1.4 !important;
  color: var(--ink2);
}
.agent-effort:focus-within {
  border-color: var(--accent);
}
.agent-effort svg {
  width: 13px;
  height: 13px;
  color: var(--accent);
  flex: none;
}
.agent-effort span {
  color: var(--muted);
  white-space: nowrap;
}
.agent-effort select {
  font-size: 11.5px;
  color: var(--ink);
  font-weight: 500;
  padding: 1px 2px;
}
.agent-panel.expanded .agent-toolbar {
  padding-left: max(18px, calc((100% - 880px) / 2));
  padding-right: max(18px, calc((100% - 880px) / 2));
}
.agent-panel.expanded .agent-body {
  padding-left: max(18px, calc((100% - 880px) / 2));
  padding-right: max(18px, calc((100% - 880px) / 2));
}
.agent-panel.expanded .agent-composer {
  padding-left: max(18px, calc((100% - 880px) / 2));
  padding-right: max(18px, calc((100% - 880px) / 2));
}
.agent-mini-btn {
  border: 1px solid var(--line);
  background: var(--paper);
  border-radius: 6px;
  padding: 4px 7px;
  font-size: 11.5px;
  color: var(--ink2);
  gap: 4px;
}
.agent-mini-btn svg {
  width: 13px;
  height: 13px;
}
.agent-tokens {
  font-size: 11px;
  color: var(--muted);
  white-space: nowrap;
}
.agent-body {
  padding: 12px 12px 8px;
  display: flex;
  flex-direction: column;
  gap: 9px;
  scroll-behavior: smooth;
}
.agent-loading,
.agent-thinking {
  display: flex;
  align-items: center;
  gap: 6px;
  color: var(--muted);
  padding: 4px 2px;
}
.agent-empty {
  border: 1px dashed color-mix(in srgb, var(--accent) 38%, var(--line));
  border-radius: 10px;
  background: var(--paper);
  padding: 14px 14px 12px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.agent-empty-head {
  display: flex;
  align-items: center;
  gap: 7px;
  color: var(--accent);
  font-size: 14px;
}
.agent-empty-head svg {
  width: 17px;
  height: 17px;
}
.agent-empty p {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.7;
  color: var(--ink2);
  white-space: normal;
}
.agent-examples {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-top: 2px;
}
.agent-examples button {
  justify-content: flex-start;
  text-align: left;
  white-space: normal;
  line-height: 1.5;
  border: 1px solid var(--line);
  border-radius: 7px;
  background: var(--panel);
  color: var(--ink2);
  padding: 7px 9px;
  font-size: 12.5px;
}
.agent-examples button:hover {
  border-color: var(--accent);
}
.agent-msg {
  display: flex;
  flex-direction: column;
  gap: 5px;
  min-width: 0;
}
.agent-msg.user {
  align-items: flex-end;
}
.agent-msg.assistant {
  align-items: stretch;
}
.agent-bubble {
  border-radius: 10px;
  padding: 9px 11px;
  line-height: 1.72;
  font-size: 13.5px;
  overflow-wrap: anywhere;
  max-width: 100%;
}
.agent-bubble.user {
  max-width: 92%;
  white-space: pre-wrap;
  background: color-mix(in srgb, var(--accent) 11%, var(--paper));
  border: 1px solid color-mix(in srgb, var(--accent) 26%, var(--line));
  color: var(--ink);
}
.agent-bubble.assistant {
  background: var(--paper);
  border: 1px solid var(--line);
  color: var(--ink);
}
.agent-markdown :deep(.md-p),
.agent-markdown :deep(.md-li),
.agent-markdown :deep(.md-h) {
  white-space: pre-wrap;
}
.agent-markdown :deep(.md-h) {
  font-weight: 650;
  color: var(--ink);
  margin: 4px 0 2px;
}
.agent-markdown :deep(.md-h1) {
  font-size: 15px;
}
.agent-markdown :deep(.md-li) {
  padding-left: 2px;
  color: var(--ink2);
}
.agent-markdown :deep(pre) {
  margin: 6px 0;
  padding: 7px 9px;
  border-radius: 6px;
  border: 1px solid var(--line);
  background: var(--panel);
  font-size: 12px;
  line-height: 1.55;
  overflow: auto;
  max-height: 240px;
  white-space: pre;
}
.agent-markdown :deep(code) {
  font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
  font-size: 12px;
  padding: 1px 4px;
  border-radius: 4px;
  background: var(--panel);
}
.agent-markdown :deep(pre code) {
  padding: 0;
  background: transparent;
}
.agent-markdown :deep(a) {
  color: var(--accent);
  text-decoration: underline;
  text-underline-offset: 2px;
}
.agent-quote {
  max-width: 92%;
  font-size: 11.5px;
  color: var(--muted);
  border-left: 2px solid color-mix(in srgb, var(--accent) 45%, var(--line));
  padding: 2px 7px;
  line-height: 1.55;
  overflow-wrap: anywhere;
}
.agent-quote small {
  margin-right: 4px;
  color: var(--accent);
}
.agent-reasoning {
  border: 1px solid var(--line);
  border-radius: 8px;
  background: var(--panel);
  padding: 5px 8px;
  margin: 0;
  border-top: 1px solid var(--line);
}
.agent-reasoning summary {
  font-size: 11.5px;
  color: var(--muted);
  cursor: pointer;
  user-select: none;
}
.agent-reasoning pre {
  margin: 5px 0 2px;
  max-height: 180px;
  overflow: auto;
  white-space: pre-wrap;
  font-size: 12px;
  line-height: 1.6;
  color: var(--ink2);
}
.agent-tools {
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.agent-tool {
  border: 1px solid var(--line);
  border-radius: 8px;
  background: var(--panel);
  padding: 0;
  margin: 0;
  font-size: 12px;
  border-top: 1px solid var(--line);
}
.agent-tool summary {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 6px 8px;
  cursor: pointer;
  list-style: none;
  min-width: 0;
}
.agent-tool summary::-webkit-details-marker {
  display: none;
}
.agent-tool[open] > summary {
  border-bottom: 1px solid var(--line);
}
.agent-chev {
  width: 13px !important;
  height: 13px !important;
  flex: none;
  color: var(--muted);
  transition: transform 0.15s;
}
.agent-tool[open] > summary .agent-chev {
  transform: rotate(90deg);
}
.agent-tool-icon {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  flex: none;
  color: var(--accent);
}
.agent-tool-icon svg {
  width: 14px;
  height: 14px;
}
.agent-tool.failed .agent-tool-icon {
  color: var(--danger);
}
.agent-tool summary b {
  flex: none;
  color: var(--ink);
  font-weight: 600;
  font-size: 12px;
}
.agent-tool-args {
  flex: 1;
  min-width: 0;
  color: var(--muted);
  font-size: 11px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.agent-tool-body {
  padding: 7px 9px 8px 26px;
  font-size: 12px;
  color: var(--ink2);
}
.agent-tool-body small {
  font-size: 11.5px;
}
.agent-tool-body pre {
  margin: 4px 0 6px;
  padding: 6px 8px;
  border: 1px solid var(--line);
  border-radius: 6px;
  background: var(--paper);
  max-height: 200px;
  overflow: auto;
  white-space: pre-wrap;
  font-size: 11.5px;
  line-height: 1.55;
}
.agent-tool-body p {
  margin: 3px 0 0;
  line-height: 1.55;
  white-space: pre-wrap;
}
.agent-tool-summary small {
  color: var(--ink2);
}
.agent-plan {
  border: 1px solid color-mix(in srgb, var(--accent) 40%, var(--line));
  border-radius: 10px;
  background: var(--paper);
  padding: 11px 12px;
  display: flex;
  flex-direction: column;
  gap: 7px;
}
.agent-plan-head {
  display: flex;
  align-items: center;
  gap: 6px;
  color: var(--accent);
  font-size: 13px;
}
.agent-plan-head svg {
  width: 16px;
  height: 16px;
}
.agent-plan-summary {
  margin: 0;
  font-size: 13px;
  line-height: 1.65;
  color: var(--ink);
  white-space: pre-wrap;
}
.agent-plan-steps {
  margin: 0;
  padding-left: 20px;
  line-height: 1.7;
  font-size: 12.5px;
  color: var(--ink2);
}
.agent-plan-steps li {
  margin: 2px 0;
}
.agent-plan-targets {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 5px;
}
.agent-plan-target {
  font-size: 11px;
  border-radius: 999px;
  padding: 1px 7px;
  color: var(--accent);
  background: var(--wash);
}
.agent-plan-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 2px;
}
.agent-plan-actions button {
  font-size: 12px;
  padding: 6px 10px;
  border: 1px solid var(--line);
  border-radius: 6px;
  color: var(--ink2);
  background: var(--paper);
}
.agent-plan-actions button.primary {
  border-color: transparent;
}
.agent-plan-actions button svg {
  width: 14px;
  height: 14px;
}
.agent-summary {
  border-top: 1px solid var(--line);
  border-bottom: 1px solid var(--line);
  padding: 9px 2px;
  margin: 2px 0;
  display: flex;
  flex-direction: column;
  gap: 7px;
}
.agent-summary-line {
  display: flex;
  align-items: center;
  gap: 8px;
  color: var(--accent);
  font-size: 11.5px;
  font-weight: 600;
}
.agent-summary-line::before,
.agent-summary-line::after {
  content: "";
  height: 1px;
  flex: 1;
  background: color-mix(in srgb, var(--accent) 35%, var(--line));
}
.agent-summary-text {
  margin: 0;
  font-size: 12.5px;
  line-height: 1.65;
  color: var(--ink2);
  white-space: pre-wrap;
  max-height: 220px;
  overflow: auto;
  padding: 7px 9px;
  border-radius: 7px;
  background: var(--panel);
  border: 1px solid var(--line);
}
.agent-history-toggle {
  align-self: flex-start;
  font-size: 11.5px;
  color: var(--accent);
  padding: 3px 6px;
  border-radius: 5px;
}
.agent-checkpoint {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  gap: 8px;
  padding: 5px 8px;
  border: 1px dashed color-mix(in srgb, var(--accent) 38%, var(--line));
  border-radius: 8px;
  background: var(--panel);
  font-size: 11.5px;
  color: var(--muted);
  margin-top: -3px;
}
.agent-rewind {
  color: var(--danger);
  font-size: 11.5px;
  border: 1px solid color-mix(in srgb, var(--danger) 35%, var(--line));
  border-radius: 6px;
  padding: 3px 7px;
  gap: 4px;
  background: var(--paper);
}
.agent-rewind svg {
  width: 12px;
  height: 12px;
}
.agent-stream {
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.agent-running-tools {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.agent-running-tool {
  display: flex;
  align-items: center;
  gap: 6px;
  padding: 5px 8px;
  border: 1px solid var(--line);
  border-radius: 7px;
  background: var(--panel);
  font-size: 12px;
  color: var(--ink2);
  min-width: 0;
}
.agent-running-tool svg {
  width: 14px;
  height: 14px;
  color: var(--accent);
  flex: none;
}
.agent-running-tool b {
  flex: none;
  font-weight: 600;
  color: var(--ink);
}
.agent-running-tool small {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-size: 11px;
}
.agent-approvals {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 2px;
}
.agent-section-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--ink2);
  display: flex;
  align-items: center;
  gap: 6px;
}
.agent-paused {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  border: 1px solid color-mix(in srgb, #d79845 48%, var(--line));
  border-radius: 8px;
  padding: 8px 10px;
  background: color-mix(in srgb, #d79845 10%, var(--paper));
  font-size: 12.5px;
  color: var(--ink2);
}
.agent-paused > svg {
  width: 15px;
  height: 15px;
  color: #b77724;
  flex: none;
}
.agent-paused button {
  font-size: 12px;
  padding: 5px 9px;
  gap: 4px;
}
.agent-paused button svg {
  width: 13px;
  height: 13px;
}
.agent-follow {
  position: sticky;
  bottom: 6px;
  align-self: center;
  background: var(--paper);
  border: 1px solid var(--line);
  box-shadow: 0 2px 8px #20372d14;
  border-radius: 999px;
  padding: 5px 11px;
  font-size: 12px;
  color: var(--ink2);
  gap: 4px;
  z-index: 2;
}
.agent-follow svg {
  width: 13px;
  height: 13px;
}
.agent-composer {
  flex: none;
  border-top: 1px solid var(--line);
  background: var(--panel);
  padding: 9px 12px 11px;
  display: flex;
  flex-direction: column;
  gap: 7px;
}
.agent-selection-badge {
  display: flex;
  align-items: center;
  gap: 5px;
  background: var(--wash);
  color: var(--accent);
  border-radius: 6px;
  padding: 3px 4px 3px 8px;
  font-size: 11.5px;
  min-width: 0;
}
.agent-selection-badge span {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.agent-selection-badge button {
  padding: 2px;
  color: var(--accent);
  flex: none;
}
.agent-selection-badge svg {
  width: 13px;
  height: 13px;
}
.agent-composer textarea {
  width: 100%;
  min-height: 66px;
  max-height: 160px;
  resize: vertical;
  border: 1px solid color-mix(in srgb, var(--accent) 30%, var(--line));
  border-radius: 8px;
  padding: 8px 9px;
  background: var(--paper);
  color: var(--ink);
  font-size: 13.5px;
  line-height: 1.6;
}
.agent-composer textarea:focus {
  border-color: var(--accent);
}
.agent-composer textarea::placeholder {
  color: var(--muted);
}
.agent-composer-actions {
  display: flex;
  align-items: center;
  gap: 7px;
}
.agent-composer-actions small {
  font-size: 11px;
}
.agent-running-hint {
  color: var(--accent) !important;
}
.agent-send,
.agent-stop {
  font-size: 12px;
  padding: 7px 12px;
  gap: 5px;
}
.agent-send svg,
.agent-stop svg {
  width: 14px;
  height: 14px;
}
.agent-stop {
  border: 1px solid color-mix(in srgb, var(--danger) 42%, var(--line));
  background: color-mix(in srgb, var(--danger) 11%, var(--paper));
}
.agent-stats-bar {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 6px 10px;
  padding-top: 6px;
  border-top: 1px dashed var(--line);
  font-size: 11px;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}
.agent-stat {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  white-space: nowrap;
}
.agent-stat-label {
  color: var(--muted);
}
.agent-stat b {
  font-weight: 600;
  color: var(--ink2);
}
.agent-stat.warn b {
  color: #b77724;
}
.agent-stat.danger b {
  color: var(--danger);
}
.agent-stat.live b {
  color: var(--accent);
}
.spin {
  animation: agent-spin 0.9s linear infinite;
}
@keyframes agent-spin {
  to {
    transform: rotate(360deg);
  }
}
.agent-rules {
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.agent-rules p {
  margin: 0;
  line-height: 1.6;
}
.agent-rules textarea {
  width: 100%;
  resize: vertical;
  border: 1px solid var(--line);
  border-radius: 6px;
  padding: 8px 10px;
  background: var(--panel);
  color: var(--ink);
  font-size: 13px;
  line-height: 1.65;
}
.agent-rules textarea:focus {
  border-color: var(--accent);
}
.agent-rules-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
}
.agent-rules-actions button {
  font-size: 12.5px;
  padding: 7px 12px;
  border: 1px solid var(--line);
  border-radius: 6px;
  gap: 5px;
}
.agent-rules-actions button.primary {
  border-color: transparent;
}
.agent-rules-actions button svg {
  width: 14px;
  height: 14px;
}
</style>
