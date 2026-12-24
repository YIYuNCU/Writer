import { defineStore } from "pinia";
import { ref } from "vue";
import { ElMessage } from "element-plus";
import { api, root, useWriter, type Data } from "./store";

export type AgentMode = "plan" | "ask" | "auto";
export type AgentReasoningEffort = "" | "none" | "low" | "medium" | "high";
export type AgentStatus =
  | "idle"
  | "running"
  | "awaiting_approval"
  | "paused"
  | "failed"
  | "cancelled";

export const REASONING_EFFORT_OPTIONS: {
  value: AgentReasoningEffort;
  label: string;
  title: string;
}[] = [
  { value: "", label: "默认", title: "沿用模型/配置默认思考设置" },
  { value: "none", label: "关闭", title: "尽量关闭思考过程，响应更快" },
  { value: "low", label: "低", title: "轻量思考，兼顾速度与质量" },
  { value: "medium", label: "中", title: "均衡思考，适合常规修订与审校" },
  { value: "high", label: "高", title: "深度思考，适合复杂构思与全书核查" },
];

export const DEFAULT_COMPACT_RATIO = 0.8;
export const CONTEXT_LIMIT_PRESETS: { value: number; label: string }[] = [
  { value: 0, label: "跟随模型" },
  { value: 16384, label: "16K" },
  { value: 32768, label: "32K" },
  { value: 65536, label: "64K" },
  { value: 131072, label: "128K" },
  { value: 200000, label: "200K" },
  { value: 262144, label: "256K" },
  { value: 1000000, label: "1M" },
];

export function parseContextLimitInput(raw: string): number | null {
  const text = String(raw || "").trim().toLowerCase().replace(/[,_\s]/g, "");
  if (!text) return null;
  const match = text.match(/^(\d+(?:\.\d+)?)([km])?$/);
  if (!match) return null;
  const base = Number(match[1]);
  if (!Number.isFinite(base) || base <= 0) return null;
  const mult = match[2] === "m" ? 1000000 : match[2] === "k" ? 1024 : 1;
  const value = Math.round(base * mult);
  if (value < 1024 || value > 2000000) return null;
  return value;
}

export interface AgentSession {
  id: string;
  project_id?: string;
  title: string;
  mode: AgentMode;
  status: AgentStatus;
  active_entry_id?: string;
  profile_id?: string;
  reasoning_effort?: AgentReasoningEffort;
  context_limit?: number;
  compact_ratio?: number;
  total_tokens?: number;
  turn_count?: number;
  meta?: Data;
  updated?: string;
  archived?: boolean;
}

export interface AgentToolCall {
  id: string;
  name: string;
  arguments?: Data;
  parse_error?: string;
}

export interface AgentMessage {
  id: string;
  session_id?: string;
  seq?: number;
  turn_id?: string;
  role: "user" | "assistant" | "tool" | "system_summary" | "plan";
  content: string;
  reasoning?: string;
  tool_calls?: AgentToolCall[];
  tool_call_id?: string;
  tool_name?: string;
  meta?: Data;
  compacted?: boolean;
  created?: string;
}

export interface AgentApproval {
  id: string;
  session_id?: string;
  turn_id?: string;
  tool_call_id?: string;
  tool_name: string;
  arguments?: Data;
  preview?: Data;
  status: "pending" | "approved" | "rejected";
  decision_note?: string;
}

export interface AgentCheckpoint {
  id: string;
  session_id?: string;
  turn_id?: string;
  label?: string;
  snapshots?: Data[];
  timeline_snapshots?: Data[];
  restored?: boolean;
  created?: string;
}

export interface RunningTool {
  id: string;
  name: string;
  args: string;
}

export interface AgentStats {
  context_tokens: number;
  context_limit: number;
  context_ratio: number;
  compact_ratio?: number;
  compact_threshold?: number;
  input_tokens: number;
  output_tokens: number;
  cache_read_tokens: number;
  cache_write_tokens: number;
  cache_hit_rate: number | null;
  last_input_tokens: number;
  last_output_tokens: number;
  last_cache_read_tokens: number;
  last_cache_hit_rate: number | null;
  elapsed_ms: number;
  last_elapsed_ms: number;
  output_rate: number | null;
  avg_output_rate: number | null;
  output_ratio: number | null;
  last_seq?: number | null;
}

export function estimateTextTokens(text: string): number {
  let cjk = 0;
  let ascii = 0;
  let other = 0;
  for (const ch of text || "") {
    const code = ch.codePointAt(0) || 0;
    if (code >= 0x2e80) cjk += 1;
    else if (code < 128) ascii += 1;
    else other += 1;
  }
  return Math.max(0, Math.floor(cjk + ascii * 0.3 + other * 0.8));
}

export function formatCompactTokens(value: number | null | undefined): string {
  const n = Number(value || 0);
  if (!Number.isFinite(n) || n < 0) return "0";
  if (n >= 1000000) return `${(n / 1000000).toFixed(1).replace(/\.0$/, "")}M`;
  if (n >= 1000) return `${(n / 1000).toFixed(n >= 10000 ? 0 : 1).replace(/\.0$/, "")}k`;
  return String(Math.round(n));
}

