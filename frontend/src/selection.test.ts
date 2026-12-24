import { describe, expect, it } from "vitest";
import { Schema } from "@tiptap/pm/model";
import { plainChars, selectionRanges } from "./selection";

const schema = new Schema({
  nodes: {
    doc: { content: "block+" },
    paragraph: { content: "inline*", group: "block" },
    text: { group: "inline" },
  },
});

function docOf(...lines: string[]) {
  return schema.node(
    "doc",
    null,
    lines.map((line) =>
      schema.node(
        "paragraph",
        null,
        line ? [schema.text(line)] : [],
      ),
    ),
  );
}

describe("编辑选区高亮", () => {
  it("按文本偏移定位同一段中的选区", () => {
    const doc = docOf("春风吹过港口。");
    expect(plainChars(doc).map((item) => item.ch).join("")).toBe(
      "春风吹过港口。",
    );
    const ranges = selectionRanges(doc, 2, "吹过");
    expect(ranges).toHaveLength(1);
    const { from, to } = ranges[0];
    expect(doc.textBetween(from, to)).toBe("吹过");
  });

  it("支持跨段落选区并跳过换行位置", () => {
    const doc = docOf("第一段结尾", "第二段开头");
    const offset = 3;
    const selection = "段结尾\n第二段";
    const ranges = selectionRanges(doc, offset, selection);
    expect(ranges.map((range) => doc.textBetween(range.from, range.to))).toEqual(
      ["段结尾", "第二段"],
    );
  });

  it("偏移不匹配时仍可按文本找回选区，找不到则不高亮", () => {
    const doc = docOf("甲段落", "乙段落");
    const ranges = selectionRanges(doc, 0, "乙段落");
    expect(ranges).toHaveLength(1);
    expect(doc.textBetween(ranges[0].from, ranges[0].to)).toBe("乙段落");
    expect(selectionRanges(doc, 0, "不存在")).toEqual([]);
  });
});
