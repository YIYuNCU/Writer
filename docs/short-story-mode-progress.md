# 短篇小说模式：实现与验收总结

设计见 `docs/short-story-mode.md`。截至本次验收，短篇小说模式后端、生成管线、Agent 工具、前端界面与自动化测试均已实现并完成独立验收，无阻塞剩余项。

## 验收结果

- 后端全量测试：`cd backend; .\.venv\Scripts\python.exe -m pytest -q` → **201 passed, 1 warning**（含 `tests/test_short_story.py` 19 项专项测试与回归测试）。
- 后端静态检查：`cd backend; .\.venv\Scripts\ruff.exe check app tests --select F,E9` → **All checks passed!**
- 前端构建：`cd frontend; npm.cmd run build`（含 `vue-tsc --noEmit` 与 `vite build`）→ **通过**。
- 前端单元测试：`cd frontend; npm.cmd test` → **7 test files / 39 passed**（含 `src/shortStory.test.ts`）。
- 前端 Playwright E2E：`cd frontend; npm.cmd run e2e` → **12 passed**（含 `e2e/short-story.spec.ts`、`e2e/workbench.spec.ts`、`e2e/agent.spec.ts`、`e2e/project-assist.spec.ts`）。

## 已完成模块

### 1. 数据模型、接口与结构限制（后端）

- `backend/app/short.py`：实现 `is_short`、`get_events`、`normalize_events`、`render_event_line`、`next_index`、`check_run`、`split_segments`、`short_chapter`、`save_events`、`state_view`、`accept_event_line`、`accept_write_events`，以及 `GET /projects/{pid}/short/state` 与 `PUT /projects/{pid}/short/events`。
- `backend/app/main.py`：已将 `short` 路由注册在 `library` 之前，避免被 `/projects/{pid}/{group}` 通配路由吞掉。
- `backend/app/library.py`：
  - `create_book` 支持 `info.mode`（`None`/`novel`/`short`，非法值 422）；短篇创建总纲与标题等于书名、`meta={"events": []}` 的唯一章节。
  - `update_book` 禁止创建后切换 `info.mode`（422）。
  - `create_entry` 拒绝短篇新建 `chapter/volume/branch/scene`；`create_branch` 拒绝短篇建分支；`remove_entry` 拒绝删除唯一章节。
  - `edit` 默认拒绝直接修改短篇章节 `content` 及通过 `PATCH` 篡改短篇章节 `meta["events"]`，仅 `short.py` 内部通过 `allow_short_content=True` 放行。
- `backend/app/documents.py`：导入文档与合并文档为章节入口均拒绝短篇作品（422）。
- `backend/app/timeline.py`：修复 `sync_project_world_timeline` 缺少 `sync_entry_fts` 导入。

### 2. 生成管线与任务采纳（后端）

- `backend/app/context.py`：
  - `Generation` 新增 `events: list[str] = []`；新增结构化模型 `EventDraft` / `EventLinePlan` 并登记到 `STRUCTURED["event_line"]` 与 `SHAPES`。
  - `DESCRIPTIONS`、`GROUP["event_line"] = "story"`、`PROSE`（含 `write_events`）接入完成。
  - `plan()` 校验短篇禁用任务（`write/revise/split_outline/extract/extract_timeline/ai_split/timeline` 以及章节目标上的 `expand` 返回 422）、非短篇禁用 `event_line/write_events`、以及 `write_events` 的未锁定与连续未写事件校验。
  - `build()` 实现 `event_line`（优先读取 `book.info["goal"]`，回退 `words`/3000）与 `write_events`（完整事件线标注 `[已写]/[本次]/[待写]`、时间线账本、按预算提供全文或末尾 3000 字、`【事件k】` 标记规则）提示词拼装。
- `backend/app/scheduler.py`：`finish()` 接入 `event_line` 与 `write_events` 草稿生成，调用 `short.split_segments` 解析段落切分与回退标记。
- `backend/app/tasks.py`：`accept()` 接入 `event_line` 与 `write_events` 采纳分支；`write_events` 缺省 `mode` 自动视为 `"append"`，显式传入非 `"append"`（除 `"discard"`）返回 422；采纳后同一事务内追加正文、绑定新增段落 ID、推进事件为 `written`、重建章节时间线账本并刷新章纲 `content`。

### 3. Agent 工具与提示词（后端）

