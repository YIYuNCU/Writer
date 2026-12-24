import { test, expect } from "@playwright/test";
import { createServer } from "node:http";
import { once } from "node:events";

type ToolCall = {
  id?: string;
  type?: string;
  name?: string;
  function?: { name?: string; arguments?: string };
};

type ChatMessage = {
  role: string;
  content?: string | null;
  tool_calls?: ToolCall[];
  tool_call_id?: string;
  name?: string;
};

type ChatRequest = {
  model?: string;
  messages: ChatMessage[];
  tools?: { type?: string; function?: { name?: string } }[];
  stream?: boolean;
};

const RULES =
  "E2E-AGENT-RULE：保持冷峻克制的叙事风格，禁止使用网络流行语。";
const ORIGINAL_BODY =
  "雾从港口漫上来。\n林深提着一盏旧灯，沿着石阶走向灯塔。\n灯塔的门虚掩着，门缝里透出一线暖光。";
const ASK_BODY =
  "雾从港口漫上来。\n林深提着一盏旧灯，沿着石阶走向灯塔。\n灯塔的铁门半掩着，门缝里透出一线暖光。";
const PLAN_BODY =
  "雾从港口漫上来。\n林深提着一盏旧灯，沿着潮湿的石阶走向灯塔。\n灯塔的门虚掩着，门缝里透出一线暖光。";
const ASK_PROMPT = "请按审阅模式把本章正文里的「门虚掩着」改成「铁门半掩着」";
const PLAN_PROMPT = "请规划一次正文修改：把本章正文里的「石阶」改成「潮湿的石阶」";
const APPROVE_PROMPT = "已批准上述计划，请按计划开始执行";

function lastUserText(messages: ChatMessage[]): string {
  for (let i = messages.length - 1; i >= 0; i--) {
    if (messages[i].role === "user") return String(messages[i].content || "");
  }
  return "";
}

function callNamesAfterLastUser(messages: ChatMessage[]): string[] {
  let index = -1;
  for (let i = messages.length - 1; i >= 0; i--) {
    if (messages[i].role === "user") {
      index = i;
      break;
    }
  }
  const after = messages.slice(index + 1);
  const names: string[] = [];
  for (const message of after) {
    if (message.role !== "assistant") continue;
    for (const call of message.tool_calls || []) {
      const name = call.function?.name || call.name || "";
      if (name) names.push(name);
    }
  }
  return names;
}

function sse(res: any, chunks: unknown[]) {
  res.writeHead(200, {
    "Content-Type": "text/event-stream",
    "Cache-Control": "no-cache",
    Connection: "keep-alive",
  });
  for (const chunk of chunks) {
    res.write("data: " + JSON.stringify(chunk) + "\n\n");
  }
  res.end("data: [DONE]\n\n");
}

function reasoningChunk(text: string) {
  return { choices: [{ delta: { reasoning_content: text } }] };
}

function contentChunk(text: string) {
  return { choices: [{ delta: { content: text } }] };
}

function toolCallChunks(id: string, name: string, args: Record<string, unknown>) {
  const raw = JSON.stringify(args);
  const half = Math.ceil(raw.length / 2);
  return [
    reasoningChunk(`准备调用 ${name}。`),
    {
      choices: [
        {
          delta: {
            tool_calls: [
              {
                index: 0,
                id,
                type: "function",
                function: { name, arguments: raw.slice(0, half) },
              },
            ],
          },
        },
      ],
    },
    {
      choices: [
        {
          delta: {
            tool_calls: [
              { index: 0, function: { arguments: raw.slice(half) } },
            ],
          },
        },
      ],
    },
    {
      choices: [{ delta: {}, finish_reason: "tool_calls" }],
      usage: {
        prompt_tokens: 100,
        completion_tokens: 20,
        total_tokens: 120,
        prompt_tokens_details: { cached_tokens: 60 },
      },
    },
  ];
}

function finalChunks(text: string) {
  const half = Math.ceil(text.length / 2);
  return [
    reasoningChunk("核对工具结果并整理最终回复。"),
    contentChunk(text.slice(0, half)),
    {
      choices: [
        { delta: { content: text.slice(half) }, finish_reason: "stop" },
      ],
      usage: {
        prompt_tokens: 120,
        completion_tokens: 30,
        total_tokens: 150,
        prompt_tokens_details: { cached_tokens: 90 },
      },
    },
  ];
}

