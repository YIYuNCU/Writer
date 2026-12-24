<script setup lang="ts">
import {
  computed,
  watch,
  ref,
  onMounted,
  onBeforeUnmount,
  nextTick,
  defineAsyncComponent,
} from "vue";
import { EditorContent, useEditor } from "@tiptap/vue-3";
import { Fragment } from "@tiptap/pm/model";
import StarterKit from "@tiptap/starter-kit";
import {
  Undo2,
  Redo2,
  Bold,
  Italic,
  Underline,
  ChevronDown,
  Search,
  Lock,
  LockOpen,
  ReplaceAll,
  Plus,
  RotateCcw,
  Sparkles,
  Link2,
  X,
  ArrowDown,
  ALargeSmall,
  Trash2,
  FilePenLine,
  ListChecks,
  Check,
  GitBranch,
} from "lucide-vue-next";
import { api, useWriter, group, type Data } from "./store";
import { ElDialog, ElMessage, ElMessageBox } from "element-plus";
import { diffRows, summary } from "./diff";
import {
  locateIssueParagraphs,
  reviewHighlightExtension,
  type IssueLocation,
} from "./review";
import {
  docFromBody,
  ensureDocParagraphIds,
  paragraphIdExtension,
} from "./paragraphs";
import { selectionHighlightExtension } from "./selection";
import ShortPanel from "./ShortPanel.vue";
const Relations = defineAsyncComponent(() => import("./Relations.vue"));
const w = useWriter(),
  e = computed(() => w.current);
const versions = ref<Data[]>([]),
  openVersions = ref<Record<string, boolean>>({}),
  find = ref(false),
  query = ref(""),
  replacement = ref(""),
  font = ref(localStorage.font || "宋体"),
  size = ref(Number(localStorage.size || 18)),
  line = ref(Number(localStorage.line || 2)),
  prefs = ref(false);
watch([font, size, line], () =>
  Object.assign(localStorage, {
    font: font.value,
    size: size.value,
    line: line.value,
  }),
);
const characters = computed(() =>
  w.entries.filter((x) => x.kind === "character"),
);
const branchChapters = computed(() =>
  e.value?.kind === "branch"
    ? w.children(e.value.id).filter((x) => x.kind === "chapter")
    : [],
);
const forkChapter = computed(() =>
  e.value?.kind === "branch"
    ? w.entries.find((x) => x.id === e.value.parent)
    : undefined,
);
function eventPeopleText() {
  return (e.value?.meta?.characters || []).join("、");
}
function setEventPeople(value: string) {
  if (!e.value) return;
  e.value.meta = {
    ...(e.value.meta || {}),
    characters: value
      .split(/[、,，;；/|\n]/)
      .map((s) => s.trim())
      .filter(Boolean),
  };
  w.changed();
}
function setEventChapter(value: string) {
  if (!e.value) return;
  const meta = { ...(e.value.meta || {}) };
  if (value !== String(meta.chapter_id || "")) {
    delete meta.order;
    delete meta.chapter_title;
    delete meta.paragraph_ids;
    delete meta.paragraphs;
  }
  if (value) {
    meta.chapter_id = value;
    meta.source = "timeline_ledger";
  } else {
    delete meta.chapter_id;
    delete meta.source;
  }
  e.value.meta = meta;
  w.changed();
}
async function writeBranchChapter(id: string) {
  await w.choose(id, "章纲");
  w.assist("write");
}
const prose = computed(() => w.tab === "正文");
const reviewLocations = ref<IssueLocation[]>([]);
const activeParagraph = ref<number | null>(null);
const highlightedParagraphId = ref("");
let highlightTimer = 0;

function normalizedDoc(rich: Data | undefined, body: string) {
  return ensureDocParagraphIds(rich?.type ? rich : docFromBody(body));
}

