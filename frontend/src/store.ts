import { defineStore } from "pinia";
import { computed, ref } from "vue";
import { useRoute, useRouter } from "vue-router";
import { ElMessage, ElMessageBox } from "element-plus";

export type Data = Record<string, any>;
export interface Entry {
  id: string;
  title: string;
  rev: number;
  parent: string;
  kind: string;
  position: number;
  body: string;
  rich: Data;
  content: string;
  meta: Data;
  stale: boolean;
  locked: boolean;
  word_count?: number;
  fingerprint?: string;
  has_body?: boolean;
  loaded?: boolean;
}
export const labels: Record<string, string> = {
  story: "故事总纲",
  volume: "卷纲",
  chapter: "章纲",
  branch: "分支",
  scene: "场景",
  character: "人物档案",
  relation: "人物关系",
  place: "地点",
  group: "组织",
  rule: "世界规则",
  item: "物品",
  term: "术语",
  event: "时间线",
  clue: "伏笔",
  style: "风格卡",
  template: "提示词",
};
export const actions: Record<string, string> = {
  chat: "自由对话",
  continue: "续写正文",
  edit_selection: "编辑选区",
  write: "生成正文",
  review: "一致性审校",
  repair: "审校修复",
  revise: "修改章节",
  story: "设计/提取总纲",
  split_outline: "拆分下级大纲",
  expand: "深化当前条目",
  character: "人物设计",
  style: "提取风格",
  extract: "提取章纲",
  extract_timeline: "提取时间线",
  ai_split: "AI 拆分章节",
  cross_review: "跨章修改预审",
  event_line: "设计事件线",
  write_events: "按事件写作",
  // Legacy task/draft types kept so historical records still display.
  develop: "扩写选区",
  polish: "润色文字",
  rewrite: "改写选区",
  shorten: "精简选区",
  revise_batch: "批量修改章节",
  extract_story: "提取总纲",
  expand_outline: "拓展章纲",
  volume: "拆分卷纲",
  chapter: "生成章纲",
  scene: "拆分场景",
  summary: "章节摘要",
};
export const hiddenActions = new Set([
  "develop",
  "polish",
  "rewrite",
  "shorten",
  "revise_batch",
  "extract_story",
  "expand_outline",
  "volume",
  "chapter",
  "scene",
  "summary",
  "cross_review",
  "event_line",
  "write_events",
]);
export const actionOptions = Object.fromEntries(
  Object.entries(actions).filter(([key]) => !hiddenActions.has(key)),
);
export const stages: Record<string, string> = {
  extract: "提取人物",
  identify: "身份判定",
  integrate: "资料整合",
  observe: "分析风格",
  synthesize: "整合风格",
  observe_story: "提取原文要点",
  synthesize_story: "汇总原文总纲",
  split_chunk: "识别章节边界",
  local: "本地整理",
  plan: "生成批次时间线",
  selection_research: "联网检索准备",
};
export const stats: Record<string, string> = {
  queued: "排队中",
  running: "生成中",
  done: "完成",
  conflict: "冲突暂停",
  paused: "已暂停",
  cancelled: "已取消",
  failed: "失败",
  pending: "待确认",
  stale: "待复核",
  confirmed: "已确认",
};
export function reviewCurrent(record: Data, chapter?: Entry) {
  if (!chapter || record.stale) return false;
  if (record.status === "stale") {
    // Upstream edits keep the review usable while this chapter's own text is
    // unchanged; the author decides whether to re-review.
    return !!record.fingerprint && record.fingerprint === chapter.fingerprint;
  }
  return (
    record.status !== "stale" &&
    !record.stale &&
    (record.usable_rev ?? record.rev) === chapter.rev
  );
}
export const root = "/api/v1";
export const count = (s: string) => [...(s || "").replace(/\s/g, "")].length;
export function group(k: string) {
  return ["story", "volume", "chapter", "branch", "scene"].includes(k)
    ? "outline"
    : ["character", "relation"].includes(k)
      ? "characters"
      : k === "template"
        ? "templates"
        : "world";
}
export class ApiError extends Error {
  status: number;
  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}
