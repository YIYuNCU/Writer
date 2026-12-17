export interface DiffRow {
  left?: string;
  right?: string;
  leftNo?: number;
  rightNo?: number;
  type: "same" | "change" | "del" | "add";
}

function splitLines(text: string) {
  return (text || "").replace(/\r\n/g, "\n").split("\n");
}

export function diffRows(
  leftText: string,
  rightText: string,
  maxCells = 600000,
): DiffRow[] {
  const a = splitLines(leftText);
  const b = splitLines(rightText);
  const n = a.length;
  const m = b.length;
  if (n * m > maxCells) {
    return naive(a, b);
  }
  const dp: Uint32Array[] = Array.from(
    { length: n + 1 },
    () => new Uint32Array(m + 1),
  );
  for (let i = n - 1; i >= 0; i--) {
    for (let j = m - 1; j >= 0; j--) {
      if (a[i] === b[j]) dp[i][j] = dp[i + 1][j + 1] + 1;
      else dp[i][j] = Math.max(dp[i + 1][j], dp[i][j + 1]);
    }
  }
  type Op = { kind: "same" | "del" | "add"; line: string };
  const ops: Op[] = [];
  let i = 0;
  let j = 0;
  while (i < n && j < m) {
    if (a[i] === b[j]) {
      ops.push({ kind: "same", line: a[i] });
      i++;
      j++;
    } else if (dp[i + 1][j] >= dp[i][j + 1]) {
      ops.push({ kind: "del", line: a[i++] });
    } else {
      ops.push({ kind: "add", line: b[j++] });
    }
  }
  while (i < n) ops.push({ kind: "del", line: a[i++] });
  while (j < m) ops.push({ kind: "add", line: b[j++] });
  return pair(ops);
}

function naive(a: string[], b: string[]): DiffRow[] {
  const rows: DiffRow[] = [];
  const len = Math.max(a.length, b.length);
  let ln = 0;
  let rn = 0;
  for (let i = 0; i < len; i++) {
    const l = i < a.length ? a[i] : undefined;
    const r = i < b.length ? b[i] : undefined;
    if (l === r) {
      rows.push({ left: l, right: r, leftNo: ++ln, rightNo: ++rn, type: "same" });
    } else {
      if (l !== undefined) rows.push({ left: l, leftNo: ++ln, type: "del" });
      if (r !== undefined) rows.push({ right: r, rightNo: ++rn, type: "add" });
    }
  }
  return rows;
}

function pair(ops: { kind: "same" | "del" | "add"; line: string }[]): DiffRow[] {
  const rows: DiffRow[] = [];
  let ln = 0;
  let rn = 0;
  let k = 0;
  while (k < ops.length) {
    const op = ops[k];
    if (op.kind === "same") {
      rows.push({
        left: op.line,
        right: op.line,
        leftNo: ++ln,
        rightNo: ++rn,
        type: "same",
      });
      k++;
      continue;
    }
    const dels: string[] = [];
    const adds: string[] = [];
    while (k < ops.length && ops[k].kind !== "same") {
      if (ops[k].kind === "del") dels.push(ops[k].line);
      else adds.push(ops[k].line);
      k++;
    }
    const count = Math.max(dels.length, adds.length);
    for (let x = 0; x < count; x++) {
      const l = x < dels.length ? dels[x] : undefined;
      const r = x < adds.length ? adds[x] : undefined;
      rows.push({
        left: l,
        right: r,
        leftNo: l !== undefined ? ++ln : undefined,
        rightNo: r !== undefined ? ++rn : undefined,
        type: l !== undefined && r !== undefined ? "change" : l !== undefined ? "del" : "add",
      });
    }
  }
  return rows;
}

export function summary(rows: DiffRow[]) {
  return {
    added: rows.filter((r) => r.type === "add" || r.type === "change").length,
    removed: rows.filter((r) => r.type === "del" || r.type === "change").length,
  };
}
