import { describe, it, expect } from "vitest";
import { cacheRate, count, group, totalTokens } from "./store";
describe("作品数据", () => {
  it("按 Unicode 字符统计非空白正文", () =>
    expect(count(" 山  海\n𠮷\t")).toBe(3));
  it("分纲和人物分组", () => {
    expect(group("scene")).toBe("outline");
    expect(group("relation")).toBe("characters");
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
