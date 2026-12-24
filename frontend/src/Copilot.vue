<script setup lang="ts">
import { ref, computed, watch, nextTick, onBeforeUnmount } from "vue";
import {
  PanelLeft,
  PanelRight,
  Maximize2,
  Minimize2,
  Sparkles,
  Bot,
  Feather,
  PenLine,
  WandSparkles,
  ArrowUp,
  SlidersHorizontal,
  BookOpen,
  Paperclip,
  ChevronDown,
  Layers3,
  Users,
  Workflow,
  ScanText,
  Eye,
  Check,
  Cpu,
  Settings2,
  FilePenLine,
  AlignLeft,
  Globe,
} from "lucide-vue-next";
import { ElMessage, ElDialog } from "element-plus";
import ChatProposals from "./ChatProposals.vue";
import AgentPanel from "./AgentPanel.vue";
import {
  actions,
  actionOptions,
  api,
  labels,
  reviewCurrent,
  stats,
  stages,
  useWriter,
  type Data,
} from "./store";
const w = useWriter(),
  include = ref(["outline", "lore", "memory", "style"]),
  copies = ref(1),
  style = ref(""),
  preview = ref(""),
  pending = ref(false),
  options = ref(false),
  materials = ref<string[]>([]),
  scope = ref<"current" | "all">("current"),
  editMode = ref("rewrite"),
  webSearch = ref(false),
  reviseScope = ref("current"),
  splitLevel = ref("chapter"),
  follow = ref(true),
  body = ref<HTMLElement>();
const editModes: Record<string, string> = {
  expand: "扩写",
  polish: "润色",
  rewrite: "自由改写",
  shorten: "精简",
};
const materialEntries = computed(() =>
  w.entries
    .filter((e) =>
      [
        "character",
        "relation",
        "place",
        "group",
        "rule",
        "item",
        "term",
        "event",
        "clue",
      ].includes(e.kind),
    )
    .slice()
    .sort((a, b) => a.kind.localeCompare(b.kind) || a.position - b.position),
);
const tools = {
  continue: Feather,
  edit_selection: FilePenLine,
  revise: FilePenLine,
  expand: WandSparkles,
  split_outline: Workflow,
  character: Users,
  write: PenLine,
  review: ScanText,
};
const context = {
  outline: "大纲与章节",
  lore: "人物与世界观",
  memory: "前文摘要与记忆",
  style: "写作风格",
};
const modes: Record<string, string> = {
  continue: "续写正文",
  edit_selection: "编辑选区",
  revise: "修改章节",
  expand: "深化当前条目",
  split_outline: "拆分下级大纲",
  character: "设计人物",
  write: "生成正文",
  review: "一致性审校",
};
const shortDisabledActions = new Set([
  "write",
  "revise",
  "split_outline",
  "extract",
  "extract_timeline",
  "ai_split",
]);
const shortDisabledTools = new Set(["write", "revise", "split_outline"]);
const toolEntries = computed(() =>
  Object.entries(tools).filter(([key]) => {
    if (!w.isShort) return true;
    if (shortDisabledTools.has(key)) return false;
    if (key === "expand" && w.current?.kind === "chapter") return false;
    return true;
  }),
);
const availableActions = computed(() =>
  Object.fromEntries(
    Object.entries(actionOptions).filter(([key]) => {
      if (!w.isShort) return true;
      if (shortDisabledActions.has(key)) return false;
      if (key === "expand" && w.current?.kind === "chapter") return false;
      return true;
    }),
  ),
);
const splitLevels = computed(() => {
  if (w.current?.kind === "story")
    return [
      ["chapter", "章纲"],
      ["volume", "卷纲"],
    ];
  if (w.current?.kind === "volume") return [["chapter", "章纲"]];
  if (w.current?.kind === "chapter") return [["scene", "场景"]];
  return [];
});
watch(
  [() => w.kind, () => w.current?.kind],
  () => {
    const levels = splitLevels.value.map(([value]) => value);
    if (levels.length && !levels.includes(splitLevel.value))
      splitLevel.value = levels[0];
    if (
      w.kind === "revise" &&
      reviseScope.value === "current" &&
      w.current?.kind !== "chapter"
    )
      reviseScope.value = "all";
  },
  { immediate: true },
);
const drafts = computed(() =>
  w.drafts
    .filter(
      (d) =>
        d.status === "pending" &&
        (scope.value === "all" || d.target === w.selected),
    )
    .slice()
    .reverse(),
);
const reviseDrafts = computed(() =>
  w.drafts.filter(
    (d) => d.status === "pending" && d.kind === "revise" && !d.stale,
  ),
);
const reviews = computed(() =>
  w.memory
    .slice()
    .reverse()
    .filter((m) => scope.value === "all" || m.target === w.selected),
);
const output = ref<HTMLElement>();
watch(
  () => [w.active?.id, w.active?.partial?.length, drafts.value[0]?.id],
  async () => {
    if (!follow.value) return;
    await nextTick();
    output.value?.scrollIntoView({ block: "nearest" });
  },
);
function trackScroll() {
  const el = body.value;
  if (!el) return;
  follow.value = el.scrollHeight - el.scrollTop - el.clientHeight < 64;
}
function bottom() {
  follow.value = true;
  const el = body.value;
  if (el) el.scrollTop = el.scrollHeight;
}
const name = (id: string) =>
  w.entries.find((e) => e.id === id)?.title || "未知条目";