const editor = useEditor({
  extensions: [
    StarterKit.configure({
      bulletList: false,
      orderedList: false,
      listItem: false,
      codeBlock: false,
      blockquote: false,
      heading: false,
      horizontalRule: false,
      link: false,
    }),
    paragraphIdExtension(() => highlightedParagraphId.value),
    reviewHighlightExtension(() => reviewLocations.value),
    selectionHighlightExtension(() => ({
      offset: w.sel.offset,
      selection: w.sel.selection,
      active: w.kind === "edit_selection",
    })),
  ],
  editable: !e.value.locked,
  content: normalizedDoc(e.value.rich, e.value.body),
  onUpdate({ editor }) {
    if (!prose.value) return;
    if (highlightedParagraphId.value) highlightedParagraphId.value = "";
    e.value.body = editor.getText({ blockSeparator: "\n" });
    e.value.rich = editor.getJSON();
    w.changed();
    scheduleMarkerLayout();
  },
  onSelectionUpdate({ editor }) {
    const { from, to } = editor.state.selection;
    const d = editor.state.doc;
    w.sel = {
      offset: [...d.textBetween(0, from, "\n", "\n")].length,
      selection: d.textBetween(from, to, "\n", "\n"),
    };
  },
});
watch(
  () => e.value?.locked,
  (val) => editor.value?.setEditable(!val, false),
);
watch(
  () => e.value?.rev,
  () => {
    if (
      editor.value &&
      e.value &&
      editor.value.getText({ blockSeparator: "\n" }) !== e.value.body
    )
      editor.value.commands.setContent(
        normalizedDoc(e.value.rich, e.value.body),
        { emitUpdate: false },
      );
  },
);

function focusJumpedParagraph(target: {
  entryId: string;
  paragraphId: string;
  nonce: number;
} | null) {
  if (!target || !prose.value || target.entryId !== e.value?.id) return;
  highlightedParagraphId.value = target.paragraphId;
  editor.value?.view.dispatch(editor.value.state.tr);
  clearTimeout(highlightTimer);
  highlightTimer = window.setTimeout(() => {
    highlightedParagraphId.value = "";
    if (editor.value) editor.value.view.dispatch(editor.value.state.tr);
  }, 2400);
  void nextTick(() => {
    const el = proseWrap.value?.querySelector<HTMLElement>(
      `[data-paragraph-id="${target.paragraphId}"]`,
    );
    el?.scrollIntoView({ behavior: "smooth", block: "center" });
  });
}
watch(() => w.jumpParagraph, focusJumpedParagraph);
const proseWrap = ref<HTMLElement>();
const markerPositions = ref<
  {
    paragraph: number;
    items: IssueLocation[];
    count: number;
    major: boolean;
    top: number;
  }[]
>([]);
const manualOpen = ref(false);
const manualBusy = ref(false);
const inlineBusy = ref(false);
const manualParagraph = ref(0);
const manualText = ref("");
const manualIndices = ref<number[]>([]);
const manualIssues = ref<IssueLocation[]>([]);
const manualReviewId = ref("");
let markerFrame = 0;
let mappedReview = "",
  mappedEntry = "",
  mappedLines = -1;
let resizeObserver: ResizeObserver | undefined;

const latestReview = computed(() => {
  const list = w.memory.filter((m) => m.target === e.value.id);
  return list.length ? list[list.length - 1] : undefined;
});
const reviewSignature = computed(() => {
  const record = latestReview.value;
  if (!record) return "";
  return [
    record.id,
    record.fingerprint || "",
    ...(record.issues || []).map((issue: Data) =>
      issue?.resolved || issue?.cleared ? "1" : "0",
    ),
  ].join(":");
});
const lineCount = computed(() => (e.value.body || "").split("\n").length);
const issueGroups = computed(() => {
  const grouped = new Map<number, IssueLocation[]>();
  for (const item of reviewLocations.value) {
    const list = grouped.get(item.paragraph) || [];
    list.push(item);
    grouped.set(item.paragraph, list);
  }
  return [...grouped.entries()]
    .map(([paragraph, items]) => ({
      paragraph,
      items,
      count: items.length,
      major: items.some((item) => item.issue.severity === "major"),
    }))
    .sort((a, b) => a.paragraph - b.paragraph);
});
const activeGroup = computed(() => {
  const groups = issueGroups.value;
  if (!groups.length) return undefined;
  return (
    groups.find((group) => group.paragraph === activeParagraph.value) ||
    groups[0]
  );
});
const annotationTop = computed(() => {
  const paragraph = activeGroup.value?.paragraph;
  return (
    markerPositions.value.find((item) => item.paragraph === paragraph)?.top ??
    0
  );
});

