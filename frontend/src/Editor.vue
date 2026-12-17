<script setup lang="ts">
import { computed, watch, ref, onMounted, defineAsyncComponent } from "vue";
import { EditorContent, useEditor } from "@tiptap/vue-3";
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
} from "lucide-vue-next";
import { api, useWriter, group, type Data } from "./store";
import { ElMessage, ElMessageBox } from "element-plus";
import { diffRows, summary } from "./diff";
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
const prose = computed(() => w.tab === "正文");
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
  ],
  editable: !e.value.locked,
  content: e.value.rich.type ? e.value.rich : doc(e.value.body),
  onUpdate({ editor }) {
    if (!prose.value) return;
    e.value.body = editor.getText({ blockSeparator: "\n" });
    e.value.rich = editor.getJSON();
    w.changed();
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
function doc(body: string) {
  return {
    type: "doc",
    content: body.split("\n").map((text) => ({
      type: "paragraph",
      content: text ? [{ type: "text", text }] : [],
    })),
  };
}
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
        e.value.rich.type ? e.value.rich : doc(e.value.body),
        { emitUpdate: false },
      );
  },
);
onMounted(async () => {
  if (w.tab === "历史版本")
    versions.value = await api(`/chapters/${e.value.id}/versions`);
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
      v-if="e.kind === 'chapter'"
      title="AI 修改章纲"
      aria-label="AI 修改章纲"
      @click="w.assist('revise')"
    >
      <FilePenLine /></button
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
    <article>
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
          v-if="e.kind !== 'story' && w.tab !== '历史版本'"
          title="移入回收站"
          aria-label="移入回收站"
          @click="remove"
        >
          <Trash2 />
        </button>
      </div>
      <EditorContent
        v-if="prose"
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
        }"
      />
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
        <section v-for="s in w.children(e.id)">
          <h3 @click="w.choose(s.id)">{{ s.title }}</h3>
          <pre>{{ s.content }}</pre>
          <div class="line">
            <button @click="w.choose(s.id)">编辑</button
            ><button @click="scene(s.content)">扩写为正文</button>
          </div>
        </section>
      </template>
      <template v-else>
        <div class="line wrap">
          <button @click="w.assist('expand')"><Sparkles />AI 扩展</button
          ><button v-if="e.kind === 'chapter'" @click="w.assist('revise')">
            <FilePenLine />修改章纲</button
          ><button
            v-if="e.kind === 'chapter'"
            @click="w.assist('revise_batch')"
          >
            <FilePenLine />批量修改章纲</button
          ><button v-if="e.kind === 'story'" @click="w.assist('story')">
            设计总纲</button
          ><button
            v-if="['story', 'volume'].includes(e.kind)"
            @click="w.assist('chapter')"
          >
            拆分章节</button
          ><button v-if="e.kind === 'chapter'" @click="w.assist('write')">
            生成正文</button
          ><button v-if="e.parent" @click="w.choose(e.parent)">返回上级</button>
        </div>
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
</template>
