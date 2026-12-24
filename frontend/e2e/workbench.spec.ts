import { test, expect } from "@playwright/test";
import { createServer } from "node:http";
import { once } from "node:events";
test("workspace", async ({ page }) => {
  const errors: string[] = [];
  page.on("pageerror", (e) => {
    errors.push(e.message);
    console.log(e);
  });
  page.on("console", (m) => {
    if (m.type() === "error") console.log(m.text());
  });
  await page.goto("/");
  const editor = page.locator(".tiptap");
  await expect(editor).toContainText("林深");
  await page.screenshot({ path: "test-results/desktop.png" });
  await editor.click();
  await page.keyboard.press("Control+End");
  await page.keyboard.insertText("验证保存。");
  await page.getByText("第二章  无名来信", { exact: true }).click();
  await page.getByText("第一章  雾中灯塔", { exact: true }).click();
  await page.reload();
  await expect(editor).toContainText("验证保存。");
  await page.getByTitle("设置", { exact: true }).click();
  await expect(page.getByText("服务名称")).toBeVisible();
  await page.keyboard.press("Escape");
  await page.locator(".book").click();
  await page.getByText("新建作品", { exact: true }).click();
  await page.getByLabel("书名").fill("纸上星光");
  await page.getByText("创建作品").click();
  await expect(page.locator(".book")).toContainText("纸上星光");
  await editor.click();
  await page.keyboard.insertText("新书第一行");
  await expect(page.locator(".saved")).toContainText("已保存");
  await page.reload();
  await expect(editor).toContainText("新书第一行");
  expect(errors).toEqual([]);
});
test("mobile", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/");
  await expect(page.locator(".title")).toBeVisible();
  await page.screenshot({ path: "test-results/mobile.png" });
  await page.getByTitle("展开目录").click();
  await expect(page.locator(".library")).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBe(
    390,
  );
});
test("local streaming and explicit acceptance", async ({ page }) => {
  const server = createServer((req, res) => {
    req.resume();
    if (req.url === "/v1/models") {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ data: [{ id: "demo" }, { id: "alternate" }] }));
      return;
    }
    res.writeHead(200, { "Content-Type": "text/event-stream" });
    res.write(
      "data: " +
        JSON.stringify({ choices: [{ delta: { content: "港口的灯火" } }] }) +
        "\n\n",
    );
    setTimeout(
      () =>
        res.end(
          "data: " +
            JSON.stringify({
              choices: [
                { delta: { content: "亮了。" }, finish_reason: "stop" },
              ],
            }) +
            "\n\ndata: [DONE]\n\n",
        ),
      350,
    );
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  try {
    const port = (server.address() as { port: number }).port;
    await page.goto("/");
    await page.getByTitle("设置", { exact: true }).click();
    await page.getByLabel("服务名称").fill("本地测试");
    await page.getByLabel("协议").selectOption("compatible");
    await page.getByLabel("API 地址").fill(`http://127.0.0.1:${port}/v1`);
    await page.getByLabel("模型名称").fill("demo");
    await page.getByText("保存服务", { exact: true }).click();
    await expect(page.getByText("模型配置已保存")).toBeVisible();
    await page.getByText("获取模型", { exact: true }).click();
    await page.getByLabel("可用模型").selectOption("alternate");
    await expect(page.getByLabel("模型名称")).toHaveValue("alternate");
    await page.getByText("测试已保存配置").click();
    await expect(page.getByText("配置已更改，请先保存服务")).toBeVisible();
    await page.getByLabel("可用模型").selectOption("demo");
    await page.getByText("测试已保存配置").click();
    await expect(page.getByText("连接成功")).toBeVisible();
    await page.keyboard.press("Escape");
    await page.locator(".grid").getByText("续写正文").click();
    await page.getByTitle("发送", { exact: true }).click();
    await expect(page.getByText("对比与采纳")).toBeVisible();
    await expect(page.locator(".tiptap")).not.toContainText("港口的灯火亮了。");
    await page.getByText("对比与采纳").click();
    await page.getByText("采纳", { exact: true }).click();
    await expect(page.locator(".tiptap")).toContainText("港口的灯火亮了。");
  } finally {
    server.close();
  }
});

