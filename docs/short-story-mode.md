# 短篇小说模式设计

## 目标

创建作品时可选「短篇」。短篇全篇只有一章，不使用章纲。作者先设计事件线，再选择事件线中的若干事件，由 AI 把这些事件写成正文，追加到唯一一章的末尾。已写事件通过段落绑定写入时间线账本。

术语：

- 事件线：计划中的事件列表（做什么、谁、何时、何地、起什么作用）。代替章纲。
- 时间线：已有的结构化账本（`ChapterTimeline`），记录已写正文里实际发生的事件及其段落绑定。
- 已写事件：状态为 `written` 的事件，对应正文里的一段或几段。

## 数据模型（无需数据库迁移）

- `Project.info["mode"]`：`"novel"`（缺省）或 `"short"`。创建后不可更改。
- 短篇作品的唯一章节条目（`Entry.kind == "chapter"`）：
  - `meta["events"]`：事件列表，是事件线的唯一数据源。
  - `content`：由 `meta["events"]` 渲染出的文本，作为章纲供现有上下文、检索、Agent 读取。禁止直接写入，只能经事件线接口更新。
  - `body` / `rich`：正文，与长篇一致。

事件对象：

```json
{
  "id": "8 位十六进制，服务端生成，创建后不变",
  "title": "必填，≤80 字",
  "summary": "事件经过，≤1000 字",
  "time": "故事内时间，自由文本，可空",
  "location": "地点，可空",
  "characters": ["人物名"],
  "beat": "叙事作用或冲突转折，可空",
  "target_words": 0,
  "status": "planned | written | stale",
  "paragraph_ids": ["正文段落 ID，written 时非空"]
}
```

约束：事件数量 1～80；`id` 唯一；`status` 与 `paragraph_ids` 只能由服务端写入，客户端提交的值被忽略，按 `id` 从现有事件继承。

不变量：`written` 事件始终构成事件线的前缀（`written` 在前，`planned` 在后）。`stale` 表示已写事件的标题或摘要在写成后被作者改过，仍按已写处理，只用于提示。

## 流程

1. 创建短篇：`POST /projects`，`info.mode="short"`。服务端建总纲和一个章节，章节标题等于书名，`meta={"events": []}`。
2. 设计事件线：
   - 手动：`PUT /projects/{pid}/short/events`。
   - AI：`POST /generations`，`kind="event_line"`，生成待审草稿，采纳后写入。
3. 写作：选择事件线中从第一个未写事件起、连续的 N 个事件，`POST /generations`，`kind="write_events"`，`events=[事件id…]`。得到正文草稿，采纳后追加到正文末尾。
4. 采纳写作草稿时，服务端在同一事务里：追加正文、给新增段落绑定事件、把这些事件置为 `written`、重建章节时间线账本、刷新章纲文本。
5. 后续修改正文使用现有功能（选区编辑、审校、修复）。事件线只负责推进和约束。

## 后端接口

