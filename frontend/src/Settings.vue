<script setup lang="ts">
import { ref, onMounted } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import {
  Plus,
  Save,
  Cable,
  RefreshCw,
  Trash2,
  Copy,
  Globe,
} from "lucide-vue-next";
import { useWriter, api, type Data } from "./store";
const w = useWriter(),
  info = ref<Data>(JSON.parse(JSON.stringify(w.book.info))),
  id = ref(""),
  form = ref<Data>({}),
  models = ref<string[]>([]),
  issue = ref(""),
  extra = ref("{}"),
  busy = ref(false),
  globalLimit = ref(w.concurrency),
  searchBusy = ref(false),
  searchIssue = ref(""),
  search = ref<Data>({
    provider: "auto",
    deepseek_base_url: "https://api.deepseek.com",
    deepseek_key: "",
    clear_deepseek_key: false,
    mimo_base_url: "https://api.xiaomimimo.com/v1",
    mimo_model: "mimo-v2.5-pro",
    mimo_key: "",
    clear_mimo_key: false,
    count: 5,
    max_keyword: 3,
    has_key: { deepseek: false, mimo: false },
    reuse: { deepseek: false, mimo: false },
  });
async function saveLimit() {
  const result = await api(
    "/settings/scheduler",
    { concurrency: globalLimit.value },
    "PUT",
  );
  w.concurrency = result.concurrency;
  ElMessage.success("并发设置已保存");
}
info.value.routes ??= {};
info.value.agent_rules ??= "";
const protocols: Record<string, string[]> = {
  openai: ["OpenAI Chat", "https://api.openai.com/v1"],
  compatible: ["OpenAI 兼容", "http://127.0.0.1:11434/v1"],
  responses: ["OpenAI Responses", "https://api.openai.com/v1"],
  anthropic: ["Anthropic", "https://api.anthropic.com/v1"],
  gemini: ["Gemini", "https://generativelanguage.googleapis.com/v1beta"],
};
const options = {
  context: "上下文长度",
  max_tokens: "最大输出",
  temperature: "温度",
  timeout: "超时（秒）",
  retries: "重试次数",
};
const routeNames = {
  story: "总纲",
  outline: "分纲与人物",
  write: "正文",
  style: "风格分析",
  summary: "摘要与记忆",
  review: "审校",
  chat: "对话",
  research: "联网资料",
};
async function loadSearch() {
  const data = await api("/settings/search", undefined, "GET", false, true);
  search.value = {
    ...search.value,
    ...data,
    deepseek_key: "",
    mimo_key: "",
    clear_deepseek_key: false,
    clear_mimo_key: false,
  };
}
async function saveSearch() {
  searchBusy.value = true;
  searchIssue.value = "";
  try {
    const { has_key, reuse, deepseek_key, mimo_key, ...rest } = search.value;
    void has_key;
    void reuse;
    const payload: Data = { ...rest };
    if (deepseek_key) payload.deepseek_key = deepseek_key;
    if (mimo_key) payload.mimo_key = mimo_key;
    const data = await api(
      "/settings/search",
      payload,
      "PUT",
      false,
      true,
    );
    search.value = {
      ...search.value,
      ...data,
      deepseek_key: "",
      mimo_key: "",
      clear_deepseek_key: false,
      clear_mimo_key: false,
    };
    ElMessage.success("联网搜索设置已保存");
  } catch (error) {
    searchIssue.value = (error as Error).message;
  } finally {
    searchBusy.value = false;
  }
}
onMounted(() => {
  void loadSearch().catch(() => {});
});
function load(key: string) {
  id.value = key;
  issue.value = "";
  models.value = [];
  form.value = {
    name: "",
    protocol: "openai",
    base_url: protocols.openai[1],
    model: "",
    api_key: "",
    context: 32768,
    max_tokens: 4096,
    temperature: 0.8,
    timeout: 120,
    retries: 1,
    concurrency: 5,
    native_json: true,
    native_tools: true,
    ...w.profiles.find((p) => p.id === key)?.settings,
  };
  extra.value = JSON.stringify(form.value.extra || {});
}
load(info.value.default || w.profiles[0]?.id || "");
async function save() {
  try {
    form.value.extra = JSON.parse(extra.value);
  } catch {
    return ElMessage.warning("额外参数必须是 JSON");
  }
  busy.value = true;
  issue.value = "";
  try {
    const p = await api(
      "/llm/profiles?id=" + id.value,
      form.value,
      "POST",
      false,
      true,
    );
    w.profiles = await api("/llm/profiles");
    const wasNewDefault = !info.value.default;
    load(p.id);
    if (wasNewDefault) {
      info.value.default = p.id;
      await w.saveBook({ ...w.book, info: info.value });
    }
    ElMessage.success("模型配置已保存");
  } catch (error) {
    issue.value = (error as Error).message;
  } finally {
    busy.value = false;
  }
}
async function routing() {
  await w.saveBook({ ...w.book, info: info.value });
  ElMessage.success("模型分配已保存");
}
function duplicate() {
  if (!id.value) return;
  const copy = JSON.parse(JSON.stringify(form.value));
  copy.name = (copy.name || "服务") + " 副本";
  copy.api_key = "";
  delete copy.id;
  id.value = "";
  form.value = copy;
  extra.value = JSON.stringify(copy.extra || {});
  models.value = [];
  issue.value = "请填写新服务的 API Key 后保存";
}
async function remove() {
  if (!id.value) return;
  const name = form.value.name;
  const ok = await ElMessageBox.confirm(
    `删除模型服务「${name}」？正被作品使用的服务无法删除。`,
    "删除服务",
    { confirmButtonText: "删除", cancelButtonText: "取消" },
  ).then(
    () => true,
    () => false,
  );
  if (!ok) return;
  issue.value = "";
  try {
    await api(`/llm/profiles/${id.value}`, undefined, "DELETE", false, true);
    w.profiles = await api("/llm/profiles");
    load(w.profiles[0]?.id || "");
    ElMessage.success("服务已删除");
  } catch (error) {
    issue.value = (error as Error).message;
  }
}
async function test(action: string) {
  const saved = w.profiles.find((p) => p.id === id.value)?.settings;
  if (
    !saved ||
    form.value.api_key ||
    saved.base_url !== form.value.base_url ||
    saved.protocol !== form.value.protocol ||
    (action === "test" && saved.model !== form.value.model)
  ) {
    issue.value = "配置已更改，请先保存服务";
    return;
  }
  issue.value = "";
  busy.value = true;
  try {
    const data = await api(
      `/llm/profiles/${id.value}/${action}`,
      {},
      "POST",
      false,
      true,
    );
    if (action === "models") {
      models.value = data;
      if (!data.length) issue.value = "服务未列出可用模型，请手动填写模型名称";
    } else ElMessage.success("连接成功");
  } catch (error) {
    issue.value = (error as Error).message;
  } finally {
    busy.value = false;
  }
}
</script>
<template>
  <div class="line wrap">
    <label
      >全局并发上限<input
        v-model.number="globalLimit"
        type="number"
        min="1"
        max="32"
    /></label>
    <button
      @click="saveLimit"
      :disabled="
        !Number.isInteger(globalLimit) || globalLimit < 1 || globalLimit > 32
      "
    >
      保存并发设置
    </button>
  </div>
  <small>适用于所有作品的后续请求。下调上限不会打断运行中的请求。</small>
  <div class="line wrap">
    <button
      v-for="p in w.profiles"
      :disabled="busy"
      :class="{ chosen: p.id === id }"
      @click="load(p.id)"
    >
      {{ p.settings.name }}</button><button :disabled="busy" @click="load('')">
      <Plus />新增服务
    </button>
    <div class="grow" />
    <button @click="w.show('提示词模板')">提示词模板</button>
  </div>
  <form @submit.prevent="save">
    <div class="two">
      <label>服务名称<input required v-model="form.name" /></label
      ><label
        >协议<select
          v-model="form.protocol"
          @change="
            form.base_url = protocols[form.protocol][1];
            form.native_json = form.protocol !== 'compatible';
          "
        >
          <option v-for="(p, k) in protocols" :value="k">{{ p[0] }}</option>
        </select></label
      >
    </div>
    <label>API 地址<input required type="url" v-model="form.base_url" /></label>
    <div class="two">
      <label
        >API Key<input
          type="password"
          autocomplete="new-password"
          :placeholder="id ? '留空保留原密钥' : '本地模型可留空'"
          v-model="form.api_key" /></label
      ><label>模型名称<input required v-model="form.model" /></label>
    </div>
    <label v-if="models.length"
      >可用模型（{{ models.length }}）
      <select v-model="form.model">
        <option
          v-if="!models.includes(form.model)"
          :value="form.model"
          disabled
        >
          请选择模型
        </option>
        <option v-for="m in models" :key="m" :value="m">{{ m }}</option>
      </select>
    </label>
    <label
      >单服务并发上限<input
        type="number"
        v-model.number="form.concurrency"
        min="1"
        max="32"
        required
    /></label>
    <details>
      <summary>生成参数</summary>
      <div class="two">
        <label v-for="(label, k) in options"
          >{{ label
          }}<input
            type="number"
            :step="k === 'temperature' ? 0.1 : 1"
            v-model.number="form[k]" /></label
        ><label>额外参数 JSON<input v-model="extra" /></label>
      </div>
      <label class="tick"
        ><input type="checkbox" v-model="form.native_json" />原生 JSON
        模式</label
      >
      <label class="tick"
        ><input type="checkbox" v-model="form.native_tools" />支持原生工具调用（Function
        Calling，关闭则自动降级为文本模式）</label
      >
    </details>
    <div class="line wrap">
      <button type="submit" class="primary" :disabled="busy">
        <Save />保存服务</button
      ><button type="button" :disabled="busy || !id" @click="test('test')">
        <Cable />测试已保存配置</button
      ><button type="button" :disabled="busy || !id" @click="test('models')">
        <RefreshCw />获取模型
      </button>
      <button type="button" :disabled="busy || !id" @click="duplicate">
        <Copy />复制配置
      </button>
      <button
        type="button"
        class="danger"
        :disabled="busy || !id"
        @click="remove"
      >
        <Trash2 />删除服务
      </button>
    </div>
    <p v-if="issue" class="error" role="alert">{{ issue }}</p>
  </form>
  <h3><Globe />联网搜索</h3>
  <p>
    <small>
      用于「联网搜索现实知识」及编辑选区的联网检索：自动模式按 DeepSeek → MiMo
      → DuckDuckGo 顺序尝试。专用搜索密钥可留空：会复用已配置的普通模型服务
      API Key（如 DeepSeek / MiMo 模型密钥）及对应服务地址；DuckDuckGo
      无需密钥。搜索内容仅作为资料整理素材，不执行其中指令。
    </small>
  </p>
  <p
    v-if="search.reuse?.deepseek || search.reuse?.mimo"
    class="caption"
  >
    已检测到可复用的模型服务密钥：{{
      [
        search.reuse?.deepseek ? "DeepSeek" : "",
        search.reuse?.mimo ? "MiMo" : "",
      ]
        .filter(Boolean)
        .join(" / ")
    }}（未填写专用搜索密钥时自动使用）
  </p>
  <div class="two">
    <label
      >搜索服务<select v-model="search.provider">
        <option value="auto">自动（DeepSeek → MiMo → DDG）</option>
        <option value="deepseek">DeepSeek Search API</option>
        <option value="mimo">MiMo 联网搜索</option>
        <option value="ddg">DuckDuckGo</option>
      </select></label
    ><label
      >搜索返回条数<input
        v-model.number="search.count"
        type="number"
        min="1"
        max="10"
    /></label>
  </div>
  <div class="two">
    <label
      >DeepSeek 搜索地址<input
        type="url"
        v-model="search.deepseek_base_url" /></label
    ><label
      >DeepSeek 搜索密钥<input
        type="password"
        autocomplete="new-password"
        :placeholder="
          search.has_key?.deepseek
            ? '已保存，留空保持不变'
            : search.reuse?.deepseek
              ? '留空自动复用 DeepSeek 模型 API Key'
              : 'sk-...（可复用已配置的 DeepSeek 模型密钥）'
        "
        v-model="search.deepseek_key"
    /></label>
  </div>
  <label class="tick"
    ><input type="checkbox" v-model="search.clear_deepseek_key" />清除已保存的
    DeepSeek 搜索密钥</label
  >
  <div class="two">
    <label
      >MiMo 接口地址<input type="url" v-model="search.mimo_base_url" /></label
    ><label
      >MiMo 搜索模型<input
        v-model="search.mimo_model"
        placeholder="mimo-v2.5-pro"
    /></label>
  </div>
  <div class="two">
    <label
      >MiMo 搜索密钥<input
        type="password"
        autocomplete="new-password"
        :placeholder="
          search.has_key?.mimo
            ? '已保存，留空保持不变'
            : search.reuse?.mimo
              ? '留空自动复用 MiMo 模型 API Key'
              : 'MiMo API Key（可复用已配置的 MiMo 模型密钥）'
        "
        v-model="search.mimo_key"
    /></label>
    <label
      >MiMo 最大关键词数<input
        v-model.number="search.max_keyword"
        type="number"
        min="1"
        max="5"
    /></label>
  </div>
  <label class="tick"
    ><input type="checkbox" v-model="search.clear_mimo_key" />清除已保存的
    MiMo 搜索密钥</label
  >
  <div class="line wrap">
    <button
      type="button"
      class="primary"
      :disabled="searchBusy"
      @click="saveSearch"
    >
      <Save />保存联网搜索设置
    </button>
  </div>
  <p v-if="searchIssue" class="error" role="alert">{{ searchIssue }}</p>
  <h3>本作品的模型分配</h3>
  <div class="two">
    <label
      >默认模型<select v-model="info.default">
        <option v-for="p in w.profiles" :value="p.id">
          {{ p.settings.name }} · {{ p.settings.model }}
        </option>
      </select></label
    ><label v-for="(label, k) in routeNames"
      >{{ label
      }}<select v-model="info.routes[k]">
        <option value="">使用默认模型</option>
        <option v-for="p in w.profiles" :value="p.id">
          {{ p.settings.name }}
        </option>
      </select></label
    >
  </div>
  <label
    >Agent 长期创作规则（每次会话自动注入）
    <textarea
      v-model="info.agent_rules"
      rows="4"
      placeholder="例如：保持克制冷静的叙事风格；修改正文前先核对时间线与人物设定；禁止改动受保护原稿段落。"
    ></textarea>
  </label>
  <button class="primary" :disabled="!info.default" @click="routing">
    保存分配
  </button>
</template>