test("character review, split, merge and accept", async ({ page, request }) => {
  const server = createServer((req, res) => {
    let raw = "";
    req.setEncoding("utf8");
    req.on("data", (chunk) => (raw += chunk));
    req.on("end", () => {
      const prompt = JSON.parse(raw).messages[0].content;
      const person = prompt.includes("整合一名人物")
        ? { name: "苏青", aliases: ["青儿"], content: "医师，擅长辨药。" }
        : {
            name: "苏青",
            aliases: ["青儿"],
            content: prompt.includes("参考片段 1") ? "医师" : "擅长辨药",
          };
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.end(
        "data: " +
          JSON.stringify({
            choices: [
              {
                delta: { content: JSON.stringify({ items: [person] }) },
                finish_reason: "stop",
              },
            ],
          }) +
          "\n\ndata: [DONE]\n\n",
      );
    });
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  try {
    const port = (server.address() as { port: number }).port;
    const profile = await (
      await request.post("/api/v1/llm/profiles", {
        data: {
          name: "人物测试",
          protocol: "compatible",
          model: "mock",
          base_url: `http://127.0.0.1:${port}/v1`,
        },
      })
    ).json();
    const book = await (
      await request.post("/api/v1/projects", {
        data: { title: "人物整理", info: { default: profile.id } },
      })
    ).json();
    const path = "/api/v1/projects/" + book.id;
    const data = await (await request.get(path)).json();
    const target = data.entries.find((e: any) => e.kind === "story").id;
    const doc = await (
      await request.post("/api/v1/documents/import", {
        multipart: {
          project_id: book.id,
          file: {
            name: "姓名.txt",
            mimeType: "text/plain",
            buffer: Buffer.from("苏青。".repeat(1800)),
          },
        },
      })
    ).json();
    await request.post("/api/v1/generations", {
      data: {
        project_id: book.id,
        kind: "character",
        target,
        document: doc.id,
        chunks: [0, 1],
      },
    });
    await page.goto("/");
    await page.getByTitle("任务中心").click();
    await page.getByText("人物归并审核").click();
    await expect(page.locator(".identity")).toHaveCount(1);
    await page.locator(".identity input").check();
    await page.getByText("拆回原记录").click();
    await expect(page.locator(".identity")).toHaveCount(2);
    for (const checkbox of await page.locator(".identity input").all())
      await checkbox.check();
    await page.getByText("合并所选").click();
    await expect(page.locator(".identity")).toHaveCount(1);
    await page.getByText("核对与采纳").click();
    await expect(page.getByLabel("采纳目标")).toBeVisible();
    await page.getByText("采纳", { exact: true }).click();
    await expect(page.getByText("人物细节")).toBeVisible();
    const saved = await (await request.get(path)).json();
    expect(
      saved.entries.find((e: any) => e.kind === "character").meta["别名"],
    ).toBe("青儿");
  } finally {
    server.close();
  }
});

test("review fixes use only checked issues and story sections are accepted together", async ({
  page,
  request,
}) => {
  const prompts: string[] = [];
  const server = createServer((req, res) => {
    let raw = "";
    req.setEncoding("utf8");
    req.on("data", (chunk) => (raw += chunk));
    req.on("end", () => {
      const prompt = JSON.parse(raw).messages[0].content;
      prompts.push(prompt);
      const content = prompt.includes("提取章节")
        ? JSON.stringify({
            summary: "重返港口",
            characters: [],
            timeline: [],
            clues: [],
          })
        : prompt.includes("对照")
          ? JSON.stringify({
              issues: [
                {
                  severity: "minor",
                  evidence: "已经离开",
                  suggestion: "改为已回港",
                },
                {
                  severity: "minor",
                  evidence: "错过末班车",
                  suggestion: "删除公交车",
                },
              ],
            })
          : prompt.includes("设计一份完整总纲")
            ? JSON.stringify({
                items: [
                  { title: "背景设定", content: "海港" },
                  { title: "主题表达", content: "归来" },
                  { title: "结局设计", content: "重逢" },
                ],
              })
            : "他已回港。";
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.end(
        "data: " +
          JSON.stringify({
            choices: [{ delta: { content }, finish_reason: "stop" }],
          }) +
          "\n\ndata: [DONE]\n\n",
      );
    });
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  try {
    const port = (server.address() as { port: number }).port;
    const profile = await (
      await request.post("/api/v1/llm/profiles", {
        data: {
          name: "审校测试",
          protocol: "compatible",
          model: "mock",
          base_url: `http://127.0.0.1:${port}/v1`,
        },
      })
    ).json();
    const book = await (
      await request.post("/api/v1/projects", {
        data: { title: "归来", info: { default: profile.id } },
      })
    ).json();
    const path = "/api/v1/projects/" + book.id;
    const data = await (await request.get(path)).json();
    const chapter = data.entries.find((e: any) => e.kind === "chapter");
    await request.patch("/api/v1/chapters/" + chapter.id, {
      data: { body: "他已经离开。", rev: chapter.rev },
    });
    const story = data.entries.find((e: any) => e.kind === "story");
    await request.patch("/api/v1/entries/" + story.id, {
      data: { content: "临时总纲", rev: story.rev },
    });
    await request.patch("/api/v1/entries/" + story.id, {
      data: { content: "", rev: story.rev + 1 },
    });
    await page.goto("/");
    await page
      .locator(".assist .tabs")
      .getByText("审校", { exact: true })
      .click();
    await page.getByText("审校当前章节").click();
    await page.getByTitle("发送", { exact: true }).click();
    await expect.poll(() => prompts.length).toBe(2);
    await page
      .locator(".assist .tabs")
      .getByText("审校", { exact: true })
      .click();
    await expect(page.getByText("引用审校修复")).toBeVisible();
    await page.getByText("标为已复核").click();
    await expect(page.getByText("标为已复核")).toHaveCount(0);
    await page.reload();
    await page
      .locator(".assist .tabs")
      .getByText("审校", { exact: true })
      .click();
    await page.getByText("引用审校修复").click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toContainText("已核对正文和章纲与审校时一致");
    await page.keyboard.press("Escape");
    await expect(dialog).not.toBeVisible();
    await page
      .locator(".assist .tabs")
      .getByText("AI 助手", { exact: true })
      .click();
    await page.getByTitle("创作任务").selectOption("repair");
    await expect(dialog).toContainText("引用审校修复");
    await dialog.getByRole("checkbox").nth(1).uncheck();
    await dialog.getByLabel("补充要求（可选）").fill("保留其余原文");
    await dialog.getByText("预览请求").click();
    await expect(dialog.locator("pre").last()).toContainText("改为已回港");
    await expect(dialog.locator("pre").last()).not.toContainText("删除公交车");
    await dialog.getByText("生成修复稿").click();
    await page.getByText("对比与采纳").click();
    expect(prompts[2]).toContain("保留其余原文");
    await expect(dialog.locator("textarea").first()).toHaveValue(
      "他已经离开。",
    );
    await dialog.getByText("采纳修复稿").click();
    await expect(page.locator(".tiptap")).toContainText("他已回港。");
    await page.getByRole("button", { name: "故事总纲", exact: true }).click();
    await page.getByRole("button", { name: "设计/提取总纲", exact: true }).click();
    await page.getByTitle("发送", { exact: true }).click();
    await page.getByText("对比与采纳").click();
    await dialog.getByText("采纳总纲").click();
    await expect(page.locator("textarea.notes")).toHaveValue(
      "【背景设定】\n海港\n\n【主题表达】\n归来\n\n【结局设计】\n重逢",
    );
  } finally {
    server.close();
  }
});

test("revise existing chapter outline with AI", async ({ page, request }) => {
  const server = createServer((req, res) => {
    let raw = "";
    req.setEncoding("utf8");
    req.on("data", (chunk) => (raw += chunk));
    req.on("end", () => {
      const prompt = JSON.parse(raw).messages[0].content;
      const content = prompt.includes("修改当前章节")
        ? JSON.stringify({
            changes: [
              {
                action: "revise",
                chapter: 1,
                title: "第一章 夜航",
                reason: "调整抵达时间",
                content: "修改后的章纲：夜晚抵达港口。",
              },
            ],
          })
        : "未预期请求";
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.end(
        "data: " +
          JSON.stringify({
            choices: [{ delta: { content }, finish_reason: "stop" }],
          }) +
          "\n\ndata: [DONE]\n\n",
      );
    });
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  try {
    const port = (server.address() as { port: number }).port;
    const profile = await (
      await request.post("/api/v1/llm/profiles", {
        data: {
          name: "章纲测试",
          protocol: "compatible",
          model: "mock",
          base_url: `http://127.0.0.1:${port}/v1`,
        },
      })
    ).json();
    const book = await (
      await request.post("/api/v1/projects", {
        data: { title: "章纲修改", info: { default: profile.id } },
      })
    ).json();
    const data = await (await request.get("/api/v1/projects/" + book.id)).json();
    const chapter = data.entries.find((e: any) => e.kind === "chapter");
    await request.patch("/api/v1/entries/" + chapter.id, {
      data: {
        rev: chapter.rev,
        content: "原始章纲：傍晚抵达港口",
        body: "已有正文",
      },
    });
    await page.goto(`/#/${book.id}/${chapter.id}`);
    await expect(page.locator(".tiptap")).toContainText("已有正文");
    await page.getByTitle("AI 修改章节").click();
    await page.getByTitle("创作任务").selectOption("revise");
    await page
      .locator(".composer textarea")
      .fill("把抵达时间改成夜晚");
    await page.getByTitle("发送", { exact: true }).click();
    await expect(page.getByText("对比与采纳")).toBeVisible();
    await page.getByText("对比与采纳").click();
    const dialog = page.getByRole("dialog");
    await expect(dialog.locator("textarea").first()).toHaveValue(
      "原始章纲：傍晚抵达港口",
    );
    await expect(dialog.locator(".candidate-title")).toHaveValue("第一章 夜航");
    await dialog.getByText("采纳修改后的章节").click();
    await page.getByRole("button", { name: "章纲", exact: true }).click();
    await expect(page.locator("textarea.notes")).toHaveValue(
      "修改后的章纲：夜晚抵达港口。",
    );
    await page.getByRole("button", { name: "正文", exact: true }).click();
    await expect(page.locator(".tiptap")).toContainText("已有正文");
  } finally {
    server.close();
  }
});

test("major review conflict auto-opens repair and re-reviews after acceptance", async ({
  page,
  request,
}) => {
  let reviewCalls = 0;
  const server = createServer((req, res) => {
    let raw = "";
    req.setEncoding("utf8");
    req.on("data", (chunk) => (raw += chunk));
    req.on("end", () => {
      const prompt = JSON.parse(raw).messages[0].content;
      let content = "";
      if (prompt.includes("依据所选审校问题")) content = "修复后的正文。";
      else if (prompt.includes("提取章节摘要"))
        content = JSON.stringify({
          summary: "摘要",
          characters: [],
          timeline: [],
          clues: [],
        });
      else if (prompt.includes("对照")) {
        reviewCalls += 1;
        content = JSON.stringify({
          issues:
            reviewCalls === 1
              ? [
                  {
                    severity: "major",
                    evidence: "时间矛盾",
                    suggestion: "改成夜晚",
                  },
                ]
              : [],
        });
      } else content = "正文";
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.end(
        "data: " +
          JSON.stringify({
            choices: [{ delta: { content }, finish_reason: "stop" }],
          }) +
          "\n\ndata: [DONE]\n\n",
      );
    });
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  try {
    const port = (server.address() as { port: number }).port;
    const profile = await (
      await request.post("/api/v1/llm/profiles", {
        data: {
          name: "自动修复测试",
          protocol: "compatible",
          model: "mock",
          base_url: `http://127.0.0.1:${port}/v1`,
        },
      })
    ).json();
    const book = await (
      await request.post("/api/v1/projects", {
        data: { title: "自动修复", info: { default: profile.id } },
      })
    ).json();
    const data = await (await request.get("/api/v1/projects/" + book.id)).json();
    const chapter = data.entries.find((e: any) => e.kind === "chapter");
    await request.patch("/api/v1/entries/" + chapter.id, {
      data: { rev: chapter.rev, body: "原始正文。" },
    });
    await page.goto(`/#/${book.id}/${chapter.id}`);
    await expect(page.locator(".tiptap")).toContainText("原始正文。");
    await page
      .locator(".assist .tabs")
      .getByText("审校", { exact: true })
      .click();
    await page.getByText("审校当前章节").click();
    await page.getByTitle("发送", { exact: true }).click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toContainText("一致性审校发现严重问题", {
      timeout: 10000,
    });
    await expect(dialog.getByRole("checkbox").first()).toBeChecked();
    await dialog
      .getByRole("button", { name: "生成修复稿" })
      .click();
    await expect(dialog.getByText("采纳修复稿")).toBeVisible({
      timeout: 10000,
    });
    await dialog.getByText("采纳修复稿").click();
    await expect(page.locator(".tiptap")).toContainText("修复后的正文。");
    await expect.poll(() => reviewCalls, { timeout: 10000 }).toBe(2);
  } finally {
    server.close();
  }
});

test("timeline ledger dialog displays and saves structured events", async ({
  page,
  request,
}) => {
  const book = await (
    await request.post("/api/v1/projects", { data: { title: "时间线测试" } })
  ).json();
  const data = await (await request.get("/api/v1/projects/" + book.id)).json();
  const chapter = data.entries.find((e: any) => e.kind === "chapter");
  await request.patch("/api/v1/entries/" + chapter.id, {
    data: { rev: chapter.rev, body: "抵达港口。" },
  });
  await request.put("/api/v1/projects/" + book.id + "/timeline/" + chapter.id, {
    data: {
      events: [
        {
          order: 1,
          time: "第一日清晨",
          location: "港口",
          characters: ["林深"],
          event: "抵达港口",
          evidence: "抵达港口。",
        },
      ],
    },
  });
  await page.goto(`/#/${book.id}/${chapter.id}`);
  await page.locator(".book").click();
  await page.getByText("时间线账本", { exact: true }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toContainText("1 个事件");
  await expect(dialog.locator(".timeline-event input").first()).toHaveValue(
    "第一日清晨",
  );
  await dialog.locator(".timeline-event input").first().fill("第二日夜晚");
  await dialog.locator(".timeline-event textarea").fill("夜里抵达港口");
  await dialog.getByRole("button", { name: "保存", exact: true }).click();
  await expect(page.getByText("时间线已保存")).toBeVisible();
  const saved = await (
    await request.get("/api/v1/projects/" + book.id + "/timeline")
  ).json();
  const row = saved.chapters.find((c: any) => c.chapter_id === chapter.id);
  expect(row.status).toBe("confirmed");
  expect(row.events[0].time).toBe("第二日夜晚");
  expect(row.events[0].event).toBe("夜里抵达港口");
});

test("legacy story fragments append to a partially accepted outline", async ({
  page,
  request,
}) => {
  const book = await (
    await request.post("/api/v1/projects", { data: { title: "旧版总纲" } })
  ).json();
  const backup = await (
    await request.post(`/api/v1/projects/${book.id}/export?format=writer`)
  ).json();
  const story = backup.entries.find((e: any) => e.kind === "story");
  story.content = "已有的背景设定";
  story.rev = 2;
  backup.generation_tasks = [
    {
      id: "story-task",
      request: { kind: "story", copies: 1 },
      steps: [],
      status: "done",
    },
  ];
  backup.drafts = ["背景设定", "主题表达", "主线剧情", "结局设计"].map(
    (title, i) => ({
      id: `part-${i}`,
      task_id: "story-task",
      kind: "story",
      target: story.id,
      rev: 1,
      created: "2026-01-01T00:00:00+00:00",
      status: i ? "pending" : "accepted",
      stale: !!i,
      meta: { title },
      content: `内容${i}`,
    }),
  );
  const restored = await (
    await request.post("/api/v1/backups/import", {
      multipart: {
        file: {
          name: "story.writer",
          mimeType: "application/json",
          buffer: Buffer.from(JSON.stringify(backup)),
        },
      },
    })
  ).json();
  await page.goto(`/#/${restored.id}`);
  await page.getByTitle("任务中心", { exact: true }).click();
  const dialog = page.getByRole("dialog");
  await dialog.getByText("主线剧情 · 查看草稿").click();
  await dialog.getByText("合并本次剩余 3 项").click();
  const combined =
    "【主题表达】\n内容1\n\n【主线剧情】\n内容2\n\n【结局设计】\n内容3";
  await expect(dialog.locator("textarea").last()).toHaveValue(combined);
  const append = dialog.getByText("追加到总纲");
  await expect(append).toBeDisabled();
  await dialog.getByLabel("已复核前文变化").check();
  await append.click();
  await expect(page.locator("textarea.notes")).toHaveValue(
    `已有的背景设定\n\n${combined}`,
  );
  const data = await (
    await request.get(`/api/v1/projects/${restored.id}`)
  ).json();
  expect(data.drafts.map((d: any) => d.status)).toEqual(
    Array(4).fill("accepted"),
  );
});