新增模块 `backend/app/short.py`，在 `main.py` 中挂到 `/api/v1`，必须在 `library` 路由之前注册，避免被 `/projects/{pid}/{group}` 吞掉。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/projects/{pid}/short/state` | 返回 `{chapter_id, rev, events, next_index, written, total, words}`。`next_index` 为第一个未写事件的 0 起下标，全部写完时等于 `total`。非短篇作品返回 422。 |
| PUT | `/projects/{pid}/short/events` | 请求 `{rev, events}`，`rev` 为章节当前 `rev`，不匹配返回 409。整体替换事件线。规则见下。返回与 `state` 相同。 |

`PUT` 的替换规则：

- 提交的事件按 `id` 匹配现有事件。无 `id` 或 `id` 不存在视为新事件，服务端生成 `id`，状态 `planned`。
- 现有 `written` 事件必须全部出现在提交列表中，且保持原相对顺序，且位于所有 `planned` 事件之前，否则 422「已写事件不能删除或后移」。
- `written` 事件的 `title` 或 `summary` 被改动则状态变为 `stale`（仍视为已写）。
- 写入走 `library.edit`，以便产生历史版本、全文检索与失效处理。

## 生成管线集成

`Generation` 新增字段 `events: list[str] = []`。新增两个任务类型：

### `event_line`（设计事件线）

- `plan()`：要求短篇作品；`target` 必须是该章节；`copies == 1`；不允许 `batch/selection/document/chunks`。单步，类别路由用 `story`（与总纲同一模型路由）。
- 提示词：沿用 `build()` 的作品信息、总纲、资料、风格块。动态部分提供「已写事件（不可改动，仅供衔接）」「当前未写事件」「作者要求」「目标字数」。规则：只输出从第 W+1 个事件开始的后续事件（W 为已写事件数）；W 为 0 时输出完整事件线；事件 5～20 个，除非作者要求另有数量；每个事件含 `title/summary/time/location/characters/beat/target_words`。
- 结构化输出 `EventLinePlan`：`{"events":[{...}]}`，至少 1 项。
- `scheduler.finish`：生成一条 `Draft`，`kind="event_line"`，`content` 为渲染文本，`meta["events"]` 为规范化后的事件（无 `id`）。
- 采纳（`tasks.accept`）：`events = 现有 written 前缀 + 草稿事件`，经与 `PUT` 相同的规范化后写入。草稿 `stale` 时遵循现有「前文已变化」规则。`mode="discard"` 走现有丢弃分支。

### `write_events`（按事件写作）

- `plan()`：要求短篇作品；`target` 必须是该章节且未锁定；`events` 非空、无重复、属于事件线、在事件线中连续、且第一个就是第一个未写事件；`copies == 1`；不允许 `batch/selection/document/chunks`。单步，不追加 `summary`/`review` 步骤。属于 `PROSE`，类别路由 `write`。
- 提示词：在 `build()` 中新增 `kind == "write_events"` 分支，放在 `PROSE - {"write"}` 分支之前。材料依次包含：
  1. 完整事件线，标注 `[已写]`、`[本次]`、`[待写]`。
  2. 已写时间线账本（来自 `ledger_for_prompt`，含当前章）。
  3. 已有正文：全文不超过预算时给全文；超过时只给末尾 3000 字，并说明前文由事件线与账本概括。预算取 `cfg["context"] - cfg["max_tokens"]` 的一半。
  4. 本次要写的事件，编号 1..N，含全部字段与 `target_words`。
  5. 输出规则：只输出新增正文；每个事件的正文前单独一行写 `【事件k】`（k 为本次编号）；事件之间自然衔接；不要重复已有内容，不要输出标题或说明；不要为交代时间而刻意报时。
- `scheduler.finish`：用 `short.split_segments(text, event_ids)` 解析标记。生成一条 `Draft`，`kind="write_events"`，`content` 为去掉标记后的正文（段落以换行分隔），`meta` 含：
  - `events`：本次事件 id 列表；
  - `start`：第一个事件在事件线中的下标；
  - `segments`：`[{"event_id": "...", "paragraphs": n}]`，各段落数之和等于 `content` 的非空段落数。
  - 标记缺失或不匹配时：所有事件共享全部段落，即每个事件对应 `paragraphs = 全部段落数`，并在 `meta["segments_fallback"] = true`。
- 采纳（`tasks.accept`，新增分支，放在 `story` 分支之后）：
  1. 校验章节 `rev` 与草稿一致（草稿 `stale` 时遵循现有规则）。
  2. 校验当前第一个未写事件的下标等于 `meta["start"]`，否则 409「事件线已变化，请重新生成」。
  3. 文本取 `a.text`（作者改过则用改后文本）否则 `d.content`。作者改过文本时，不使用 `meta["segments"]`，所有事件共享全部新增段落。
  4. `body = 原正文 + ("\n" if 原正文 else "") + 文本`，用 `library.edit` 写入（`checkpoint=True`，`invalidate_timelines="none"`）。
  5. 通过 `extract_paragraphs` 取新增段落的 ID（原段落数之后的部分），按 `segments` 切分后写入对应事件的 `paragraph_ids`，状态置 `written`。
  6. 用 `save_chapter_timeline` 重建时间线：每个 `written` 事件一条，字段 `order/time/location/characters/event(标题＋摘要)/paragraph_ids/confidence="explicit"`。
  7. 重新渲染章纲 `content` 并写回 `meta["events"]`，与第 4 步的正文写入合并为一次 `library.edit` 最佳；若无法合并，先写正文再写事件，二者在同一事务内。
  8. 草稿置 `accepted`。
- `a.mode` 对该类型只接受 `append`（缺省视为 `append`），其他值返回 422。

### 短篇作品中被禁用的现有任务

`plan()` 对短篇作品拒绝：`write`、`revise`、`split_outline`、`extract`、`extract_timeline`、`ai_split`、`expand`（目标是章节时）、`timeline`。提示信息：「短篇模式请使用事件线与按事件写作」。`review`、`repair`、`edit_selection`、`style`、`character`、`story`、`chat` 保持可用。

## 结构限制

短篇作品中：

- `library.create_entry` 拒绝 `chapter/volume/branch/scene`，422「短篇模式全篇只有一章」。
- 创建分支的接口同样拒绝。
- `remove_entry` 拒绝删除唯一章节。
- `library.edit` 拒绝直接修改章节 `content`，提示「短篇的章纲由事件线生成」；`short.py` 内部写入除外（通过 `edit` 的新增关键字参数放行）。
- `update_book` 拒绝修改 `info.mode`。
- 文档导入、合并为章节的入口拒绝短篇作品。
- Agent 工具里创建章节、创建分支的路径必须经过同一检查；直接 `Entry(...)` 构造的路径要补检查。

## Agent 工具

- 新增只读工具 `read_event_line`：返回事件列表、`next_index`、章节 ID 与 `rev`。
- 新增写工具 `update_event_line`：参数 `events`（整体替换，规则同 `PUT`）。需要先读取（沿用 `read_tracker` 的指纹检查，`read_event_line` 也要登记章节指纹）。要有预览处理器，预览展示新增、修改、删除的事件。
- 系统提示词增加一条：短篇作品用事件线推进，章纲由事件线生成，不要直接编辑章纲；正文用 `edit_entry_text` / `write_entry`，但事件的写作推进走「按事件写作」任务。
- `write_entry` / `edit_entry_text` 对短篇章节正文的修改不改变事件状态。

## 前端

- 新建作品对话框：新增「作品形式」单选，`长篇（多章）`/`短篇（单章·事件线）`，写入 `info.mode`。选「短篇」时隐藏目标字数以外与章节有关的字段（`goal` 保留）。
- `store.ts`：暴露 `isShort`（`book.info.mode === "short"`）、`shortState`、`loadShort()`、`saveEvents()`、`runEventLine(instruction)`、`runWriteEvents(ids, instruction)`。
- 新组件 `ShortPanel.vue`：
  - 事件列表：每项显示序号、状态标签（待写/已写/需复核）、标题、摘要、时间、地点、人物；待写事件可编辑、上移/下移、删除；可新增。已写事件只可编辑文本，不可删除、不可移出前缀。
  - 工具栏：「AI 设计事件线」（可填要求）、「写作选中事件」（复选框只允许从第一个未写事件起的连续范围，选择后显示「将写 N 个事件」）、「全部写完」不提供。
  - 草稿区：列出 `kind` 为 `event_line` 与 `write_events` 且 `pending` 的草稿，显示内容，提供「采纳」「放弃」，调用 `/drafts/{id}/accept`（`write_events` 传 `mode="append"`）。
  - 任务进度沿用现有任务状态。
- 短篇作品界面：目录只显示总纲、唯一章节和资料；隐藏「新增章节/卷/分支」「拆分大纲」「批量连写」「章纲编辑区」，章节页用 `ShortPanel` 代替章纲区。
- 纯函数放 `frontend/src/shortStory.ts`：`nextIndex(events)`、`selectableRange(events, selectedIds)`、`statusLabel(status)`、`reorder(events, from, to)`，配 `shortStory.test.ts`。

## 测试要求

后端（`backend/tests/test_short_story.py` 及相关文件，沿用 `api` fixture 与 `monkeypatch.setattr(Provider, "stream", fake)` 的写法）：

1. 创建短篇：有总纲与一个章节，`info.mode == "short"`；非法 `mode` 返回 422；更新作品不能改 `mode`。
2. 结构限制：创建章节/卷/分支/场景、删除唯一章节、直接 PATCH 章节 `content` 全部被拒绝；长篇作品行为不变。
3. `PUT /short/events`：新增、改序、`rev` 冲突 409、已写事件不能删除或后移、标题长度与数量上限、客户端传入的 `status/paragraph_ids` 被忽略；章纲 `content` 同步更新。
4. `event_line` 任务：假模型返回事件 JSON，生成草稿，采纳后事件线写入；已有已写事件时前缀保留。
5. `write_events` 任务：校验 `events` 必须从第一个未写事件起连续；假模型返回带 `【事件k】` 标记的文本；采纳后正文追加、事件置 `written`、`paragraph_ids` 对应新增段落、时间线账本含对应事件；标记缺失时走回退；作者改过文本时走回退；采纳时事件线已变化返回 409。
6. 禁用任务：短篇作品上 `write/revise/split_outline` 返回 422。
7. 提示词：`build()` 对 `write_events` 生成的提示包含事件线标注、`【事件1】` 输出规则、已有正文（超预算时只含末尾）。
8. Agent：`read_event_line`、`update_event_line` 的预览与执行、先读后改约束；短篇下 `create_entry(kind="chapter")` 被拒绝。
9. 回归：`backend` 全量 `pytest -q` 必须通过（当前基线 182 项）。

前端：`npm.cmd run build`（含 `vue-tsc`）和 `npm.cmd test` 通过；`shortStory.test.ts` 覆盖纯函数。

## 范围外

- 不做事件线的多候选对比（`copies > 1`）。
- 不做事件的插入式写作（只能从第一个未写事件起顺序追加）。
- 不做长篇与短篇之间的转换。
- 不改现有长篇流程。
