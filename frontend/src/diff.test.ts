import { describe, expect, it } from "vitest";
import { diffRows, summary } from "./diff";

describe("差异视图", () => {
  it("相同文本没有变更", () => {
    const rows = diffRows("第一段\n第二段", "第一段\n第二段");
    expect(rows.every((r) => r.type === "same")).toBe(true);
    expect(summary(rows)).toEqual({ added: 0, removed: 0 });
  });
  it("标记新增、删除与替换行", () => {
    const rows = diffRows("甲\n乙\n丙", "甲\n乙改\n丙\n丁");
    expect(summary(rows)).toEqual({ added: 2, removed: 1 });
    expect(rows.some((r) => r.type === "change")).toBe(true);
    expect(rows.some((r) => r.type === "add" && r.right === "丁")).toBe(true);
    const changed = rows.find((r) => r.type === "change")!;
    expect(changed.left).toBe("乙");
    expect(changed.right).toBe("乙改");
  });
  it("超长文本走降级路径", () => {
    const a = Array.from({ length: 900 }, (_, i) => "旧" + i).join("\n");
    const b = Array.from({ length: 900 }, (_, i) => "新" + i).join("\n");
    expect(diffRows(a, b).length).toBeGreaterThan(0);
  });
});