test("agent ask diff/approve, rewind, plan and auto execution", async ({
  page,
  request,
}) => {
  test.setTimeout(90000);
  const pageErrors: string[] = [];
  page.on("pageerror", (error) => {
    pageErrors.push(error.message);
    console.log(error);
  });
  page.on("console", (message) => {
    if (message.type() === "error") console.log(message.text());
  });

  const chatRequests: ChatRequest[] = [];
  const unexpectedPrompts: string[] = [];
  let chapterId = "";

  const server = createServer((req, res) => {
    const url = req.url || "";
    if (req.method === "GET" && url.startsWith("/v1/models")) {
      req.resume();
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ data: [{ id: "mock-agent" }] }));
      return;
    }
    if (req.method === "POST" && url === "/v1/chat/completions") {
      let raw = "";
      req.setEncoding("utf8");
      req.on("data", (chunk) => (raw += chunk));
      req.on("end", () => {
        let body: ChatRequest;
        try {
          body = JSON.parse(raw);
        } catch {
          res.writeHead(400, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ error: "invalid json" }));
          return;
        }
        chatRequests.push(body);
        const messages = body.messages || [];
        const prompt = lastUserText(messages);
        const names = callNamesAfterLastUser(messages);

        if (prompt.includes(APPROVE_PROMPT)) {
          if (!names.includes("read_entry")) {
            sse(
              res,
              toolCallChunks("call_plan_read", "read_entry", {
                entry_id: chapterId,
                field: "body",
              }),
            );
            return;
          }
          if (!names.includes("edit_entry_text")) {
            sse(
              res,
              toolCallChunks("call_plan_edit", "edit_entry_text", {
                entry_id: chapterId,
                field: "body",
                old_text: "沿着石阶走向灯塔",
                new_text: "沿着潮湿的石阶走向灯塔",
                reason: "补充雨后石阶潮湿的环境细节",
              }),
            );
            return;
          }
          sse(
            res,
            finalChunks(
              "已按计划完成自动修改：正文中的「石阶」已改为「潮湿的石阶」。",
            ),
          );
          return;
        }

        if (prompt.includes(PLAN_PROMPT)) {
          sse(
            res,
            toolCallChunks("call_submit_plan", "submit_plan", {
              summary: "润色第一章环境描写并补充潮湿石阶的细节",
              steps: [
                "读取第一章正文，确认当前语句",
                "将「沿着石阶走向灯塔」精确改为「沿着潮湿的石阶走向灯塔」",
                "复查修改后的正文与字数",
              ],
              target_entry_ids: [chapterId],
            }),
          );
          return;
        }

        if (prompt.includes(ASK_PROMPT)) {
          if (!names.includes("read_entry")) {
            sse(
              res,
              toolCallChunks("call_ask_read", "read_entry", {
                entry_id: chapterId,
                field: "body",
              }),
            );
            return;
          }
          if (!names.includes("edit_entry_text")) {
            sse(
              res,
              toolCallChunks("call_ask_edit", "edit_entry_text", {
                entry_id: chapterId,
                field: "body",
                old_text: "灯塔的门虚掩着",
                new_text: "灯塔的铁门半掩着",
                reason: "强化灯塔铁门的质感",
              }),
            );
            return;
          }
          sse(
            res,
            finalChunks(
              "已完成修改：已将「灯塔的门虚掩着」改为「灯塔的铁门半掩着」，请核对。",
            ),
          );
          return;
        }

        unexpectedPrompts.push(prompt);
        sse(res, finalChunks("未预期请求"));
      });
      return;
    }
    req.resume();
    res.writeHead(404, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ detail: "not found" }));
  });

  let createdBookId = "";
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  try {
    const port = (server.address() as { port: number }).port;

    // 1. 打开工作台，在设置页通过真实页面配置本地模拟模型服务。
    await page.goto("/");
    const editor = page.locator(".tiptap");
    await expect(editor).toContainText("林深");

    await page.getByTitle("设置", { exact: true }).click();
    const settings = page.getByRole("dialog", { name: "设置" });
    await expect(settings).toBeVisible();
    await settings.getByLabel("服务名称", { exact: true }).fill("Agent E2E");
    await settings
      .locator("select")
      .filter({ has: page.locator('option[value="compatible"]') })
      .selectOption("compatible");
    await settings
      .getByLabel("API 地址", { exact: true })
      .fill(`http://127.0.0.1:${port}/v1`);
    await settings.getByLabel("模型名称", { exact: true }).fill("mock-agent");
    await settings.getByText("生成参数", { exact: true }).click();
    const nativeTools = settings
      .locator("label.tick", { hasText: "支持原生工具调用" })
      .locator("input");
    await nativeTools.uncheck();
    await expect(nativeTools).not.toBeChecked();
    await nativeTools.check();
    await expect(nativeTools).toBeChecked();
    await settings.getByText("保存服务", { exact: true }).click();
    await expect(page.getByText("模型配置已保存")).toBeVisible();
    await settings.getByText("保存分配", { exact: true }).waitFor();
    await page.keyboard.press("Escape");
    await expect(settings).not.toBeVisible();

    const profiles = await (await request.get("/api/v1/llm/profiles")).json();
    const profile = profiles.find(
      (item: any) => item.settings?.name === "Agent E2E",
    );
    expect(profile).toBeTruthy();
    expect(profile.settings.protocol).toBe("compatible");
    expect(profile.settings.model).toBe("mock-agent");
    expect(profile.settings.native_tools).toBe(true);

    const book = await (
      await request.post("/api/v1/projects", {
        data: { title: "Agent E2E 作品", info: { default: profile.id } },
      })
    ).json();
    createdBookId = book.id;
    const workspace = await (
      await request.get(`/api/v1/projects/${book.id}`)
    ).json();
    const chapter = workspace.entries.find((e: any) => e.kind === "chapter");
    chapterId = chapter.id;
    await request.patch(`/api/v1/entries/${chapter.id}`, {
      data: { rev: chapter.rev, title: "第一章 雾港来客", body: ORIGINAL_BODY },
    });

    await page.goto(`/?e2e=1#/${book.id}/${chapter.id}`);
    await expect(editor).toContainText("雾从港口漫上来");
    await expect(editor).toContainText("门虚掩着");

    // 切换到右侧栏 Agent Tab。
    await page
      .locator(".assist .tabs")
      .getByText("Agent", { exact: true })
      .click();
    await expect(page.locator(".agent-panel")).toBeVisible();

    // 验证 Agent 侧边栏可放大到中间区域并还原。
    const assistPane = page.locator("aside.assist");
    const mainPane = page.locator("main");
    const narrowWidth = (await assistPane.boundingBox())?.width ?? 0;
    expect(narrowWidth).toBeGreaterThan(250);
    await page.getByRole("button", { name: "放大到中间区域" }).click();
    await expect(assistPane).toHaveClass(/agent-expanded/);
    await expect(mainPane).toBeHidden();
    const expandedWidth = (await assistPane.boundingBox())?.width ?? 0;
    expect(expandedWidth).toBeGreaterThan(narrowWidth * 1.5);
    await page.getByRole("button", { name: "还原到侧边栏" }).click();
    await expect(assistPane).not.toHaveClass(/agent-expanded/);
    await expect(mainPane).toBeVisible();

    // 配置 Agent 思考强度为「高」、模型上下文为 128K，确认统计栏与后续请求生效。
    const effortSelect = page.getByLabel("思考强度");
    await expect(effortSelect).toBeVisible();
    await effortSelect.selectOption("high");
    await expect(effortSelect).toHaveValue("high");

    const contextSelect = page.getByLabel("模型上下文");
    await expect(contextSelect).toBeVisible();
    await contextSelect.selectOption("131072");
    await expect(contextSelect).toHaveValue("131072");
    const contextStat = page.locator('.agent-stat[data-stat="context"]');
    await expect(contextStat).toContainText("131k");
    await expect(contextStat).toHaveAttribute("title", /自动压缩线 80%/);

    // 打开作品创作规则配置，保存并验证持久化。
    await page.locator(".agent-panel").getByTitle("作品创作规则").click();
    const rulesDialog = page
      .getByRole("dialog")
      .filter({ hasText: "作品创作规则" });
    await expect(rulesDialog).toBeVisible();
    await rulesDialog.locator("textarea").fill(RULES);
    await rulesDialog.getByRole("button", { name: /保存规则/ }).click();
    await expect(page.getByText("创作规则已保存")).toBeVisible();

    let persisted = await (
      await request.get(`/api/v1/projects/${book.id}`)
    ).json();
    expect(persisted.book?.info?.agent_rules ?? persisted.info?.agent_rules).toBe(
      RULES,
    );

    await page.reload();
    await expect(editor).toContainText("雾从港口漫上来");
    await page
      .locator(".assist .tabs")
      .getByText("Agent", { exact: true })
      .click();
    await page.locator(".agent-panel").getByTitle("作品创作规则").click();
    const rulesDialogReloaded = page
      .getByRole("dialog")
      .filter({ hasText: "作品创作规则" });
    await expect(rulesDialogReloaded.locator("textarea")).toHaveValue(RULES);
    await rulesDialogReloaded.getByRole("button", { name: "取消" }).click();

    const decideRequests: string[] = [];
    page.on("request", (req) => {
      if (
        req.method() === "POST" &&
        req.url().includes("/agent/approvals/") &&
        req.url().endsWith("/decide")
      ) {
        decideRequests.push(req.url());
      }
    });

    // 2. 闭环 1：ask 模式 Diff 审阅 + 批准写入 + 编辑器实时刷新。
    const askMode = page
      .locator(".agent-modes")
      .getByRole("button", { name: "审阅 (Ask)", exact: true });
    await expect(askMode).toHaveAttribute("aria-pressed", "true");
    const agentInput = page.getByLabel("Agent 指令");
    await agentInput.fill(ASK_PROMPT);
    await page.locator(".agent-send").click();

    const diffCard = page.locator(".agent-diff-card");
    await expect(diffCard).toBeVisible({ timeout: 10000 });
    await expect(diffCard).toHaveAttribute("data-tool", "edit_entry_text");
    await expect(diffCard.locator(".agent-diff-badge")).toContainText("精确改写");
    await expect(diffCard.locator(".agent-diff-target")).toContainText(
      "第一章 雾港来客",
    );
    await expect(diffCard.locator(".agent-diff-status")).toContainText("待审批");
    await expect(diffCard.locator(".agent-diff-reason")).toContainText(
      "强化灯塔铁门的质感",
    );
    const changedRow = diffCard.locator(".agent-diff .diff-row.change").first();
    await expect(changedRow.locator(".left")).toContainText("门虚掩着");
    await expect(changedRow.locator(".right")).toContainText("铁门半掩着");
    const leftBackground = await changedRow
      .locator(".left")
      .evaluate((el) => getComputedStyle(el).backgroundColor);
    const rightBackground = await changedRow
      .locator(".right")
      .evaluate((el) => getComputedStyle(el).backgroundColor);
    expect(leftBackground).toBe("rgb(248, 215, 208)");
    expect(rightBackground).toBe("rgb(216, 240, 226)");
    await expect(diffCard.getByRole("button", { name: /允许修改/ })).toBeVisible();

    // 审批前编辑器与服务端正文都还没有改动。
    await expect(editor).toContainText("门虚掩着");
    await expect(editor).not.toContainText("铁门半掩着");
    let entry = await (
      await request.get(`/api/v1/entries/${chapter.id}`)
    ).json();
    expect(entry.body).toBe(ORIGINAL_BODY);

    // 检查系统提示已注入作品规则、工具已通过 native_tools 下发、思考强度已透传。
    const firstAskRequest = chatRequests.find((item) =>
      lastUserText(item.messages || []).includes(ASK_PROMPT),
    );
    expect(firstAskRequest).toBeTruthy();
    expect((firstAskRequest as Record<string, unknown>).reasoning_effort).toBe("high");
    const firstAskSystem = String(
      (firstAskRequest?.messages || []).find((m) => m.role === "system")
        ?.content || "",
    );
    expect(firstAskSystem).toContain(RULES);
    const askToolNames = (firstAskRequest?.tools || [])
      .map((t) => t.function?.name || "")
      .filter(Boolean);
    expect(askToolNames).toEqual(
      expect.arrayContaining(["read_entry", "edit_entry_text"]),
    );
    expect(askToolNames).not.toContain("submit_plan");
    expect(firstAskSystem).toContain("ask（确认模式）");

    await diffCard.getByRole("button", { name: /允许修改/ }).click();
    await expect(diffCard).toHaveCount(0);

    await expect
      .poll(
        async () => {
          const current = await (
            await request.get(`/api/v1/entries/${chapter.id}`)
          ).json();
          return current.body;
        },
        { timeout: 10000 },
      )
      .toBe(ASK_BODY);
    await expect(
      page.locator(".agent-bubble.assistant").filter({
        hasText: "已完成修改：已将「灯塔的门虚掩着」",
      }),
    ).toBeVisible({ timeout: 10000 });
    await expect(page.locator(".agent-rewind").first()).toBeVisible();
    await expect(page.locator(".agent-send")).toBeVisible({ timeout: 10000 });
    await expect(page.locator(".agent-reasoning").first()).toBeVisible();
    // 预期编辑器正文实时热更新（当前实现若未刷新编辑器，这里会稳定失败）。
    await expect
      .soft(editor, "批准写入后编辑器正文应实时刷新为新文本")
      .toContainText("铁门半掩着", { timeout: 4000 });

    const checkpointCount = await page.locator(".agent-rewind").count();
    await expect(checkpointCount, "每轮只应在末尾展示一个「回滚本轮」按钮").toBe(1);

    // 3. 闭环 2：一键 Rewind 回滚并确认。
    await page.locator(".agent-rewind").last().click();
    const confirmBox = page
      .locator(".el-message-box")
      .filter({ hasText: "回滚本轮修改" });
    await expect(confirmBox).toBeVisible();
    await expect(confirmBox).toContainText("确认将本轮修改的");
    await confirmBox.getByRole("button", { name: "确认回滚" }).click();
    await expect(page.getByText("已回滚本轮修改")).toBeVisible();
    await expect
      .poll(
        async () => {
          const current = await (
            await request.get(`/api/v1/entries/${chapter.id}`)
          ).json();
          return current.body;
        },
        { timeout: 10000 },
      )
      .toBe(ORIGINAL_BODY);
    await expect(page.locator(".agent-rewind")).toHaveCount(0);
    await expect
      .soft(editor, "回滚后编辑器正文应精确恢复为原始文本")
      .toContainText("门虚掩着", { timeout: 4000 });
    await expect
      .soft(editor, "回滚后编辑器正文不应残留已替换文本")
      .not.toContainText("铁门半掩着", { timeout: 4000 });

    // 4. 闭环 3：plan 模式规划 -> 批准并切 auto 自动执行。
    const planMode = page
      .locator(".agent-modes")
      .getByRole("button", { name: "规划 (Plan)", exact: true });
    await planMode.click();
    await expect(planMode).toHaveAttribute("aria-pressed", "true");

    await agentInput.fill(PLAN_PROMPT);
    await page.locator(".agent-send").click();

    const planCard = page.locator(".agent-plan");
    await expect(planCard).toBeVisible({ timeout: 10000 });
    await expect(planCard.locator(".agent-plan-head")).toContainText("执行计划");
    await expect(planCard.locator(".agent-plan-summary")).toContainText(
      "润色第一章环境描写并补充潮湿石阶的细节",
    );
    await expect(planCard.locator(".agent-plan-steps li")).toHaveCount(3);
    await expect(planCard.locator(".agent-plan-steps")).toContainText(
      "将「沿着石阶走向灯塔」精确改为「沿着潮湿的石阶走向灯塔」",
    );
    await expect(planCard.locator(".agent-plan-targets")).toContainText(
      "第一章 雾港来客",
    );
    await expect(
      planCard.getByRole("button", { name: /批准并自动执行 \(Auto\)/ }),
    ).toBeVisible();
    await expect(
      planCard.getByRole("button", { name: /批准并逐项审阅 \(Ask\)/ }),
    ).toBeVisible();

    const planRequest = chatRequests.find((item) =>
      lastUserText(item.messages || []).includes(PLAN_PROMPT),
    );
    expect(planRequest).toBeTruthy();
    const planToolNames = (planRequest?.tools || [])
      .map((t) => t.function?.name || "")
      .filter(Boolean);
    expect(planToolNames).toContain("submit_plan");
    expect(planToolNames).toContain("read_entry");
    expect(planToolNames).not.toContain("edit_entry_text");
    expect(planToolNames).not.toContain("write_entry");
    const planSystem = String(
      (planRequest?.messages || []).find((m) => m.role === "system")?.content ||
        "",
    );
    expect(planSystem).toContain("plan（规划模式）");

    // 审批前正文未改动。
    entry = await (
      await request.get(`/api/v1/entries/${chapter.id}`)
    ).json();
    expect(entry.body).toBe(ORIGINAL_BODY);

    await planCard
      .getByRole("button", { name: /批准并自动执行 \(Auto\)/ })
      .click();
    await expect(page.getByText("已批准计划，Agent 将自动执行")).toBeVisible();
    const autoMode = page
      .locator(".agent-modes")
      .getByRole("button", { name: "全自动 (Auto)", exact: true });
    await expect(autoMode).toHaveAttribute("aria-pressed", "true");

    await expect(
      page.locator(".agent-bubble.assistant").filter({
        hasText: "已按计划完成自动修改：正文中的「石阶」已改为「潮湿的石阶」。",
      }),
    ).toBeVisible({ timeout: 10000 });
    await expect
      .poll(
        async () => {
          const current = await (
            await request.get(`/api/v1/entries/${chapter.id}`)
          ).json();
          return current.body;
        },
        { timeout: 10000 },
      )
      .toBe(PLAN_BODY);
    await expect(page.locator(".agent-diff-card")).toHaveCount(0);
    await expect(page.locator(".agent-approvals")).toHaveCount(0);
    await expect(page.locator(".agent-send")).toBeVisible({ timeout: 10000 });
    // 闭环 3 不应产生新的审批请求（只有闭环 1 的那一次）。
    expect(decideRequests).toHaveLength(1);

    const approvalRequests = chatRequests.filter((item) =>
      lastUserText(item.messages || []).includes(APPROVE_PROMPT),
    );
    expect(approvalRequests).toHaveLength(3);
    const autoToolNames = (approvalRequests[0]?.tools || [])
      .map((t) => t.function?.name || "")
      .filter(Boolean);
    expect(autoToolNames).toContain("edit_entry_text");
    const autoSystem = String(
      (approvalRequests[0]?.messages || []).find((m) => m.role === "system")
        ?.content || "",
    );
    expect(autoSystem).toContain("auto（自动模式）");

    const sessions = await (
      await request.get(`/api/v1/projects/${book.id}/agent/sessions`)
    ).json();
    expect(sessions[0].mode).toBe("auto");

    // 预期编辑器正文也应随自动模式写入实时更新。
    await expect
      .soft(editor, "自动执行写入后编辑器正文应实时刷新")
      .toContainText("潮湿的石阶", { timeout: 4000 });

    // 验证输入框下方的上下文长度（已使用自定义 128K 上下文）、缓存命中率与输出率统计栏。
    const statsBar = page.locator(".agent-composer .agent-stats-bar");
    await expect(statsBar).toBeVisible();
    await expect(statsBar.locator('[data-stat="context"]')).toContainText(
      /上下文.*\d+.*\/.*131k/i,
    );
    await expect(statsBar.locator('[data-stat="context"]')).toHaveAttribute(
      "title",
      /自动压缩线 80%/,
    );
    await expect(statsBar.locator('[data-stat="cache"]')).toContainText(
      /缓存命中.*\d+(\.\d+)?%/,
    );
    await expect(statsBar.locator('[data-stat="output-rate"]')).toContainText(
      /输出率.*\d+(\.\d+)?\s*tok\/s/,
    );
    // 切回「模型默认」后统计栏立即恢复为 Profile 上下文 (33k)。
    await page.getByLabel("模型上下文").selectOption("0");
    await expect(statsBar.locator('[data-stat="context"]')).toContainText(
      /上下文.*\d+.*\/.*33k/i,
    );

    // 5. 回归验证：新建第二个会话并来回切换会话后，Agent 模式按钮依然可正常切换。
    const firstSessionId = sessions[0].id as string;
    await page.getByRole("button", { name: "新建会话" }).click();
    await expect(page.getByText("已新建会话")).toBeVisible();
    // 新会话继承当前模式 auto，切换为 plan / ask 后应立即生效且不影响第一个会话。
    await expect(autoMode).toHaveAttribute("aria-pressed", "true");
    await planMode.click();
    await expect(planMode).toHaveAttribute("aria-pressed", "true");
    await askMode.click();
    await expect(askMode).toHaveAttribute("aria-pressed", "true");

    // 切回第一个会话（之前为 auto）并验证模式随会话同步，且仍可切换。
    await page.getByLabel("切换会话").selectOption(firstSessionId);
    await expect(autoMode).toHaveAttribute("aria-pressed", "true");
    await planMode.click();
    await expect(planMode).toHaveAttribute("aria-pressed", "true");

    expect(unexpectedPrompts).toEqual([]);
    expect(pageErrors).toEqual([]);
  } finally {
    if (createdBookId) {
      await request.delete(`/api/v1/projects/${createdBookId}`).catch(() => {});
    }
    server.close();
  }
});