watch(
  () => w.book.id,
  () => {
    style.value = "";
    copies.value = 1;
    materials.value = [];
    webSearch.value = false;
  },
);
const currentReview = (m: Data) =>
  reviewCurrent(
    m,
    w.entries.find((e) => e.id === m.target),
  );
async function selectTask(event: Event) {
  const menu = event.target as HTMLSelectElement;
  if (menu.value !== "repair") {
    w.kind = menu.value;
    return;
  }
  // Repair uses a specific review, never the general-purpose send form.
  menu.value = w.kind;
  if (w.current.kind !== "chapter")
    return ElMessage.info("请先选择要修复的章节");
  await w.flush();
  await w.refresh(true);
  const latest = w.memory
    .slice()
    .reverse()
    .find((m) => m.target === w.selected && currentReview(m));
  if (!latest || !latest.issues.length) {
    w.side = "审校";
    return ElMessage.info(
      latest
        ? "本章最近一次审校未发现问题"
        : "本章没有有效审校记录，请先审校当前章节",
    );
  }
  w.repair(latest.id, { instruction: w.instruction });
}
function params() {
  const k = w.kind;
  const storyExtract =
    k === "story" && !!w.doc.id && w.chunks.length > 0;
  const target =
    k === "story" || k === "extract_timeline"
      ? w.story.id
      : k === "extract"
        ? w.current.kind === "volume"
          ? w.selected
          : w.story.id
        : w.selected;
  const usesDocument = !["revise", "split_outline", "expand"].includes(k);
  return {
    project_id: w.book.id,
    target,
    kind: k,
    mode:
      k === "edit_selection"
        ? editMode.value
        : storyExtract
          ? "extract"
          : "",
    scope: k === "revise" ? reviseScope.value : "",
    level: k === "split_outline" ? splitLevel.value : "",
    instruction: w.instruction,
    include: include.value,
    document: usesDocument ? w.doc.id || "" : "",
    chunks: usesDocument ? w.chunks : [],
    materials: k === "review" ? materials.value : [],
    style: style.value,
    web_search: k === "edit_selection" ? webSearch.value : false,
    copies: k === "revise" ? 1 : copies.value,
    batch:
      k === "write"
        ? w.chapters.filter((c) => w.batch.includes(c.id)).map((c) => c.id)
        : k === "revise" && reviseScope.value === "selected"
          ? w.chapters
              .filter((c) => w.batch.includes(c.id))
              .map((c) => c.id)
          : [],
    ...(["continue", "edit_selection", "chat"].includes(k) ? w.sel : {}),
  };
}
async function send(look = false) {
  if (pending.value) return;
  await w.flush();
  if (!w.model) {
    w.show("设置");
    return;
  }
  if (w.kind === "edit_selection" && !w.sel.selection)
    return ElMessage.info("请先选择正文中的文字");
  pending.value = true;
  try {
    const g = params();
    if (look) {
      const p = await api("/generations/preview", g);
      preview.value =
        p.steps
          .map(
            (s: Data) =>
              `${stages[s.stage] || actions[s.kind] || s.kind} · ${s.model}`,
          )
          .join("\n") +
        "\n\n首步请求\n" +
        p.prompt +
        (g.kind === "character" && g.chunks.length
          ? "\n\n提取后将按需调用同一服务判定人物身份并整合资料。"
          : "");
      return;
    }
    await api("/generations", g);
    if (g.kind === "revise" && g.scope !== "current") scope.value = "all";
    w.instruction = "";
    options.value = false;
    w.batch = [];
    w.chunks = [];
    materials.value = [];
    style.value = "";
    webSearch.value = false;
    copies.value = 1;
    w.side = "AI 助手";
    await w.refresh(true);
  } finally {
    pending.value = false;
  }
}
const AGENT_WIDTH_KEY = "agentPaneWidth";
const savedWidth = Number(
  typeof localStorage !== "undefined" ? localStorage.getItem(AGENT_WIDTH_KEY) : 0,
);
const agentWidth = ref(
  Number.isFinite(savedWidth) && savedWidth >= 294 ? savedWidth : 0,
);
const draggingWidth = ref(false);
let dragStartX = 0;
let dragStartWidth = 0;

