import { test, expect } from "@playwright/test";
import { createServer } from "node:http";
import { once } from "node:events";

test("new work AI assist generates title and genre interactively", async ({
  page,
  request,
}) => {
  const prompts: string[] = [];
  let createdBookId = "";
  let createdProfileId = "";
  const server = createServer((req, res) => {
    let raw = "";
    req.setEncoding("utf8");
    req.on("data", (chunk) => (raw += chunk));
    req.on("end", () => {
      prompts.push(raw);
      const first = prompts.length === 1;
      const payload = first
        ? {
            reply: "可以先走文艺悬疑方向，继续告诉我你想调整的基调。",
            title: "雾港来信",
            genre: "悬疑小说",
            title_options: ["雾港来信", "灯塔未眠"],
            genre_options: ["悬疑小说", "都市奇幻"],
          }
        : {
            reply: "已按更文艺的方向调整，书名可以再轻一点。",
            title: "纸上星光",
            genre: "成长小说",
            title_options: ["纸上星光", "灯塔未眠"],
            genre_options: ["成长小说"],
          };
      const content = JSON.stringify(payload);
      res.writeHead(200, { "Content-Type": "text/event-stream" });
      res.write(
        "data: " +
          JSON.stringify({
            choices: [{ delta: { content: content.slice(0, 18) } }],
          }) +
          "\n\n",
      );
      res.write(
        "data: " +
          JSON.stringify({
            choices: [
              {
                delta: { content: content.slice(18) },
                finish_reason: "stop",
              },
            ],
          }) +
          "\n\n",
      );
      res.end("data: [DONE]\n\n");
    });
  });
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  try {
    const port = (server.address() as { port: number }).port;
    const profile = await (
      await request.post("/api/v1/llm/profiles", {
        data: {
          name: "新作AI辅助测试",
          protocol: "compatible",
          model: "assist-mock",
          base_url: `http://127.0.0.1:${port}/v1`,
        },
      })
    ).json();
    createdProfileId = profile.id;
    const book = await (
      await request.post("/api/v1/projects", {
        data: { title: "AI辅助测试作品", info: { default: profile.id } },
      })
    ).json();
    createdBookId = book.id;
    await page.goto(`/#/${book.id}`);
    await page.locator(".book").click();
    await page.getByText("新建作品", { exact: true }).click();
    await page
      .getByRole("button", { name: /AI 辅助生成标题与类型/ })
      .click();
    const input = page.getByLabel("AI 辅助需求");
    await input.fill("想写一个关于灯塔和旧信的海边悬疑故事");
    await page.locator(".ai-assist-panel .ai-assist-compose button").click();
    await expect(page.getByLabel("书名")).toHaveValue("雾港来信");
    await expect(page.getByLabel("类型")).toHaveValue("悬疑小说");
    await expect(
      page.getByText("可以先走文艺悬疑方向，继续告诉我你想调整的基调。"),
    ).toBeVisible();
    await page.getByRole("button", { name: "灯塔未眠" }).click();
    await expect(page.getByLabel("书名")).toHaveValue("灯塔未眠");
    await input.fill("再文艺一点");
    await page.locator(".ai-assist-panel .ai-assist-compose button").click();
    await expect(
      page.getByText("已按更文艺的方向调整，书名可以再轻一点。"),
    ).toBeVisible();
    await expect(page.getByLabel("书名")).toHaveValue("灯塔未眠");
    await page.getByRole("button", { name: "采用书名" }).last().click();
    await expect(page.getByLabel("书名")).toHaveValue("纸上星光");
    await page.getByRole("button", { name: "采用类型" }).last().click();
    await expect(page.getByLabel("类型")).toHaveValue("成长小说");
    expect(prompts.length).toBe(2);
    expect(prompts[0]).toContain("想写一个关于灯塔和旧信的海边悬疑故事");
    expect(prompts[1]).toContain("作者：再文艺一点");
    expect(prompts[1]).toContain("AI助手：可以先走文艺悬疑方向");
  } finally {
    if (createdBookId)
      await request.delete(`/api/v1/projects/${createdBookId}`);
    if (createdProfileId)
      await request.delete(`/api/v1/llm/profiles/${createdProfileId}`);
    server.close();
  }
});
