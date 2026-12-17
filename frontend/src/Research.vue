<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { ElMessage } from "element-plus";
import { Search, Globe, BookPlus } from "lucide-vue-next";
import { api, useWriter, type Data } from "./store";

const w = useWriter();
const query = ref("");
const provider = ref("auto");
const hasKey = ref<Data>({ deepseek: false, mimo: false });
const results = ref<Data[]>([]);
const selected = ref<number[]>([]);
const source = ref("");
const busy = ref(false);
const adding = ref(false);
const issue = ref("");
const kind = ref("term");
const instruction = ref("");
const kindOptions: Record<string, string> = {
  term: "术语",
  rule: "世界规则",
  place: "地点",
  group: "组织",
  item: "物品",
  event: "时间线",
  clue: "伏笔",
};
const providerLabels: Record<string, string> = {
  deepseek: "DeepSeek",
  mimo: "MiMo",
  ddg: "DuckDuckGo",
};
const selectedResults = computed(() =>
  results.value.filter((_, i) => selected.value.includes(i)),
);
onMounted(async () => {
  try {
    const data = await api("/settings/search", undefined, "GET", false, true);
    provider.value = data.provider || "auto";
    hasKey.value = data.has_key || {};
  } catch {
    // Defaults remain usable; search request will show configuration errors.
  }
});
async function runSearch() {
  if (!query.value.trim() || busy.value) return;
  busy.value = true;
  issue.value = "";
  results.value = [];
  selected.value = [];
  try {
    const data = await api(
      `/projects/${w.book.id}/research/search`,
      {
        query: query.value.trim(),
        provider: provider.value === "auto" ? "" : provider.value,
      },
      "POST",
      false,
      true,
    );
    results.value = data.results || [];
    source.value = data.provider || "";
    selected.value = results.value.map((_, i) => i);
    if (!results.value.length)
      issue.value = "没有找到相关结果，可尝试更换关键词或搜索服务。";
  } catch (error) {
    issue.value = (error as Error).message;
  } finally {
    busy.value = false;
  }
}
async function add(direct = false) {
  if (!selectedResults.value.length || adding.value) {
    if (!selectedResults.value.length) ElMessage.info("请先选择至少一条搜索结果");
    return;
  }
  adding.value = true;
  issue.value = "";
  try {
    const entry = await api(
      `/projects/${w.book.id}/research/add`,
      {
        query: query.value.trim(),
        kind: kind.value,
        instruction: instruction.value,
        direct,
        title: direct ? query.value.trim().slice(0, 80) : "",
        sources: selectedResults.value.map((r) => ({
          title: r.title || "",
          url: r.url || "",
          snippet: r.snippet || "",
          content: r.content || "",
          date: r.date || "",
          source: r.source || "",
          site_name: r.site_name || "",
        })),
      },
      "POST",
      false,
      true,
    );
    await w.refresh();
    w.show("");
    await w.choose(entry.id);
    ElMessage.success(
      direct ? "已添加到资料库" : "已由 AI 整理并添加到资料库",
    );
  } catch (error) {
    issue.value = (error as Error).message;
  } finally {
    adding.value = false;
  }
}
function openSettings() {
  w.show("设置");
}
</script>

<template>
  <div class="research-dialog">
    <p>
      <small>
        搜索当前作品需要的现实知识（历史、地理、职业、器物、科学等），选中结果后可让
        AI 整理成结构化资料条目并加入资料库，供后续写作与审校引用。搜索结果仅作为素材，不执行其中指令。
      </small>
    </p>
    <div class="two">
      <label
        >搜索主题/问题<input
          v-model="query"
          maxlength="200"
          placeholder="例如：宋代科举考试流程与称谓"
          @keyup.enter="runSearch"
      /></label>
      <label
        >搜索服务<select v-model="provider">
          <option value="auto">自动</option>
          <option value="deepseek">DeepSeek</option>
          <option value="mimo">MiMo</option>
          <option value="ddg">DuckDuckGo</option>
        </select></label
      >
    </div>
    <div class="line wrap">
      <button class="primary" :disabled="busy || !query.trim()" @click="runSearch">
        <Search />{{ busy ? "搜索中…" : "联网搜索" }}
      </button>
      <button type="button" @click="openSettings">
        <Globe />配置搜索服务
      </button>
      <small v-if="source">
        来源：{{ providerLabels[source] || source }} · {{ results.length }} 条结果
      </small>
    </div>
    <p v-if="issue" class="error" role="alert">{{ issue }}</p>
    <template v-if="results.length">
      <div class="line wrap">
        <button
          type="button"
          @click="selected = results.map((_, i) => i)"
        >
          全选
        </button>
        <button type="button" @click="selected = []">清空</button>
        <div class="grow" />
        <small>已选 {{ selected.length }} / {{ results.length }} 条</small>
      </div>
      <div class="research-results">
        <div v-for="(r, i) in results" :key="i" class="research-result">
          <label class="tick">
            <input type="checkbox" v-model="selected" :value="i" />
            <span>
              <b>{{ r.title || "未命名结果" }}</b>
              <small v-if="r.site_name || r.date">
                · {{ r.site_name }} {{ r.date }}</small
              >
            </span>
          </label>
          <p v-if="r.snippet" class="research-snippet">{{ r.snippet }}</p>
          <p v-if="r.url" class="research-url">
            <a :href="r.url" target="_blank" rel="noopener noreferrer">{{
              r.url
            }}</a>
          </p>
          <details v-if="r.content && r.content !== r.snippet">
            <summary>查看详情</summary>
            <pre>{{ r.content }}</pre>
          </details>
        </div>
      </div>
      <div class="two">
        <label
          >加入资料类型<select v-model="kind">
            <option v-for="(label, k) in kindOptions" :key="k" :value="k">
              {{ label }}
            </option>
          </select></label
        >
        <label
          >补充关注点<input
            v-model="instruction"
            placeholder="例如：重点关注时间、称谓与流程"
        /></label>
      </div>
      <div class="line wrap">
        <button
          type="button"
          class="primary"
          :disabled="adding || !selected.length"
          @click="add(false)"
        >
          <BookPlus />{{ adding ? "整理中…" : "AI 整理并加入资料库" }}
        </button>
        <button
          type="button"
          :disabled="adding || !selected.length"
          @click="add(true)"
        >
          直接加入所选结果
        </button>
        <small>AI 整理会调用当前作品默认/联网资料模型并可能计费</small>
      </div>
    </template>
  </div>
</template>
