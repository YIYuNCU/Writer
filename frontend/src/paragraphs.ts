import { Extension } from "@tiptap/core";
import { Plugin, PluginKey } from "@tiptap/pm/state";
import { Decoration, DecorationSet } from "@tiptap/pm/view";
import type { Data } from "./store";

const PARAGRAPH_ID_PREFIX = "p_";

function randomHex(length = 12): string {
  const cryptoApi = globalThis.crypto;
  if (cryptoApi?.randomUUID) {
    return cryptoApi.randomUUID().replace(/-/g, "").slice(0, length);
  }
  let out = "";
  while (out.length < length) {
    out += Math.floor(Math.random() * 0xffffffff)
      .toString(16)
      .padStart(8, "0");
  }
  return out.slice(0, length);
}

export function createParagraphId(avoid?: Set<string>): string {
  const blocked = avoid ?? new Set<string>();
  while (true) {
    const id = PARAGRAPH_ID_PREFIX + randomHex(12);
    if (!blocked.has(id)) return id;
  }
}

export function ensureDocParagraphIds(doc: Data): Data {
  if (!doc || doc.type !== "doc" || !Array.isArray(doc.content)) {
    return {
      type: "doc",
      content: [
        {
          type: "paragraph",
          attrs: { id: createParagraphId() },
          content: [],
        },
      ],
    };
  }
  const used = new Set<string>();
  const content = doc.content.map((node: Data) => {
    if (!node || node.type !== "paragraph") return node;
    const rawId =
      typeof node.attrs?.id === "string" ? node.attrs.id.trim() : "";
    const id = rawId && !used.has(rawId) ? rawId : createParagraphId(used);
    used.add(id);
    return {
      ...node,
      attrs: { ...(node.attrs || {}), id },
    };
  });
  return { ...doc, content };
}

export function docFromBody(body: string): Data {
  const used = new Set<string>();
  return {
    type: "doc",
    content: (body || "").split("\n").map((text) => {
      const id = createParagraphId(used);
      used.add(id);
      return {
        type: "paragraph",
        attrs: { id },
        content: text ? [{ type: "text", text }] : [],
      };
    }),
  };
}

export function paragraphIdExtension(getHighlightId?: () => string) {
  return Extension.create({
    name: "paragraphId",

    addGlobalAttributes() {
      return [
        {
          types: ["paragraph"],
          attributes: {
            id: {
              default: null,
              parseHTML: (element) =>
                element.getAttribute("data-paragraph-id") || null,
              renderHTML: (attributes) =>
                attributes.id ? { "data-paragraph-id": attributes.id } : {},
            },
          },
        },
      ];
    },

    addProseMirrorPlugins() {
      const key = new PluginKey("paragraphId");
      return [
        new Plugin({
          key,
          appendTransaction(transactions, oldState, newState) {
            const docChanged = transactions.some((tr) => tr.docChanged);
            const entries: { pos: number; node: any; id: string }[] = [];
            const counts = new Map<string, number>();
            let needsFix = false;

            newState.doc.forEach((node, pos) => {
              if (node.type.name !== "paragraph") return;
              const rawId =
                typeof node.attrs?.id === "string" ? node.attrs.id.trim() : "";
              entries.push({ pos, node, id: rawId });
              if (!rawId) {
                needsFix = true;
              } else {
                const next = (counts.get(rawId) || 0) + 1;
                counts.set(rawId, next);
                if (next > 1) needsFix = true;
              }
            });

            if (!needsFix || (!docChanged && transactions.length > 0 && !needsFix)) {
              return null;
            }

            const oldTextById = new Map<string, string>();
            const blocked = new Set<string>();
            oldState.doc.forEach((node) => {
              if (node.type.name !== "paragraph") return;
              const oldId =
                typeof node.attrs?.id === "string" ? node.attrs.id.trim() : "";
              if (oldId) {
                blocked.add(oldId);
                oldTextById.set(oldId, node.textContent);
              }
            });
            for (const entry of entries) {
              if (entry.id) blocked.add(entry.id);
            }

            // Pick a single winner for each duplicate ID group.
            const grouped = new Map<string, number[]>();
            entries.forEach((entry, idx) => {
              if (!entry.id) return;
              const list = grouped.get(entry.id) || [];
              list.push(idx);
              grouped.set(entry.id, list);
            });

            const keepIndex = new Set<number>();
            for (const [id, indices] of grouped) {
              if (indices.length === 1) {
                keepIndex.add(indices[0]);
                continue;
              }
              const oldText = oldTextById.get(id) || "";
              let winner = indices[0];
              if (oldText) {
                // If Enter was pressed at the very start of a paragraph, the first
                // half becomes empty while the second half retains the original text.
                const exact = indices.find(
                  (i) => entries[i].node.textContent === oldText,
                );
                if (exact !== undefined) {
                  winner = exact;
                } else {
                  const nonEmpty = indices.find(
                    (i) => entries[i].node.textContent.trim().length > 0,
                  );
                  if (nonEmpty !== undefined) winner = nonEmpty;
                }
              }
              keepIndex.add(winner);
            }

            const tr = newState.tr;
            let modified = false;
            entries.forEach((entry, idx) => {
              if (entry.id && keepIndex.has(idx)) return;
              const fresh = createParagraphId(blocked);
              blocked.add(fresh);
              tr.setNodeMarkup(entry.pos, undefined, {
                ...entry.node.attrs,
                id: fresh,
              });
              modified = true;
            });

            if (!modified) return null;
            tr.setMeta("addToHistory", false);
            return tr;
          },

          props: {
            decorations(state) {
              const highlightId = getHighlightId?.() || "";
              const decorations: Decoration[] = [];
              let paragraphNo = 0;
              state.doc.forEach((node, pos) => {
                if (node.type.name !== "paragraph") return;
                paragraphNo += 1;
                const attrs: Record<string, string> = {
                  "data-paragraph-no": String(paragraphNo),
                };
                if (highlightId && node.attrs?.id === highlightId) {
                  attrs.class = "paragraph-jump-highlight";
                }
                decorations.push(
                  Decoration.node(pos, pos + node.nodeSize, attrs),
                );
              });
              return DecorationSet.create(state.doc, decorations);
            },
          },
        }),
      ];
    },
  });
}
