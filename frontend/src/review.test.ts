import { describe, it, expect } from "vitest";
import {
  locateIssueParagraphs,
  locateIssueRange,
  normalizeForMatch,
} from "./review";

describe("人工校对定位", () => {
  it("使用审校返回的段落下标", () => {
    const found = locateIssueParagraphs("第一段。\n第二段。", [
      { severity: "minor", paragraph: 2, evidence: "x", suggestion: "y" },
    ]);
    expect(found[0].paragraph).toBe(1);
  });
  it("旧记录按引文与措辞匹配段落，跳过已修复项", () => {
    const body = "林知夏抬头。\n“你慢慢来，我们不走。”程橙说。\n她关上门。";
    const found = locateIssueParagraphs(body, [
      {
        severity: "minor",
        evidence: "程橙的台词「你慢慢来，我们不走」",
        suggestion: "调整语气",
      },
      {
        severity: "minor",
        evidence: "门",
        suggestion: "已处理",
        resolved: true,
      },
    ]);
    expect(found).toHaveLength(1);
    expect(found[0].paragraph).toBe(1);
  });
  it("定位问题句用于文字标红或标黄", () => {
    const text = "她站在门口，听见他说“你慢慢来，我们不走”，然后关上了门。";
    const range = locateIssueRange(text, {
      evidence: "程橙说「你慢慢来，我们不走」",
      suggestion: "保持",
    });
    expect(range).not.toBeNull();
    expect(text.slice(range!.from, range!.to)).toBe("你慢慢来，我们不走");
  });
  it("章节内容变化后优先按段落锚点定位，避免提示错位", () => {
    const old = "第一段。\n第二段有问题。\n第三段。";
    const issues = [
      {
        severity: "minor",
        paragraph: 2,
        anchor: "第二段有问题。",
        evidence: "第二段有问题",
        suggestion: "调整",
      },
      {
        severity: "minor",
        paragraph: 1,
        evidence: "第三段",
        suggestion: "原先段落号已变化",
      },
    ];
    const before = locateIssueParagraphs(old, issues);
    expect(before.map((item) => item.paragraph)).toEqual([1, 2]);
    const changed = "新增开头。\n第一段。\n第二段有问题。\n第三段。";
    const after = locateIssueParagraphs(changed, issues);
    expect(after.map((item) => item.paragraph)).toEqual([2, 3]);
  });
  it("跳过已人工修复和 AI 修复清理的标记", () => {
    const body = "第一段。\n第二段。";
    const found = locateIssueParagraphs(body, [
      { severity: "major", paragraph: 1, evidence: "第一段", suggestion: "A" },
      { severity: "minor", paragraph: 2, evidence: "第二段", suggestion: "B" },
      { severity: "minor", paragraph: 2, evidence: "第二段", suggestion: "C", cleared: true },
    ]);
    expect(found.map((item) => item.index)).toEqual([0, 1]);
    expect(found.map((item) => item.paragraph)).toEqual([0, 1]);
  });
  it("找不到依据时挂在首段以便人工核对", () => {
    const found = locateIssueParagraphs("第一段。\n第二段。", [
      { severity: "major", evidence: "章纲顺序问题", suggestion: "调整" },
    ]);
    expect(found[0].paragraph).toBe(0);
    expect(normalizeForMatch("「ABC」 第1步！")).toBe("abc第1步");
  });
});