export async function api(
  path: string,
  body?: any,
  method = body === undefined ? "GET" : "POST",
  download = false,
  silent = false,
): Promise<any> {
  try {
    const file = body instanceof FormData;
    const res = await fetch(root + path, {
      method,
      headers: file ? {} : { "Content-Type": "application/json" },
      body: file ? body : JSON.stringify(body),
    });
    if (!res.ok) {
      let detail = "";
      const text = await res.text();
      try {
        const data = JSON.parse(text);
        detail =
          typeof data.detail === "string"
            ? data.detail
            : data.detail?.[0]?.msg || "";
      } catch {
        detail = "";
      }
      throw new ApiError(detail || `请求失败（HTTP ${res.status}）`, res.status);
    }
    return download ? await res.blob() : await res.json();
  } catch (e) {
    const raw = e as Error;
    let message = raw.message;
    if (raw instanceof TypeError) {
      if (/Failed to fetch|NetworkError/i.test(raw.message))
        message = "无法连接本地 Writer 服务，请检查服务是否仍在运行";
    }
    const error = raw instanceof ApiError ? raw : new ApiError(message, 0);
    if (!silent) ElMessage.error(error.message);
    throw error;
  }
}
export function totalTokens(tokens: Data | undefined) {
  const t = tokens || {};
  return (
    t.total_tokens ??
    t.totalTokenCount ??
    t.total_tokens ??
    (t.input_tokens ?? t.prompt_tokens ?? 0) +
      (t.output_tokens ?? t.completion_tokens ?? 0)
  );
}
export function cacheRate(summary: Data | undefined) {
  const s = summary || {};
  const input = s.input_tokens || 0;
  return input ? Math.round((100 * (s.cache_read_tokens || 0)) / input) : 0;
}
export const useWriter = defineStore("writer", () => {
  const router = useRouter(),
    route = useRoute();
  const books = ref<Data[]>([]),
    profiles = ref<Data[]>([]),
    book = ref<Data>({ info: {} }),
    entries = ref<Entry[]>([]),
    documents = ref<Data[]>([]),
    tasks = ref<Data[]>([]),
    drafts = ref<Data[]>([]),
    shortState = ref<Data>({
      chapter_id: "",
      rev: 0,
      events: [],
      next_index: 0,
      written: 0,
      total: 0,
      words: 0,
    }),
    memory = ref<Data[]>([]),
    usageSummary = ref<Data>({ count: 0 }),
    taskUsage = ref<Record<string, Data[]>>({}),
    repairContext = ref<Data>({ target: "", sourceTaskId: "", auto: false });
  const promptedConflicts = new Set<string>();
  const promptedRepairDrafts = new Set<string>();
  const resumeChains = new Map<string, string[]>();
  let pendingAutoRepair = "";
  const selected = ref(""),
    tab = ref("正文"),
    side = ref("AI 助手"),
    modal = ref(""),
    left = ref(innerWidth >= 880),
    right = ref(innerWidth >= 1120),
    agentExpanded = ref(false),
    status = ref("已保存"),
    dirty = ref(false);
  const sel = ref({ selection: "", offset: 0 }),
    kind = ref("chat"),
    instruction = ref(""),
    doc = ref<Data>({}),
    chunks = ref<number[]>([]),
    candidate = ref<Data>({ content: "", meta: {} }),
    batch = ref<string[]>([]);
  const current = computed(() =>
      entries.value.find((e) => e.id === selected.value)!,
    ),
    story = computed(() => entries.value.find((e) => e.kind === "story")!),
    isShort = computed(() => book.value.info?.mode === "short");
  function blankShortState() {
    return {
      chapter_id: "",
      rev: 0,
      events: [],
      next_index: 0,
      written: 0,
      total: 0,
      words: 0,
    };
  }
  let shortSequence = 0;
  const children = (id: string) =>
    entries.value
      .filter((e) => e.parent === id)
      .sort((a, b) => a.position - b.position);
  function outlineChapters(list: Entry[]): Entry[] {
    const result: Entry[] = [];
    for (const item of [...list].sort((a, b) => a.position - b.position)) {
      if (item.kind === "chapter") {
        result.push(item);
        for (const branch of children(item.id).filter(
          (x) => x.kind === "branch",
        )) {
          result.push(...outlineChapters(children(branch.id)));
        }
      } else if (item.kind === "volume" || item.kind === "branch") {
        result.push(...outlineChapters(children(item.id)));
      }
    }
    return result;
  }
  const chapters = computed(() =>
    story.value ? outlineChapters(children(story.value.id)) : [],
  );
  const total = computed(() =>
    chapters.value.reduce((n, e) => n + (e.word_count ?? count(e.body || "")), 0),
  );
  const activeId = ref("");
  const activeTasks = computed(() =>
    tasks.value.filter((t) => ["queued", "running"].includes(t.status)),
  );
  const active = computed(
    () =>
      activeTasks.value.find((t) => t.id === activeId.value) ||
      activeTasks.value[0],
  );
  const concurrency = ref(5);
  const model = computed(() =>
    profiles.value.find((p) => p.id === book.value.info.default),
  );
  let timer = 0,
    draftTimer = 0,
    writing: Promise<void> | undefined;

  function draftKey(id: string) {
    return `writer:draft:${book.value.id}:${id}`;
  }
  function saveLocalDraft() {
    const e = current.value;
    if (!e || !dirty.value || !e.loaded) return;
    try {
      localStorage.setItem(
        draftKey(e.id),
        JSON.stringify({
          rev: e.rev,
          title: e.title,
          body: e.body,
          rich: e.rich,
          content: e.content,
          meta: e.meta,
          at: Date.now(),
        }),
      );
    } catch {
      // localStorage may be full; server autosave remains primary.
    }
  }
  function clearLocalDraft(id: string) {
    try {
      localStorage.removeItem(draftKey(id));
    } catch {
      // ignore
    }
  }
  function changed() {
    dirty.value = true;
    status.value = "待保存";
    clearTimeout(timer);
    timer = window.setTimeout(() => {
      timer = 0;
      void flush(false).catch(() => {});
    }, 700);
    clearTimeout(draftTimer);
    draftTimer = window.setTimeout(saveLocalDraft, 350);
  }
  async function flush(force = true): Promise<void> {
    if (force) {
      clearTimeout(timer);
      timer = 0;
    }
    if (writing) await writing;
    if (!dirty.value) return;
    const e = current.value;
    if (!e) return;
    dirty.value = false;
    status.value = "保存中";
    const payload = {
      title: e.title,
      rev: e.rev,
      body: e.body,
      rich: e.rich,
      content: e.content,
      meta: e.meta,
    };
    writing = (async () => {
      try {
        const result = await api(`/entries/${e.id}`, payload, "PATCH", false, true);
        e.rev = result.rev;
        e.word_count = result.word_count ?? count(e.body);
        e.fingerprint = result.fingerprint || e.fingerprint;
        if (result.rich?.type && !dirty.value) e.rich = result.rich;
        if (!dirty.value) {
          if (result.title !== undefined) e.title = result.title;
          if (result.content !== undefined) e.content = result.content;
          if (result.meta !== undefined) e.meta = result.meta;
        }
        clearLocalDraft(e.id);
        browserStatus(idleStatus());
      } catch (err) {
        dirty.value = true;
        status.value = "保存失败";
        saveLocalDraft();
        if (err instanceof ApiError) ElMessage.error(err.message);
        throw err;
      } finally {
        writing = undefined;
      }
    })();
    try {
      await writing;
    } finally {
      writing = undefined;
    }
    if (dirty.value) {
      if (force) return flush(true);
      clearTimeout(timer);
      timer = window.setTimeout(() => {
        timer = 0;
        void flush(false).catch(() => {});
      }, 700);
    }
  }
  function idleStatus() {
    return dirty.value ? "待保存" : "已保存";
  }
  function browserStatus(value: string) {
    status.value = value;
  }
  let channel: EventSource | undefined,
    watched = "",
    aiTimer = 0,
    requestId = 0;
  function stopWatching() {
    channel?.close();
    channel = undefined;
    watched = "";
  }
  function scheduleRefresh() {
    if (aiTimer) return;
    aiTimer = window.setTimeout(() => {
      aiTimer = 0;
      void refresh(true);
    }, 350);
  }
  function watchTasks() {
    const ids = activeTasks.value.map((t) => t.id).join(",");
    if (ids === watched) return;
    stopWatching();
    if (!ids) return;
    watched = ids;
    const source = new EventSource(
      `${root}/projects/${book.value.id}/task-events?ids=${ids}`,
    );
    channel = source;
    source.onmessage = (event) => {
      if (source !== channel) return;
      for (const t of JSON.parse(event.data)) {
        const old = tasks.value.find((x) => x.id === t.id);
        if (!old) continue;
        const advanced = old.cursor !== t.cursor;
        const delta = t.partial_delta;
        delete t.partial_delta;
        if (typeof delta === "string") {
          old.partial = (old.partial || "") + delta;
          delete t.partial;
        }
        Object.assign(old, t);
        if (!["queued", "running"].includes(t.status)) {
          if (t.error) ElMessage.warning(t.error);
          if (t.status === "conflict") side.value = "审校";
          if (
            t.status === "done" &&
            t.request?.kind === "revise_batch" &&
            t.revise_count !== undefined
          ) {
            ElMessage.success(
              t.revise_count
                ? `已生成 ${t.revise_count} 条章节修改候选（含修改/新增/插入）`
                : "AI 判断当前章节无需修改",
            );
          }
          if (t.status === "done" && t.request?.kind === "ai_split") {
            ElMessage.success(
              `AI 拆分方案已生成：${t.split_count ?? 0} 章，请在候选中核对并应用`,
            );
          }
          scheduleRefresh();
          void processResumeChains();
        } else if (advanced && !t.progress?.stage) scheduleRefresh();
      }
      watchTasks();
    };
  }
  function syncCandidate() {
    if (!candidate.value?.id) return;
    const live = drafts.value.find((d) => d.id === candidate.value.id);
    if (live) Object.assign(candidate.value, live);
  }
  async function refresh(onlyAI = false) {
    if (!onlyAI) await flush();
    const sequence = ++requestId;
    const pid = book.value.id;
    if (onlyAI) {
      const data = await api(`/projects/${pid}/ai-state`);
      if (sequence !== requestId || pid !== book.value.id) return;
      tasks.value = data.tasks;
      drafts.value = data.drafts;
      memory.value = data.memory;
      usageSummary.value = data.usage_summary;
      syncCandidate();
      watchTasks();
      maybeAutoRepair();
      maybeAutoOpenRepairDraft();
      void processResumeChains();
      return;
    }
    const [data, ai] = await Promise.all([
      api(`/projects/${pid}/bootstrap`),
      api(`/projects/${pid}/ai-state`),
    ]);
    await flush();
    if (sequence !== requestId || pid !== book.value.id) return;
    const previous = new Map(entries.value.map((e) => [e.id, e]));
    const selectedId = selected.value;
    const selectedMeta = data.entries.find((e: Entry) => e.id === selectedId);
    const selectedOld = previous.get(selectedId);
    let freshSelected: Entry | undefined;
    if (
      selectedMeta &&
      (!selectedOld?.loaded || selectedOld.rev < selectedMeta.rev)
    ) {
      try {
        freshSelected = {
          ...(await api(`/entries/${selectedId}`)),
          loaded: true,
        };
      } catch {
        freshSelected = undefined;
      }
    }
    const merged = data.entries.map((meta: Entry) => {
      const old = previous.get(meta.id);
      if (old?.loaded && old.rev > meta.rev) return old;
      if (meta.id === selectedId && freshSelected) {
        return freshSelected;
      }
      if (old?.loaded) {
        if (old.rev === meta.rev) {
          Object.assign(old, meta, {
            body: old.body,
            rich: old.rich,
            loaded: true,
          });
          return old;
        }
        return { ...meta, loaded: false };
      }
      return { ...meta, loaded: false };
    });
    book.value = data.book;
    entries.value = merged;
    documents.value = data.documents;
    tasks.value = ai.tasks;
    drafts.value = ai.drafts;
    memory.value = ai.memory;
    usageSummary.value = ai.usage_summary;
    syncCandidate();
    if (isShort.value) await loadShort().catch(() => {});
    else shortState.value = blankShortState();
    if (selected.value) {
      const cur = entries.value.find((e) => e.id === selected.value);
      if (!cur) {
        const first = chapters.value[0];
        if (first) {
          await loadEntry(first.id);
          selected.value = first.id;
        }
      } else if (!cur.loaded) {
        await loadEntry(cur.id);
      }
    }
    watchTasks();
    maybeAutoRepair();
    maybeAutoOpenRepairDraft();
    void processResumeChains();
  }
  async function loadEntry(id: string, force = false): Promise<Entry | undefined> {
    const index = entries.value.findIndex((e) => e.id === id);
    if (index < 0) return;
    const meta = entries.value[index];
    if (meta.loaded && !force) return meta;
    const data = await api(`/entries/${id}`);
    const merged: Entry = {
      ...entries.value[index],
      ...data,
      loaded: true,
    };
    entries.value[index] = merged;
    const raw = localStorage.getItem(draftKey(id));
    if (raw) {
      try {
        const local = JSON.parse(raw);
        const differs =
          local &&
          local.body !== undefined &&
          (local.title !== merged.title ||
            local.body !== merged.body ||
            local.content !== merged.content ||
            JSON.stringify(local.meta) !== JSON.stringify(merged.meta));
        if (differs) {
          const sameRev = local.rev === merged.rev;
          Object.assign(merged, {
            rev: local.rev,
            title: local.title,
            body: local.body,
            rich: local.rich,
            content: local.content,
            meta: local.meta,
          });
          dirty.value = true;
          if (sameRev) {
            status.value = "待保存";
            clearTimeout(timer);
            timer = window.setTimeout(() => {
              timer = 0;
              void flush(false).catch(() => {});
            }, 700);
          } else {
            status.value = "保存失败";
          }
        } else {
          clearLocalDraft(id);
        }
      } catch {
        clearLocalDraft(id);
      }
    }
    return merged;
  }
  async function loadShort() {
    if (!isShort.value) {
      shortState.value = blankShortState();
      return shortState.value;
    }
    const pid = book.value.id;
    const sequence = ++shortSequence;
    const data = await api(`/projects/${pid}/short/state`);
    if (sequence !== shortSequence || pid !== book.value.id) return;
    shortState.value = data;
    return data;
  }
  async function saveEvents(events: Data[]) {
    const pid = book.value.id;
    try {
      const data = await api(
        `/projects/${pid}/short/events`,
        { rev: shortState.value.rev ?? 0, events },
        "PUT",
        false,
        true,
      );
      shortState.value = data;
      await refresh();
      return data;
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        ElMessage.warning("事件线已变化，已重新加载最新版本");
        await loadShort().catch(() => {});
      } else if (error instanceof ApiError) {
        ElMessage.error(error.message);
      }
      throw error;
    }
  }
  async function shortTarget() {
    if (!shortState.value.chapter_id) await loadShort().catch(() => {});
    return shortState.value.chapter_id || chapters.value[0]?.id || selected.value;
  }
  async function runEventLine(instruction = "") {
    await flush();
    const target = await shortTarget();
    const task = await api("/generations", {
      project_id: book.value.id,
      kind: "event_line",
      target,
      instruction: instruction || "",
    });
    await refresh(true);
    return task;
  }
  async function runWriteEvents(ids: string[], instruction = "") {
    if (!ids.length) return;
    await flush();
    const target = await shortTarget();
    const task = await api("/generations", {
      project_id: book.value.id,
      kind: "write_events",
      target,
      events: [...ids],
      instruction: instruction || "",
    });
    await refresh(true);
    return task;
  }
  async function choose(id: string, view = "") {
    await flush();
    const e = entries.value.find((x) => x.id === id);
    if (!e) return;
    if (!e.loaded) {
      await loadEntry(id);
    } else if (localStorage.getItem(draftKey(id)) && !current.value) {
      await loadEntry(id);
    }
    const full = entries.value.find((x) => x.id === id)!;
    selected.value = id;
    tab.value =
      view || (full.kind === "chapter" ? "正文" : "设定");
    sel.value = { selection: "", offset: [...(full.body || "")].length };
    if (innerWidth < 880) {
      left.value = false;
      right.value = false;
    }
    localStorage.setItem("writer:last", book.value.id + "/" + id);
    await router.replace("/" + book.value.id + "/" + id);
  }
  async function open(id: string, entry = "") {
    await flush();
    stopWatching();
    clearTimeout(aiTimer);
    aiTimer = 0;
    doc.value = {};
    chunks.value = [];
    batch.value = [];
    instruction.value = "";
    kind.value = "chat";
    side.value = "AI 助手";
    modal.value = "";
    taskUsage.value = {};
    usageSummary.value = { count: 0 };
    book.value = { id, info: {} };
    entries.value = [];
    selected.value = "";
    shortSequence += 1;
    shortState.value = blankShortState();
    await refresh();
    await choose(
      entries.value.find((e) => e.id === entry)?.id ||
        chapters.value[0]?.id ||
        entries.value[0]?.id,
    );
  }
  async function init() {
    concurrency.value = (await api("/settings/scheduler")).concurrency;
    books.value = await api("/projects");
    if (!books.value.length) books.value = [await api("/sample", {})];
    profiles.value = await api("/llm/profiles");
    const [bid, eid] = (localStorage.getItem("writer:last") || "").split("/");
    await open(
      books.value.find((p) => p.id === (route.params.book || bid))?.id ||
        books.value[0].id,
      String(route.params.entry || eid || ""),
    );
  }
  async function saveBook(data: Data) {
    await flush();
    book.value = await api("/projects/" + book.value.id, data, "PATCH");
    books.value = await api("/projects");
  }
  async function removeBook() {
    const id = book.value.id;
    const title = book.value.title;
    const ok = await ElMessageBox.confirm(
      `删除作品《${title}》及其全部章节、版本、参考原稿与任务记录？此操作不可撤销，建议先导出备份。`,
      "删除作品",
      { confirmButtonText: "永久删除", cancelButtonText: "取消" },
    ).then(
      () => true,
      () => false,
    );
    if (!ok) return;
    await flush();
    await api("/projects/" + id, undefined, "DELETE");
    books.value = await api("/projects");
    if (!books.value.length) books.value = [await api("/sample", {})];
    await open(books.value[0].id);
  }
  async function add(k: string, parent = "", name = "") {
    await flush();
    let title = name;
    if (!title) {
      const result = await ElMessageBox.prompt(
        "请输入" + labels[k] + "标题",
        "新建" + labels[k],
        {
          confirmButtonText: "创建",
          cancelButtonText: "取消",
          inputValidator: (value) => (!!value?.trim() || "标题不能为空"),
        },
      ).then(
        (value) => value.value.trim(),
        () => "",
      );
      title = result;
    }
    if (!title) return;
    const e = await api(`/projects/${book.value.id}/${group(k)}`, {
      kind: k,
      title,
      parent,
    });
    await refresh();
    await choose(e.id);
  }
  async function createBranch(forkChapterId: string) {
    await flush();
    const fork = entries.value.find((e) => e.id === forkChapterId);
    if (!fork || fork.kind !== "chapter") return;
    const title = await ElMessageBox.prompt("请输入分支名称", "创建分支", {
      confirmButtonText: "下一步",
      cancelButtonText: "取消",
      inputPlaceholder: `例如：${fork.title}·另一条路`,
      inputValidator: (value) => (!!value?.trim() || "分支名称不能为空"),
    }).then(
      (value) => value.value.trim(),
      () => "",
    );
    if (!title) return;
    const chapterTitle = await ElMessageBox.prompt("请输入分支首章标题", "创建分支章节", {
      confirmButtonText: "创建",
      cancelButtonText: "取消",
      inputValue: `${fork.title}·分支`,
      inputValidator: (value) => (!!value?.trim() || "章节标题不能为空"),
    }).then(
      (value) => value.value.trim(),
      () => "",
    );
    if (!chapterTitle) return;
    const result = await api(
      `/projects/${book.value.id}/chapters/${fork.id}/branches`,
      { title, chapter_title: chapterTitle },
    );
    await refresh();
    if (result.chapter?.id) await choose(result.chapter.id);
    ElMessage.success("分支已创建，可在此分支下继续新建章节与续写");
  }
  async function toggle(field: "locked" | "stale") {
    await flush();
    const e = current.value;
    Object.assign(
      e,
      await api("/entries/" + e.id, { rev: e.rev, [field]: !e[field] }, "PATCH"),
    );
    if (e.kind === "chapter") await refresh(true);
  }
  async function removeEntry(id: string) {
    await flush();
    if (id === selected.value) {
      const alternative =
        chapters.value.find((c) => c.id !== id) ||
        entries.value.find((e) => e.id !== id && e.kind !== "story");
      if (alternative) await choose(alternative.id);
    }
    await api("/entries/" + id, undefined, "DELETE");
    await refresh();
  }
  async function restoreEntry(id: string) {
    await api(`/entries/${id}/restore`, {});
    await refresh();
  }
  async function resolveConflict(mode: "local" | "server") {
    const e = current.value;
    if (!e) return;
    if (mode === "server") {
      const server = await loadEntry(e.id, true);
      if (server) {
        clearLocalDraft(e.id);
        dirty.value = false;
        status.value = "已保存";
        await refresh();
      }
      return;
    }
    const latest = await api(`/entries/${e.id}`);
    const result = await api(
      `/entries/${e.id}`,
      {
        rev: latest.rev,
        title: e.title,
        body: e.body,
        rich: e.rich,
        content: e.content,
        meta: e.meta,
        checkpoint: true,
      },
      "PATCH",
    );
    Object.assign(e, {
      rev: result.rev,
      word_count: result.word_count,
      fingerprint: result.fingerprint,
    });
    clearLocalDraft(e.id);
    dirty.value = false;
    status.value = "已保存";
    await refresh();
  }
  async function loadTaskUsage(id: string, force = false) {
    if (taskUsage.value[id] && !force) return taskUsage.value[id];
    const data = await api(`/tasks/${id}/usage`);
    taskUsage.value = { ...taskUsage.value, [id]: data };
    return data;
  }
  async function archiveTask(id: string, archived: boolean) {
    await api(`/tasks/${id}/archive?archived=${archived}`, {});
    await refresh(true);
  }
  async function clearUsage() {
    await api(`/projects/${book.value.id}/usage`, undefined, "DELETE");
    await refresh(true);
  }
  function assist(k: string) {
    side.value = "AI 助手";
    right.value = true;
    kind.value = k;
    if (innerWidth < 880) left.value = false;
  }
  function show(name: string) {
    modal.value = name;
    if (!name && pendingAutoRepair) {
      const taskId = pendingAutoRepair;
      pendingAutoRepair = "";
      window.setTimeout(() => {
        const task = tasks.value.find((t) => t.id === taskId);
        if (!task || task.status !== "conflict" || modal.value) return;
        const record = memory.value.find(
          (m) => m.id === task.conflict_review,
        );
        if (record) void openAutoRepair(record, task);
      }, 0);
    }
  }
  const repairRequest = ref<Data>({});
  function maybeAutoRepair() {
    const conflict = tasks.value.find(
      (t) =>
        t.status === "conflict" &&
        t.conflict_review &&
        !promptedConflicts.has(t.conflict_review),
    );
    if (!conflict) return;
    const record = memory.value.find(
      (m) => m.id === conflict.conflict_review,
    );
    if (
      !record ||
      record.status === "stale" ||
      !record.issues?.some((i: Data) => i.severity === "major")
    )
      return;
    promptedConflicts.add(conflict.conflict_review);
    if (!modal.value) {
      void openAutoRepair(record, conflict);
    } else {
      pendingAutoRepair = conflict.id;
    }
  }
  async function openAutoRepair(record: Data, task: Data) {
    if (record.target && entries.value.some((e) => e.id === record.target)) {
      try {
        await choose(record.target);
      } catch {
        // Keep repair dialog usable even if focus navigation fails.
      }
    }
    const indices = record.issues
      .map((issue: Data, i: number) => (issue.severity === "major" ? i : -1))
      .filter((i: number) => i >= 0);
    await repair(record.id, {
      issue_indices: indices.length ? indices : undefined,
      instruction: "",
      source_task: task.id,
      auto: true,
    });
  }
  function maybeAutoOpenRepairDraft() {
    const context = repairContext.value;
    if (!context.auto || !context.target || modal.value) return;
    const draft = drafts.value.find(
      (d) =>
        d.status === "pending" &&
        d.kind === "repair" &&
        d.target === context.target &&
        !promptedRepairDrafts.has(d.id),
    );
    if (!draft) return;
    promptedRepairDrafts.add(draft.id);
    void inspect(draft);
  }
  async function repair(id: string, previous?: Data) {
    repairRequest.value = {
      review_id: id,
      issue_indices: previous?.issue_indices,
      instruction: previous?.instruction || "",
      source_task: previous?.source_task || "",
      auto: !!previous?.auto,
    };
    const record = memory.value.find((m) => m.id === id);
    if (record?.target && entries.value.some((e) => e.id === record.target)) {
      try {
        await loadEntry(record.target);
      } catch {
        // Dialog will display a missing-record message if loading fails.
      }
    }
    show("引用审校修复");
  }
  async function acceptAllRevise() {
    const list = drafts.value.filter(
      (d) => d.status === "pending" && d.kind === "revise" && !d.stale,
    );
    if (!list.length) return;
    const ok = await ElMessageBox.confirm(
      `将采纳 ${list.length} 章章节修改（含标题、章纲；新增/插入章节会创建新章节），确认？`,
      "批量采纳章节修改",
      { confirmButtonText: "全部采纳", cancelButtonText: "取消" },
    ).then(
      () => true,
      () => false,
    );
    if (!ok) return;
    let done = 0;
    for (const d of list) {
      try {
        await api(
          `/drafts/${d.id}/accept`,
          { mode: "replace", text: d.content },
          "POST",
          false,
          true,
        );
        done += 1;
      } catch (error) {
        if (error instanceof ApiError) ElMessage.error(error.message);
      }
    }
    await refresh();
    if (done) ElMessage.success(`已采纳 ${done} 条章节修改`);
  }
  async function processResumeChains() {
    if (!resumeChains.size) return;
    const finished: [string, string[]][] = [];
    for (const [reviewId, chain] of [...resumeChains.entries()]) {
      const task = tasks.value.find((t) => t.id === reviewId);
      if (!task) continue;
      if (task.status === "done") {
        resumeChains.delete(reviewId);
        finished.push([reviewId, chain]);
      } else if (["failed", "cancelled"].includes(task.status)) {
        resumeChains.delete(reviewId);
      }
    }
    if (!finished.length) return;
    let resumed = false;
    for (const [, chain] of finished) {
      for (const sourceId of chain) {
        const source = tasks.value.find((t) => t.id === sourceId);
        if (source && source.status === "conflict") {
          try {
            await api(
              `/tasks/${sourceId}/actions?action=resolve`,
              {},
              "POST",
              false,
              true,
            );
            resumed = true;
          } catch {
            // Leave the conflict task for manual handling in task center.
          }
        }
      }
    }
    if (resumed) {
      await refresh(true);
      ElMessage.success("重新审校通过，已继续原任务");
    }
  }
  async function continueAfterRepair(
    entryId: string,
    modifiedIds?: string[],
    reviewTaskIds?: string[],
  ) {
    const context = repairContext.value;
    repairContext.value = { target: "", sourceTaskId: "", auto: false };
    const ids = [
      ...new Set(
        (modifiedIds?.length ? modifiedIds : [entryId]).filter(Boolean),
      ),
    ];
    const taskIds = [...(reviewTaskIds || [])];
    if (!taskIds.length) {
      for (const id of ids) {
        try {
          const created = await api("/generations", {
            project_id: book.value.id,
            target: id,
            kind: "review",
            include: ["outline", "lore", "memory", "style"],
          });
          if (created?.id) taskIds.push(created.id);
        } catch {
          // Error toast is already shown by api().
        }
      }
    }
    if (taskIds.length && context.sourceTaskId) {
      const source = tasks.value.find((t) => t.id === context.sourceTaskId);
      if (source && source.status === "conflict") {
        // Keep the original batch/conflict task paused until the re-review
        // passes, so following chapters see the repaired timeline/memory.
        const chain = [
          context.sourceTaskId,
          ...(resumeChains.get(context.sourceTaskId) || []),
        ].filter((value, index, all) => all.indexOf(value) === index);
        for (const taskId of taskIds) resumeChains.set(taskId, chain);
      }
    }
    await refresh(true);
    if (taskIds.length)
      ElMessage.success(
        ids.length > 1
          ? `已采纳修复稿，正在自动重新审校 ${ids.length} 个修改章节`
          : "已采纳修复稿，正在自动重新审校；通过后将继续原任务",
      );
  }
  async function runChatProposals(id: string, indices: number[]) {
    const result = await api(`/drafts/${id}/chat-actions`, { indices });
    await refresh(true);
    return result;
  }
  const jumpParagraph = ref<{
    entryId: string;
    paragraphId: string;
    nonce: number;
  } | null>(null);
  async function jumpToParagraph(entryId: string, paragraphId: string) {
    if (!entryId || !paragraphId) return;
    show("");
    await choose(entryId, "正文");
    jumpParagraph.value = { entryId, paragraphId, nonce: Date.now() };
  }
  async function inspect(d: Data) {
    candidate.value = d;
    if (d.target && entries.value.some((e) => e.id === d.target)) {
      try {
        await loadEntry(d.target);
      } catch {
        // Keep dialog usable with metadata if target fetch fails.
      }
    }
    show("候选对比");
  }
  return {
    books,
    book,
    profiles,
    model,
    entries,
    documents,
    tasks,
    drafts,
    memory,
    jumpParagraph,
    jumpToParagraph,
    usageSummary,
    taskUsage,
    selected,
    tab,
    side,
    modal,
    left,
    right,
    agentExpanded,
    status,
    dirty,
    sel,
    kind,
    instruction,
    doc,
    chunks,
    candidate,
    batch,
    current,
    story,
    isShort,
    shortState,
    children,
    chapters,
    total,
    active,
    activeId,
    activeTasks,
    concurrency,
    changed,
    flush,
    refresh,
    choose,
    open,
    init,
    saveBook,
    removeBook,
    add,
    createBranch,
    toggle,
    loadShort,
    saveEvents,
    runEventLine,
    runWriteEvents,
    removeEntry,
    restoreEntry,
    resolveConflict,
    loadEntry,
    loadTaskUsage,
    archiveTask,
    clearUsage,
    assist,
    show,
    inspect,
    repair,
    runChatProposals,
    acceptAllRevise,
    continueAfterRepair,
    repairRequest,
    repairContext,
  };
});
