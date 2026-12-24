import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createPinia, setActivePinia } from "pinia";
import { ElMessage } from "element-plus";

const hoisted = vi.hoisted(() => {
  const writer = {
    book: { id: "p1", info: {} },
    profiles: [] as any[],
    selected: "e1",
    sel: { selection: "原文片段", offset: 4 },
    dirty: false,
    flush: vi.fn(async () => {}),
    refresh: vi.fn(async () => {}),
    saveBook: vi.fn(async () => {}),
  };
  return { writer, api: vi.fn() };
});

vi.mock("./store", () => ({
  root: "/api/v1",
  api: hoisted.api,
  useWriter: () => hoisted.writer,
}));

vi.mock("element-plus", () => ({
  ElMessage: {
    warning: vi.fn(),
    error: vi.fn(),
    success: vi.fn(),
    info: vi.fn(),
  },
  ElMessageBox: { confirm: vi.fn() },
}));

import {
  useAgent,
  toolLabel,
  summarizeToolArgs,
  formatCompactTokens,
  formatPercent,
  formatOutputRate,
  parseContextLimitInput,
} from "./agentStore";

class MockSource {
  static instances: MockSource[] = [];
  url: string;
  onmessage: ((event: MessageEvent) => void) | null = null;
  closed = false;
  constructor(url: string) {
    this.url = url;
    MockSource.instances.push(this);
  }
  close() {
    this.closed = true;
  }
  emit(payload: unknown) {
    this.onmessage?.({ data: JSON.stringify(payload) } as MessageEvent);
  }
}

function latestSource() {
  const source = MockSource.instances[MockSource.instances.length - 1];
  if (!source) throw new Error("EventSource 尚未建立");
  return source;
}

function makeSession(overrides: Record<string, any> = {}) {
  return {
    id: "s1",
    project_id: "p1",
    title: "会话一",
    mode: "ask",
    status: "idle",
    active_entry_id: "e1",
    profile_id: "",
    total_tokens: 120,
    turn_count: 0,
    meta: {},
    updated: "",
    archived: false,
    ...overrides,
  };
}

function setupApi(
  options: {
    sessions?: any[];
    messages?: any[];
    pending?: any[];
    checkpoints?: any[];
    createdSession?: any;
  } = {},
) {
  const state = {
    sessions: options.sessions ?? [makeSession()],
    messages: options.messages ?? [],
    pending: options.pending ?? [],
    checkpoints: options.checkpoints ?? [],
    createdSession: options.createdSession ?? null as any,
    turns: null as any,
    calls: [] as { path: string; body: any; method: any }[],
  };
  hoisted.api.mockImplementation(
    async (path: string, body?: any, method?: string) => {
      state.calls.push({ path, body, method: method || "" });
      if (path === "/projects/p1/agent/sessions") {
        if (method === "POST" || body !== undefined)
          return (
            state.createdSession ||
            makeSession({
              id: "s2",
              title: "新会话",
              mode: body?.mode || "ask",
              status: "idle",
            })
          );
        return state.sessions;
      }
      if (path.endsWith("/messages")) {
        const sid = path.split("/")[3];
        const session =
          state.sessions.find((item: any) => item.id === sid) ||
          (state.createdSession?.id === sid
            ? state.createdSession
            : makeSession({ id: sid }));
        return {
          session,
          messages: state.messages,
          pending_approvals: state.pending,
          checkpoints: state.checkpoints,
        };
      }
      if (method === "PATCH" && path.startsWith("/agent/sessions/")) {
        const sid = path.split("/").pop();
        const base =
          state.sessions.find((item: any) => item.id === sid) ||
          state.createdSession ||
          makeSession({ id: sid });
        const updated = { ...base, ...body };
        const index = state.sessions.findIndex((item: any) => item.id === sid);
        if (index >= 0) state.sessions[index] = updated;
        else state.sessions.push(updated);
        if (state.createdSession?.id === sid) state.createdSession = updated;
        return updated;
      }
      if (method === "DELETE" && path.startsWith("/agent/sessions/"))
        return { ok: true };
      if (path.endsWith("/turns")) {
        state.turns = body;
        const sid = path.split("/")[3];
        const session =
          state.sessions.find((item: any) => item.id === sid) ||
          state.createdSession ||
          makeSession({ id: sid });
        session.status = "running";
        if (state.createdSession?.id === sid) state.createdSession = session;
        return { turn_id: "t1", status: "running", session: { ...session } };
      }
      if (path.endsWith("/continue"))
        return { turn_id: "t1", status: "running" };
      if (path.endsWith("/stop")) return { ok: true, status: "cancelled" };
      if (path.endsWith("/compact")) return { ok: true, saved_tokens: 100 };
      if (path.includes("/agent/approvals/"))
        return {
          ok: true,
          ready_to_resume: true,
          decision: body?.decision,
        };
      if (path.includes("/agent/checkpoints/"))
        return {
          ok: true,
          checkpoint_id: "cp1",
          restored_entries: [{ entry_id: "e1", title: "第一章" }],
        };
      return {};
    },
  );
  return state;
}