function refreshReviewDecorations() {
  const ed = editor.value;
  if (!ed || ed.isDestroyed) return;
  ed.view.dispatch(ed.state.tr.setMeta("reviewHighlightRefresh", Date.now()));
}
function refreshSelectionDecorations() {
  const ed = editor.value;
  if (!ed || ed.isDestroyed) return;
  ed.view.dispatch(
    ed.state.tr.setMeta("selectionHighlightRefresh", Date.now()),
  );
}
watch(
  () => [w.sel.selection, w.sel.offset, w.kind],
  () => refreshSelectionDecorations(),
);
function remapReview() {
  const record = latestReview.value;
  if (!record || !e.value.loaded) {
    reviewLocations.value = [];
    mappedReview = "";
    mappedEntry = "";
    mappedLines = -1;
    return;
  }
  const signature = reviewSignature.value;
  if (
    signature === mappedReview &&
    e.value.id === mappedEntry &&
    lineCount.value === mappedLines
  )
    return;
  reviewLocations.value = locateIssueParagraphs(
    e.value.body || "",
    record.issues || [],
  );
  mappedReview = signature;
  mappedEntry = e.value.id;
  mappedLines = lineCount.value;
}
function scheduleMarkerLayout() {
  if (typeof window === "undefined" || typeof requestAnimationFrame === "undefined")
    return;
  if (markerFrame) cancelAnimationFrame(markerFrame);
  markerFrame = requestAnimationFrame(() => {
    markerFrame = 0;
    void layoutMarkers();
  });
}
async function layoutMarkers() {
  await nextTick();
  const wrap = proseWrap.value;
  if (!wrap || !prose.value) {
    markerPositions.value = [];
    return;
  }
  const root = wrap.querySelector(".tiptap") as HTMLElement | null;
  if (!root) {
    markerPositions.value = [];
    return;
  }
  const nodes = Array.from(root.children).filter(
    (node): node is HTMLElement => node instanceof HTMLElement,
  );
  if (!nodes.length) {
    markerPositions.value = [];
    return;
  }
  const wrapRect = wrap.getBoundingClientRect();
  markerPositions.value = issueGroups.value
    .map((group) => {
      const node = nodes[Math.min(group.paragraph, nodes.length - 1)];
      if (!node) return null;
      const rect = node.getBoundingClientRect();
      return {
        ...group,
        top: rect.top - wrapRect.top + Math.min(10, Math.max(0, (rect.height - 24) / 2)),
      };
    })
    .filter((item): item is NonNullable<typeof item> => !!item);
}
watch(
  [reviewSignature, () => e.value?.id, () => e.value?.loaded, lineCount, prose],
  () => {
    remapReview();
    nextTick(() => {
      refreshReviewDecorations();
      scheduleMarkerLayout();
    });
  },
  { immediate: true },
);
watch(
  issueGroups,
  (groups) => {
    if (!groups.some((group) => group.paragraph === activeParagraph.value)) {
      activeParagraph.value = groups[0]?.paragraph ?? null;
    }
    scheduleMarkerLayout();
  },
  { deep: true },
);
watch(
  [issueGroups, () => editor.value, lineCount],
  () => {
    scheduleMarkerLayout();
  },
  { deep: true },
);
watch(proseWrap, (element, old) => {
  if (old && resizeObserver) resizeObserver.unobserve(old);
  if (element && resizeObserver) resizeObserver.observe(element);
  scheduleMarkerLayout();
});

