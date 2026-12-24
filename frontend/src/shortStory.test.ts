import { describe, it, expect } from "vitest";
import {
  emptyEvent,
  nextIndex,
  reorder,
  selectableRange,
  statusLabel,
  toggleSelect,
  type ShortEvent,
} from "./shortStory";

const events: ShortEvent[] = [
  { id: "a1", title: "已写一", status: "written" },
  { id: "a2", title: "已写二", status: "written" },
  { id: "b1", title: "待写一", status: "planned" },
  { id: "b2", title: "待写二", status: "planned" },
  { id: "b3", title: "待写三", status: "planned" },
];

describe("短篇事件线纯函数", () => {
  it("定位第一个未写事件", () => {
    expect(nextIndex([])).toBe(0);
    expect(nextIndex(events)).toBe(2);
    expect(nextIndex(events.slice(2))).toBe(0);
    expect(nextIndex(events.slice(0, 2))).toBe(2);
    expect(
      nextIndex([
        { id: "s1", title: "复核", status: "stale" },
        { id: "p1", title: "待写", status: "planned" },
      ]),
    ).toBe(1);
  });

  it("只返回从第一个未写事件起的连续选择", () => {
    expect(selectableRange(events, [])).toEqual([]);
    expect(selectableRange(events, ["a1", "a2"])).toEqual([]);
    expect(selectableRange(events, ["b2"])).toEqual(["b1", "b2"]);
    expect(selectableRange(events, ["b1", "b3"])).toEqual([
      "b1",
      "b2",
      "b3",
    ]);
    expect(selectableRange(events, ["a2", "b3", "b3"])).toEqual([
      "b1",
      "b2",
      "b3",
    ]);
    expect(selectableRange(events.slice(0, 2), ["a1"])).toEqual([]);
  });

  it("点击事件按连续规则扩展或收缩", () => {
    let picked = toggleSelect(events, [], "b1");
    expect(picked).toEqual(["b1"]);
    picked = toggleSelect(events, picked, "b3");
    expect(picked).toEqual(["b1", "b2", "b3"]);
    picked = toggleSelect(events, picked, "b2");
    expect(picked).toEqual(["b1"]);
    picked = toggleSelect(events, picked, "b1");
    expect(picked).toEqual([]);
    expect(toggleSelect(events, ["b2"], "a1")).toEqual(["b1", "b2"]);
    expect(toggleSelect(events, [], "missing")).toEqual([]);
  });

  it("状态标签", () => {
    expect(statusLabel("planned")).toBe("待写");
    expect(statusLabel("written")).toBe("已写");
    expect(statusLabel("stale")).toBe("需复核");
  });

  it("调整顺序时保护已写事件", () => {
    const moved = reorder(events, 2, 4);
    expect(moved.map((event) => event.id)).toEqual([
      "a1",
      "a2",
      "b2",
      "b3",
      "b1",
    ]);
    expect(events.map((event) => event.id)).toEqual([
      "a1",
      "a2",
      "b1",
      "b2",
      "b3",
    ]);
    expect(reorder(events, 0, 3)).toBe(events);
    expect(reorder(events, 2, 1)).toBe(events);
    expect(reorder(events, 3, 2).map((event) => event.id)).toEqual([
      "a1",
      "a2",
      "b2",
      "b1",
      "b3",
    ]);
    expect(reorder(events, 2, 2)).toBe(events);
    expect(reorder(events, -1, 2)).toBe(events);
    expect(reorder(events, 2, 9)).toBe(events);
    expect(reorder([], 0, 0)).toEqual([]);
  });

  it("空事件使用独立默认值", () => {
    const first = emptyEvent();
    const second = emptyEvent();
    expect(first.status).toBe("planned");
    expect(first.title).toBe("");
    expect(first.characters).toEqual([]);
    expect(first.paragraph_ids).toEqual([]);
    expect(first.target_words).toBe(0);
    first.characters!.push("林深");
    expect(second.characters).toEqual([]);
  });
});
