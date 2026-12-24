<script setup lang="ts">
import { ref, onMounted, watch, computed } from "vue";
import {
  Feather,
  ChevronDown,
  CloudCheck,
  Settings2,
  Download,
  ListChecks,
  PanelLeft,
  PanelRight,
  BookOpen,
  Moon,
  Sun,
  Plus,
  FolderOpen,
  Lock,
  Check,
  Maximize,
  Minimize,
  FileText,
  Library,
  ChevronRight,
  BookText,
  Folder,
  Users,
  Globe,
  Waypoints,
  History,
  Bookmark,
  Paperclip,
  BookMarked,
  Menu,
  Sparkles,
  Trash2,
  GitBranch,
  ChevronUp,
} from "lucide-vue-next";
import { ElMessageBox } from "element-plus";
import { api, useWriter, count, labels, stats, type Entry } from "./store";
import Editor from "./Editor.vue";
import Copilot from "./Copilot.vue";
import Dialogs from "./Dialogs.vue";
const w = useWriter(),
  dark = ref(localStorage.theme === "dark"),
  focus = ref(false),
  menu = ref(false),
  section = ref("目录"),
  closed = ref<string[]>([]);
watch(
  dark,
  (v) => {
    document.documentElement.classList.toggle("dark", v);
    localStorage.theme = v ? "dark" : "light";
  },
  { immediate: true },
);
onMounted(async () => {
  await w.init();
  closed.value = w.entries
    .filter((e) => e.kind === "volume" && w.current.parent !== e.id)
    .map((e) => e.id);
});
window.addEventListener("beforeunload", (e) => {
  if (w.status !== "已保存") {
    e.preventDefault();
    e.returnValue = true;
  }
});
window.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    focus.value = false;
    menu.value = false;
    if (!w.modal && w.agentExpanded) w.agentExpanded = false;
  }
  if (e.ctrlKey && e.key === "s") {
    e.preventDefault();
    w.flush();
  }
});
const agentFull = computed(
  () => w.right && !focus.value && w.side === "Agent" && w.agentExpanded,
);
const nav: Record<string, any> = {
  character: Users,
  relation: Waypoints,
  world: Globe,
  event: History,
  clue: Bookmark,
  style: Feather,
};
const items = (type: string) =>
  w.entries
    .filter((e) =>
      type === "world"
        ? ["place", "rule", "item", "term", "group"].includes(e.kind)
        : e.kind === type,
    )
    .sort((a, b) => a.position - b.position);