export function formatPercent(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value))
    return "--";
  const rounded = Math.round(value * 10) / 10;
  return `${Number.isInteger(rounded) ? rounded : rounded.toFixed(1)}%`;
}

export function formatOutputRate(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value) || value <= 0)
    return "--";
  const rounded = Math.round(value * 10) / 10;
  return `${rounded >= 100 ? Math.round(rounded) : rounded.toFixed(1)} tok/s`;
}

export const AGENT_TOOL_LABELS: Record<string, string> = {
  edit_entry_text: "精确改写",
  write_entry: "整篇写入",
  create_entry: "新建条目",
  update_project: "修改作品信息",
  update_entry: "更新条目属性",
  delete_entry: "移入回收站",
  restore_entry: "恢复条目",
  move_entry: "移动条目",
  create_branch: "创建分支",
  update_timeline: "更新时间线",
  update_event_line: "更新事件线",
  list_entries: "列出条目",
  read_project: "读取作品信息",
  read_entry: "读取条目",
  search_book: "搜索作品",
  read_timeline: "读取时间线",
  read_event_line: "读取事件线",
  read_reviews: "读取审校记录",
  web_search: "联网搜索",
  lint_chapter: "章节检查",
  run_consistency_audit: "一致性审校",
  submit_plan: "提交计划",
  spawn_subagent: "子任务",
};

export function toolLabel(name: string): string {
  return AGENT_TOOL_LABELS[name] || name || "工具";
}

export function fieldLabel(field: string): string {
  return field === "body" ? "正文" : field === "content" ? "内容" : field || "文本";
}

function shorten(value: unknown, max = 20): string {
  const text = String(value ?? "").replace(/\s+/g, " ").trim();
  if (!text) return "";
  const chars = [...text];
  return chars.length > max ? chars.slice(0, max).join("") + "…" : text;
}

function normalizeArgs(args: unknown): Data {
  if (args && typeof args === "object" && !Array.isArray(args))
    return args as Data;
  if (typeof args === "string" && args.trim()) {
    try {
      const parsed = JSON.parse(args);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed))
        return parsed as Data;
    } catch {
      return { value: args };
    }
  }
  return {};
}

export function summarizeToolArgs(name: string, rawArgs: unknown): string {
  const a = normalizeArgs(rawArgs);
  switch (name) {
    case "edit_entry_text": {
      const field = fieldLabel(String(a.field || ""));
      const oldText = shorten(a.old_text, 12);
      const newText = shorten(a.new_text, 12);
      return `${field}「${oldText}」→「${newText}」`;
    }
    case "write_entry": {
      const field = fieldLabel(String(a.field || ""));
      const mode = a.mode === "append" ? "追加" : "写入";
      return `${field} · ${mode} ${[...String(a.text || "")].length} 字`;
    }
    case "create_entry":
      return `${a.kind || "条目"}「${shorten(a.title, 16)}」${
        a.kind === "relation" && a.from_id ? " · 人物关系" : ""
      }${a.kind === "clue" ? " · 伏笔" : ""}`;
    case "update_project":
      return [a.title ? `书名「${shorten(a.title, 14)}」` : "", a.idea ? `创意「${shorten(a.idea, 12)}」` : "", a.genre ? `类型「${shorten(a.genre, 10)}」` : ""]
        .filter(Boolean)
        .join(" · ") || "作品信息";
    case "update_entry":
      return [shorten(a.entry_id, 12), a.title ? `标题「${shorten(a.title, 14)}」` : "", a.meta ? "meta" : "", a.locked !== undefined ? (a.locked ? "锁定" : "解锁") : ""]
        .filter(Boolean)
        .join(" · ");
    case "delete_entry":
    case "restore_entry":
      return shorten(a.entry_id, 16) || "条目";
    case "move_entry":
      return [shorten(a.entry_id, 12), a.parent_id ? `→ ${shorten(a.parent_id, 10)}` : "", a.before_id ? `前于 ${shorten(a.before_id, 10)}` : "", a.after_id ? `后于 ${shorten(a.after_id, 10)}` : "", a.position ? `第 ${a.position} 位` : ""]
        .filter(Boolean)
        .join(" · ");
    case "create_branch":
      return [shorten(a.title, 12), `自「${shorten(a.chapter_title || a.title, 12)}」`, shorten(a.fork_chapter_id || a.chapter_id, 10)]
        .filter(Boolean)
        .join(" · ");
    case "update_timeline": {
      const mode = String(a.mode || "replace");
      if (mode === "invalidate") {
        const ids = Array.isArray(a.chapter_ids) ? a.chapter_ids : a.chapter_id ? [a.chapter_id] : [];
        return `分段销毁 ${ids.length || 1} 章时间线`;
      }
      if (mode === "remove") {
        const orders = Array.isArray(a.remove_orders) ? a.remove_orders.length : 0;
        const target = orders ? `${orders} 条事件` : a.remove_match ? `匹配「${shorten(a.remove_match, 10)}」` : "局部事件";
        return `分段移除 ${target}${a.chapter_id ? ` · ${shorten(a.chapter_id, 10)}` : ""}`;
      }
      if (mode === "upsert") {
        return `增量更新 ${Array.isArray(a.events) ? a.events.length : 0} 条事件${
          a.chapter_id ? ` · ${shorten(a.chapter_id, 10)}` : ""
        }`;
      }
      return `${Array.isArray(a.events) ? a.events.length : 0} 条事件${
        a.chapter_id ? ` · ${shorten(a.chapter_id, 10)}` : ""
      }`;
    }
    case "read_entry":
      return [a.entry_id, a.field ? fieldLabel(String(a.field)) : ""]
        .filter(Boolean)
        .join(" · ") || "条目";
    case "list_entries":
      return [a.kind ? String(a.kind) : "全部条目", a.include_deleted ? "含回收站" : ""]
        .filter(Boolean)
        .join(" · ");
    case "read_project":
      return "作品信息";
    case "search_book":
      return `「${shorten(a.query || a.q || "", 18)}」`;
    case "read_timeline":
      return a.chapter_id ? shorten(a.chapter_id, 16) : "全书时间线";
    case "read_event_line":
      return "短篇事件线";
    case "update_event_line":
      return [shorten(a.chapter_id, 12), `${Array.isArray(a.events) ? a.events.length : 0} 个事件`]
        .filter(Boolean)
        .join(" · ");
    case "read_reviews":
      return a.entry_id ? shorten(a.entry_id, 16) : "审校记录";
    case "web_search":
      return `「${shorten(a.query || "", 18)}」`;
    case "lint_chapter":
      return shorten(a.entry_id || a.chapter_id, 16) || "章节";
    case "run_consistency_audit":
      return a.entry_id ? shorten(a.entry_id, 16) : "整体审校";
    case "submit_plan":
      return `${Array.isArray(a.steps) ? a.steps.length : 0} 步`;
    case "spawn_subagent":
      return [a.role || "子任务", shorten(a.task, 18)].filter(Boolean).join(" · ");
    default: {
      const entries = Object.entries(a)
        .filter(([, value]) => value !== "" && value !== undefined && value !== null)
        .map(([key, value]) => {
          if (typeof value === "string") return `${key}=${shorten(value, 14)}`;
          if (typeof value === "number" || typeof value === "boolean")
            return `${key}=${value}`;
          if (Array.isArray(value)) return `${key}[${value.length}]`;
          return `${key}={…}`;
        });
      return entries.length ? shorten(entries.join(" "), 42) : "—";
    }
  }
}

