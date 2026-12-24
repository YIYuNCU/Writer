import { describe, it, expect } from "vitest";
import { Editor } from "@tiptap/core";
import { EditorState, TextSelection } from "@tiptap/pm/state";
import StarterKit from "@tiptap/starter-kit";
import {
  createParagraphId,
  docFromBody,
  ensureDocParagraphIds,
  paragraphIdExtension,
} from "./paragraphs";

function createTestState(body: string, highlightId = "") {
  const editor = new Editor({
    extensions: [
      StarterKit.configure({
        bulletList: false,
        orderedList: false,
        listItem: false,
        codeBlock: false,
        blockquote: false,
        heading: false,
        horizontalRule: false,
        link: false,
      }),
      paragraphIdExtension(() => highlightId),
    ],
    content: docFromBody(body),
  });
  const state = EditorState.create({
    doc: editor.state.doc,
    schema: editor.schema,
    plugins: editor.extensionManager.plugins,
  });
  editor.destroy();
  return state;
}

function paragraphIds(state: EditorState): string[] {
  const ids: string[] = [];
  state.doc.forEach((node) => {
    if (node.type.name === "paragraph") ids.push(String(node.attrs.id || ""));
  });
  return ids;
}

function paragraphNosFromDecorations(state: EditorState): string[] {
  const plugin = state.plugins.find((p) =>
    String((p as any).key || "").startsWith("paragraphId"),
  );
  expect(plugin).toBeTruthy();
  const decos = plugin!.props.decorations?.call(plugin!, state) as any;
  const found = decos.find();
  return found.map((d: any) => d.type.attrs["data-paragraph-no"]);
}

describe("paragraph IDs and numbering", () => {
  it("generates unique IDs and deduplicates incoming docs", () => {
    const a = createParagraphId();
    const b = createParagraphId(new Set([a]));
    expect(a.startsWith("p_")).toBe(true);
    expect(a).not.toBe(b);

    const normalized = ensureDocParagraphIds({
      type: "doc",
      content: [
        { type: "paragraph", attrs: { id: "p_keep1" }, content: [{ type: "text", text: "一" }] },
        { type: "paragraph", attrs: { id: "p_keep1" }, content: [{ type: "text", text: "二" }] },
        { type: "paragraph", content: [{ type: "text", text: "三" }] },
      ],
    });
    const ids = normalized.content.map((n: any) => n.attrs.id);
    expect(ids[0]).toBe("p_keep1");
    expect(new Set(ids).size).toBe(3);
    expect(ids.every((id: string) => id.startsWith("p_"))).toBe(true);
  });

  it("keeps paragraph IDs stable on text edits/deletions and numbers every paragraph 1..N", () => {
    let state = createTestState("第一段\n第二段\n第三段");
    const [p1, p2, p3] = paragraphIds(state);
    expect(new Set([p1, p2, p3]).size).toBe(3);
    expect(paragraphNosFromDecorations(state)).toEqual(["1", "2", "3"]);

    // 1) Edit text inside paragraph 2 -> ALL IDs remain unchanged.
    let p2From = 0;
    let p2To = 0;
    state.doc.forEach((node, offset, idx) => {
      if (idx === 1) {
        p2From = offset + 1;
        p2To = offset + 1 + node.textContent.length;
      }
    });
    state = state.apply(state.tr.insertText("修改后的第二段内容", p2From, p2To));
    expect(state.doc.textBetween(0, state.doc.content.size, "\n")).toBe(
      "第一段\n修改后的第二段内容\n第三段",
    );
    expect(paragraphIds(state)).toEqual([p1, p2, p3]);
    expect(paragraphNosFromDecorations(state)).toEqual(["1", "2", "3"]);

    // 2) Delete paragraph 2 -> p1 and p3 stay unchanged, numbering becomes 1, 2.
    let delStart = 0;
    let delEnd = 0;
    state.doc.forEach((node, offset, idx) => {
      if (idx === 1) {
        delStart = offset;
        delEnd = offset + node.nodeSize;
      }
    });
    state = state.apply(state.tr.delete(delStart, delEnd));
    expect(state.doc.textBetween(0, state.doc.content.size, "\n")).toBe("第一段\n第三段");
    expect(paragraphIds(state)).toEqual([p1, p3]);
    expect(paragraphNosFromDecorations(state)).toEqual(["1", "2"]);

    // 3) Split paragraph 1 in the middle -> first half keeps p1, second half gets fresh ID != p1,p2,p3.
    state = state.apply(state.tr.split(3));
    const afterSplit = paragraphIds(state);
    expect(afterSplit.length).toBe(3);
    expect(afterSplit[0]).toBe(p1);
    expect(afterSplit[2]).toBe(p3);
    expect(afterSplit[1]).not.toBe(p1);
    expect(afterSplit[1]).not.toBe(p2);
    expect(afterSplit[1]).not.toBe(p3);
    expect(paragraphNosFromDecorations(state)).toEqual(["1", "2", "3"]);

    // 4) Split at the very start of paragraph 3 -> empty new paragraph gets fresh ID, original text keeps p3!
    let p3Pos = 0;
    state.doc.forEach((_node, offset, idx) => {
      if (idx === 2) p3Pos = offset + 1;
    });
    state = state.apply(
      state.tr.setSelection(TextSelection.create(state.doc, p3Pos)).split(p3Pos),
    );
    const afterHeadSplit = paragraphIds(state);
    expect(afterHeadSplit.length).toBe(4);
    expect(afterHeadSplit[3]).toBe(p3);
    expect(afterHeadSplit[2]).not.toBe(p3);
    expect(new Set(afterHeadSplit).size).toBe(4);
    expect(paragraphNosFromDecorations(state)).toEqual(["1", "2", "3", "4"]);
  });
});
