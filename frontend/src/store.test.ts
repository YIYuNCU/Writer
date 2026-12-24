import { describe, it, expect } from "vitest";
import {
  actionOptions,
  cacheRate,
  count,
  group,
  reviewCurrent,
  totalTokens,
} from "./store";
describe("作品数据", () => {
  it("按 Unicode 字符统计非空白正文", () =>
    expect(count(" 山  海\n𠮷\t")).toBe(3));
  it("分纲和人物分组", () => {
    expect(group("scene")).toBe("outline");
    expect(group("relation")).toBe("characters");
  });
  it("快捷任务只暴露整合后的动作，旧类型仅保留显示兼容", () => {
    expect(Object.keys(actionOptions)).toEqual(
      expect.arrayContaining(["edit_selection", "revise", "split_outline", "story"]),
    );
    for (const legacy of [
      "develop",
      "polish",
      "rewrite",
      "shorten",
      "revise_batch",
      "expand_outline",
      "extract_story",
      "volume",
      "chapter",
      "scene",
    ])
      expect(actionOptions[legacy]).toBeUndefined();
  });
  it("上游变更但本章正文未变时保留审校可用性", () => {
    const chapter = { fingerprint: "fp-1", rev: 3 } as any;
    expect(
      reviewCurrent(
        { status: "stale", fingerprint: "fp-1", rev: 1 },
        chapter,
      ),
    ).toBe(true);
    expect(
      reviewCurrent(
        { status: "stale", fingerprint: "fp-old", rev: 1 },
        chapter,
      ),
    ).toBe(false);
    expect(
      reviewCurrent({ status: "pending", rev: 3 }, chapter),
    ).toBe(true);
  });
  it("统计归一化用量与缓存命中率", () => {
    expect(
      totalTokens({
        input_tokens: 100,
        output_tokens: 20,
        total_tokens: 120,
        cache_read_tokens: 60,
      }),
    ).toBe(120);
    expect(
      cacheRate({ input_tokens: 100, cache_read_tokens: 60 }),
    ).toBe(60);
    expect(cacheRate({ input_tokens: 0 })).toBe(0);
  });
});