function openManual(paragraph: number) {
  const review = latestReview.value;
  const group = issueGroups.value.find((item) => item.paragraph === paragraph);
  if (!review || !group?.items.length) return;
  if (e.value.locked) {
    ElMessage.info("章节已锁定，请先解锁后再进行人工校对修复");
    return;
  }
  manualReviewId.value = review.id;
  manualParagraph.value = paragraph;
  manualIssues.value = group.items;
  manualIndices.value = group.items.map((item) => item.index);
  manualText.value = (e.value.body || "").split("\n")[paragraph] || "";
  manualOpen.value = true;
}
function activateParagraph(paragraph: number) {
  activeParagraph.value = paragraph;
  if (typeof window !== "undefined" && window.innerWidth < 1100) {
    openManual(paragraph);
  }
}
function onProseClick(event: MouseEvent) {
  const target = (event.target as HTMLElement | null)?.closest?.(
    ".review-highlight",
  ) as HTMLElement | null;
  if (!target) return;
  const paragraph = Number(target.dataset.reviewParagraph);
  if (Number.isInteger(paragraph)) activateParagraph(paragraph);
}
async function finishInline(paragraph: number) {
  if (inlineBusy.value) return;
  const review = latestReview.value;
  const group = issueGroups.value.find((item) => item.paragraph === paragraph);
  if (!review || !group?.items.length) return;
  if (e.value.locked) {
    ElMessage.info("章节已锁定，请先解锁后再进行人工校对修复");
    return;
  }
  inlineBusy.value = true;
  try {
    await w.flush();
    await api(`/memory-changes/${review.id}/manual-repair`, {
      indices: group.items.map((item) => item.index),
    });
    await w.refresh(true);
    ElMessage.success("该段人工校对修复已完成");
  } finally {
    inlineBusy.value = false;
  }
}
function openFirstReview() {
  if (!issueGroups.value.length) {
    ElMessage.info("当前章节没有待处理的校对建议");
    return;
  }
  openManual(issueGroups.value[0].paragraph);
}
function applyParagraphEdit(index: number, text: string) {
  const ed = editor.value;
  if (!ed) return false;
  let foundOffset = -1;
  let foundNode: any = null;
  ed.state.doc.forEach((node, offset, childIndex) => {
    if (childIndex === index) {
      foundOffset = offset;
      foundNode = node;
    }
  });
  if (foundOffset < 0 || !foundNode) return false;
  const lines = text.split(/\r?\n/);
  if (lines.length === 1 && foundNode.textContent === lines[0]) return false;
  const nodes = lines.map((line, i) =>
    ed.schema.nodes.paragraph.create(
      i === 0 && foundNode.attrs?.id ? { id: foundNode.attrs.id } : null,
      line ? ed.schema.text(line) : undefined,
    ),
  );
  const tr = ed.state.tr.replaceWith(
    foundOffset,
    foundOffset + foundNode.nodeSize,
    Fragment.fromArray(nodes),
  );
  ed.view.dispatch(tr);
  return true;
}
async function finishManual() {
  if (manualBusy.value || !manualReviewId.value) return;
  manualBusy.value = true;
  try {
    applyParagraphEdit(manualParagraph.value, manualText.value);
    await w.flush();
    await api(`/memory-changes/${manualReviewId.value}/manual-repair`, {
      indices: manualIndices.value,
    });
    manualOpen.value = false;
    await w.refresh(true);
    ElMessage.success("人工校对修复已完成");
  } finally {
    manualBusy.value = false;
  }
}

