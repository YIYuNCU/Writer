<script setup lang="ts">
import { ref, computed, onMounted, watch } from "vue";
import { ElDialog, ElMessage, ElMessageBox } from "element-plus";
import {
  Upload,
  Download,
  Save,
  Copy,
  RotateCcw,
  Check,
  Play,
  Trash2,
  FolderOpen,
} from "lucide-vue-next";
import {
  useWriter,
  reviewCurrent,
  api,
  actions,
  stats,
  labels,
  totalTokens,
  cacheRate,
  type Data,
  root,
} from "./store";
import { diffRows } from "./diff";
import RepairReview from "./RepairReview.vue";
import TaskDetails from "./TaskDetails.vue";
import Settings from "./Settings.vue";
import TimelineLedger from "./TimelineLedger.vue";
import Research from "./Research.vue";
const w = useWriter(),
  title = w.modal,
  copy = (v: any) => JSON.parse(JSON.stringify(v));
const book = ref<Data>(
    title === "新建作品"
      ? {
          title: "",
          info: { goal: 100000, words: 3000, default: w.book.info.default },
        }
      : copy(w.book),
  ),
  mode = ref("从零创作"),
  meta = ref<Data>(copy(w.current.meta)),
  selected = ref("place");
meta.value.links ??= [];
const fields = {
  genre: "类型",
  theme: "主题",
  reader: "目标读者",
  pov: "叙事视角",
  goal: "预计总字数",
  number: "章节数量",
  words: "单章字数",
  tone: "写作基调",
};
const styles = computed(() => w.entries.filter((e) => e.kind === "style"));
const d = w.candidate,
  candidate = ref(d.content),
  target = w.entries.find((e) => e.id === d.target),
  reviewed = ref(false);
const review =
  d.kind === "repair"
    ? w.memory.find((m) => m.id === d.meta.review_id)
    : undefined;
const source = review?.draft_id
  ? w.drafts.find((x) => x.id === review.draft_id)
  : undefined;
const reviewedDraft = source?.status === "pending" ? source : undefined;
const issues = review?.issues.filter(
  (_: Data, n: number) =>
    !d.meta.issue_indices || d.meta.issue_indices.includes(n),
);
const repairExpired =
  d.kind === "repair" &&
  (!review || !reviewCurrent(review, target) || !reviewCurrent(d, target));
const storyParts =
  d.kind === "story" &&
  !d.meta.story_parts &&
  (w.tasks.find((t) => t.id === d.task_id)?.request.copies ?? 1) === 1
    ? w.drafts.filter(
        (x) =>
          x.task_id === d.task_id &&
          x.kind === "story" &&
          x.target === d.target &&
          x.rev === d.rev &&
          x.status === "pending" &&
          !x.meta.story_parts,
      )
    : [];
const combined = ref(false);
function combineStory() {
  candidate.value = storyParts
    .map(
      (p) =>
        `【${p.meta.title}】\n${p.id === d.id ? candidate.value : p.content}`,
    )
    .join("\n\n");
  combined.value = true;
}
const storyChanged = computed(
  () =>
    d.kind === "story" &&
    (d.rev !== target?.rev ||
      d.stale ||
      (combined.value && storyParts.some((p) => p.stale))),
);
const profileId = ref(""),
  mergeMode = ref("fill");
const profiles = computed(() =>
  w.entries.filter((e) => e.kind === "character"),
);
const existing = computed(() =>
  profiles.value.find((e) => e.id === profileId.value),
);
function identityNames(name: string, aliases = "") {
  return [name, ...aliases.split(/[、,，；;\n]/)]
    .map((v) =>
      v
        .normalize("NFKC")
        .replace(/\([^()]*\)|\s/g, "")
        .toLowerCase(),
    )
    .filter(Boolean);
}
const suggested = computed(() => {
  if (d.kind !== "character") return [];
  const names = identityNames(d.meta.title, d.meta.fields?.["别名"]);
  return profiles.value.filter(
    (e) =>
      d.meta.matches?.includes(e.id) ||
      identityNames(e.title, e.meta["别名"]).some((v) => names.includes(v)),
  );
});
if (title === "候选对比" && suggested.value.length) profileId.value = "choose";
const formats = {
  txt: "纯文本",
  md: "Markdown",
  docx: "Word 文档",
  writer: "完整备份",
};
const defaults = ref<Data>({}),
  template = ref(""),
  key = ref(w.kind),
  hist = ref<Data[]>([]);