- `backend/app/agent/tools/read_tools.py`：新增只读工具 `read_event_line`，返回事件列表、`next_index`、章节 ID、`rev` 并登记章节指纹到 `ctx.read_tracker`。
- `backend/app/agent/tools/edit_tools.py`：新增写工具 `update_event_line` 及预览处理器 `update_event_line_preview`（展示新增/修改/删除事件），执行先读后改与事件线规范化校验；`create_entry` 走 `library.create_entry` 受短篇结构限制约束。
- `backend/app/agent/tools/structure_tools.py`：`create_branch` 走 `library.create_branch`；本次验收补齐 `update_project` 禁止修改 `info.mode` 与 `delete_entry` / `delete_entry_preview` 禁止删除短篇唯一章节。
- `backend/app/agent/prompts.py` 与 `compact.py`：系统提示词已说明短篇事件线推进规则，压缩策略已纳入 `update_event_line`。

### 4. 前端界面与测试

- `frontend/src/shortStory.ts` 与 `shortStory.test.ts`：纯函数 `isWrittenEvent`、`nextIndex`、`selectableRange`、`toggleSelect`、`statusLabel`、`reorder`、`emptyEvent` 及单元测试。
- `frontend/src/ShortPanel.vue`：短篇事件线管理、顺序/内容编辑、连续未写事件勾选（显示「将写 N 个事件」）、AI 设计事件线与按事件写作触发、草稿采纳/放弃、409 冲突刷新。
- `frontend/src/store.ts`、`App.vue`、`Editor.vue`、`Copilot.vue`、`Dialogs.vue`：
  - 新建作品支持「作品形式」单选（长篇/短篇），短篇隐藏 `number`/`words` 保留 `goal`。
  - 短篇下隐藏新建章节/卷/分支、拆分大纲、批量写作及禁用创作入口，章节页使用 `ShortPanel` 替代章纲编辑区；长篇界面与回归测试保持不变。
- `frontend/e2e/short-story.spec.ts`：覆盖短篇面板、连续勾选、保存事件线、草稿采纳/放弃、短篇入口隔离及新建短篇表单。

## 本次验收期间的定点修正

1. `backend/app/agent/tools/structure_tools.py`：阻止 Agent 通过 `update_project` 修改或清空 `info.mode`，阻止 `delete_entry` / `delete_entry_preview` 删除短篇唯一章节。
2. `backend/app/agent/tools/edit_tools.py`：`_prepare_event_line` 增加空数组校验，使 `update_event_line_preview` 与执行阶段对空事件线报错保持一致。
3. `backend/app/context.py`：`event_line` 提示词的目标字数优先取 `book.info.get("goal")`，回退 `words` 与 `3000`，与前端新建短篇保留「预计总字数（`goal`）」一致。
4. `frontend/src/Dialogs.vue`：在通用草稿弹窗采纳已过期（`stale`）的短篇草稿时带上 `reviewed: true`。
5. `backend/tests/test_short_story.py`：新增 `test_short_agent_structure_guards_and_event_line_goal` 回归测试覆盖上述后端修正。

## 与设计文档的细微偏差与已知限制

- 放行参数命名：`library.edit` 的内部放行参数名为 `allow_short_content`（设计文档曾写作 `via_events`），行为一致。
- `update_book` 缺省 `mode`：请求 `info` 中未携带 `mode` 时会被视为 `"novel"`，对短篇作品会触发 422 保护；前端保存作品信息（`Dialogs.vue` / `Settings.vue` / `AgentPanel.vue`）均完整克隆并保留 `book.info.mode`。
- 审校/选区/对话草稿弹窗的「另建章节」按钮：在 `Dialogs.vue` 中未按 `isShort` 隐藏，但点击后后端 `library.create_entry` 会以 422 拒绝，不会破坏单章不变量。
- 短篇 `ShortPanel.vue` 内的待处理草稿采纳按钮在草稿标为 `stale` 时仅展示提示、不带 `reviewed` 复选框（需在任务中心弹窗勾选「已复核前文变化」后采纳，或重新生成）。
- E2E 测试范围：`frontend/e2e/short-story.spec.ts` 使用 Playwright `page.route` 拦截模拟 `/api/v1/**` 响应验证前端交互；前后端联合真库与真实模型流式联调（不含外部 API Key）目前由后端 `TestClient` + 假模型测试覆盖，未在真实浏览器直连真实后端库跑短篇全流程。