onMounted(async () => {
  if (w.tab === "历史版本")
    versions.value = await api(`/chapters/${e.value.id}/versions`);
  if (typeof window !== "undefined") {
    window.addEventListener("resize", scheduleMarkerLayout);
  }
  if (typeof ResizeObserver !== "undefined") {
    resizeObserver = new ResizeObserver(scheduleMarkerLayout);
    if (proseWrap.value) resizeObserver.observe(proseWrap.value);
  }
  scheduleMarkerLayout();
  if (w.jumpParagraph && w.jumpParagraph.entryId === e.value?.id) {
    focusJumpedParagraph(w.jumpParagraph);
  }
});
onBeforeUnmount(() => {
  if (typeof window !== "undefined") {
    window.removeEventListener("resize", scheduleMarkerLayout);
  }
  clearTimeout(highlightTimer);
  if (markerFrame && typeof cancelAnimationFrame !== "undefined")
    cancelAnimationFrame(markerFrame);
  resizeObserver?.disconnect();
});
async function restore(id: string) {
  if (
    await ElMessageBox.confirm("将当前内容恢复到此版本？", "恢复历史版本", {
      confirmButtonText: "恢复",
      cancelButtonText: "取消",
    }).then(
      () => true,
      () => false,
    )
  ) {
    await api(`/entries/${e.value.id}/restore/${id}?rev=${e.value.rev}`, {});
    await w.refresh();
    await w.choose(e.value.id);
  }
}
async function remove() {
  if (
    await ElMessageBox.confirm(
      `将《${e.value.title}》移入回收站？相关待处理候选与审校记录会标记为过期。`,
      "删除条目",
      { confirmButtonText: "移入回收站", cancelButtonText: "取消" },
    ).then(
      () => true,
      () => false,
    )
  ) {
    await w.removeEntry(e.value.id);
    ElMessage.success("已移入回收站");
  }
}
const personFields = [
  "别名",
  "性别",
  "年龄",
  "身份",
  "外貌",
  "背景经历",
  "性格",
  "语言",
  "动机",
  "秘密",
  "关系",
  "成长线",
  "初始状态",
  "身份依据",
  "推测",
  "待核对",
];
function versionText(item: Data) {
  const head = item.title ? `【${item.title}】\n` : "";
  return head + (item.body || item.content || "");
}
function rowsForVersion(v: Data) {
  return diffRows(versionText(v.snapshot), versionText(e.value));
}
function versionSummary(v: Data) {
  return summary(rowsForVersion(v));
}
function search(all = false) {
  const ed = editor.value;
  if (!ed || !query.value) return;
  const found: { from: number; to: number }[] = [];
  ed.state.doc.forEach((p, offset) => {
    const text = p.textContent;
    let i = text.indexOf(query.value);
    while (i >= 0) {
      found.push({
        from: offset + i + 1,
        to: offset + i + 1 + query.value.length,
      });
      i = text.indexOf(query.value, i + query.value.length);
    }
  });
  if (!found.length) return ElMessage.info("没有匹配文字");
  if (all) {
    const tr = ed.state.tr;
    for (const f of found.reverse())
      tr.insertText(replacement.value, f.from, f.to);
    ed.view.dispatch(tr);
    return;
  }
  ed.chain()
    .focus()
    .setTextSelection(
      found.find((f) => f.from >= ed.state.selection.to) || found[0],
    )
    .scrollIntoView()
    .run();
}
function scene(text: string) {
  w.instruction = "请把下面的场景写成小说正文：\n" + text;
  w.assist("continue");
  w.tab = "正文";
}
</script>
<template>
  <div class="toolbar" v-if="editor && prose">
    <button
      title="撤销"
      @click="editor.chain().focus().undo().run()"
      :disabled="!editor.can().undo()"
    >
      <Undo2 /></button
    ><button
      title="重做"
      @click="editor.chain().focus().redo().run()"
      :disabled="!editor.can().redo()"
    >
      <Redo2 />
    </button>
    <span class="divider" />
    <button title="字体与行距" @click="prefs = !prefs">
      <ALargeSmall />{{ font }}<ChevronDown />
    </button>
    <select v-model="size" title="字号">
      <option v-for="n in [14, 16, 17, 18, 19, 20, 22, 24]" :value="n">
        {{ n }}
      </option>
    </select>
    <span class="divider" /><button
      title="加粗"
      :class="{ chosen: editor.isActive('bold') }"
      @click="editor.chain().focus().toggleBold().run()"
    >
      <Bold /></button
    ><button
      title="斜体"
      :class="{ chosen: editor.isActive('italic') }"
      @click="editor.chain().focus().toggleItalic().run()"
    >
      <Italic /></button
    ><button
      title="下划线"
      :class="{ chosen: editor.isActive('underline') }"
      @click="editor.chain().focus().toggleUnderline().run()"
    >
      <Underline />
    </button>
    <div class="grow" />
    <button
      v-if="e.kind === 'chapter' && reviewLocations.length"
      title="人工校对修复"
      aria-label="人工校对修复"
      @click="openFirstReview"
    >
      <ListChecks /><span>人工校对</span>
      <b class="review-count">{{ reviewLocations.length }}</b>
    </button>
    <button
      v-if="e.kind === 'chapter' && !w.isShort"
      title="AI 修改章节"
      aria-label="AI 修改章节"
      @click="w.assist('revise')"
    >
      <FilePenLine /></button
    ><button
      v-if="e.kind === 'chapter' && !w.isShort"
      title="创建分支"
      aria-label="创建分支"
      @click="w.createBranch(e.id)"
    >
      <GitBranch /></button
    ><button
      title="关联资料"
      aria-label="关联资料"
      @click="w.show('关联资料')"
    >
      <Link2 /></button
    ><button
      title="查找与替换"
      aria-label="查找与替换"
      @click="find = !find"
    >
      <Search /></button
    ><button
      :title="e.locked ? '解锁' : '锁定'"
      :aria-label="e.locked ? '解锁' : '锁定'"
      @click="w.toggle('locked')"
    >
      <Lock v-if="e.locked" /><LockOpen v-else />
    </button>
  </div>
  <div class="toolbar" v-if="prefs">
    <select v-model="font">
      <option v-for="f in ['宋体', '黑体', '楷体', '等线']">
        {{ f }}
      </option></select
    >行距<input
      v-model.number="line"
      type="range"
      min="1.4"
      max="2.6"
      step="0.1"
    />{{ line }}<button @click="prefs = false"><X /></button>
  </div>
  <div class="toolbar" v-if="find">
    <input placeholder="查找" v-model="query" @keyup.enter="search()" /><button
      title="下一个"
      @click="search()"
    >
      <ArrowDown /></button
    ><input v-model="replacement" placeholder="替换为" /><button
      title="全部替换"
      @click="search(true)"
      :disabled="e.locked"
    >
      <ReplaceAll /></button
    ><button @click="find = false"><X /></button>
  </div>
  <div class="scroll">
    <article
      :class="{ 'has-review': prose && !!activeGroup, 'with-prose': prose }"
    >
      <div class="line" v-if="e.stale || e.meta.protected">
        <small>{{
          e.stale ? "上游内容有变化" : "原稿段落已锁定"
        }}</small><button v-if="e.stale" @click="w.toggle('stale')">
          标为已复核
        </button>
      </div>
      <div class="line">
        <input
          class="title"
          v-model="e.title"
          :readonly="e.locked || w.tab === '历史版本'"
          @input="w.changed"
          placeholder="标题"
        /><button
          v-if="!prose"
          :title="e.locked ? '解锁' : '锁定'"
          :aria-label="e.locked ? '解锁' : '锁定'"
          @click="w.toggle('locked')"
        >
          <Lock v-if="e.locked" /><LockOpen v-else />
        </button>
        <button
          v-if="
            e.kind !== 'story' &&
            w.tab !== '历史版本' &&
            !(w.isShort && e.kind === 'chapter')
          "
          title="移入回收站"
          aria-label="移入回收站"
          @click="remove"
        >
          <Trash2 />
        </button>
      </div>
      <div
        v-if="prose"
        ref="proseWrap"
        class="prose-wrap"
        @click="onProseClick"
      >
        <EditorContent
          :editor="editor"
          class="prose"
          :style="{
            fontFamily: (
              {
                宋体: 'Songti SC, SimSun, serif',
                楷体: 'KaiTi,serif',
                黑体: 'Microsoft YaHei,sans-serif',
                等线: 'DengXian,sans-serif',
              } as Record<string, string>
            )[font],
            fontSize: size + 'px',
            lineHeight: line,
            '--prose-size': size + 'px',
            '--prose-line': String(line),
          }"
        />
        <aside
          v-if="activeGroup"
          class="review-annotation"
          :style="{ top: annotationTop + 'px' }"
          role="region"
          aria-label="校对批注"
          @click.stop
        >
          <div class="annotation-head">
            <span class="sev" :class="activeGroup.major ? 'major' : 'minor'">
              {{ activeGroup.major ? "严重" : "提示" }}
            </span>
            <b>第 {{ activeGroup.paragraph + 1 }} 段 · {{ activeGroup.count }} 条批注</b>
          </div>
          <div
            v-for="item in activeGroup.items"
            :key="item.index"
            class="annotation-issue"
            :class="{ major: item.issue.severity === 'major' }"
          >
            <b>{{
              item.issue.severity === "major" ? "严重" : "提示"
            }}</b>
            <p>{{ item.issue.evidence }}</p>
            <p class="suggestion">建议：{{ item.issue.suggestion }}</p>
          </div>
          <div class="annotation-actions">
            <button
              type="button"
              @click="openManual(activeGroup.paragraph)"
            >
              修改文字
            </button>
            <button
              type="button"
              class="primary"
              :disabled="inlineBusy"
              @click="finishInline(activeGroup.paragraph)"
            >
              <Check />{{ inlineBusy ? "保存中…" : "修复完成" }}
            </button>
          </div>
        </aside>
      </div>
      <template v-else-if="w.tab === '历史版本'">
        <p v-if="!versions.length">暂无历史版本</p>
        <details
          v-for="v in versions"
          :key="v.id"
          @toggle="
            openVersions[v.id] = ($event.target as HTMLDetailsElement).open
          "
        >
          <summary>
            v{{ v.snapshot.rev }} · {{ new Date(v.created).toLocaleString() }}
          </summary>
          <template v-if="openVersions[v.id]">
            <p>
              <small
                >相对当前版本：新增 {{ versionSummary(v).added }} 行 · 删除
                {{ versionSummary(v).removed }} 行</small
              >
            </p>
            <div class="diff" role="table" aria-label="版本差异">
              <div
                v-for="(row, i) in rowsForVersion(v)"
                :key="i"
                class="diff-row"
                :class="row.type"
                role="row"
              >
                <span class="no" role="cell">{{ row.leftNo ?? "" }}</span>
                <span class="left" role="cell">{{ row.left ?? "" }}</span>
                <span class="no" role="cell">{{ row.rightNo ?? "" }}</span>
                <span class="right" role="cell">{{ row.right ?? "" }}</span>
              </div>
            </div>
          </template>
          <button @click="restore(v.id)"><RotateCcw />恢复版本</button>
        </details>
      </template>
      <template v-else-if="w.tab === '场景'">
        <div class="line">
          <button @click="w.add('scene', e.id)"><Plus />新建场景</button
          ><button @click="w.assist('scene')"><Sparkles />拆分场景</button>
        </div>
        <section v-for="s in w.children(e.id).filter((x) => x.kind === 'scene')">
          <h3 @click="w.choose(s.id)">{{ s.title }}</h3>
          <pre>{{ s.content }}</pre>
          <div class="line">
            <button @click="w.choose(s.id)">编辑</button
            ><button @click="scene(s.content)">扩写为正文</button>
          </div>
        </section>
      </template>
      <template v-else-if="w.isShort && e.kind === 'chapter'">
        <ShortPanel />
      </template>
      <template v-else>
        <div class="line wrap">
          <button
            v-if="e.kind === 'chapter'"
            @click="w.assist('expand')"
          >
            <Sparkles />拓展章纲</button
          ><button v-else @click="w.assist('expand')">
            <Sparkles />深化当前条目</button
          ><button v-if="e.kind === 'chapter'" @click="w.assist('revise')">
            <FilePenLine />修改章节</button
          ><button v-if="e.kind === 'story'" @click="w.assist('story')">
            设计/提取总纲</button
          ><button
            v-if="['story', 'volume'].includes(e.kind) && !w.isShort"
            @click="w.assist('split_outline')"
          >
            拆分下级大纲</button
          ><button v-if="e.kind === 'chapter'" @click="w.assist('write')">
            生成正文</button
          ><button v-if="e.kind === 'chapter'" @click="w.createBranch(e.id)">
            <GitBranch />创建分支</button
          ><button v-if="e.parent" @click="w.choose(e.parent)">返回上级</button>
        </div>
        <template v-if="e.kind === 'branch'">
          <p>
            <small
              >分支起点：
              <button v-if="forkChapter" class="linkish" @click="w.choose(e.parent)">
                {{ forkChapter.title }}
              </button>
              · 本分支共 {{ branchChapters.length }} 章（各分支独立续写，互不串线）</small
            >
          </p>
          <div class="line wrap">
            <button @click="w.add('chapter', e.id)">
              <Plus />新建分支章节
            </button>
          </div>
          <section v-for="c in branchChapters" :key="c.id">
            <h3 @click="w.choose(c.id)">{{ c.title }}</h3>
            <pre>{{ c.content }}</pre>
            <div class="line">
              <button @click="w.choose(c.id)">编辑</button>
              <button @click="writeBranchChapter(c.id)">生成正文</button>
            </div>
          </section>
        </template>
        <template v-if="e.kind === 'event'">
          <div class="two">
            <label
              >账本时间<input
                v-model="e.meta.time"
                :readonly="e.locked"
                @input="w.changed"
            /></label>
            <label
              >相对上一事件/章节<input
                v-model="e.meta.relative"
                :readonly="e.locked"
                @input="w.changed"
            /></label>
            <label
              >客观间隔时长<input
                v-model="e.meta.elapsed"
                :readonly="e.locked"
                @input="w.changed"
            /></label>
            <label
              >地点<input
                v-model="e.meta.location"
                :readonly="e.locked"
                @input="w.changed"
            /></label>
            <label
              >人物<input
                :value="eventPeopleText()"
                :readonly="e.locked"
                @input="setEventPeople(($event.target as HTMLInputElement).value)"
            /></label>
            <label
              >置信度<select
                v-model="e.meta.confidence"
                :disabled="e.locked"
                @change="w.changed"
              >
                <option value="explicit">明确</option>
                <option value="inferred">推断</option>
                <option value="uncertain">不确定</option>
              </select></label
            >
            <label
              >关联章节<select
                :value="e.meta.chapter_id || ''"
                :disabled="e.locked"
                @change="
                  setEventChapter(($event.target as HTMLSelectElement).value)
                "
              >
                <option value="">独立世界事件（不关联章节账本）</option>
                <option v-for="c in w.chapters" :key="c.id" :value="c.id">
                  {{ c.title }}
                </option>
              </select></label
            >
          </div>
          <label
            >事件<textarea
              v-model="e.content"
              rows="3"
              :readonly="e.locked"
              @input="w.changed"
              placeholder="发生了什么"
          /></label>
          <label
            >事件备注/依据<input
              v-model="e.meta.evidence"
              :readonly="e.locked"
              @input="w.changed"
              placeholder="可选：简短剧情依据"
          /></label>
        </template>
        <div v-if="e.kind === 'relation'" class="two">
          <select
            v-for="k in ['from', 'to']"
            v-model="e.meta[k]"
            :disabled="e.locked"
            @change="w.changed"
          >
            <option v-for="a in characters" :value="a.id">{{ a.title }}</option>
          </select>
        </div>
        <textarea
          v-if="e.kind !== 'event'"
          class="notes"
          v-model="e.content"
          @input="w.changed"
          :readonly="e.locked"
          placeholder="写下构思…"
        />
        <Relations v-if="e.kind === 'relation'" />
        <details v-if="e.kind === 'character'" open>
          <summary>人物细节</summary>
          <div class="two">
            <label v-for="k in personFields"
              >{{ k
              }}<input
                v-model="e.meta[k]"
                @input="w.changed"
                :readonly="e.locked"
                :placeholder="'填写' + k"
            /></label>
          </div>
        </details>
        <template v-if="e.meta.sources?.length"
          ><p v-for="ref in e.meta.sources" :key="ref.source">
            来源：{{ w.documents.find((d) => d.id === ref.source)?.name }} ·
            {{ ref.chapters?.join("、") }} · 片段
            {{ ref.chunks.map((x: number) => x + 1).join("、") }}
          </p></template
        >
        <p v-else-if="e.meta.source">
          来源：{{ w.documents.find((d) => d.id === e.meta.source)?.name }}
          {{ e.meta.chunks?.map((n: number) => n + 1).join("、") }}
        </p>
      </template>
    </article>
  </div>
  <ElDialog
    v-model="manualOpen"
    title="人工校对修复"
    width="min(92vw, 640px)"
    append-to-body
    top="7vh"
  >
    <div class="manual-review">
      <p>
        <small
          >第 {{ manualParagraph + 1 }} 段 · 共
          {{ manualIssues.length }}
          项校对建议。可直接修改下方段落文字，也可关闭窗口后在正文中手工修改；
          完成后点击“修复完成”标记并按当前版本更新审校记录。</small
        >
      </p>
      <div
        v-for="item in manualIssues"
        :key="item.index"
        class="manual-issue"
      >
        <b :class="{ error: item.issue.severity === 'major' }">{{
          item.issue.severity === "major" ? "严重" : "提示"
        }}</b>
        <p>依据：{{ item.issue.evidence }}</p>
        <p>建议：{{ item.issue.suggestion }}</p>
      </div>
      <label
        >段落文字
        <textarea v-model="manualText" rows="10" /></label
      >
      <div class="line wrap">
        <small>将标记完成 {{ manualIndices.length }} 项人工修复</small>
        <div class="grow" />
        <button type="button" :disabled="manualBusy" @click="manualOpen = false">
          取消
        </button>
        <button
          type="button"
          class="primary"
          :disabled="manualBusy"
          @click="finishManual"
        >
          <Check />{{ manualBusy ? "保存中…" : "修复完成" }}
        </button>
      </div>
    </div>
  </ElDialog>
</template>