export const useAgent = defineStore("agent", () => {
  const w = useWriter();

  const sessions = ref<AgentSession[]>([]);
  const currentId = ref("");
  const session = ref<AgentSession | null>(null);
  const preferredEffort = ref<AgentReasoningEffort>(
    (typeof localStorage !== "undefined" &&
      (["", "none", "low", "medium", "high"].includes(
        localStorage.getItem("agentReasoningEffort") || "",
      )
        ? (localStorage.getItem("agentReasoningEffort") as AgentReasoningEffort)
        : "")) ||
      "",
  );
  const storedContextLimit = Number(
    typeof localStorage !== "undefined"
      ? localStorage.getItem("agentContextLimit") || 0
      : 0,
  );
  const preferredContextLimit = ref<number>(
    Number.isFinite(storedContextLimit) &&
      storedContextLimit >= 1024 &&
      storedContextLimit <= 2000000
      ? Math.round(storedContextLimit)
      : 0,
  );
  const messages = ref<AgentMessage[]>([]);
  const pendingApprovals = ref<AgentApproval[]>([]);
  const checkpoints = ref<AgentCheckpoint[]>([]);
  const streamingText = ref("");
  const streamingReasoning = ref("");
  const runningTools = ref<RunningTool[]>([]);
  const stats = ref<AgentStats | null>(null);
  const liveOutputRate = ref<number | null>(null);
  const loading = ref(false);
  const sending = ref(false);

  let source: EventSource | undefined;
  let reloadTimer: ReturnType<typeof setTimeout> | undefined;
  let reloadSeq = 0;
  let loadSeq = 0;
  let reloading = false;
  let reloadQueued = false;
  let runningSeq = 0;
  let streamStartedAt = 0;
  let streamTokenCount = 0;
  let configRev = 0;
  let activeConfigPatches = 0;
  let configPatchQueue: Promise<unknown> = Promise.resolve();
  let pendingCreateSession: Promise<AgentSession> | null = null;
  const modePatchSeqBySession = new Map<string, number>();
  const effortPatchSeqBySession = new Map<string, number>();
  const limitPatchSeqBySession = new Map<string, number>();
  const pendingModeBySession = new Map<string, AgentMode>();
  const pendingEffortBySession = new Map<string, AgentReasoningEffort>();
  const pendingLimitBySession = new Map<string, number>();
  const confirmedModeBySession = new Map<string, AgentMode>();

  function enqueueConfigPatch<T>(task: () => Promise<T>): Promise<T> {
    const run = configPatchQueue.then(task, task);
    configPatchQueue = run.then(
      () => undefined,
      () => undefined,
    );
    return run;
  }

  function applyPendingConfig(next: AgentSession): AgentSession {
    const sid = next.id;
    let merged = next;
    const pendingMode = pendingModeBySession.get(sid);
    if (pendingMode !== undefined && merged.mode !== pendingMode) {
      merged = { ...merged, mode: pendingMode };
    }
    const pendingEffort = pendingEffortBySession.get(sid);
    if (pendingEffort !== undefined) {
      merged = {
        ...merged,
        reasoning_effort: pendingEffort,
        meta: { ...(merged.meta || {}), reasoning_effort: pendingEffort },
      };
    }
    const pendingLimit = pendingLimitBySession.get(sid);
    if (pendingLimit !== undefined) {
      merged = {
        ...merged,
        context_limit: pendingLimit,
        meta: { ...(merged.meta || {}), context_limit: pendingLimit },
      };
    }
    return merged;
  }

  function resetStreaming() {
    streamingText.value = "";
    streamingReasoning.value = "";
    runningTools.value = [];
    streamStartedAt = 0;
    streamTokenCount = 0;
    liveOutputRate.value = null;
  }

  function recordStreamDelta(text: string) {
    if (!text) return;
    const nowMs =
      typeof performance !== "undefined" ? performance.now() : Date.now();
    if (!streamStartedAt) streamStartedAt = nowMs;
    streamTokenCount += estimateTextTokens(text);
    const elapsedSec = (nowMs - streamStartedAt) / 1000;
    if (elapsedSec >= 0.15 && streamTokenCount > 0) {
      liveOutputRate.value = Math.round((streamTokenCount / elapsedSec) * 10) / 10;
    }
  }

  function syncSession(
    next: AgentSession | null | undefined,
    preserveLocalConfig = false,
  ) {
    if (!next || !next.id) return;
    if (!preserveLocalConfig && next.mode && !pendingModeBySession.has(next.id)) {
      confirmedModeBySession.set(next.id, next.mode);
    }
    let incoming = applyPendingConfig(next);
    if (preserveLocalConfig && session.value?.id === incoming.id) {
      const cur = session.value;
      const curEffort =
        cur.reasoning_effort ??
        (cur.meta?.reasoning_effort as AgentReasoningEffort | undefined);
      const curLimit =
        cur.context_limit ?? (cur.meta?.context_limit as number | undefined);
      incoming = {
        ...incoming,
        mode: cur.mode || incoming.mode,
        ...(curEffort !== undefined ? { reasoning_effort: curEffort } : {}),
        ...(curLimit !== undefined ? { context_limit: curLimit } : {}),
        meta: {
          ...(incoming.meta || {}),
          ...(curEffort !== undefined ? { reasoning_effort: curEffort } : {}),
          ...(curLimit !== undefined ? { context_limit: curLimit } : {}),
        },
      };
    }
    if (incoming.id === currentId.value) {
      session.value =
        session.value?.id === incoming.id
          ? { ...session.value, ...incoming }
          : { ...incoming };
    } else if (!currentId.value && !session.value) {
      session.value = { ...incoming };
    }
    const index = sessions.value.findIndex((s) => s.id === incoming.id);
    if (index >= 0)
      sessions.value[index] = { ...sessions.value[index], ...incoming };
    else sessions.value = [incoming, ...sessions.value];
  }

  function closeSource() {
    if (!source) return;
    const old = source;
    source = undefined;
    old.onmessage = null;
    old.close();
  }

  function clearReload() {
    if (reloadTimer !== undefined) {
      clearTimeout(reloadTimer);
      reloadTimer = undefined;
    }
  }

  function clearState() {
    session.value = null;
    messages.value = [];
    pendingApprovals.value = [];
    checkpoints.value = [];
    stats.value = null;
    resetStreaming();
    sending.value = false;
  }

  async function fetchMessages(
    sid = currentId.value,
    silent = true,
    force = false,
  ) {
    if (!sid) return;
    if (reloading && !force) {
      reloadQueued = true;
      return;
    }
    const seq = ++reloadSeq;
    const startConfigRev = configRev;
    reloading = true;
    try {
      const data = await api(
        `/agent/sessions/${sid}/messages`,
        undefined,
        "GET",
        false,
        silent,
      );
      if (sid !== currentId.value || seq !== reloadSeq) return;
      syncSession(
        data?.session,
        configRev !== startConfigRev || activeConfigPatches > 0,
      );
      messages.value = Array.isArray(data?.messages) ? data.messages : [];
      pendingApprovals.value = (
        Array.isArray(data?.pending_approvals) ? data.pending_approvals : []
      ).filter(
        (item: AgentApproval) => !item.status || item.status === "pending",
      );
      checkpoints.value = Array.isArray(data?.checkpoints)
        ? data.checkpoints
        : [];
      if (data?.stats && typeof data.stats === "object") {
        stats.value = data.stats as AgentStats;
      } else if (data?.session?.meta?.stats) {
        stats.value = data.session.meta.stats as AgentStats;
      } else {
        stats.value = null;
      }
    } finally {
      if (seq === reloadSeq) {
        reloading = false;
        if (reloadQueued) {
          reloadQueued = false;
          const next = currentId.value;
          if (next) void fetchMessages(next).catch(() => {});
        }
      }
    }
  }

  function scheduleReload(delay = 100) {
    clearReload();
    reloadTimer = setTimeout(() => {
      reloadTimer = undefined;
      const sid = currentId.value;
      if (sid) void fetchMessages(sid).catch(() => {});
    }, delay);
  }

  async function applyWriterRefresh(data: Data, rewound = false) {
    const title = String(data?.title || "");
    if (w.dirty) {
      ElMessage.warning(
        rewound
          ? `已回滚${title ? `「${title}」` : "相关条目"}，但当前编辑器有未保存修改，请先保存或放弃本地修改`
          : `当前条目已被 Agent 更新${title ? `（${title}）` : ""}，请先保存或放弃本地修改后再刷新`,
      );
      return;
    }
    try {
      await w.refresh(false);
    } catch {
      // api() already surfaced the error.
    }
  }

  async function handleEntryChanged(data: Data, rewound = false) {
    await applyWriterRefresh(data, rewound);
  }

  function handleEvent(data: Data) {
    const type = String(data?.type || "");
    switch (type) {
      case "connected": {
        if (data.status && session.value)
          syncSession({ ...session.value, status: data.status as AgentStatus });
        break;
      }
      case "reasoning_delta": {
        const chunk = String(data.text || "");
        streamingReasoning.value += chunk;
        recordStreamDelta(chunk);
        break;
      }
      case "text_delta": {
        const chunk = String(data.text || "");
        streamingText.value += chunk;
        recordStreamDelta(chunk);
        break;
      }
      case "stats": {
        if (data.stats && typeof data.stats === "object") {
          stats.value = data.stats as AgentStats;
          streamStartedAt = 0;
          streamTokenCount = 0;
          liveOutputRate.value = null;
        }
        break;
      }
      case "tool_start": {
        const name = String(data.name || "tool");
        const id = String(
          data.tool_call_id || data.id || `${name}:${++runningSeq}`,
        );
        const tool: RunningTool = {
          id,
          name,
          args: summarizeToolArgs(name, data.arguments),
        };
        const index = runningTools.value.findIndex((item) => item.id === id);
        if (index >= 0) runningTools.value[index] = tool;
        else runningTools.value.push(tool);
        break;
      }
      case "tool_result": {
        const id = String(data.tool_call_id || data.id || "");
        const name = String(data.name || "");
        let index = id
          ? runningTools.value.findIndex((item) => item.id === id)
          : -1;
        if (index < 0 && name)
          index = runningTools.value.findIndex((item) => item.name === name);
        if (index >= 0) runningTools.value.splice(index, 1);
        scheduleReload();
        break;
      }
      case "approval_required": {
        const approvals = Array.isArray(data.approvals) ? data.approvals : [];
        pendingApprovals.value = approvals.filter(
          (item: AgentApproval) => !item.status || item.status === "pending",
        );
        resetStreaming();
        sending.value = false;
        if (session.value)
          syncSession({ ...session.value, status: "awaiting_approval" });
        scheduleReload();
        break;
      }
      case "plan_ready": {
        resetStreaming();
        scheduleReload();
        break;
      }
      case "compact_boundary": {
        resetStreaming();
        if (data.stats && typeof data.stats === "object") {
          stats.value = data.stats as AgentStats;
        }
        scheduleReload();
        break;
      }
      case "max_steps_reached": {
        resetStreaming();
        sending.value = false;
        if (session.value) syncSession({ ...session.value, status: "paused" });
        scheduleReload();
        break;
      }
      case "turn_done": {
        resetStreaming();
        sending.value = false;
        if (data.status && session.value)
          syncSession({
            ...session.value,
            status: String(data.status) as AgentStatus,
          });
        scheduleReload();
        break;
      }
      case "error": {
        resetStreaming();
        sending.value = false;
        if (data.message) ElMessage.error(String(data.message));
        scheduleReload();
        break;
      }
      case "entry_updated": {
        void handleEntryChanged(data);
        break;
      }
      case "checkpoint_rewound": {
        resetStreaming();
        void handleEntryChanged(data, true);
        scheduleReload();
        break;
      }
      default:
        break;
    }
  }

  function connect(sid: string) {
    closeSource();
    if (typeof EventSource === "undefined") return;
    const es = new EventSource(`${root}/agent/sessions/${sid}/events`);
    source = es;
    es.onmessage = (event: MessageEvent) => {
      if (source !== es) return;
      let data: Data;
      try {
        data = JSON.parse(String(event.data));
      } catch {
        return;
      }
      if (data && typeof data === "object") handleEvent(data);
    };
  }

  async function selectSession(sid: string) {
    if (!sid) return;
    const switched = currentId.value !== sid;
    clearReload();
    closeSource();
    resetStreaming();
    reloading = false;
    reloadQueued = false;
    currentId.value = sid;
    sending.value = false;
    const cached = sessions.value.find((item) => item.id === sid) || null;
    if (switched) {
      session.value = cached ? applyPendingConfig({ ...cached }) : null;
      messages.value = [];
      pendingApprovals.value = [];
      checkpoints.value = [];
      stats.value = (cached?.meta?.stats as AgentStats | undefined) || null;
    } else if (cached && session.value?.id !== sid) {
      session.value = applyPendingConfig({ ...cached });
    }
    try {
      await fetchMessages(sid, false, true);
    } finally {
      if (currentId.value === sid) connect(sid);
    }
  }

  async function loadSessions(projectId: string) {
    if (!projectId) return;
    const seq = ++loadSeq;
    loading.value = true;
    try {
      const list = await api(`/projects/${projectId}/agent/sessions`);
      if (seq !== loadSeq) return;
      sessions.value = Array.isArray(list) ? list : [];
      if (!sessions.value.length) {
        clearReload();
        closeSource();
        reloadSeq++;
        reloading = false;
        reloadQueued = false;
        currentId.value = "";
        clearState();
        return;
      }
      const keep = sessions.value.some((item) => item.id === currentId.value);
      await selectSession(keep ? currentId.value : sessions.value[0].id);
    } finally {
      if (seq === loadSeq) loading.value = false;
    }
  }

  async function createSession(
    projectId: string,
    mode: AgentMode = "ask",
    reasoningEffort?: AgentReasoningEffort,
    contextLimit?: number,
  ) {
    const task = (async () => {
      const effort =
        reasoningEffort !== undefined ? reasoningEffort : preferredEffort.value;
      const limit =
        contextLimit !== undefined ? contextLimit : preferredContextLimit.value;
      const payload: Data = { mode };
      if (effort) payload.reasoning_effort = effort;
      if (limit >= 1024) payload.context_limit = limit;
      if (w.selected) payload.active_entry_id = w.selected;
      const created: AgentSession = await api(
        `/projects/${projectId}/agent/sessions`,
        payload,
      );
      sessions.value = [
        created,
        ...sessions.value.filter((item) => item.id !== created.id),
      ];
      await selectSession(created.id);
      return created;
    })();
    pendingCreateSession = task;
    try {
      return await task;
    } finally {
      if (pendingCreateSession === task) pendingCreateSession = null;
    }
  }

  async function deleteSession(sid: string) {
    if (!sid) return;
    await api(`/agent/sessions/${sid}`, undefined, "DELETE");
    pendingModeBySession.delete(sid);
    pendingEffortBySession.delete(sid);
    pendingLimitBySession.delete(sid);
    confirmedModeBySession.delete(sid);
    modePatchSeqBySession.delete(sid);
    effortPatchSeqBySession.delete(sid);
    limitPatchSeqBySession.delete(sid);
    sessions.value = sessions.value.filter((item) => item.id !== sid);
    if (currentId.value !== sid) return;
    clearReload();
    closeSource();
    reloadSeq++;
    reloading = false;
    reloadQueued = false;
    currentId.value = "";
    clearState();
    if (sessions.value.length) await selectSession(sessions.value[0].id);
  }

  async function updateMode(mode: AgentMode) {
    if (!currentId.value) throw new Error("尚未创建会话");
    const sid = currentId.value;
    const baseSession =
      (session.value?.id === sid ? session.value : null) ||
      sessions.value.find((item) => item.id === sid) ||
      null;
    const rollbackMode: AgentMode =
      confirmedModeBySession.get(sid) || baseSession?.mode || "ask";
    if (!confirmedModeBySession.has(sid) && baseSession?.mode) {
      confirmedModeBySession.set(sid, baseSession.mode);
    }

    const patchSeq = (modePatchSeqBySession.get(sid) || 0) + 1;
    modePatchSeqBySession.set(sid, patchSeq);
    configRev++;
    pendingModeBySession.set(sid, mode);
    if (baseSession) {
      syncSession({ ...baseSession, mode });
    }

    return enqueueConfigPatch(async () => {
      activeConfigPatches++;
      try {
        const updated = await api(`/agent/sessions/${sid}`, { mode }, "PATCH");
        if (updated?.mode) confirmedModeBySession.set(sid, updated.mode);
        else confirmedModeBySession.set(sid, mode);
        if (patchSeq === modePatchSeqBySession.get(sid)) {
          pendingModeBySession.delete(sid);
        }
        configRev++;
        if (updated && updated.id) syncSession(updated);
        else {
          const cur =
            (session.value?.id === sid ? session.value : null) ||
            sessions.value.find((item) => item.id === sid) ||
            null;
          if (cur) syncSession({ ...cur, mode });
        }
        return session.value;
      } catch (error) {
        if (patchSeq === modePatchSeqBySession.get(sid)) {
          pendingModeBySession.delete(sid);
          configRev++;
          const cur =
            (session.value?.id === sid ? session.value : null) ||
            sessions.value.find((item) => item.id === sid) ||
            null;
          if (cur) syncSession({ ...cur, mode: rollbackMode });
        }
        throw error;
      } finally {
        activeConfigPatches = Math.max(0, activeConfigPatches - 1);
      }
    });
  }

  async function switchMode(mode: AgentMode, projectId?: string) {
    if (currentId.value) return updateMode(mode);
    if (pendingCreateSession) {
      await pendingCreateSession;
      if (currentId.value) return updateMode(mode);
    }
    const pid = projectId || w.book.id;
    if (!pid) return null;
    await createSession(pid, mode);
    return session.value;
  }

  async function updateReasoningEffort(effort: AgentReasoningEffort) {
    preferredEffort.value = effort;
    if (typeof localStorage !== "undefined") {
      try {
        localStorage.setItem("agentReasoningEffort", effort);
      } catch {
        // ignore storage quota errors
      }
    }
    if (!currentId.value) return null;
    const sid = currentId.value;
    const baseSession =
      (session.value?.id === sid ? session.value : null) ||
      sessions.value.find((item) => item.id === sid) ||
      null;
    const patchSeq = (effortPatchSeqBySession.get(sid) || 0) + 1;
    effortPatchSeqBySession.set(sid, patchSeq);
    configRev++;
    pendingEffortBySession.set(sid, effort);
    if (baseSession) {
      syncSession({
        ...baseSession,
        reasoning_effort: effort,
        meta: { ...(baseSession.meta || {}), reasoning_effort: effort },
      });
    }

    return enqueueConfigPatch(async () => {
      activeConfigPatches++;
      try {
        const updated = await api(
          `/agent/sessions/${sid}`,
          { reasoning_effort: effort },
          "PATCH",
        );
        if (patchSeq === effortPatchSeqBySession.get(sid)) {
          pendingEffortBySession.delete(sid);
        }
        configRev++;
        if (updated && updated.id) syncSession(updated);
        else {
          const cur =
            (session.value?.id === sid ? session.value : null) ||
            sessions.value.find((item) => item.id === sid) ||
            null;
          if (cur)
            syncSession({
              ...cur,
              reasoning_effort: effort,
              meta: { ...(cur.meta || {}), reasoning_effort: effort },
            });
        }
        return session.value;
      } catch (error) {
        if (patchSeq === effortPatchSeqBySession.get(sid)) {
          pendingEffortBySession.delete(sid);
          configRev++;
        }
        throw error;
      } finally {
        activeConfigPatches = Math.max(0, activeConfigPatches - 1);
      }
    });
  }

  async function updateContextLimit(limit: number) {
    const normalized =
      Number.isFinite(limit) && limit >= 1024
        ? Math.min(2000000, Math.round(limit))
        : 0;
    preferredContextLimit.value = normalized;
    if (typeof localStorage !== "undefined") {
      try {
        if (normalized) localStorage.setItem("agentContextLimit", String(normalized));
        else localStorage.removeItem("agentContextLimit");
      } catch {
        // ignore storage quota errors
      }
    }
    if (!currentId.value) return null;
    const sid = currentId.value;
    const baseSession =
      (session.value?.id === sid ? session.value : null) ||
      sessions.value.find((item) => item.id === sid) ||
      null;
    const patchSeq = (limitPatchSeqBySession.get(sid) || 0) + 1;
    limitPatchSeqBySession.set(sid, patchSeq);
    configRev++;
    pendingLimitBySession.set(sid, normalized);
    if (baseSession) {
      syncSession({
        ...baseSession,
        context_limit: normalized,
        meta: { ...(baseSession.meta || {}), context_limit: normalized },
      });
    }

    return enqueueConfigPatch(async () => {
      activeConfigPatches++;
      try {
        const updated = await api(
          `/agent/sessions/${sid}`,
          { context_limit: normalized },
          "PATCH",
        );
        if (patchSeq === limitPatchSeqBySession.get(sid)) {
          pendingLimitBySession.delete(sid);
        }
        configRev++;
        if (updated && updated.id) syncSession(updated);
        else {
          const cur =
            (session.value?.id === sid ? session.value : null) ||
            sessions.value.find((item) => item.id === sid) ||
            null;
          if (cur)
            syncSession({
              ...cur,
              context_limit: normalized,
              meta: { ...(cur.meta || {}), context_limit: normalized },
            });
        }
        if (
          stats.value &&
          currentId.value === sid &&
          patchSeq === limitPatchSeqBySession.get(sid)
        ) {
          const profileId =
            session.value?.profile_id ||
            w.book?.info?.routes?.chat ||
            w.book?.info?.default;
          const profile = w.profiles.find((p) => p.id === profileId);
          const effectiveLimit =
            normalized || Number(profile?.settings?.context || 32768) || 32768;
          const ratio =
            session.value?.compact_ratio ??
            stats.value.compact_ratio ??
            DEFAULT_COMPACT_RATIO;
          const tokens = stats.value.context_tokens ?? 0;
          stats.value = {
            ...stats.value,
            context_limit: effectiveLimit,
            context_ratio:
              effectiveLimit > 0
                ? Math.round((tokens * 1000) / effectiveLimit) / 10
                : 0,
            compact_ratio: ratio,
            compact_threshold: Math.floor(effectiveLimit * ratio),
          };
        }
        return session.value;
      } catch (error) {
        if (patchSeq === limitPatchSeqBySession.get(sid)) {
          pendingLimitBySession.delete(sid);
          configRev++;
        }
        throw error;
      } finally {
        activeConfigPatches = Math.max(0, activeConfigPatches - 1);
      }
    });
  }

  async function sendPrompt(prompt: string) {
    const text = String(prompt || "").trim();
    if (!text) return null;
    await w.flush();
    if (!currentId.value && pendingCreateSession) {
      await pendingCreateSession;
    }
    if (!currentId.value)
      await createSession(
        w.book.id,
        "ask",
        preferredEffort.value,
        preferredContextLimit.value,
      );
    const sid = currentId.value;
    if (!sid) throw new Error("尚未创建会话");
    resetStreaming();
    sending.value = true;
    try {
      const startConfigRev = configRev;
      const activeEffort =
        session.value?.reasoning_effort ??
        (session.value?.meta?.reasoning_effort as AgentReasoningEffort) ??
        preferredEffort.value;
      const activeLimit = Number(
        session.value?.context_limit ??
          session.value?.meta?.context_limit ??
          preferredContextLimit.value ??
          0,
      );
      const result = await api(`/agent/sessions/${sid}/turns`, {
        prompt: text,
        active_entry_id:
          w.selected || session.value?.active_entry_id || "",
        selection: w.sel?.selection || "",
        offset: w.sel?.offset || 0,
        mode: session.value?.mode || "ask",
        reasoning_effort: activeEffort,
        context_limit: activeLimit >= 1024 ? activeLimit : 0,
      });
      if (result?.session)
        syncSession(
          result.session,
          configRev !== startConfigRev || activeConfigPatches > 0,
        );
      else if (session.value && result?.status)
        syncSession({
          ...session.value,
          status: String(result.status) as AgentStatus,
        });
      if (result?.status && !["running", "queued"].includes(result.status))
        sending.value = false;
      scheduleReload();
      return result;
    } catch (error) {
      sending.value = false;
      throw error;
    }
  }

  async function stop() {
    if (!currentId.value) return null;
    const sid = currentId.value;
    const result = await api(`/agent/sessions/${sid}/stop`, {}, "POST");
    sending.value = false;
    resetStreaming();
    if (session.value)
      syncSession({
        ...session.value,
        status: (result?.status as AgentStatus) || "cancelled",
      });
    scheduleReload();
    return result;
  }

  async function continueTurn(extraSteps = 10) {
    if (!currentId.value) return null;
    const sid = currentId.value;
    resetStreaming();
    sending.value = true;
    try {
      const result = await api(
        `/agent/sessions/${sid}/continue`,
        { extra_steps: extraSteps },
        "POST",
      );
      if (session.value)
        syncSession({
          ...session.value,
          status: (result?.status as AgentStatus) || "running",
        });
      if (result?.status && !["running", "queued"].includes(result.status))
        sending.value = false;
      scheduleReload();
      return result;
    } catch (error) {
      sending.value = false;
      throw error;
    }
  }

  async function compact() {
    if (!currentId.value) return null;
    const sid = currentId.value;
    const result = await api(`/agent/sessions/${sid}/compact`, {}, "POST");
    await fetchMessages(sid, true, true);
    return result;
  }

  async function decideApproval(
    approvalId: string,
    decision: "approve" | "reject" | "approve_all_turn",
    note = "",
  ) {
    const result = await api(
      `/agent/approvals/${approvalId}/decide`,
      { decision, note },
      "POST",
    );
    if (decision === "approve_all_turn") pendingApprovals.value = [];
    else
      pendingApprovals.value = pendingApprovals.value.filter(
        (item) => item.id !== approvalId,
      );
    if (decision !== "reject" && Array.isArray(result?.results)) {
      const failed = result.results.find((item: Data) => item && !item.ok);
      if (failed) {
        ElMessage.warning(
          failed.error || "已批准的修改未能应用，Agent 将根据最新内容调整",
        );
      }
    }
    if (result?.ready_to_resume) {
      sending.value = true;
      resetStreaming();
      if (session.value)
        syncSession({ ...session.value, status: "running" });
    }
    scheduleReload();
    return result;
  }

  async function rewind(checkpointId: string) {
    const result = await api(
      `/agent/checkpoints/${checkpointId}/rewind`,
      {},
      "POST",
    );
    const restored = Array.isArray(result?.restored_entries)
      ? result.restored_entries
      : [];
    await handleEntryChanged({ title: restored[0]?.title || "" }, true);
    if (currentId.value) {
      try {
        await fetchMessages(currentId.value, true, true);
      } catch {
        // The SSE checkpoint_rewound event will trigger another refresh.
      }
    }
    return result;
  }

  async function approvePlan(targetMode: "ask" | "auto") {
    if (!currentId.value) throw new Error("尚未创建会话");
    await updateMode(targetMode);
    return sendPrompt("已批准上述计划，请按计划开始执行");
  }

  function disconnect() {
    clearReload();
    closeSource();
    resetStreaming();
    reloadSeq++;
    reloading = false;
    reloadQueued = false;
    sending.value = false;
  }

  return {
    sessions,
    currentId,
    session,
    preferredEffort,
    preferredContextLimit,
    messages,
    pendingApprovals,
    checkpoints,
    streamingText,
    streamingReasoning,
    runningTools,
    stats,
    liveOutputRate,
    loading,
    sending,
    loadSessions,
    createSession,
    deleteSession,
    updateMode,
    switchMode,
    updateReasoningEffort,
    updateContextLimit,
    selectSession,
    sendPrompt,
    stop,
    continueTurn,
    compact,
    decideApproval,
    rewind,
    approvePlan,
    disconnect,
  };
});