const assistExpanded = computed(
  () => w.side === "Agent" && w.agentExpanded,
);
const assistStyle = computed(() => {
  if (w.side !== "Agent" || w.agentExpanded || !agentWidth.value) return {};
  return { width: `${agentWidth.value}px` };
});

function toggleAgentExpand() {
  w.agentExpanded = !w.agentExpanded;
}

function resetAgentWidth() {
  agentWidth.value = 0;
  if (typeof localStorage !== "undefined") {
    try {
      localStorage.removeItem(AGENT_WIDTH_KEY);
    } catch {
      // ignore storage errors
    }
  }
}

function onDragMove(event: PointerEvent) {
  if (!draggingWidth.value) return;
  const maxWidth = Math.max(420, Math.floor(window.innerWidth * 0.72));
  const next = Math.min(
    maxWidth,
    Math.max(294, Math.round(dragStartWidth + (dragStartX - event.clientX))),
  );
  agentWidth.value = next;
}

function stopDragWidth() {
  if (!draggingWidth.value) return;
  draggingWidth.value = false;
  window.removeEventListener("pointermove", onDragMove);
  window.removeEventListener("pointerup", stopDragWidth);
  window.removeEventListener("pointercancel", stopDragWidth);
  document.body.style.userSelect = "";
  document.body.style.cursor = "";
  if (agentWidth.value && typeof localStorage !== "undefined") {
    try {
      localStorage.setItem(AGENT_WIDTH_KEY, String(agentWidth.value));
    } catch {
      // ignore storage errors
    }
  }
}

function startDragWidth(event: PointerEvent) {
  if (w.side !== "Agent" || w.agentExpanded) return;
  const aside = (event.currentTarget as HTMLElement)?.closest("aside");
  if (!aside) return;
  dragStartX = event.clientX;
  dragStartWidth = aside.getBoundingClientRect().width;
  draggingWidth.value = true;
  document.body.style.userSelect = "none";
  document.body.style.cursor = "col-resize";
  window.addEventListener("pointermove", onDragMove);
  window.addEventListener("pointerup", stopDragWidth);
  window.addEventListener("pointercancel", stopDragWidth);
}

onBeforeUnmount(() => {
  stopDragWidth();
});

