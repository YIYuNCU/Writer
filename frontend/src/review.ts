import { Extension } from "@tiptap/core";
import { Plugin, PluginKey } from "@tiptap/pm/state";
import { Decoration, DecorationSet } from "@tiptap/pm/view";
import type { Data } from "./store";

export interface IssueLocation {
  index: number;
  issue: Data;
  paragraph: number;
}

export interface ReviewRange {
  from: number;
  to: number;
}

export function normalizeForMatch(text: string): string {
  let out = "";
  for (const ch of text.toLowerCase()) {
    const code = ch.codePointAt(0) || 0;
    if (
      (code >= 48 && code <= 57) ||
      (code >= 97 && code <= 122) ||
      (code >= 0x3400 && code <= 0x4dbf) ||
      (code >= 0x4e00 && code <= 0x9fff)
    )
      out += ch;
  }
  return out;
}

function bigrams(text: string) {
  const set = new Set<string>();
  for (let i = 0; i + 1 < text.length; i++) set.add(text.slice(i, i + 2));
  return set;
}

function overlap(a: string, b: string) {
  if (a.length < 2 || b.length < 2) return 0;
  const left = bigrams(a);
  const right = bigrams(b);
  let hit = 0;
  for (const gram of left) if (right.has(gram)) hit++;
  return hit / Math.max(left.size, 1);
}

function quotesOf(text: string) {
  const values: string[] = [];
  const pattern = /[“「『‘"']([^”」』’"']{2,})[”」』’"']/g;
  let match: RegExpExecArray | null;
  while ((match = pattern.exec(text))) values.push(match[1]);
  return values;
}

export function scoreIssueAgainstLine(
  line: string,
  evidence: string,
  suggestion: string,
) {
  const target = normalizeForMatch(line);
  if (!target) return 0;
  let score = 0;
  for (const quote of [...quotesOf(evidence), ...quotesOf(suggestion)]) {
    const q = normalizeForMatch(quote);
    if (q.length < 2) continue;
    if (target.includes(q)) score += 100 + q.length * 10;
    else if (q.length >= 4) score += overlap(q, target) * Math.min(80, q.length * 4);
  }
  for (const source of [evidence, suggestion]) {
    const value = normalizeForMatch(source);
    if (value.length >= 2) {
      if (target.includes(value)) score += 120 + value.length * 8;
      else if (value.includes(target) && target.length >= 6)
        score += 40 + target.length * 3;
    }
    const segments = source
      .split(/[，。；：、！？,.!?;:\n\t]|……|——|--/)
      .map(normalizeForMatch)
      .filter((item) => item.length >= 3);
    for (const segment of segments) {
      if (target.includes(segment)) score += 30 + segment.length * 6;
      else if (segment.length >= 4)
        score += overlap(segment, target) * Math.min(30, segment.length * 3);
    }
  }
  return score;
}

function compactWithMap(text: string) {
  let value = "";
  const map: number[] = [];
  let offset = 0;
  for (const ch of text) {
    const code = ch.codePointAt(0) || 0;
    if (
      (code >= 48 && code <= 57) ||
      (code >= 97 && code <= 122) ||
      (code >= 0x3400 && code <= 0x4dbf) ||
      (code >= 0x4e00 && code <= 0x9fff)
    ) {
      value += ch.toLowerCase();
      map.push(offset);
    }
    offset += ch.length;
  }
  return { value, map };
}

function longestCommonRun(left: string, right: string) {
  if (!left || !right) return { left: 0, right: 0, length: 0 };
  let previous = new Array(right.length + 1).fill(0);
  let best = { left: 0, right: 0, length: 0 };
  for (let i = 1; i <= left.length; i++) {
    const current = new Array(right.length + 1).fill(0);
    for (let j = 1; j <= right.length; j++) {
      if (left[i - 1] === right[j - 1]) {
        current[j] = previous[j - 1] + 1;
        if (current[j] > best.length)
          best = { left: i - current[j], right: j - current[j], length: current[j] };
      }
    }
    previous = current;
  }
  return best;
}

