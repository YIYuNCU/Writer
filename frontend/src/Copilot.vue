<script setup lang="ts">
import { ref, computed, watch, nextTick } from "vue";
import {
  PanelRight,
  Sparkles,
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
import {
  actions,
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
  follow = ref(true),
  body = ref<HTMLElement>();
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
  develop: PenLine,
  polish: WandSparkles,
  rewrite: FilePenLine,
  revise: FilePenLine,
  revise_batch: Layers3,
  character: Users,
  chapter: Workflow,
};
const context = {
  outline: "大纲与章节",
  lore: "人物与世界观",
  memory: "前文摘要与记忆",
  style: "写作风格",
};
const modes: Record<string, string> = {
  continue: "续写正文",
  develop: "扩写选区",
  polish: "润色文字",
  rewrite: "改写选区",
  revise: "修改章纲",
  revise_batch: "批量修改章纲",
  character: "设计人物",
  chapter: "拆分章节",
};
const special = ["story", "volume", "chapter", "extract", "revise_batch"];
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
  const target = special.includes(k)
    ? w.current.kind === "volume" && ["chapter", "extract"].includes(k)
      ? w.selected
      : w.story.id
    : w.selected;
  return {
    project_id: w.book.id,
    target,
    kind: k,
    instruction: w.instruction,
    include: include.value,
    document:
      k === "revise" || k === "revise_batch" ? "" : w.doc.id || "",
    chunks: k === "revise" || k === "revise_batch" ? [] : w.chunks,
    materials: k === "review" ? materials.value : [],
    style: style.value,
    copies: k === "revise_batch" ? 1 : copies.value,
    batch:
      k === "write"
        ? w.chapters.filter((c) => w.batch.includes(c.id)).map((c) => c.id)
        : [],
    ...(["continue", "develop", "polish", "rewrite", "shorten"].includes(k)
      ? w.sel
      : {}),
  };
}
async function send(look = false) {
  if (pending.value) return;
  await w.flush();
  if (!w.model) {
    w.show("设置");
    return;
  }
  if (
    ["develop", "polish", "rewrite", "shorten"].includes(w.kind) &&
    !w.sel.selection
  )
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
    if (g.kind === "revise_batch") scope.value = "all";
    w.instruction = "";
    options.value = false;
    w.batch = [];
    w.chunks = [];
    materials.value = [];
    style.value = "";
    copies.value = 1;
    w.side = "AI 助手";
    await w.refresh(true);
  } finally {
    pending.value = false;
  }
}
async function confirm(id: string) {
  await w.flush();
  await api("/memory-changes/" + id + "/confirm", {});
  await w.refresh(true);
}
</script>
<template>
  <aside class="assist">
    <div class="tabs">
      <button
        v-for="t in ['AI 助手', '资料', '审校']"
        :class="{ active: w.side === t }"
        @click="w.side = t"
      >
        <Sparkles v-if="t === 'AI 助手'" />{{ t }}
      </button>
      <div class="grow" />
      <button title="收起助手" @click="w.right = false"><PanelRight /></button>
    </div>
    <template v-if="w.side === 'AI 助手'">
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
          <button title="批量写作" @click="w.show('批量写作')">
            <Layers3 />批量写作
          </button>
        </div>
        <div class="grid">
          <button
            v-for="(icon, k) in tools"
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
          <Check />一键采纳全部 {{ reviseDrafts.length }} 章章纲修改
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
            >{{ actions[d.kind] }} · {{ name(d.target) }}
            {{ d.stale ? "待复核" : "" }}</small
          >
          <p v-if="d.meta.instruction">{{ d.meta.instruction }}</p>
          <p v-if="d.meta.reason" class="error">
            修改理由：{{ d.meta.reason }}
          </p>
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
            {{ w.batch.length ? `连写 ${w.batch.length} 章` : "" }}</small
          >
        </div>
        <div v-if="options" class="two">
          <label
            >候选数<input
              v-model.number="copies"
              type="number"
              min="1"
              max="5" /></label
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
        <div class="line">
          <select :value="w.kind" @change="selectTask" title="创作任务">
            <option
              v-for="(v, k) in actions"
              :value="k"
              :disabled="k === 'summary'"
            >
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
          v-else-if="m.issues.length"
          @click="w.repair(m.id)"
        >
          <WandSparkles />引用审校修复
        </button>
        <p v-else>本次审校未发现问题，无需修复。</p>
        <div class="error" v-for="i in m.issues">
          {{ i.severity === "major" ? "严重" : "提示" }}：{{ i.evidence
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