const close = () => w.show("");
const navigator = window.navigator;
const originalText = computed(() => {
  if (!target) return "";
  return d.kind === "character"
    ? existing.value?.content || ""
    : reviewedDraft
      ? reviewedDraft.content
      : [
            "story",
            "expand",
            "chapter",
            "volume",
            "scene",
            "style",
            "extract",
            "revise",
          ].includes(d.kind)
        ? target.content || ""
        : target.body || "";
});
const candidateDiff = computed(() =>
  diffRows(originalText.value, candidate.value),
);
const conflictServer = ref<Data | null>(null);
const trash = ref<Data[]>([]);
const showArchived = ref(false);
function entryText(e: Data | null | undefined) {
  if (!e) return "";
  return (
    (e.title ? `【${e.title}】\n` : "") +
    (e.body || e.content || "")
  );
}
const conflictDiff = computed(() =>
  diffRows(entryText(w.current), entryText(conflictServer.value)),
);
async function downloadLocal() {
  const local = JSON.stringify(w.current, null, 2);
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([local], { type: "application/json" }));
  a.download = w.current.title + "-本地未保存稿.json";
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 3000);
}
async function resolveConflict(mode: "local" | "server") {
  await w.resolveConflict(mode);
  ElMessage.success(mode === "local" ? "已用本地稿覆盖保存" : "已载入服务器版本");
  close();
}
function regenerate() {
  const draft = w.candidate;
  w.instruction = draft.meta.instruction || "";
  const targetId = draft.target;
  close();
  void w
    .choose(targetId)
    .then(() => w.assist(draft.kind))
    .catch(() => {});
}
async function discard() {
  const ok = await ElMessageBox.confirm(
    "丢弃后该候选不再出现在待处理列表，确认丢弃？",
    "丢弃候选",
    { confirmButtonText: "丢弃", cancelButtonText: "取消" },
  ).then(
    () => true,
    () => false,
  );
  if (ok) await accept("discard");
}
async function removeDoc(id: string, name: string) {
  const ok = await ElMessageBox.confirm(
    `删除参考原稿《${name}》？若仍被章节引用将无法删除。`,
    "删除原稿",
    { confirmButtonText: "删除", cancelButtonText: "取消" },
  ).then(
    () => true,
    () => false,
  );
  if (!ok) return;
  await api(`/documents/${id}`, undefined, "DELETE");
  if (w.doc.id === id) w.doc = {};
  await w.refresh();
}
async function loadTrash() {
  trash.value = await api(`/projects/${w.book.id}/trash`);
}
async function restoreTrash(id: string) {
  await w.restoreEntry(id);
  await loadTrash();
}
async function openUsage(id: string, event: Event) {
  if ((event.target as HTMLDetailsElement).open) await w.loadTaskUsage(id);
}
async function clearUsage() {
  const ok = await ElMessageBox.confirm(
    "清理当前作品的全部调用记录与用量统计？此操作不影响作品内容。",
    "清空用量记录",
    { confirmButtonText: "清空", cancelButtonText: "取消" },
  ).then(
    () => true,
    () => false,
  );
  if (ok) await w.clearUsage();
}
async function tpl() {
  const old = w.entries.find(
    (e) => e.kind === "template" && e.title === key.value,
  );
  template.value = old?.content || defaults.value[key.value];
  hist.value = old ? await api(`/chapters/${old.id}/versions`) : [];
}
onMounted(async () => {
  if (title === "提示词模板") {
    defaults.value = await api("/prompts");
    await tpl();
  }
  if (title === "保存冲突" && w.current) {
    conflictServer.value = await api(
      "/entries/" + w.current.id,
      undefined,
      "GET",
      false,
      true,
    ).catch(() => null);
  }
  if (title === "回收站") await loadTrash();
});
watch(key, tpl);
async function saveTpl() {
  await api("/prompts", {
    project_id: w.book.id,
    kind: key.value,
    content: template.value,
  });
  await w.refresh();
  close();
}
async function saveBook() {
  if (title === "新建作品") {
    const b = await api("/projects", book.value);
    w.books.unshift(b);
    await w.open(b.id);
    if (mode.value !== "从零创作") {
      w.assist(mode.value === "参考仿写" ? "style" : "extract");
      w.show("参考文章");
    }
  } else {
    await w.saveBook(book.value);
    close();
  }
}
async function download(format: string) {
  await w.flush();
  const blob = await api(
    `/projects/${w.book.id}/export?format=${format}`,
    {},
    "POST",
    true,
  );
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = w.book.title + "." + format;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 3000);
}
async function upload(event: Event) {
  const file = (event.target as HTMLInputElement).files?.[0];
  if (!file) return;
  const form = new FormData();
  form.append("file", file);
  form.append("project_id", w.book.id);
  if (title === "恢复备份") {
    const b = await api("/backups/import", form);
    w.books.unshift(b);
    await w.open(b.id);
    return;
  }
  w.doc = await api("/documents/import", form);
  w.chunks = [];
  await w.refresh();
}
async function load(id: string) {
  w.doc = await api("/documents/" + id);
  w.chunks = [];
}
async function preserve() {
  const vol = await api("/documents/" + w.doc.id + "/preserve", {});
  await w.refresh();
  await w.choose(w.children(vol.id)[0].id);
  close();
}
function fromDoc(k: string) {
  if (!w.chunks.length) return ElMessage.info("请选择原文片段");
  w.assist(k);
  close();
}
const control: Record<string, string> = {
  pause: "暂停",
  cancel: "取消",
  resume: "继续",
  retry: "重试",
  resolve: "确认冲突并继续",
};
function buttons(status: string) {
  return (
    (
      {
        queued: ["pause", "cancel"],
        running: ["pause", "cancel"],
        paused: ["resume", "cancel"],
        failed: ["retry", "cancel"],
        conflict: ["resolve", "cancel"],
      } as Record<string, string[]>
    )[status] || []
  );
}
async function act(id: string, k: string) {
  await api(`/tasks/${id}/actions?action=${k}`, {});
  await w.refresh(true);
}
async function accept(m: string) {
  await w.flush();
  const repairReplace = d.kind === "repair" && m === "replace";
  const result = await api(`/drafts/${d.id}/accept`, {
    mode: m,
    story_ids: combined.value ? storyParts.map((p) => p.id) : [],
    target_rev: target?.rev,
    character_id: profileId.value,
    character_rev: existing.value?.rev,
    character_mode: existing.value ? mergeMode.value : "new",
    text: candidate.value,
    reviewed: reviewed.value,
    offset: w.selected === d.target ? w.sel.offset : null,
  });
  await w.refresh();
  close();
  if (m !== "discard") {
    await w.choose(result.id);
    if (!repairReplace) ElMessage.success("已采纳");
  }
  if (repairReplace) await w.continueAfterRepair(result.id);
}
async function links() {
  await w.flush();
  await api(
    "/entries/" + w.current.id,
    { rev: w.current.rev, meta: meta.value },
    "PATCH",
  );
  await w.refresh();
  close();
}
function total(data: Data) {
  return (
    data.total_tokens ??
    data.totalTokenCount ??
    (data.input_tokens || 0) + (data.output_tokens || 0)
  );
}
</script>
<template>
  <ElDialog
    :model-value="true"
    :title="title"
    width="min(92vw, 670px)"
    append-to-body
    @close="close"
    top="6vh"
  >
    <Settings v-if="title === '设置'" />
    <RepairReview v-if="title === '引用审校修复'" />
    <TimelineLedger v-if="title === '时间线账本'" />
    <Research v-if="title === '联网搜索'" />
    <template v-if="title === '保存冲突'">
      <p class="error">
        服务器已有更新版本，当前本地编辑尚未写入数据库。你可以对比差异后选择保留哪一份，或先下载本地稿。
      </p>
      <details v-if="conflictServer" open>
        <summary>差异预览（左侧服务器 / 右侧本地）</summary>
        <div class="diff conflict" role="table" aria-label="保存冲突差异">
          <div
            v-for="(row, i) in conflictDiff"
            :key="i"
            class="diff-row"
            :class="row.type"
            role="row"
          >
            <span class="no">{{ row.leftNo ?? "" }}</span>
            <span class="left">{{ row.left ?? "" }}</span>
            <span class="no">{{ row.rightNo ?? "" }}</span>
            <span class="right">{{ row.right ?? "" }}</span>
          </div>
        </div>
      </details>
      <div class="line wrap">
        <button @click="downloadLocal"><Download />下载本地稿</button
        ><button class="primary" @click="resolveConflict('local')">
          用本地稿覆盖保存
        </button>
        <button @click="resolveConflict('server')">载入服务器版本</button>
      </div>
      <small v-if="!conflictServer"
        >无法读取服务器版本，请检查服务状态后再试。</small
      >
    </template>
    <form
      v-if="['作品信息', '新建作品'].includes(title)"
      @submit.prevent="saveBook"
    >
      <div class="line wrap" v-if="title === '新建作品'">
        <button
          type="button"
          v-for="s in ['从零创作', '参考仿写', '原文扩写']"
          :class="{ chosen: mode === s }"
          @click="mode = s"
        >
          {{ s }}
        </button>
      </div>
      <label>书名<input v-model="book.title" required maxlength="200" /></label
      ><label>创意与简介<textarea rows="3" v-model="book.info.idea" /></label>
      <div class="two">
        <label v-for="(name, k) in fields"
          >{{ name
          }}<input
            v-model="book.info[k]"
            :type="['goal', 'words', 'number'].includes(k) ? 'number' : 'text'"
            min="1"
        /></label>
      </div>
      <label>创作限制<input v-model="book.info.constraints" /></label
      ><label v-if="styles.length && title === '作品信息'"
        >默认风格<select v-model="book.info.style">
          <option value="">无</option>
          <option v-for="s in styles" :value="s.id">{{ s.title }}</option>
        </select></label
      >
      <button type="submit" class="primary">
        <Save />{{ title === "新建作品" ? "创建作品" : "保存" }}
      </button>
    </form>
    <div v-if="title === '导出作品'" class="two">
      <button v-for="(name, k) in formats" @click="download(k)">
        <Download />{{ name }} · .{{ k }}
      </button>
    </div>
    <label v-if="title === '恢复备份' || title === '参考文章'"
      ><Upload />选择本地文件<input
        type="file"
        :accept="title === '恢复备份' ? '.writer' : '.txt,.md,.docx'"
        @change="upload"
    /></label>
    <template v-if="title === '参考文章'">
      <div class="line wrap">
        <button
          v-for="doc in w.documents"
          :class="{ chosen: w.doc.id === doc.id }"
          @click="load(doc.id)"
        >
          <FolderOpen />{{ doc.name }}
        </button>
      </div>
      <div
        v-if="w.doc.id"
        class="line wrap"
        style="justify-content: flex-end"
      >
        <button
          @click="removeDoc(w.doc.id, w.doc.name)"
          title="删除当前参考原稿"
        >
          <Trash2 />删除原稿
        </button>
      </div>
      <template v-if="w.doc.id">
        <div class="line wrap">
          <button
            @click="w.chunks = w.doc.chunks.map((_: any, i: number) => i)"
          >
            全选</button
          ><button @click="w.chunks = []">清空引用</button>
          <div class="grow" />
          <a :href="root + '/documents/' + w.doc.id + '?download=true'"
            >下载原件</a
          >
        </div>
        <div class="blocks">
          <div v-for="(c, i) in w.doc.chunks" :key="i">
            <label class="tick"
              ><input type="checkbox" v-model="w.chunks" :value="Number(i)" />{{
                Number(i) + 1
              }}
              · {{ c.title }} · 偏移 {{ c.offset }}</label
            >
            <details>
              <summary>{{ c.text.slice(0, 35) }}…</summary>
              <pre>{{ c.text }}</pre>
            </details>
          </div>
        </div>
        <div class="line wrap">
          <button
            v-for="k in ['style', 'extract', 'character']"
            @click="fromDoc(k)"
          >
            {{ k === "character" ? "提取人物" : actions[k] }}</button><button
            @click="preserve"
          >
            锁定原文建卷</button
          ><button class="primary" @click="close">
            引用 {{ w.chunks.length }} 段
          </button>
        </div>
      </template>
    </template>
    <template v-if="title === '新建世界观'"
      ><select v-model="selected">
        <option
          v-for="k in ['place', 'group', 'rule', 'item', 'term']"
          :value="k"
        >
          {{ labels[k] }}
        </option></select
      ><button
        @click="
          w.add(selected);
          close();
        "
      >
        新建
      </button></template
    >
    <template v-if="title === '关联资料'">
      <label
        >章节风格<select v-model="meta.style">
          <option value="">作品默认</option>
          <option v-for="s in styles" :value="s.id">{{ s.title }}</option>
        </select></label
      >
      <label
        v-for="e in w.entries.filter(
          (x) =>
            ![
              'story',
              'volume',
              'chapter',
              'scene',
              'template',
              'style',
            ].includes(x.kind),
        )"
        class="tick"
        ><input type="checkbox" v-model="meta.links" :value="e.id" />{{
          labels[e.kind]
        }}
        · {{ e.title }}</label
      ><button @click="links" class="primary">保存关联</button>
    </template>
    <template v-if="title === '提示词模板'">
      <select v-model="key">
        <option v-for="(v, k) in actions" :value="k">{{ v }}</option>
      </select>
      <textarea v-model="template" rows="14" />
      <div class="line wrap">
        <button
          v-for="s in defaults[key]?.match(/\{\{.*?\}\}/g)"
          @click="template += s"
        >
          {{ s.slice(2, -2) }}
        </button>
      </div>
      <div class="line wrap">
        <button @click="template = defaults[key]"><RotateCcw />恢复默认</button
        ><button @click="navigator.clipboard.writeText(template)">
          <Copy />复制</button
        ><select
          v-if="hist.length"
          @change="template = ($event.target as HTMLSelectElement).value"
        >
          <option disabled selected>历史版本</option>
          <option v-for="v in hist" :value="v.snapshot.content">
            v{{ v.snapshot.rev }}
          </option></select
        ><button @click="saveTpl" class="primary">保存模板</button>
      </div>
    </template>
    <template v-if="title === '任务中心'">
      <p>
        本作品运行
        {{ w.activeTasks.reduce((n, t) => n + (t.progress?.running || 0), 0) }}
        · 全局上限 {{ w.concurrency }} · 调用
        {{ w.usageSummary.count || 0 }} 次 · 已报告
        {{ totalTokens(w.usageSummary) }} tokens
        <span v-if="w.usageSummary.cache_read_tokens">
          · 缓存命中 {{ cacheRate(w.usageSummary) }}%
        </span>
      </p>
      <div class="line wrap">
        <label class="tick"
          ><input type="checkbox" v-model="showArchived" />显示已归档</label
        >
        <div class="grow" />
        <button v-if="w.usageSummary.count" @click="clearUsage">
          <Trash2 />清空用量记录
        </button>
      </div>
      <section
        v-for="t in w.tasks
          .slice()
          .reverse()
          .filter((t) => showArchived || !t.archived)"
        :key="t.id"
      >
        <div class="line wrap">
          <b
            >{{
              t.organization?.origin ? "历史人物整理" : actions[t.request.kind]
            }}
            · {{ stats[t.status] }}</b
          >{{ t.progress?.done ?? t.cursor }} / {{ t.total
          }}<button v-for="k in buttons(t.status)" @click="act(t.id, k)">
            {{ control[k] }}
          </button>
          <button
            v-if="!['queued', 'running'].includes(t.status)"
            @click="w.archiveTask(t.id, !t.archived)"
          >
            {{ t.archived ? "取消归档" : "归档" }}
          </button>
        </div>
        <p v-if="t.error" class="error">{{ t.error }}</p>
        <pre>{{ t.partial }}</pre>
        <TaskDetails :task="t" />
        <details @toggle="openUsage(t.id, $event)">
          <summary>调用记录</summary>
          <p
            v-for="u in w.taskUsage[t.id] || []"
            :key="u.id"
          >
            {{ u.model }} · {{ u.elapsed }} ms ·
            {{ totalTokens(u.tokens) }} tokens
            <span v-if="u.tokens?.cache_read_tokens">
              （缓存读 {{ u.tokens.cache_read_tokens }}）
            </span>
            {{ u.error }}
          </p>
          <p v-if="!(w.taskUsage[t.id] || []).length">
            <small>暂无调用记录</small>
          </p>
        </details>
      </section>
    </template>
    <template v-if="title === '批量写作'">
      <p>
        <small>
          将依次生成正文、摘要与审校；合计约
          {{ w.batch.length * 3 }} 步，使用作品默认正文/摘要/审校模型。
        </small>
      </p>
      <div class="line wrap" v-if="w.chapters.length">
        <button
          @click="
            w.batch = w.chapters
              .filter((c) => (c.content || '').trim())
              .map((c) => c.id)
          "
        >
          全选可写章节
        </button>
        <button @click="w.batch = []">清空</button>
      </div>
      <label class="tick" v-for="c in w.chapters" :key="c.id"
        ><input
          type="checkbox"
          :value="c.id"
          v-model="w.batch"
          :disabled="!(c.content || '').trim()"
        />{{ c.title }} {{ (c.content || "").trim() ? "" : "· 缺少章纲" }}</label
      >
      <button
        class="primary"
        :disabled="!w.batch.length"
        @click="
          w.assist('write');
          close();
        "
      >
        <Play />选择 {{ w.batch.length }} 章
      </button>
    </template>
    <template v-if="title === '回收站'">
      <p v-if="!trash.length"><small>回收站为空</small></p>
      <section v-for="item in trash" :key="item.id">
        <div class="line wrap">
          <b>{{ item.title }}</b>
          <small>{{ labels[item.kind] || item.kind }}</small>
          <div class="grow" />
          <button @click="restoreTrash(item.id)">恢复</button>
        </div>
      </section>
    </template>
    <template v-if="title === '快捷键'">
      <div class="two">
        <p><b>Ctrl+S</b> 立即保存当前条目</p>
        <p><b>Ctrl+Enter</b> 在输入框发送创作请求</p>
        <p><b>Esc</b> 关闭弹窗或退出专注模式</p>
        <p><b>Ctrl+Z / Ctrl+Y</b> 撤销或重做正文编辑</p>
      </div>
      <p>
        <small
          >目录中的“上移/下移”按钮与拖拽排序等效；选中正文后可在右侧使用扩写、润色、改写和精简。</small
        >
      </p>
    </template>
    <template v-if="title === '候选对比' && target">
      <template v-if="d.kind === 'story'">
        <p v-if="d.meta.story_parts > 1">
          本份总纲包含 {{ d.meta.story_parts }} 个部分，可直接编辑后整体采纳。
        </p>
        <template v-if="storyParts.length > 1">
          <button v-if="!combined" @click="combineStory">
            合并本次剩余 {{ storyParts.length }} 项
          </button>
          <p v-else>
            已按原顺序合并
            {{ storyParts.length }} 项，采纳时一并处理。关闭窗口可返回单项模式。
          </p>
        </template>
        <p v-if="storyChanged">
          总纲已有改动。请对照当前版本，复核后可追加，不能直接覆盖。
        </p>
      </template>
      <template v-if="d.kind === 'revise'">
        <p v-if="d.meta.reason">
          <b>修改理由：</b>{{ d.meta.reason }}
        </p>
        <p v-if="d.meta.batch_revise">
          <small>此候选来自批量章纲修改，采纳只替换《{{ target.title }}》的章纲，不影响正文。</small>
        </p>
      </template>
      <template v-if="d.kind === 'repair'">
        <p v-if="repairExpired" class="error">
          审校来源已变化，请重新审校后修复。
        </p>
        <p v-else>
          采纳会替换《{{ target.title }}》的完整正文{{
            reviewedDraft ? "，并将原候选标记为已替代" : ""
          }}。修改后请重新审校。
        </p>
        <details open>
          <summary>引用的审校问题 · {{ issues?.length }}</summary>
          <p v-for="i in issues">{{ i.evidence }} → {{ i.suggestion }}</p>
        </details>
        <details v-if="reviewedDraft && target.body">
          <summary>查看将被替换的已保存正文</summary>
          <pre>{{ target.body }}</pre>
        </details>
      </template>
      <template v-if="d.kind === 'character'">
        <p v-if="suggested.length">
          匹配到已有档案：{{
            suggested.map((e) => e.title).join("、")
          }}。请核实是否为同一人。
        </p>
        <div class="two">
          <label
            >采纳目标<select v-model="profileId">
              <option disabled value="choose">请选择已有档案或保持独立</option>
              <option value="">新建人物（保持独立）</option>
              <option v-for="e in profiles" :key="e.id" :value="e.id">
                {{ e.title }}{{ e.locked ? "（已锁定）" : "" }}
                {{ suggested.includes(e) ? "· 匹配" : "" }}
              </option>
            </select></label
          >
          <label v-if="existing"
            >更新方式<select v-model="mergeMode">
              <option value="fill">仅补充空缺</option>
              <option value="merge">合并并保留原资料</option>
            </select></label
          >
        </div>
        <p v-if="existing?.locked" class="error">人物已锁定，请先解锁。</p>
        <p v-if="existing && mergeMode === 'fill' && existing.content">
          此档案已有正文，仅补充空白字段与来源。
        </p>
        <p v-for="warning in d.meta.warnings" class="error">{{ warning }}</p>
        <p v-for="reason in d.meta.reasons">{{ reason }}</p>
        <p v-for="ref in d.meta.sources">
          {{ w.documents.find((doc) => doc.id === ref.source)?.name }} · 片段
          {{ ref.chunks.map((n: number) => n + 1).join("、") }}
        </p>
        <div v-for="(value, k) in d.meta.fields" class="two">
          <template v-if="value"
            ><small>{{ k }} · {{ existing?.meta[k] || "—" }}</small
            ><small>{{ value }}</small></template
          >
        </div>
      </template>
      <div class="two">
        <label
          >{{
            d.kind === "character"
              ? existing?.title || "新建人物"
              : reviewedDraft
                ? "审校时的待采纳草稿"
                : target.title
          }}
          · 原文<textarea readonly rows="13" :value="originalText" /></label
        ><label
          >{{ combined ? "合并总纲" : d.meta.title || actions[d.kind] }} ·
          候选<textarea v-model="candidate" rows="13" />
        </label>
      </div>
      <details class="candidate-diff">
        <summary>差异视图（新增/删除高亮）</summary>
        <div class="diff" role="table" aria-label="候选差异">
          <div
            v-for="(row, i) in candidateDiff"
            :key="i"
            class="diff-row"
            :class="row.type"
            role="row"
          >
            <span class="no">{{ row.leftNo ?? "" }}</span>
            <span class="left">{{ row.left ?? "" }}</span>
            <span class="no">{{ row.rightNo ?? "" }}</span>
            <span class="right">{{ row.right ?? "" }}</span>
          </div>
        </div>
      </details>
      <label v-if="(d.stale || storyChanged) && !repairExpired" class="tick"
        ><input type="checkbox" v-model="reviewed" />已复核前文变化</label
      >
      <div class="line wrap">
        <button v-if="!combined" @click="discard">
          <Trash2 />丢弃
        </button>
        <button
          v-if="d.kind === 'repair'"
          :disabled="repairExpired"
          @click="w.repair(d.meta.review_id, d.meta)"
        >
          <RotateCcw />重新修复
        </button>
        <button v-else-if="!combined" @click="regenerate">
          <RotateCcw />重新生成
        </button>
        <template
          v-if="
            [
              'write',
              'continue',
              'polish',
              'rewrite',
              'develop',
              'shorten',
              'chat',
            ].includes(d.kind)
          "
          ><button @click="accept('append')">追加</button
          ><button @click="accept('insert')">插入</button
          ><button @click="accept('new')">另建章节</button></template
        >
        <button
          v-if="d.kind === 'repair'"
          :disabled="repairExpired"
          @click="accept('new')"
        >
          另建章节
        </button>
        <button
          v-if="d.kind === 'story' && (target.content || storyChanged)"
          :class="{ primary: storyChanged }"
          :disabled="target.locked || (storyChanged && !reviewed)"
          @click="accept('append')"
        >
          追加到总纲
        </button>
        <button
          v-if="!storyChanged"
          class="primary"
          :disabled="
            existing?.locked ||
            profileId === 'choose' ||
            repairExpired ||
            (['repair', 'story', 'revise'].includes(d.kind) && target.locked)
          "
          @click="
            accept(['continue', 'chat'].includes(d.kind) ? 'append' : 'replace')
          "
        >
          <Check />{{
            d.kind === "story"
              ? target.content
                ? "替换总纲"
                : "采纳总纲"
              : d.kind === "repair"
                ? "采纳修复稿"
                : d.kind === "revise"
                  ? "采纳修改后的章纲"
                  : "采纳"
          }}
        </button>
      </div>
    </template>
  </ElDialog>
</template>
