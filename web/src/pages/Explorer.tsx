import { useMutation, useQueries } from "@tanstack/react-query";
import { useState, type FormEvent, type KeyboardEvent } from "react";
import { api } from "../api";
import { buttonClass } from "../components/Brand";
import { NotLicensed } from "../components/Licence";
import { saveFile } from "../download";
import {
  DEFAULT_SPAN_MS,
  MAX_SQL_CHARS,
  MAX_TABLES,
  cellText,
  codePoints,
  csvOf,
  exampleSql,
  explorerApi,
  tableNameError,
  tablesOf,
  type ExplorerLayer,
  type ExplorerResult,
  type ExplorerTable,
} from "../explorer";
import { featureNotLicensed } from "../licence";
import { ErrorLine, inputClass, linkButtonClass, panelClass, selectClass } from "./admin/ui";
import { SeriesPicker } from "./compare/SeriesPicker";
import { localInput, nsOfInput } from "./SeriesDetail";

const NS_PER_MS = 1e6;
const MINUTE_MS = 60_000;

/** The last seven days up to the current minute, as the window's two inputs show them. */
function defaultWindow(): { from: string; to: string } {
  const to = Math.floor(Date.now() / MINUTE_MS) * MINUTE_MS;
  return { from: localInput((to - DEFAULT_SPAN_MS) * NS_PER_MS), to: localInput(to * NS_PER_MS) };
}

/** The ISO instant of a ns timestamp. */
function isoOf(ns: number): string {
  return new Date(ns / NS_PER_MS).toISOString();
}

