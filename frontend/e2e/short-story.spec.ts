import { test, expect } from "@playwright/test";

test("short story panel, event editing and draft actions", async ({ page }) => {
  const errors: string[] = [];
  const draftBodies: { id: string; body: any }[] = [];
  const projectBodies: any[] = [];
  const eventBodies: any[] = [];
  page.on("pageerror", (error) => errors.push(error.message));

  const profiles = [
    { id: "profile-1", settings: { name: "测试服务", model: "mock" } },
  ];
  const books = [
    {
      id: "short-1",
      title: "短篇样章",
      info: { mode: "short", goal: 20000, default: "profile-1" },
    },
  ];
  const entryMap: Record<string, any> = {
    "story-1": {
      id: "story-1",
      title: "短篇样章",
      rev: 1,
      parent: "",
      kind: "story",
      position: 0,
      body: "",
      rich: {},
      content: "总纲内容",
      meta: {},
      stale: false,
      locked: false,
    },
    "chapter-1": {
      id: "chapter-1",
      title: "短篇样章",
      rev: 1,
      parent: "story-1",
      kind: "chapter",
      position: 0,
      body: "已有正文。",
      rich: {},
      content: "事件线文本",
      meta: { events: [] },
      stale: false,
      locked: false,
      word_count: 5,
      fingerprint: "fp-1",
    },
  };
  const chapterEntries: Record<string, string> = {
    "short-1": "chapter-1",
    "short-2": "chapter-2",
  };
  const shortStates: Record<string, any> = {
    "short-1": {
      chapter_id: "chapter-1",
      rev: 1,
      events: [
        {
          id: "e0000001",
          title: "已写事件",
          summary: "已经写好的经过",
          time: "清晨",
          location: "码头",
          characters: ["林深"],
          beat: "开篇",
          target_words: 200,
          status: "written",
          paragraph_ids: ["p-1"],
        },
        {
          id: "e0000002",
          title: "待写事件一",
          summary: "第一段待写",
          time: "",
          location: "",
          characters: [],
          beat: "",
          target_words: 0,
          status: "planned",
          paragraph_ids: [],
        },
        {
          id: "e0000003",
          title: "待写事件二",
          summary: "第二段待写",
          time: "",
          location: "",
          characters: [],
          beat: "",
          target_words: 0,
          status: "planned",
          paragraph_ids: [],
        },
      ],
      next_index: 1,
      written: 1,
      total: 3,
      words: 5,
    },
  };
  const draftMap: Record<string, any[]> = {
    "short-1": [
      {
        id: "draft-line",
        kind: "event_line",
        status: "pending",
        target: "chapter-1",
        rev: 1,
        stale: false,
        content: "1. 新事件",
        meta: { events: [{ title: "新事件", summary: "摘要" }] },
      },
      {
        id: "draft-write",
        kind: "write_events",
        status: "pending",
        target: "chapter-1",
        rev: 1,
        stale: false,
        content: "新生成的正文。",
        meta: { events: ["e0000002"], start: 1, segments: [] },
      },
    ],
  };

  const payload = (route: any) => {
    try {
      return route.request().postDataJSON() || {};
    } catch {
      return {};
    }
  };

  await page.route("**/api/v1/**", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace(/^\/api\/v1/, "");
    const method = request.method();
    const json = (body: any) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify(body),
      });
    if (path === "/settings/scheduler") return json({ concurrency: 3 });
    if (path === "/llm/profiles") return json(profiles);
    if (path === "/projects" && method === "GET") return json(books);
    if (path === "/projects" && method === "POST") {
      const body = payload(route);
      projectBodies.push(body);
      const id = "short-2";
      books.push({
        id,
        title: body.title,
        info: { ...body.info, default: body.info?.default || "profile-1" },
      });
      entryMap["story-2"] = { ...entryMap["story-1"], id: "story-2", title: body.title };
      entryMap["chapter-2"] = {
        ...entryMap["chapter-1"],
        id: "chapter-2",
        parent: "story-2",
        title: body.title,
        body: "",
        rev: 1,
        word_count: 0,
      };
      shortStates[id] = {
        chapter_id: "chapter-2",
        rev: 1,
        events: [],
        next_index: 0,
        written: 0,
        total: 0,
        words: 0,
      };
      draftMap[id] = [];
      return json(books[books.length - 1]);
    }
    const match = path.match(/^\/projects\/([^/]+)\/(bootstrap|ai-state|short\/state|short\/events)$/);
    if (match) {
      const [, id, action] = match;
      if (action === "bootstrap") {
        const chapter = entryMap[chapterEntries[id]];
        const story = entryMap[id === "short-1" ? "story-1" : "story-2"];
        return json({
          book: books.find((book) => book.id === id),
          entries: [story, chapter],
          documents: [],
        });
      }
      if (action === "ai-state")
        return json({
          tasks: [],
          drafts: draftMap[id] || [],
          memory: [],
          usage_summary: { count: 0 },
        });
      if (action === "short/state") return json(shortStates[id]);
      if (action === "short/events" && method === "PUT") {
        const body = payload(route);
        eventBodies.push(body);
        const state = shortStates[id];
        if (body.rev !== state.rev) {
          return route.fulfill({
            status: 409,
            contentType: "application/json",
            body: JSON.stringify({ detail: "版本冲突" }),
          });
        }
        const oldById = new Map(
          state.events.map((event: any) => [event.id, event]),
        );
        let nextId = 10;
        state.events = (body.events || []).map((event: any) => {
          const old = oldById.get(event.id);
          return {
            ...event,
            id: old ? event.id : `e00000${nextId++}`,
            status: old?.status || "planned",
            paragraph_ids: old?.paragraph_ids || [],
          };
        });
        state.rev += 1;
        state.total = state.events.length;
        state.written = state.events.filter((event: any) =>
          ["written", "stale"].includes(event.status),
        ).length;
        state.next_index = state.written;
        return json(state);
      }
    }
    const entryMatch = path.match(/^\/entries\/([^/]+)$/);
    if (entryMatch && method === "GET") {
      const entry = entryMap[entryMatch[1]];
      return entry
        ? json({ ...entry, loaded: true })
        : route.fulfill({ status: 404, body: "{}" });
    }
    if (entryMatch && method === "PATCH") {
      return json({ rev: 2, word_count: 5, fingerprint: "fp-1" });
    }
    const draftMatch = path.match(/^\/drafts\/([^/]+)\/accept$/);
    if (draftMatch && method === "POST") {
      const body = payload(route);
      draftBodies.push({ id: draftMatch[1], body });
      draftMap["short-1"] = draftMap["short-1"].filter(
        (draft) => draft.id !== draftMatch[1],
      );
      return json({ id: chapterEntries["short-1"] });
    }
    return route.fulfill({ status: 404, body: "{}" });
  });

  await page.goto("/#/short-1/chapter-1");
  await page.getByRole("button", { name: "事件线", exact: true }).click();
  await expect(page.locator(".short-panel")).toBeVisible();
  await expect(page.getByText("已写", { exact: true })).toBeVisible();
  await expect(page.getByText("新建章节", { exact: true })).toHaveCount(0);
  await expect(page.getByText("拆分下级大纲", { exact: true })).toHaveCount(0);
  await expect(page.getByTitle("批量写作")).toHaveCount(0);

  const pending = page.locator(".short-event");
  await expect(pending).toHaveCount(3);
  await pending.nth(2).locator('input[type="checkbox"]').check();
  await expect(page.getByText("将写 2 个事件")).toBeVisible();
  await expect(
    pending.nth(0).locator('input[type="checkbox"]'),
  ).toBeDisabled();
  await pending.nth(1).getByLabel("标题").fill("改过的待写一");
  await page.getByRole("button", { name: /保存事件线/ }).click();
  await expect(page.getByText("事件线已保存")).toBeVisible();
  expect(eventBodies[0].rev).toBe(1);
  expect(eventBodies[0].events[1].title).toBe("改过的待写一");

  const drafts = page.locator(".short-draft");
  await expect(drafts).toHaveCount(2);
  await drafts.nth(0).getByRole("button", { name: /采纳/ }).click();
  await expect(page.getByText("已采纳事件线")).toBeVisible();
  expect(draftBodies[0]).toEqual({
    id: "draft-line",
    body: { mode: "replace" },
  });
  await expect(drafts).toHaveCount(1);
  await drafts.nth(0).getByRole("button", { name: /放弃/ }).click();
  await page
    .locator(".el-message-box")
    .getByRole("button", { name: "放弃", exact: true })
    .click();
  await expect(page.getByText("已放弃草稿")).toBeVisible();
  expect(draftBodies[1]).toEqual({
    id: "draft-write",
    body: { mode: "discard" },
  });
  await expect(drafts).toHaveCount(0);

  await page.locator(".book").click();
  await page.getByText("新建作品", { exact: true }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByLabel("长篇（多章）")).toBeChecked();
  await dialog.getByLabel("短篇（单章·事件线）").check();
  await expect(dialog.getByText("章节数量", { exact: true })).toHaveCount(0);
  await expect(dialog.getByText("单章字数", { exact: true })).toHaveCount(0);
  await expect(dialog.getByText("预计总字数", { exact: true })).toBeVisible();
  await dialog.getByLabel("书名").fill("新短篇");
  await dialog.getByText("创建作品", { exact: true }).click();
  await expect(page.locator(".book")).toContainText("新短篇");
  expect(projectBodies[0].info.mode).toBe("short");
  expect(errors).toEqual([]);
});