export function locateIssueRange(text: string, issue: Data): ReviewRange | null {
  if (!text) return null;
  const evidence = String(issue?.evidence || "");
  const suggestion = String(issue?.suggestion || "");
  const rawCandidates = [
    ...quotesOf(evidence),
    ...quotesOf(suggestion),
  ];
  const trimmed = evidence.trim();
  if (trimmed.length >= 2 && !rawCandidates.includes(trimmed))
    rawCandidates.push(trimmed);
  for (const source of [evidence, suggestion]) {
    for (const piece of source.split(/[，。；：、！？,.!?;:\n\t]|……|——|--/)) {
      const cleaned = piece
        .replace(/^[“「『‘"'（(【\[]+|[”」』’"'）)】\]]+$/g, "")
        .trim();
      if (cleaned.length >= 2) rawCandidates.push(cleaned);
    }
  }
  const sorted = rawCandidates
    .filter((item, index, all) => all.indexOf(item) === index)
    .sort((a, b) => b.length - a.length);
  for (const candidate of sorted) {
    const index = text.indexOf(candidate);
    if (index >= 0) return { from: index, to: index + candidate.length };
  }
  const compact = compactWithMap(text);
  if (!compact.value) return null;
  for (const candidate of sorted) {
    const piece = compactWithMap(candidate).value;
    if (piece.length < 2) continue;
    const index = compact.value.indexOf(piece);
    if (index >= 0) {
      const from = compact.map[index];
      const to = compact.map[index + piece.length - 1] + 1;
      return { from, to };
    }
  }
  const normalizedEvidence = normalizeForMatch(evidence);
  if (normalizedEvidence.length >= 4) {
    const run = longestCommonRun(compact.value, normalizedEvidence);
    if (run.length >= 4) {
      const from = compact.map[run.left];
      const to = compact.map[run.left + run.length - 1] + 1;
      return { from, to };
    }
  }
  return null;
}

export function reviewHighlightExtension(getLocations: () => IssueLocation[]) {
  return Extension.create({
    name: "reviewHighlight",
    addProseMirrorPlugins() {
      return [
        new Plugin({
          key: new PluginKey("reviewHighlight"),
          props: {
            decorations(state) {
              const locations = getLocations();
              if (!locations.length) return DecorationSet.empty;
              const byParagraph = new Map<number, IssueLocation[]>();
              for (const location of locations) {
                const list = byParagraph.get(location.paragraph) || [];
                list.push(location);
                byParagraph.set(location.paragraph, list);
              }
              const decorations: Decoration[] = [];
              let childIndex = 0;
              state.doc.forEach((node, offset) => {
                const items = byParagraph.get(childIndex);
                if (items?.length && node.isTextblock) {
                  const text = node.textContent;
                  if (text) {
                    const ranges = new Map<
                      string,
                      { from: number; to: number; major: boolean }
                    >();
                    for (const item of items) {
                      const range =
                        locateIssueRange(text, item.issue) || {
                          from: 0,
                          to: text.length,
                        };
                      if (range.to <= range.from) continue;
                      const key = `${range.from}:${range.to}`;
                      const major = item.issue.severity === "major";
                      const old = ranges.get(key);
                      if (old) old.major = old.major || major;
                      else ranges.set(key, { ...range, major });
                    }
                    for (const [key, range] of ranges) {
                      const [from, to] = key.split(":").map(Number);
                      decorations.push(
                        Decoration.inline(offset + 1 + from, offset + 1 + to, {
                          class: `review-highlight ${range.major ? "major" : "minor"}`,
                          "data-review-paragraph": String(childIndex),
                        }),
                      );
                    }
                  }
                }
                childIndex++;
              });
              return DecorationSet.create(state.doc, decorations);
            },
          },
        }),
      ];
    },
  });
}

export function locateIssueParagraphs(body: string, issues: Data[]): IssueLocation[] {
  const lines = body.split("\n");
  const normalized = lines.map(normalizeForMatch);
  const result: IssueLocation[] = [];
  issues.forEach((issue, index) => {
    if (!issue || issue.resolved || issue.cleared) return;
    const evidence = String(issue.evidence || "");
    const suggestion = String(issue.suggestion || "");
    const anchor = String(issue.anchor || "").trim();
    const given = Number(issue.paragraph);
    const givenValid =
      Number.isInteger(given) &&
      given >= 1 &&
      given <= lines.length &&
      !!lines[given - 1].trim();
    let paragraph = -1;
    if (anchor.length >= 2) {
      const exact = lines.findIndex((line) => line.trim() === anchor);
      if (exact >= 0) paragraph = exact;
    }
    if (paragraph < 0 && anchor) {
      const normAnchor = normalizeForMatch(anchor);
      let best = -1;
      let bestScore = 0;
      normalized.forEach((line, lineIndex) => {
        if (!line) return;
        let score = scoreIssueAgainstLine(lines[lineIndex], anchor, "");
        if (normAnchor && line.includes(normAnchor))
          score += 100 + normAnchor.length * 10;
        else if (normAnchor.includes(line) && line.length >= 6)
          score += 60 + line.length * 3;
        if (normAnchor) score += overlap(normAnchor, line) * 20;
        if (score > bestScore) {
          best = lineIndex;
          bestScore = score;
        }
      });
      if (best >= 0 && bestScore >= 24) paragraph = best;
    }
    if (paragraph < 0) {
      let best = -1;
      let bestScore = 0;
      normalized.forEach((line, lineIndex) => {
        if (!line) return;
        const score = scoreIssueAgainstLine(
          lines[lineIndex],
          evidence,
          suggestion,
        );
        if (score > bestScore) {
          best = lineIndex;
          bestScore = score;
        }
      });
      if (best >= 0 && bestScore >= 12) paragraph = best;
    }
    if (paragraph < 0 && givenValid) paragraph = given - 1;
    if (paragraph < 0) paragraph = 0;
    result.push({ index, issue, paragraph });
  });
  return result;
}
