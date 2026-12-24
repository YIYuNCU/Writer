export interface ShortEvent {
  id?: string;
  title: string;
  summary?: string;
  time?: string;
  location?: string;
  characters?: string[];
  beat?: string;
  target_words?: number;
  status?: string;
  paragraph_ids?: string[];
}

export interface ShortState {
  chapter_id: string;
  rev: number;
  events: ShortEvent[];
  next_index: number;
  written: number;
  total: number;
  words: number;
}

export function isWrittenEvent(event: ShortEvent | undefined | null) {
  return ["written", "stale"].includes(event?.status || "");
}

export function nextIndex(events: ShortEvent[] = []) {
  const index = events.findIndex((event) => !isWrittenEvent(event));
  return index < 0 ? events.length : index;
}

export function selectableRange(
  events: ShortEvent[] = [],
  selectedIds: string[] = [],
) {
  const start = nextIndex(events);
  if (start >= events.length) return [];
  const picked = new Set(selectedIds);
  let end = start - 1;
  for (let index = start; index < events.length; index += 1) {
    const id = events[index].id;
    if (id && picked.has(id)) end = index;
  }
  if (end < start) return [];
  return events
    .slice(start, end + 1)
    .map((event) => event.id)
    .filter((id): id is string => !!id);
}

export function toggleSelect(
  events: ShortEvent[] = [],
  selectedIds: string[] = [],
  id: string,
) {
  const current = selectableRange(events, selectedIds);
  if (!id) return current;
  const start = nextIndex(events);
  const index = events.findIndex((event) => event.id === id);
  if (index < start) return current;
  const at = current.indexOf(id);
  if (at >= 0) return current.slice(0, at);
  return events
    .slice(start, index + 1)
    .map((event) => event.id)
    .filter((item): item is string => !!item);
}

export function statusLabel(status: string) {
  return (
    ({
      planned: "待写",
      written: "已写",
      stale: "需复核",
    }) as Record<string, string>
  )[status] || status;
}

export function reorder(events: ShortEvent[] = [], from: number, to: number) {
  const length = events.length;
  if (
    !Number.isInteger(from) ||
    !Number.isInteger(to) ||
    from < 0 ||
    to < 0 ||
    from >= length ||
    to >= length ||
    from === to
  )
    return events;
  const item = events[from];
  if (isWrittenEvent(item)) return events;
  const written = events.filter(isWrittenEvent).length;
  if (to < written) return events;
  const next = [...events];
  next.splice(from, 1);
  next.splice(to, 0, item);
  return next;
}

export function emptyEvent(): ShortEvent {
  return {
    title: "",
    summary: "",
    time: "",
    location: "",
    characters: [],
    beat: "",
    target_words: 0,
    status: "planned",
    paragraph_ids: [],
  };
}