let agent: ReturnType<typeof useAgent>;

beforeEach(() => {
  setActivePinia(createPinia());
  MockSource.instances = [];
  vi.stubGlobal("EventSource", MockSource);
  hoisted.api.mockReset();
  hoisted.writer.book = { id: "p1", info: {} };
  hoisted.writer.selected = "e1";
  hoisted.writer.sel = { selection: "原文片段", offset: 4 };
  hoisted.writer.dirty = false;
  hoisted.writer.flush.mockClear();
  hoisted.writer.refresh.mockClear();
  hoisted.writer.saveBook.mockClear();
  vi.mocked(ElMessage.warning).mockClear();
  vi.mocked(ElMessage.error).mockClear();
  agent = useAgent();
});

afterEach(() => {
  agent.disconnect();
  vi.unstubAllGlobals();
});

describe("agentStore 工具映射与参数摘要", () => {
  it("映射 Agent 工具中文名并为未知工具保留原名", () => {
    expect(toolLabel("edit_entry_text")).toBe("精确改写");
    expect(toolLabel("write_entry")).toBe("整篇写入");
    expect(toolLabel("create_entry")).toBe("新建条目");
    expect(toolLabel("update_timeline")).toBe("更新时间线");
    expect(toolLabel("read_event_line")).toBe("读取事件线");
    expect(toolLabel("update_event_line")).toBe("更新事件线");
    expect(toolLabel("custom_tool")).toBe("custom_tool");
  });

  it("生成易读的工具参数摘要", () => {
    expect(
      summarizeToolArgs("edit_entry_text", {
        field: "body",
        old_text: "旧句子",
        new_text: "新句子",
      }),
    ).toContain("正文");
    expect(
      summarizeToolArgs("write_entry", {
        field: "content",
        mode: "append",
        text: "追加内容",
      }),
    ).toContain("追加");
    expect(
      summarizeToolArgs("create_entry", { kind: "chapter", title: "新章节" }),
    ).toContain("新章节");
    expect(
      summarizeToolArgs("update_timeline", { events: [{}, {}] }),
    ).toContain("2");
    expect(
      summarizeToolArgs("update_timeline", { mode: "invalidate", chapter_ids: ["c1", "c2"] }),
    ).toContain("分段销毁 2 章");
    expect(
      summarizeToolArgs("update_timeline", { mode: "remove", remove_orders: [2] }),
    ).toContain("分段移除 1 条事件");
    expect(
      summarizeToolArgs("update_timeline", { mode: "upsert", events: [{}] }),
    ).toContain("增量更新 1 条事件");
    expect(summarizeToolArgs("submit_plan", { steps: ["甲", "乙", "丙"] })).toContain(
      "3",
    );
    expect(summarizeToolArgs("read_event_line", {})).toContain("事件线");
    expect(
      summarizeToolArgs("update_event_line", {
        chapter_id: "abcdef1234567890",
        events: [{ title: "开端" }, { title: "转折" }],
      }),
    ).toContain("2 个事件");
    expect(summarizeToolArgs("read_reviews", { entry_id: "abcdef1234567890" })).toContain(
      "abcdef",
    );
    expect(
      summarizeToolArgs("lint_chapter", { entry_id: "abcdef1234567890" }),
    ).toContain("abcdef");
  });
});