function outlineRows(list: Entry[]): Entry[] {
  const rows: Entry[] = [];
  for (const e of [...list].sort((a, b) => a.position - b.position)) {
    if (e.kind === "scene") continue;
    rows.push(e);
    if (e.kind === "volume" && !closed.value.includes(e.id)) {
      rows.push(...outlineRows(w.children(e.id)));
    } else if (e.kind === "chapter") {
      for (const branch of w.children(e.id).filter((x) => x.kind === "branch")) {
        rows.push(branch);
        if (!closed.value.includes(branch.id)) {
          rows.push(...outlineRows(w.children(branch.id)));
        }
      }
    }
  }
  return rows;
}
const tree = computed(() => outlineRows(w.children(w.story.id)));
function fold(id: string) {
  closed.value = closed.value.includes(id)
    ? closed.value.filter((i) => i !== id)
    : [...closed.value, id];
}
let dragged: Entry | undefined;
const dropTarget = ref("");
const dropAfter = ref(false);
function dragOver(e: Entry, event: DragEvent) {
  if (!dragged || dragged.parent !== e.parent || dragged.id === e.id) {
    dropTarget.value = "";
    return;
  }
  const rect = (event.currentTarget as HTMLElement).getBoundingClientRect();
  dropTarget.value = e.id;
  dropAfter.value = event.clientY > rect.top + rect.height / 2;
}
async function reorder(e: Entry, ids: string[]) {
  const before = w.children(e.parent).map((c) => c.id);
  if (before.join(",") === ids.join(",")) return;
  if (["story", "volume", "chapter", "scene"].includes(e.kind)) {
    const impact =
      w.drafts.filter((d) => d.status === "pending").length +
      w.memory.filter((m) => m.status !== "stale").length;
    if (impact > 0) {
      const ok = await ElMessageBox.confirm(
        `调整目录顺序会使 ${impact} 条待处理候选或审校记录标记为需重新核对。确认继续？`,
        "调整顺序",
        { confirmButtonText: "继续", cancelButtonText: "取消" },
      ).then(
        () => true,
        () => false,
      );
      if (!ok) return;
    }
  }
  await w.flush();
  await api(`/projects/${w.book.id}/reorder`, ids);
  await w.refresh();
}
async function drop(e: Entry) {
  if (!dragged || dragged.parent !== e.parent || dragged.id === e.id) {
    dropTarget.value = "";
    return;
  }
  const ids = w.children(e.parent).map((c) => c.id);
  const from = ids.indexOf(dragged.id);
  ids.splice(from, 1);
  const to = ids.indexOf(e.id);
  ids.splice(to + (dropAfter.value ? 1 : 0), 0, dragged.id);
  await reorder(e, ids);
  dragged = undefined;
  dropTarget.value = "";
}
async function move(e: Entry, delta: number) {
  const siblings = w
    .children(e.parent)
    .filter((x) => x.kind !== "scene" && (e.kind !== "branch" || x.kind === "branch"));
  const index = siblings.findIndex((x) => x.id === e.id);
  const target = siblings[index + delta];
  if (!target) return;
  const ids = siblings.map((c) => c.id);
  ids.splice(index, 1);
  ids.splice(index + delta, 0, e.id);
  dragged = e;
  await reorder(target, ids);
  dragged = undefined;
}
function dropClass(e: Entry) {
  if (dropTarget.value !== e.id) return "";
  return dropAfter.value ? "drop-after" : "drop-before";
}
function togglePane(left: boolean) {
  if (left) {
    w.left = !w.left;
    if (innerWidth < 880) w.right = false;
  } else {
    w.right = !w.right;
    if (innerWidth < 880) w.left = false;
  }
}
function startChapter() {
  const e = w.current;
  w.add(
    "chapter",
    e.kind === "branch"
      ? e.id
      : e.kind === "volume"
        ? e.id
        : e.kind === "chapter"
          ? e.parent
          : w.story.id,
  );
}
</script>
<template>
  <div class="workspace" v-if="w.current" @click="menu = false">
    <header>
      <div class="logo">
        <i><Feather /></i>Writer
      </div>
      <span class="divider" />
      <div class="books">
        <button class="book" @click.stop="menu = !menu">
          <BookOpen /><span>{{ w.book.title }}</span
          ><ChevronDown />
        </button>
        <div v-if="menu" class="dropdown">
          <button v-for="b in w.books" @click="w.open(b.id)">
            {{ b.title }}<Check v-if="b.id === w.book.id" />
          </button>
          <hr />
          <button @click="w.show('新建作品')"><Plus />新建作品</button
          ><button @click="w.show('恢复备份')"><FolderOpen />恢复备份</button
          ><button @click="w.show('回收站')"><Trash2 />回收站</button
          ><button @click="w.show('时间线账本')"><Waypoints />时间线账本</button
          ><button @click="w.removeBook()"><Trash2 />删除当前作品</button
          ><button @click="w.show('快捷键')">快捷键</button>
        </div>
      </div>
      <button
        class="saved"
        :class="{ error: w.status === '保存失败' }"
        @click="w.status === '保存失败' ? w.show('保存冲突') : w.flush()"
      >
        <CloudCheck />{{ w.status }}
      </button>
      <div class="grow" />
      <button
        title="任务中心"
        aria-label="任务中心"
        @click="w.show('任务中心')"
      >
        <ListChecks /><span>任务中心</span><i class="dot" v-if="w.active" />
      </button>
      <button title="导出" aria-label="导出" @click="w.show('导出作品')">
        <Download /><span>导出</span></button
      ><span class="divider" />
      <button
        title="切换主题"
        aria-label="切换主题"
        @click="dark = !dark"
      >
        <Sun v-if="dark" /><Moon v-else />
      </button>
      <button title="设置" aria-label="设置" @click="w.show('设置')">
        <Settings2 />
      </button>
    </header>
    <div class="panes">
      <div
        v-if="!focus && (w.left || w.right)"
        class="scrim"
        @click="
          w.left = false;
          w.right = false;
          w.agentExpanded = false;
        "
      />
      <aside v-if="w.left && !focus" class="library">
        <div class="tabs">
          <button
            v-for="(k, i) in ['目录', '世界设定']"
            :class="{ active: section === k }"
            @click="section = k"
          >
            <component :is="i ? Library : Menu" />{{ k }}
          </button>
          <div class="grow" />
          <button title="收起目录" @click="w.left = false">
            <PanelLeft />
          </button>
        </div>
        <div class="navscroll">
          <template v-if="section === '目录'">
            <button class="row" @click="w.show('作品信息')">
              <BookMarked />作品信息
            </button>
            <button
              class="row"
              :class="{ chosen: w.selected === w.story.id }"
              @click="w.choose(w.story.id)"
            >
              <BookText />故事总纲
            </button>
            <hr />
            <div class="line caption">
              章节目录
              <div class="grow" />
              <template v-if="!w.isShort"
                ><button title="新建卷" @click="w.add('volume', w.story.id)">
                  <Folder /></button
                ><button title="新建章节" @click="startChapter">
                  <Plus /></button></template
              >
            </div>
            <div
              v-for="e in tree"
              :key="e.id"
              class="row"
              :class="[
                {
                  chosen: e.id === w.selected,
                  nested: (e.kind === 'chapter' && e.parent !== w.story.id) || e.kind === 'branch',
                  volume: e.kind === 'volume',
                  branch: e.kind === 'branch',
                },
                dropClass(e),
              ]"
              :draggable="!w.isShort"
              tabindex="0"
              @dragstart="dragged = e"
              @dragover.prevent="dragOver(e, $event)"
              @dragleave="dropTarget === e.id ? (dropTarget = '') : null"
              @drop="drop(e)"
              @click="w.choose(e.id)"
              @keydown.enter="w.choose(e.id)"
            >
              <template v-if="e.kind === 'volume'"
                ><button
                  title="展开或折叠"
                  :aria-label="closed.includes(e.id) ? '展开卷' : '折叠卷'"
                  @click.stop="fold(e.id)"
                >
                  <ChevronRight v-if="closed.includes(e.id)" /><ChevronDown
                    v-else
                  /></button
                ><FolderOpen v-if="!closed.includes(e.id)" /><Folder
                  v-else /></template
              ><template v-else-if="e.kind === 'branch'"
                ><button
                  title="展开或折叠"
                  :aria-label="closed.includes(e.id) ? '展开分支' : '折叠分支'"
                  @click.stop="fold(e.id)"
                >
                  <ChevronRight v-if="closed.includes(e.id)" /><ChevronDown
                    v-else
                  /></button
                ><GitBranch /></template
              ><FileText v-else /> <span>{{ e.title }}</span><Lock
                v-if="e.locked"
              /><i v-if="e.stale" title="待复核" class="dot warn" /><b
                v-else-if="e.kind === 'chapter' && (e.word_count ?? e.body)"
                >{{ e.word_count ?? count(e.body) }}</b
              >
              <span class="row-move" v-if="!w.isShort" @click.stop>
                <button
                  title="上移"
                  aria-label="上移"
                  @click="move(e, -1)"
                >
                  <ChevronUp />
                </button>
                <button
                  title="下移"
                  aria-label="下移"
                  @click="move(e, 1)"
                >
                  <ChevronDown />
                </button>
              </span>
            </div>
            <button class="row new" v-if="!w.isShort" @click="startChapter">
              <Plus />新建章节
            </button>
          </template>
          <template v-else>
            <button class="row" @click="w.show('参考文章')">
              <Paperclip />参考文章与原稿
            </button>
            <button class="row" @click="w.show('时间线账本')">
              <Waypoints />时间线账本
            </button>
            <div v-for="(icon, key) in nav" :key="key">
              <div class="row volume" @click="fold(String(key))">
                <component :is="icon" />{{ labels[key] || "世界观" }}
                <div class="grow" />
                <button
                  title="新建资料"
                  @click.stop="
                    key === 'world' ? w.show('新建世界观') : w.add(String(key))
                  "
                >
                  <Plus />
                </button>
              </div>
              <template v-if="!closed.includes(String(key))"
                ><button
                  v-for="e in items(String(key))"
                  class="row nested"
                  draggable="true"
                  tabindex="0"
                  @dragstart="dragged = e"
                  @dragover.prevent="dragOver(e, $event)"
                  @drop="drop(e)"
                  :class="[{ chosen: e.id === w.selected }, dropClass(e)]"
                  @click="w.choose(e.id)"
                  @keydown.enter="w.choose(e.id)"
                >
                  {{ e.title }}
                </button></template
              >
            </div>
          </template>
        </div>
        <div class="progress">
          <div class="line">
            全书进度
            <div class="grow" />
            {{ Math.round((100 * w.total) / (w.book.info.goal || 100000)) }}%
          </div>
          <progress :max="w.book.info.goal || 100000" :value="w.total" /><small
            >{{ w.total.toLocaleString() }} /
            {{ (w.book.info.goal || 100000).toLocaleString() }} 字</small
          >
        </div>
      </aside>
      <main v-show="!agentFull">
        <div class="tabs">
          <button
            v-if="!w.left && !focus"
            title="展开目录"
            @click="togglePane(true)"
          >
            <PanelLeft />
          </button>
          <button
            v-for="t in w.current.kind === 'chapter'
              ? w.isShort
                ? ['正文', '事件线', '历史版本']
                : ['正文', '章纲', '场景', '历史版本']
              : ['设定', '历史版本']"
            :class="{ active: w.tab === t }"
            @click="w.flush().then(() => (w.tab = t)).catch(() => {})"
          >
            {{ t }}
          </button>
          <div class="grow" />
          <button
            title="专注模式"
            aria-label="专注模式"
            @click="focus = !focus"
          >
            <Minimize v-if="focus" /><Maximize v-else />
          </button>
          <button
            v-if="!w.right && !focus"
            title="打开 AI 助手"
            aria-label="打开 AI 助手"
            @click="togglePane(false)"
          >
            <Sparkles />
          </button>
        </div>
        <Editor :key="w.selected + w.tab" />
      </main>
      <Copilot v-show="w.right && !focus" />
    </div>
    <footer>
      <span><i class="dot" />本地工作区</span>
      <div class="grow" />
      <span v-if="w.current.kind === 'chapter'"
        >本章
        {{
          (
            w.current.word_count ?? count(w.current.body || "")
          ).toLocaleString()
        }}
        / {{ w.book.info.words || 3000 }} 字</span
      ><span class="divider" /><span
        >全书 {{ w.total.toLocaleString() }} 字</span
      >
      <div class="grow" />
      <button @click="w.show('任务中心')">
        <ListChecks />{{
          w.active
            ? `${w.activeTasks.length} 个任务 · ${stats[w.active.status]}`
            : "暂无进行中任务"
        }}
      </button>
    </footer>
    <Dialogs v-if="w.modal" :key="w.modal" />
  </div>
  <div v-else class="loading">Writer</div>
</template>
