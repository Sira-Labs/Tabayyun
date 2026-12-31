// The Explorer (spec 093): one SQL SELECT over series of the cache, run by the api in a
// process of its own. Types of the route, the table names, and the CSV of a result.
import { apiSend } from "./api";

export const MAX_TABLES = 8;
export const MAX_SQL_CHARS = 20_000;
export const DAY_MS = 86_400_000;
export const DEFAULT_SPAN_MS = 7 * DAY_MS;
const TABLE_NAME = /^[a-z][a-z0-9_]{0,30}$/;
const RESERVED = ["information_schema", "datafusion", "public"];

export type ExplorerLayer = "raw" | "corrected";
/** A table of a query: the series, the name the SQL uses and the layer its rows come from. */
export type ExplorerTable = { seriesId: string; name: string; layer: ExplorerLayer };
export type ExplorerColumn = { name: string; type: string };
export type ExplorerCell = string | number | boolean | null;
export type ExplorerResult = {
  columns: ExplorerColumn[];
  rows: ExplorerCell[][];
  row_count: number;
  truncated: boolean;
  elapsed_ms: number;
  tables: { name: string; rows: number }[];
};
export type ExplorerQuery = { sql: string; tables: ExplorerTable[]; start: string; end: string };

export const explorerApi = {
  query: (q: ExplorerQuery) =>
    apiSend<ExplorerResult>("POST", "/api/explorer/query", {
      sql: q.sql,
      tables: q.tables.map((t) => ({ name: t.name, series_id: t.seriesId, layer: t.layer })),
      start: q.start,
      end: q.end,
    }),
};

/** The length of a text as the api counts it: in code points. `length` counts UTF-16 units,
 * so a character outside the basic plane would count twice. */
export function codePoints(text: string): number {
  return [...text].length;
}

/** The example the editor starts with, over the first table. */
export function exampleSql(table: string): string {
  return `SELECT date_trunc('hour', ts) AS hour, avg(value) AS mean, count(*) AS n\nFROM ${table}\nGROUP BY 1\nORDER BY 1`;
}

/** The first of `s1`, `s2`, … that no table uses yet. */
export function freeName(used: string[]): string {
  for (let n = 1; ; n += 1) if (!used.includes(`s${n}`)) return `s${n}`;
}

/** The tables of a new choice of series: a series that was chosen keeps its name and layer, a
 * new one gets the next free default name and the raw layer. */
export function tablesOf(seriesIds: string[], previous: ExplorerTable[]): ExplorerTable[] {
  const kept = previous.filter((t) => seriesIds.includes(t.seriesId));
  const used = kept.map((t) => t.name);
  return seriesIds.map((seriesId) => {
    const before = kept.find((t) => t.seriesId === seriesId);
    if (before) return before;
    const name = freeName(used);
    used.push(name);
    return { seriesId, name, layer: "raw" as const };
  });
}

/** Why the table names cannot be sent, or null: the rule of the api, said before the request. */
export function tableNameError(tables: ExplorerTable[]): string | null {
  for (const t of tables) {
    if (!TABLE_NAME.test(t.name)) return `Table name "${t.name}": a lower-case letter, then up to 30 lower-case letters, digits or _.`;
    if (RESERVED.includes(t.name)) return `Table name "${t.name}" is reserved.`;
    if (tables.filter((o) => o.name === t.name).length > 1) return `Table name "${t.name}" is used twice.`;
  }
  return null;
}

/** A cell as text: null is empty. */
export function cellText(cell: ExplorerCell): string {
  return cell === null ? "" : String(cell);
}

// A text cell that starts with one of these is a formula to a spreadsheet.
const FORMULA_START = /^[=+\-@\t\r]/;

function csvField(cell: ExplorerCell | string): string {
  let text = cell === null ? "" : String(cell);
  // Only text is guarded: a negative number stays a number.
  if (typeof cell === "string" && FORMULA_START.test(text)) text = `'${text}`;
  return /[",\r\n]/.test(text) ? `"${text.replaceAll('"', '""')}"` : text;
}

/** The shown result as CSV (RFC 4180): a header of the column names, null as an empty field,
 * and text that a spreadsheet would run as a formula prefixed with an apostrophe. */
export function csvOf(result: Pick<ExplorerResult, "columns" | "rows">): string {
  const lines = [result.columns.map((c) => csvField(c.name)).join(",")];
  for (const row of result.rows) lines.push(row.map(csvField).join(","));
  return `${lines.join("\r\n")}\r\n`;
}