describe("agentStore SSE 事件处理", () => {
  it("实时更新流式文本、运行中工具、待审批与写回刷新", async () => {
    const state = setupApi({ sessions: [makeSession()], messages: [] });
    await agent.loadSessions("p1");
    expect(agent.currentId).toBe("s1");
    expect(agent.session?.id).toBe("s1");
    const source = latestSource();
    expect(source.url).toBe("/api/v1/agent/sessions/s1/events");

    source.emit({ type: "reasoning_delta", text: "先读" });
    source.emit({ type: "reasoning_delta", text: "后写" });
    source.emit({ type: "text_delta", text: "已" });
    source.emit({ type: "text_delta", text: "修改" });
    expect(agent.streamingReasoning).toBe("先读后写");
    expect(agent.streamingText).toBe("已修改");

    source.emit({
      type: "tool_start",
      tool_call_id: "call_edit",
      name: "edit_entry_text",
      arguments: { field: "body", old_text: "旧句子", new_text: "新句子" },
    });
    expect(agent.runningTools).toHaveLength(1);
    expect(agent.runningTools[0].name).toBe("edit_entry_text");
    expect(agent.runningTools[0].args).toContain("正文");

    source.emit({
      type: "tool_result",
      tool_call_id: "call_edit",
      name: "edit_entry_text",
      ok: true,
      summary: "已修改",
    });
    expect(agent.runningTools).toHaveLength(0);

    source.emit({ type: "text_delta", text: "临时输出" });
    const approval = {
      id: "a1",
      session_id: "s1",
      turn_id: "t1",
      tool_call_id: "call_edit",
      tool_name: "edit_entry_text",
      arguments: {},
      preview: { title: "第一章", summary: "润色" },
      status: "pending",
      decision_note: "",
    };
    state.pending = [approval];
    state.sessions[0].status = "awaiting_approval";
    source.emit({ type: "approval_required", approvals: [approval] });
    expect(agent.streamingText).toBe("");
    expect(agent.streamingReasoning).toBe("");
    expect(agent.runningTools).toHaveLength(0);
    expect(agent.pendingApprovals).toHaveLength(1);
    expect(agent.pendingApprovals[0].id).toBe("a1");
    expect(agent.session?.status).toBe("awaiting_approval");

    await new Promise((resolve) => setTimeout(resolve, 150));
    const messagesCalls = state.calls.filter((call) =>
      call.path.endsWith("/messages"),
    );
    expect(messagesCalls.length).toBeGreaterThanOrEqual(2);
    expect(agent.pendingApprovals.map((item) => item.id)).toEqual(["a1"]);

    source.emit({ type: "entry_updated", entry_id: "e1", title: "第一章" });
    await vi.waitFor(() =>
      expect(hoisted.writer.refresh).toHaveBeenCalledWith(false),
    );

    hoisted.writer.dirty = true;
    source.emit({ type: "entry_updated", entry_id: "e1", title: "第一章" });
    await vi.waitFor(() => expect(ElMessage.warning).toHaveBeenCalled());

    hoisted.writer.dirty = false;
    hoisted.writer.refresh.mockClear();
    source.emit({
      type: "checkpoint_rewound",
      checkpoint_id: "cp1",
      restored_entries: [{ entry_id: "e1", title: "第一章" }],
    });
    await vi.waitFor(() =>
      expect(hoisted.writer.refresh).toHaveBeenCalledWith(false),
    );
  });

  it("turn_done 清空流式状态、结束运行态并刷新消息", async () => {
    const state = setupApi({ sessions: [makeSession({ status: "running" })] });
    await agent.loadSessions("p1");
    const source = latestSource();
    source.emit({ type: "text_delta", text: "完成" });
    source.emit({ type: "tool_start", tool_call_id: "c1", name: "read_entry" });
    source.emit({ type: "turn_done", status: "idle", turn_id: "t1" });
    expect(agent.streamingText).toBe("");
    expect(agent.runningTools).toHaveLength(0);
    expect(agent.session?.status).toBe("idle");
    expect(agent.sending).toBe(false);
    await new Promise((resolve) => setTimeout(resolve, 150));
    expect(
      state.calls.filter((call) => call.path.endsWith("/messages")).length,
    ).toBeGreaterThanOrEqual(2);
  });

  it("sendPrompt 自动创建会话并附带当前条目与选区", async () => {
    const state = setupApi({
      sessions: [],
      createdSession: makeSession({
        id: "s2",
        title: "新会话",
        mode: "ask",
        status: "idle",
      }),
    });
    await agent.loadSessions("p1");
    expect(agent.currentId).toBe("");
    expect(agent.session).toBeNull();

    await agent.sendPrompt("帮我润色这一段");
    expect(hoisted.writer.flush).toHaveBeenCalled();
    expect(agent.currentId).toBe("s2");
    const createCall = state.calls
      .filter((call) => call.path === "/projects/p1/agent/sessions")
      .pop();
    expect(createCall?.body).toMatchObject({ mode: "ask" });
    expect(state.turns).toMatchObject({
      prompt: "帮我润色这一段",
      active_entry_id: "e1",
      selection: "原文片段",
      offset: 4,
      mode: "ask",
    });
    expect(agent.sending).toBe(true);
    expect(agent.session?.status).toBe("running");

    latestSource().emit({ type: "turn_done", status: "idle", turn_id: "t1" });
    expect(agent.sending).toBe(false);
    expect(agent.session?.status).toBe("idle");
  });

  it("approvePlan 切换模式并发送批准执行的指令", async () => {
    const state = setupApi({
      sessions: [makeSession({ id: "s1", mode: "plan" })],
    });
    await agent.loadSessions("p1");
    await agent.approvePlan("auto");
    expect(
      state.calls.find((call) => call.method === "PATCH")?.body,
    ).toEqual({ mode: "auto" });
    expect(agent.session?.mode).toBe("auto");
    expect(state.turns?.mode).toBe("auto");
    expect(state.turns?.prompt).toContain("已批准上述计划");
  });

  it("updateReasoningEffort 持久化思考强度并在发送时透传", async () => {
    const state = setupApi({
      sessions: [makeSession({ id: "s1", mode: "ask" })],
    });
    await agent.loadSessions("p1");
    await agent.updateReasoningEffort("high");
    const patchCall = state.calls
      .filter((call) => call.method === "PATCH")
      .pop();
    expect(patchCall?.body).toEqual({ reasoning_effort: "high" });
    expect(agent.preferredEffort).toBe("high");
    expect(agent.session?.reasoning_effort).toBe("high");

    await agent.sendPrompt("请深度审校本章");
    expect(state.turns?.reasoning_effort).toBe("high");

    await agent.updateReasoningEffort("");
    expect(agent.preferredEffort).toBe("");
    expect(agent.session?.reasoning_effort).toBe("");
  });

  it("updateContextLimit 持久化模型上下文并按 80% 同步压缩线统计", async () => {
    expect(parseContextLimitInput("64k")).toBe(65536);
    expect(parseContextLimitInput("128000")).toBe(128000);
    expect(parseContextLimitInput("1m")).toBe(1000000);
    expect(parseContextLimitInput("500")).toBeNull();
    expect(parseContextLimitInput("abc")).toBeNull();

    const state = setupApi({
      sessions: [makeSession({ id: "s1", mode: "ask" })],
    });
    await agent.loadSessions("p1");
    agent.stats = {
      context_tokens: 16000,
      context_limit: 32768,
      context_ratio: 48.8,
      input_tokens: 16000,
      output_tokens: 500,
      cache_read_tokens: 8000,
      cache_write_tokens: 0,
      cache_hit_rate: 50,
      last_input_tokens: 16000,
      last_output_tokens: 500,
      last_cache_read_tokens: 8000,
      last_cache_hit_rate: 50,
      elapsed_ms: 1000,
      last_elapsed_ms: 1000,
      output_rate: 500,
      avg_output_rate: 500,
      output_ratio: 3,
    };

    await agent.updateContextLimit(131072);
    const patchCall = state.calls
      .filter((call) => call.method === "PATCH")
      .pop();
    expect(patchCall?.body).toEqual({ context_limit: 131072 });
    expect(agent.preferredContextLimit).toBe(131072);
    expect(agent.stats?.context_limit).toBe(131072);
    expect(agent.stats?.compact_ratio).toBe(0.8);
    expect(agent.stats?.compact_threshold).toBe(Math.floor(131072 * 0.8));

    await agent.sendPrompt("检查自定义上下文");
    expect(state.turns?.context_limit).toBe(131072);

    await agent.updateContextLimit(0);
    expect(agent.preferredContextLimit).toBe(0);
  });

  it("decideApproval 在批准执行失败时通过警告提示作者", async () => {
    setupApi({
      sessions: [makeSession({ id: "s1", mode: "ask", status: "awaiting_approval" })],
    });
    hoisted.api.mockImplementationOnce(async () => ({
      ok: true,
      ready_to_resume: true,
      decision: "approve",
      results: [{ ok: false, error: "条目未读取或已变更" }],
    }));
    await agent.decideApproval("a1", "approve");
    expect(ElMessage.warning).toHaveBeenCalledWith("条目未读取或已变更");
  });

  it("格式化并实时同步上下文长度、缓存命中率与输出率统计", async () => {
    expect(formatCompactTokens(850)).toBe("850");
    expect(formatCompactTokens(4250)).toBe("4.3k");
    expect(formatCompactTokens(32768)).toBe("33k");
    expect(formatPercent(60)).toBe("60%");
    expect(formatPercent(62.34)).toBe("62.3%");
    expect(formatPercent(null)).toBe("--");
    expect(formatOutputRate(48.36)).toBe("48.4 tok/s");
    expect(formatOutputRate(null)).toBe("--");

    setupApi({ sessions: [makeSession()] });
    await agent.loadSessions("p1");
    const source = latestSource();
    source.emit({
      type: "stats",
      stats: {
        context_tokens: 4200,
        context_limit: 32768,
        context_ratio: 12.8,
        input_tokens: 4000,
        output_tokens: 200,
        cache_read_tokens: 2600,
        cache_write_tokens: 0,
        cache_hit_rate: 65.0,
        last_input_tokens: 4000,
        last_output_tokens: 200,
        last_cache_read_tokens: 2600,
        last_cache_hit_rate: 65.0,
        elapsed_ms: 4000,
        last_elapsed_ms: 4000,
        output_rate: 50.0,
        avg_output_rate: 50.0,
        output_ratio: 4.8,
      },
    });
    expect(agent.stats?.context_tokens).toBe(4200);
    expect(agent.stats?.cache_hit_rate).toBe(65.0);
    expect(agent.stats?.output_rate).toBe(50.0);
  });

  it("切换或新建会话后同步更新当前 session，切换模式不再失效", async () => {
    const s1 = makeSession({ id: "s1", title: "会话一", mode: "ask" });
    const s2 = makeSession({ id: "s2", title: "会话二", mode: "plan" });
    const s3 = makeSession({ id: "s3", title: "新会话", mode: "ask" });
    const state = setupApi({ sessions: [s1, s2], createdSession: s3 });
    await agent.loadSessions("p1");
    expect(agent.currentId).toBe("s1");
    expect(agent.session?.id).toBe("s1");
    expect(agent.session?.mode).toBe("ask");

    // 切换到已有会话 s2 后，session 应随之切换到 s2，且 updateMode 生效
    await agent.selectSession("s2");
    expect(agent.currentId).toBe("s2");
    expect(agent.session?.id).toBe("s2");
    expect(agent.session?.mode).toBe("plan");

    await agent.updateMode("auto");
    expect(agent.session?.id).toBe("s2");
    expect(agent.session?.mode).toBe("auto");
    expect(state.calls.filter((c) => c.method === "PATCH").pop()).toEqual({
      path: "/agent/sessions/s2",
      body: { mode: "auto" },
      method: "PATCH",
    });

    // 在已有会话时新建会话 s3，随后切换模式也必须立即更新
    await agent.createSession("p1", "ask");
    expect(agent.currentId).toBe("s3");
    expect(agent.session?.id).toBe("s3");
    expect(agent.session?.mode).toBe("ask");

    await agent.switchMode("plan");
    expect(agent.session?.id).toBe("s3");
    expect(agent.session?.mode).toBe("plan");
  });

  it("在途旧消息拉取或快速连点不会把新切换的模式覆盖回旧值", async () => {
    vi.useFakeTimers();
    try {
      const s1 = makeSession({ id: "s1", mode: "ask" });
      setupApi({ sessions: [s1] });
      await agent.loadSessions("p1");
      expect(agent.session?.mode).toBe("ask");

      let resolveSlowFetch!: (val: any) => void;
      const slowFetch = new Promise((resolve) => {
        resolveSlowFetch = resolve;
      });
      const patchOrder: string[] = [];
      let releaseFirstPatch!: () => void;
      const firstPatchGate = new Promise<void>((resolve) => {
        releaseFirstPatch = resolve;
      });

      hoisted.api.mockImplementation(
        async (path: string, body?: any, method?: string) => {
          if (path === "/agent/sessions/s1/messages") {
            return slowFetch;
          }
          if (method === "PATCH" && path === "/agent/sessions/s1") {
            patchOrder.push(body.mode);
            if (body.mode === "plan") {
              await firstPatchGate;
            }
            return { ...s1, mode: body.mode };
          }
          return {};
        },
      );

      // 触发一次较慢的 SSE reload（fetchMessages 在切换模式前已发起）
      const source = latestSource();
      source.emit({ type: "tool_result", name: "read_entry" });
      await vi.advanceTimersByTimeAsync(120);

      // 在 fetchMessages 在途期间快速连点 plan -> auto
      const p1 = agent.updateMode("plan");
      expect(agent.session?.mode).toBe("plan");
      const p2 = agent.updateMode("auto");
      expect(agent.session?.mode).toBe("auto");

      // 较早的 fetchMessages 返回旧快照 mode="ask"，不应覆盖新的 auto
      resolveSlowFetch({
        session: { ...s1, mode: "ask" },
        messages: [],
        pending_approvals: [],
        checkpoints: [],
      });
      await Promise.resolve();
      await Promise.resolve();
      expect(agent.session?.mode).toBe("auto");

      // 放行第一次 PATCH，串行队列应依次发送 plan、auto 且最终停留在 auto
      releaseFirstPatch();
      await Promise.all([p1, p2]);
      expect(patchOrder).toEqual(["plan", "auto"]);
      expect(agent.session?.mode).toBe("auto");
    } finally {
      vi.useRealTimers();
    }
  });

  it("模式切换请求失败时回滚到服务端已确认的模式", async () => {
    const s1 = makeSession({ id: "s1", mode: "ask" });
    setupApi({ sessions: [s1] });
    await agent.loadSessions("p1");

    hoisted.api.mockRejectedValueOnce(new Error("network error"));
    await expect(agent.updateMode("auto")).rejects.toThrow("network error");
    expect(agent.session?.mode).toBe("ask");
  });

  it("无会话时并发调用 switchMode 只创建一个会话并落到最终模式", async () => {
    const sNew = makeSession({ id: "s-new", mode: "plan" });
    let createCalls = 0;
    let releaseCreate!: () => void;
    const createGate = new Promise<void>((resolve) => {
      releaseCreate = resolve;
    });
    const patchedModes: string[] = [];

    hoisted.api.mockImplementation(
      async (path: string, body?: any, method?: string) => {
        if (path === "/projects/p1/agent/sessions" && body !== undefined) {
          createCalls++;
          await createGate;
          return { ...sNew, mode: body.mode };
        }
        if (path === "/agent/sessions/s-new/messages") {
          return {
            session: sNew,
            messages: [],
            pending_approvals: [],
            checkpoints: [],
          };
        }
        if (method === "PATCH" && path === "/agent/sessions/s-new") {
          patchedModes.push(body.mode);
          return { ...sNew, mode: body.mode };
        }
        return [];
      },
    );

    const first = agent.switchMode("plan", "p1");
    const second = agent.switchMode("auto", "p1");
    releaseCreate();
    await Promise.all([first, second]);
    expect(createCalls).toBe(1);
    expect(patchedModes).toEqual(["auto"]);
    expect(agent.currentId).toBe("s-new");
    expect(agent.session?.mode).toBe("auto");
  });
});
