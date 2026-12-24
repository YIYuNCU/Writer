import { Extension } from "@tiptap/core";
import type { Node as ProseNode } from "@tiptap/pm/model";
import { Plugin, PluginKey } from "@tiptap/pm/state";
import { Decoration, DecorationSet } from "@tiptap/pm/view";

export interface SelectionHighlightState {
  offset: number;
  selection: string;
  active: boolean;
}

interface PlainChar {
  ch: string;
  pos: number;
}

interface Range {
  from: number;
  to: number;
}

function collectInline(node: ProseNode, nodePos: number, chars: PlainChar[]) {
  node.forEach((child, offset) => {
    const pos = nodePos + 1 + offset;
    if (child.isText && child.text) {
      let cursor = pos;
      for (const ch of Array.from(child.text)) {
        chars.push({ ch, pos: cursor });
        cursor += ch.length;
      }
      return;
    }
    if (child.type.name === "hardBreak") {
      chars.push({ ch: "\n", pos });
      return;
    }
    if (!child.isLeaf) collectInline(child, pos, chars);
  });
}

export function plainChars(doc: ProseNode): PlainChar[] {
  const chars: PlainChar[] = [];
  let first = true;
  doc.forEach((block, offset) => {
    if (!first) chars.push({ ch: "\n", pos: offset });
    first = false;
    collectInline(block, offset, chars);
  });
  return chars;
}

export function selectionRanges(
  doc: ProseNode,
  offset: number,
  selection: string,
): Range[] {
  const target = Array.from(selection || "");
  if (!target.length) return [];
  const chars = plainChars(doc);
  if (!chars.length) return [];
  let start = Math.max(
    0,
    Math.min(chars.length, Math.floor(Number(offset) || 0)),
  );
  const matches = (index: number) =>
    target.every((ch, i) => chars[index + i]?.ch === ch);
  if (start + target.length > chars.length || !matches(start)) {
    let best = -1;
    let bestDistance = Infinity;
    for (let i = 0; i + target.length <= chars.length; i++) {
      if (!matches(i)) continue;
      const distance = Math.abs(i - start);
      if (distance < bestDistance) {
        best = i;
        bestDistance = distance;
      }
    }
    if (best < 0) return [];
    start = best;
  }
  const ranges: Range[] = [];
  let current: Range | null = null;
  for (let i = start; i < start + target.length; i++) {
    const item = chars[i];
    if (!item || item.ch === "\n") {
      current = null;
      continue;
    }
    const end = item.pos + item.ch.length;
    if (current && item.pos === current.to) {
      current.to = end;
    } else {
      current = { from: item.pos, to: end };
      ranges.push(current);
    }
  }
  return ranges.filter((range) => range.to > range.from);
}

export function selectionHighlightExtension(
  getState: () => SelectionHighlightState,
) {
  return Extension.create({
    name: "selectionHighlight",
    addProseMirrorPlugins() {
      return [
        new Plugin({
          key: new PluginKey("selectionHighlight"),
          props: {
            decorations(state) {
              const current = getState();
              if (!current?.active || !current.selection)
                return DecorationSet.empty;
              const ranges = selectionRanges(
                state.doc,
                current.offset,
                current.selection,
              );
              if (!ranges.length) return DecorationSet.empty;
              return DecorationSet.create(
                state.doc,
                ranges.map((range) =>
                  Decoration.inline(range.from, range.to, {
                    class: "selection-highlight",
                    "data-selection-highlight": "true",
                  }),
                ),
              );
            },
          },
        }),
      ];
    },
  });
}