/** `/explorer`: choose up to eight series and a window, write one SELECT, see the rows. */
export function Explorer() {
  const [tables, setTables] = useState<ExplorerTable[]>([]);
  const [choosing, setChoosing] = useState(true);
  const [range, setRange] = useState(defaultWindow);
  const [sql, setSql] = useState(exampleSql("s1"));
  const [problem, setProblem] = useState<string | null>(null);
  const run = useMutation({ mutationFn: explorerApi.query });
  // The Explorer is a feature a licence can leave out (spec 095): a panel, not an error.
  const notLicensed = featureNotLicensed(run.error);
  const names = useQueries({
    queries: tables.map((t) => ({ queryKey: ["series", t.seriesId], queryFn: () => api.getSeries(t.seriesId), retry: false })),
  });

  const edit = (seriesId: string, change: Partial<ExplorerTable>) =>
    setTables((prev) => prev.map((t) => (t.seriesId === seriesId ? { ...t, ...change } : t)));

  const submit = () => {
    // The Run button is disabled while a query runs; the keyboard shortcut comes here too.
    if (run.isPending) return;
    const from = nsOfInput(range.from);
    const to = nsOfInput(range.to);
    if (tables.length === 0) return setProblem("Choose at least one series.");
    const nameProblem = tableNameError(tables);
    if (nameProblem) return setProblem(nameProblem);
    if (!Number.isFinite(from) || !Number.isFinite(to)) return setProblem("Enter both From and To.");
    if (to <= from) return setProblem("To must be later than From.");
    if (!sql.trim()) return setProblem("Write a query.");
    if (codePoints(sql) > MAX_SQL_CHARS) return setProblem(`The query is longer than ${MAX_SQL_CHARS} characters.`);
    setProblem(null);
    run.mutate({ sql, tables, start: isoOf(from), end: isoOf(to) });
  };
  const onSubmit = (e: FormEvent) => {
    e.preventDefault();
    submit();
  };
  const onKey = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      submit();
    }
  };

  return (
    <section className="space-y-4">
      <header className="space-y-1">
        <h1 className="text-xl font-semibold">Explorer</h1>
        <p className="text-sm text-slate-600 dark:text-slate-400">
          One SQL SELECT over cached series. Each series is a table with the columns <code>ts</code>, <code>value</code> and <code>quality</code>;
          a query only reads, and is stopped when it runs too long.
        </p>
      </header>

      <div className={panelClass}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <h2 className="font-medium">Tables</h2>
          {!choosing && (
            <button type="button" className={linkButtonClass} onClick={() => setChoosing(true)}>
              Change series
            </button>
          )}
        </div>
        {choosing ? (
          <SeriesPicker
            initial={tables.map((t) => t.seriesId)}
            min={1}
            max={MAX_TABLES}
            submitLabel="Use these series"
            onSubmit={(ids) => {
              setTables((prev) => tablesOf(ids, prev));
              setChoosing(false);
            }}
          />
        ) : (
          <ul aria-label="Tables" className="space-y-2 pt-2 text-sm">
            {tables.map((t, i) => {
              const seriesName = names[i]?.data?.name ?? t.seriesId;
              return (
                <li key={t.seriesId} className="flex flex-wrap items-end gap-3">
                  <label className="flex flex-col gap-1">
                    Table name
                    <input
                      className={`${inputClass} font-mono`}
                      aria-label={`Table name of ${seriesName}`}
                      value={t.name}
                      maxLength={31}
                      spellCheck={false}
                      onChange={(e) => edit(t.seriesId, { name: e.target.value })}
                    />
                  </label>
                  <label className="flex flex-col gap-1">
                    Layer
                    <select
                      className={selectClass}
                      aria-label={`Layer of ${seriesName}`}
                      value={t.layer}
                      onChange={(e) => edit(t.seriesId, { layer: e.target.value as ExplorerLayer })}
                    >
                      <option value="raw">Raw</option>
                      <option value="corrected">Corrected</option>
                    </select>
                  </label>
                  <span className="break-all pb-2">{seriesName}</span>
                </li>
              );
            })}
          </ul>
        )}
      </div>

      <form onSubmit={onSubmit} aria-label="Query" className="space-y-3">
        <div className="flex flex-wrap items-end gap-2">
          <label className="flex flex-col gap-1 text-sm">
            From
            <input type="datetime-local" className={inputClass} value={range.from} onChange={(e) => setRange({ ...range, from: e.target.value })} />
          </label>
          <label className="flex flex-col gap-1 text-sm">
            To
            <input type="datetime-local" className={inputClass} value={range.to} onChange={(e) => setRange({ ...range, to: e.target.value })} />
          </label>
          <button type="button" className={linkButtonClass} onClick={() => setRange(defaultWindow())}>
            Last 7 days
          </button>
        </div>
        <label className="flex flex-col gap-1 text-sm">
          SQL
          <textarea
            className="min-h-40 rounded border border-slate-300 bg-white p-3 font-mono text-sm dark:border-slate-700 dark:bg-slate-900"
            value={sql}
            spellCheck={false}
            aria-describedby="explorer-sql-hint"
            onChange={(e) => setSql(e.target.value)}
            onKeyDown={onKey}
          />
        </label>
        <p id="explorer-sql-hint" className="text-xs text-slate-600 dark:text-slate-400">
          Ctrl+Enter or ⌘+Enter runs the query.
        </p>
        <button type="submit" className={buttonClass} disabled={run.isPending}>
          {run.isPending ? "Running…" : "Run"}
        </button>
        {problem && (
          <p role="alert" className="text-sm text-red-700 dark:text-red-400">
            {problem}
          </p>
        )}
        {!problem && !notLicensed && <ErrorLine error={run.error} prefix="The query did not run" />}
        {!problem && notLicensed && <NotLicensed feature={notLicensed} />}
      </form>

      {run.data && !run.isPending && <Result result={run.data} />}
    </section>
  );
}

/** The rows of a result with their count, the time the query took and a note when cut. */
function Result({ result }: { result: ExplorerResult }) {
  const download = () => saveFile("explorer.csv", new Blob([csvOf(result)], { type: "text/csv;charset=utf-8" }));
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2 text-sm">
        <p role="status">
          {result.row_count} {result.row_count === 1 ? "row" : "rows"} in {result.elapsed_ms} ms
          {result.truncated && <span className="font-medium"> · truncated: more rows exist than are shown</span>}
        </p>
        <button type="button" className={buttonClass} onClick={download} disabled={result.columns.length === 0}>
          Download CSV
        </button>
      </div>
      <div className="max-h-[32rem] overflow-auto rounded border border-slate-200 dark:border-slate-800">
        <table aria-label="Result" className="w-full border-collapse text-left text-sm">
          <thead className="sticky top-0 bg-slate-100 dark:bg-slate-800">
            <tr>
              {result.columns.map((c, i) => (
                <th key={i} scope="col" title={c.type} className="px-3 py-2 font-medium">
                  {c.name}
                </th>
              ))}
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-200 font-mono dark:divide-slate-800">
            {result.rows.map((row, r) => (
              <tr key={r}>
                {row.map((cell, c) => (
                  <td key={c} className={`px-3 py-1 ${cell === null ? "text-slate-500" : ""} ${typeof cell === "number" ? "text-right tabular-nums" : ""}`}>
                    {cell === null ? "null" : cellText(cell)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