async function confirm(id: string) {
  await w.flush();
  await api("/memory-changes/" + id + "/confirm", {});
  await w.refresh(true);
}
</script>
<template>
  <aside
    class="assist"
    :class="{ 'agent-expanded': assistExpanded, 'is-resizing': draggingWidth }"
    :style="assistStyle"
  >
    <div
      v-if="w.side === 'Agent' && !w.agentExpanded"
      class="assist-resizer"
      role="separator"
      aria-orientation="vertical"
      aria-label="拖动调节 Agent 面板宽度（双击恢复默认）"
      title="向左拖动加宽 Agent 面板，双击恢复默认宽度"
      @pointerdown="startDragWidth"
      @dblclick="resetAgentWidth"
    />
    <div class="tabs">
      <button
        v-if="assistExpanded && !w.left"
        title="展开目录"
        aria-label="展开目录"
        @click="w.left = true"
      >
        <PanelLeft />
      </button>
      <button
        v-for="t in ['Agent', 'AI 助手', '资料', '审校']"
        :class="{ active: w.side === t }"
        @click="w.side = t"
      >
        <Bot v-if="t === 'Agent'" /><Sparkles v-else-if="t === 'AI 助手'" />{{
          t
        }}
      </button>
      <div class="grow" />
      <button
        v-if="w.side === 'Agent'"
        class="agent-expand-btn"
        :title="w.agentExpanded ? '还原到侧边栏' : '放大到中间区域'"
        :aria-label="w.agentExpanded ? '还原到侧边栏' : '放大到中间区域'"
        :aria-pressed="w.agentExpanded"
        @click="toggleAgentExpand"
      >
        <Minimize2 v-if="w.agentExpanded" /><Maximize2 v-else />
      </button>
      <button
        title="收起助手"
        aria-label="收起助手"
        @click="
          w.agentExpanded = false;
          w.right = false;
        "
      >
        <PanelRight />
      </button>
    </div>
    <AgentPanel v-if="w.side === 'Agent'" />
    <template v-else-if="w.side === 'AI 助手'">
      <div class="assistant-body scroll" ref="body" @scroll.passive="trackScroll">
        <button class="model" @click="w.show('设置')">
          <Cpu />{{ w.model?.settings.name || "配置 AI 模型" }}
          <div class="grow" />
          <ChevronDown />
        </button>
        <div class="line caption">
          快捷创作
          <div class="grow" />
          <button
            title="显示范围"
            @click="scope = scope === 'current' ? 'all' : 'current'"
          >
            {{ scope === "current" ? "仅当前条目" : "全部条目" }}
          </button>
          <button
            v-if="!w.isShort"
            title="批量写作"
            @click="w.show('批量写作')"
          >
            <Layers3 />批量写作
          </button>
        </div>
        <div class="grid">
          <button
            v-for="[k, icon] in toolEntries"
            :key="k"
            :class="{ selected: w.kind === k }"
            @click="w.assist(k)"
          >
            <component :is="icon" />{{ modes[k] }}
          </button>
        </div>
        <div class="line caption">
          参考范围
          <div class="grow" />
          <button title="管理素材与设定" @click="w.side = '资料'">
            <Settings2 />
          </button>
        </div>
        <label v-for="(title, k) in context" class="tick"
          ><input type="checkbox" v-model="include" :value="k" />{{
            title
          }}</label
        >
        <details v-if="w.kind === 'review'" class="review-materials">
          <summary>
            审校携带资料（{{
              materials.length
                ? `已选 ${materials.length} 项`
                : "自动携带关联/考据资料"
            }}）
          </summary>
          <p>
            <small>
              未勾选时自动携带本章关联资料、规则、伏笔与联网考据资料；勾选后作为本次审校重点判断依据。
            </small>
          </p>
          <label
            v-for="entry in materialEntries"
            :key="entry.id"
            class="tick"
          >
            <input type="checkbox" v-model="materials" :value="entry.id" />
            {{ labels[entry.kind] || entry.kind }} · {{ entry.title }}
            <small v-if="entry.meta?.research">考据</small>
          </label>
          <p v-if="!materialEntries.length">
            <small>暂无可用资料，可先在「联网搜索现实知识」中添加。</small>
          </p>
        </details>
        <div v-if="w.active || drafts.length" ref="output" class="result">
          <select
            v-if="w.activeTasks.length > 1"
            aria-label="切换生成任务"
            :value="w.active?.id"
            @change="w.activeId = ($event.target as HTMLSelectElement).value"
          >
            <option v-for="(t, i) in w.activeTasks" :key="t.id" :value="t.id">
              {{ i + 1 }} · {{ actions[t.request.kind] }} ·
              {{ name(t.request.target) }} · {{ stats[t.status] }}
            </option>
          </select>
          <b v-if="w.active"
            >{{
              stages[w.active.progress?.stage] || actions[w.active.request.kind]
            }}
            · {{ w.active.progress?.done ?? w.active.cursor }}/{{
              w.active.total
            }}</b
          >
          <pre v-if="w.active">{{ w.active.partial }}</pre>
          <button v-else @click="w.inspect(drafts[0])">
            查看最新候选 · {{ drafts.length }} 条待处理
          </button>
        </div>
        <button
          v-if="w.active && !follow"
          class="follow-bottom"
          @click="bottom"
        >
          <ArrowUp />回到底部
        </button>
        <button
          v-if="reviseDrafts.length > 1"
          class="primary accept-all-revise"
          @click="w.acceptAllRevise()"
        >
          <Check />一键采纳全部 {{ reviseDrafts.length }} 条章节修改
        </button>
        <section
          v-for="d in drafts"
          :key="d.id"
          class="result"
          role="button"
          tabindex="0"
          @click="w.inspect(d)"
          @keydown.enter="w.inspect(d)"
        >
          <small
            >{{
              d.kind === "revise" && d.meta.action === "insert"
                ? "插入章节"
                : d.kind === "revise" && d.meta.action === "append"
                  ? "新增章节"
                  : actions[d.kind]
            }}
            · {{ name(d.target) }}
            {{ d.stale ? "待复核" : "" }}</small
          >
          <p v-if="d.meta.instruction">{{ d.meta.instruction }}</p>
          <p v-if="d.meta.reason" class="error">
            修改理由：{{ d.meta.reason }}
          </p>
          <ChatProposals
            v-if="d.kind === 'chat' && d.meta?.proposals?.length"
            :draft="d"
          />
          <details
            v-if="d.meta.web_search"
            class="web-search-summary"
            @click.stop
          >
            <summary>
              联网检索 · {{ d.meta.web_search.sources?.length || 0 }} 条来源
              <template v-if="d.meta.web_search.errors?.length">
                · {{ d.meta.web_search.errors.length }} 个异常
              </template>
            </summary>
            <p v-if="d.meta.web_search.queries?.length">
              <small>检索词：{{ d.meta.web_search.queries.join("；") }}</small>
            </p>
            <p v-for="(err, i) in d.meta.web_search.errors || []" :key="i">
              <small class="error">{{ err }}</small>
            </p>
            <p
              v-for="(src, i) in d.meta.web_search.sources || []"
              :key="'src' + i"
            >
              <small>{{ src.title || src.url }}{{ src.url ? ` · ${src.url}` : "" }}</small>
            </p>
          </details>
          <b>{{ d.meta.title }}</b>
          <pre>{{ d.content }}</pre>
          <button @click.stop="w.inspect(d)">
            <ScanText />对比与采纳
          </button>
        </section>
      </div>
      <div class="composer">
        <div
          class="line"
          v-if="w.chunks.length || w.sel.selection || w.batch.length"
        >
          <small
            >{{ w.chunks.length ? `引用 ${w.chunks.length} 个原文片段` : "" }}
            {{ w.sel.selection ? "已选择正文" : "" }}
            {{
              w.batch.length
                ? w.kind === "revise"
                  ? `修改 ${w.batch.length} 章`
                  : `连写 ${w.batch.length} 章`
                : ""
            }}</small
          >
        </div>
        <label v-if="w.kind === 'edit_selection'" class="tick edit-web-search">
          <input type="checkbox" v-model="webSearch" />
          <Globe />允许 AI 联网检索相关资料
        </label>
        <div v-if="options" class="two">
          <label v-if="w.kind === 'edit_selection'"
            >编辑模式<select v-model="editMode">
              <option v-for="(label, value) in editModes" :value="value">
                {{ label }}
              </option>
            </select></label
          >
          <label v-else-if="w.kind === 'revise'"
            >修改范围<select v-model="reviseScope">
              <option value="current">仅当前章节</option>
              <option value="selected">所选章节</option>
              <option value="all">全部章节</option>
            </select></label
          >
          <label v-else-if="w.kind === 'split_outline'"
            >拆分级别<select v-model="splitLevel">
              <option
                v-for="item in splitLevels"
                :key="item[0]"
                :value="item[0]"
              >
                {{ item[1] }}
              </option>
            </select></label
          >
          <label
            >候选数<input
              v-model.number="copies"
              type="number"
              min="1"
              max="5"
              :disabled="w.kind === 'revise'" /></label
          ><label
            >风格<select v-model="style">
              <option value="">跟随章节</option>
              <option
                v-for="e in w.entries.filter((x) => x.kind === 'style')"
                :value="e.id"
              >
                {{ e.title }}
              </option>
            </select></label
          >
        </div>
        <details
          v-if="
            options &&
            w.kind === 'revise' &&
            reviseScope === 'selected' &&
            w.chapters.length
          "
          class="chapter-picker"
        >
          <summary>选择要修改的章节（{{ w.batch.length }}）</summary>
          <label class="tick" v-for="c in w.chapters" :key="c.id">
            <input type="checkbox" :value="c.id" v-model="w.batch" />
            {{ c.title }}
          </label>
        </details>
        <div class="line">
          <select :value="w.kind" @change="selectTask" title="创作任务">
            <option v-for="(v, k) in availableActions" :value="k">
              {{ v }}
            </option>
          </select>
          <div class="grow" />
          <button title="预览请求" @click="send(true)"><Eye /></button>
        </div>
        <textarea
          v-model="w.instruction"
          rows="3"
          placeholder="输入你的创作想法…"
          @keydown.ctrl.enter="send()"
        />
        <div class="line">
          <button title="引用原文" @click="w.show('参考文章')">
            <Paperclip /></button
          ><button title="生成参数" @click="options = !options">
            <SlidersHorizontal />
          </button>
          <div class="grow" />
          <button
            class="primary send"
            title="发送"
            :disabled="pending"
            @click="send()"
          >
            <ArrowUp />
          </button>
        </div>
      </div>
    </template>
    <div class="assistant-body scroll" v-else-if="w.side === '资料'">
      <button class="row" @click="w.show('参考文章')">
        <Paperclip />参考文章与原稿</button
      ><button class="row" @click="w.show('关联资料')">
        <BookOpen />关联资料与风格</button
      ><button class="row" @click="w.show('提示词模板')">
        <AlignLeft />提示词模板</button
      ><button class="row" @click="w.show('时间线账本')">
        <Workflow />时间线账本</button
      ><button class="row" @click="w.show('联网搜索')">
        <Globe />联网搜索现实知识
      </button>
      <button class="row" @click="scope = scope === 'current' ? 'all' : 'current'">
        {{ scope === "current" ? "显示全部条目" : "仅显示当前条目" }}
      </button>
      <details
        v-for="e in w.entries.filter((i) =>
          [
            'story',
            'character',
            'style',
            'clue',
            'event',
            'place',
            'rule',
          ].includes(i.kind),
        )"
      >
        <summary>{{ e.title }}</summary>
        <pre>{{ e.content }}</pre>
        <button @click="w.choose(e.id)">编辑</button>
      </details>
    </div>
    <div v-else class="assistant-body scroll">
      <button class="model" @click="w.assist('review')">
        <ScanText />审校当前章节
      </button>
      <div class="line">
        <small>范围</small>
        <button
          @click="scope = scope === 'current' ? 'all' : 'current'"
        >
          {{ scope === "current" ? "仅当前章节" : "全部章节" }}
        </button>
      </div>
      <p v-if="!reviews.length">暂无审校记录</p>
      <section
        v-for="m in reviews"
        :key="m.id"
        class="result"
        :class="{ focus: m.target === w.selected }"
      >
        <b>{{ name(m.target) }} · {{ stats[m.status] }}</b>
        <p v-if="!currentReview(m)">记录已过期，请重新审校。</p>
        <button
          v-else-if="m.issues.some((i: Data) => !i.resolved && !i.cleared)"
          @click="w.repair(m.id)"
        >
          <WandSparkles />引用审校修复
        </button>
        <p v-else-if="m.issues.length">
          {{
            m.issues.some((i: Data) => i.cleared)
              ? "审校问题已由 AI 修复清理。"
              : "审校问题已全部人工修复或处理。"
          }}
        </p>
        <p v-else>本次审校未发现问题，无需修复。</p>
        <div
          class="error"
          v-for="(i, idx) in m.issues"
          :key="idx"
          :class="{ resolved: i.resolved || i.cleared }"
        >
          <template v-if="i.cleared">AI 已修复 · </template
          ><template v-else-if="i.resolved">已人工修复 · </template
          >{{ i.severity === "major" ? "严重" : "提示" }}：{{ i.evidence
          }}<br />建议：{{ i.suggestion }}
        </div>
        <p>{{ m.details.summary }}</p>
        <p
          v-for="s in [
            ...m.details.characters,
            ...m.details.timeline,
            ...m.details.clues,
          ]"
        >
          {{ s }}
        </p>
        <button
          v-if="m.status === 'pending' && currentReview(m)"
          @click="confirm(m.id)"
        >
          <Check />确认记忆
        </button>
      </section>
      <button @click="w.show('任务中心')">任务中心</button>
    </div>
    <ElDialog
      :model-value="!!preview"
      title="上下文预览"
      @close="preview = ''"
      append-to-body
    >
      <pre>{{ preview }}</pre>
    </ElDialog>
  </aside>
</template>
