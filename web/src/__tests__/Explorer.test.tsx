import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { codePoints, csvOf, freeName, tableNameError, tablesOf, type ExplorerResult } from "../explorer";
import { json, renderApp, stubFetch } from "./helpers";

// jsdom has no object URLs: what the page offers as a download is recorded.
const saved = vi.hoisted(() => [] as { name: string; blob: Blob }[]);
vi.mock("../download", () => ({
  saveFile: (name: string, blob: Blob) => {
    saved.push({ name, blob });
  },
}));

const IDS = ["5e7a1c2b-0000-4000-8000-000000000001", "5e7a1c2b-0000-4000-8000-000000000002", "5e7a1c2b-0000-4000-8000-000000000003"];
const NAMES = ["Flow north", "Level tank", "Pressure"];
const RESULT: ExplorerResult = {
  columns: [
    { name: "hour", type: "timestamp[ns, tz=UTC]" },
    { name: "mean", type: "double" },
    { name: "note", type: "string" },
  ],
  rows: [
    ["2026-12-01T00:00:00Z", 4.25, 'said "hi", twice'],
    ["2026-12-01T01:00:00Z", null, "=SUM(A1)"],
    ["2026-12-01T02:00:00Z", -3, null],
  ],
  row_count: 3,
  truncated: false,
  elapsed_ms: 41,
  tables: [{ name: "s1", rows: 168 }],
};

type Sent = { sql: string; tables: { name: string; series_id: string; layer: string }[]; start: string; end: string };

/** The series catalogue and the query route; `answer` decides what a query returns. */
function backend(answer: (sent: Sent) => unknown = () => RESULT) {
  const asked: Sent[] = [];
  stubFetch((url, init) => {
    const path = url.split("?")[0]!;
    if (path === "/api/explorer/query" && init?.method === "POST") {
      const sent = JSON.parse(String(init.body)) as Sent;
      asked.push(sent);
      return answer(sent);
    }
    if (path === "/api/series") {
      return {
        items: IDS.map((id, n) => ({ id, source_id: "s", external_id: `e${n}`, name: NAMES[n], unit: "m3/h", kind: "measurement", latest_score: null, corrected_score: null, open_findings: 0, last_run_at: null })),
        next_cursor: null,
      };
    }
    if (path.startsWith("/api/series/")) {
      const n = IDS.indexOf(path.slice("/api/series/".length));
      return n === -1 ? json({ detail: "series not found" }, 404) : { id: IDS[n], name: NAMES[n], unit: "m3/h" };
    }
    throw new Error(`unexpected ${url}`);
  });
  return asked;
}

/** Open the page and choose the first `count` series of the catalogue. */
async function choose(count: number) {
  const user = userEvent.setup();
  renderApp("/explorer");
  const catalogue = await screen.findByRole("list", { name: "Catalogue" });
  for (const name of NAMES.slice(0, count)) await user.click(within(catalogue).getByRole("checkbox", { name: new RegExp(name) }));
  await user.click(screen.getByRole("button", { name: "Use these series" }));
  await screen.findByRole("list", { name: "Tables" });
  return user;
}

function setWindow(from: string, to: string) {
  fireEvent.change(screen.getByLabelText("From"), { target: { value: from } });
  fireEvent.change(screen.getByLabelText("To"), { target: { value: to } });
}

function cellsOf(table: HTMLElement): string[][] {
  return within(table)
    .getAllByRole("row")
    .map((row) => within(row).queryAllByRole("cell").map((c) => c.textContent ?? ""))
    .filter((cells) => cells.length > 0);
}

beforeEach(() => {
  saved.length = 0;
});

describe("Explorer", () => {
  it("is in the navigation and starts with the series picker, the last seven days and an example", async () => {
    backend();
    renderApp("/");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("link", { name: "Explorer" }));
    expect(await screen.findByRole("heading", { name: "Explorer" })).toBeTruthy();
    expect(await screen.findByRole("list", { name: "Catalogue" })).toBeTruthy();
    expect((screen.getByLabelText("SQL") as HTMLTextAreaElement).value).toContain("FROM s1");
    const from = Date.parse((screen.getByLabelText("From") as HTMLInputElement).value);
    const to = Date.parse((screen.getByLabelText("To") as HTMLInputElement).value);
    expect(to - from).toBe(7 * 86_400_000);
    expect(Math.abs(Date.now() - to)).toBeLessThan(120_000);
  });

  it("runs a query over the chosen series and shows the result", async () => {
    const asked = backend();
    const user = await choose(2);
    expect((screen.getByLabelText("Table name of Flow north") as HTMLInputElement).value).toBe("s1");
    expect((screen.getByLabelText("Table name of Level tank") as HTMLInputElement).value).toBe("s2");
    await user.clear(screen.getByLabelText("Table name of Level tank"));
    await user.type(screen.getByLabelText("Table name of Level tank"), "level");
    await user.selectOptions(screen.getByLabelText("Layer of Level tank"), "corrected");
    // The test runs in Asia/Riyadh (UTC+3): the inputs are local time, the request is UTC.
    setWindow("2026-12-01T03:00", "2026-12-08T03:00");
    fireEvent.change(screen.getByLabelText("SQL"), { target: { value: "SELECT * FROM s1 JOIN level USING (ts)" } });
    await user.click(screen.getByRole("button", { name: "Run" }));

    const table = await screen.findByRole("table", { name: "Result" });
    expect(asked).toEqual([
      {
        sql: "SELECT * FROM s1 JOIN level USING (ts)",
        tables: [
          { name: "s1", series_id: IDS[0], layer: "raw" },
          { name: "level", series_id: IDS[1], layer: "corrected" },
        ],
        start: "2026-12-01T00:00:00.000Z",
        end: "2026-12-08T00:00:00.000Z",
      },
    ]);
    expect(within(table).getAllByRole("columnheader").map((h) => [h.textContent, h.getAttribute("title")])).toEqual([
      ["hour", "timestamp[ns, tz=UTC]"],
      ["mean", "double"],
      ["note", "string"],
    ]);
    expect(cellsOf(table)).toEqual([
      ["2026-12-01T00:00:00Z", "4.25", 'said "hi", twice'],
      ["2026-12-01T01:00:00Z", "null", "=SUM(A1)"],
      ["2026-12-01T02:00:00Z", "-3", "null"],
    ]);
    expect(screen.getByRole("status").textContent).toBe("3 rows in 41 ms");
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("runs with Ctrl+Enter and with ⌘+Enter in the editor", async () => {
    const asked = backend();
    const user = await choose(1);
    const editor = screen.getByLabelText("SQL");
    await user.click(editor);
    await user.keyboard("{Control>}{Enter}{/Control}");
    await screen.findByRole("table", { name: "Result" });
    await user.keyboard("{Meta>}{Enter}{/Meta}");
    await waitFor(() => expect(asked).toHaveLength(2));
    // Enter alone is a new line.
    await user.keyboard("{Enter}");
    expect(asked).toHaveLength(2);
    expect((editor as HTMLTextAreaElement).value.endsWith("\n")).toBe(true);
  });

  it("does not start a second query from the keyboard while one runs", async () => {
    let finish: (value: unknown) => void = () => undefined;
    const asked = backend(() => new Promise((resolve) => (finish = resolve)));
    const user = await choose(1);
    const editor = screen.getByLabelText("SQL");
    await user.click(editor);
    await user.keyboard("{Control>}{Enter}{/Control}");
    expect(await screen.findByRole("button", { name: "Running…" })).toHaveProperty("disabled", true);
    await user.keyboard("{Control>}{Enter}{/Control}");
    await user.keyboard("{Meta>}{Enter}{/Meta}");
    expect(asked).toHaveLength(1);
    finish(RESULT);
    await screen.findByRole("table", { name: "Result" });
    await user.keyboard("{Control>}{Enter}{/Control}");
    await waitFor(() => expect(asked).toHaveLength(2));
  });

  it("counts the query's length in code points, as the api does, and cuts nothing", async () => {
    const asked = backend();
    const user = await choose(1);
    const editor = screen.getByLabelText("SQL") as HTMLTextAreaElement;
    expect(editor.getAttribute("maxlength")).toBeNull();
    // 20 000 characters, 39 991 UTF-16 units: the api accepts it, so the page sends it whole.
    const fits = `SELECT '${"😀".repeat(19_991)}'`;
    expect(fits.length).toBe(39_991);
    fireEvent.change(editor, { target: { value: fits } });
    await user.click(screen.getByRole("button", { name: "Run" }));
    await screen.findByRole("table", { name: "Result" });
    expect(asked.map((a) => a.sql)).toEqual([fits]);
    // One more is too long, and is said, not cut.
    fireEvent.change(editor, { target: { value: `${fits} ` } });
    expect(editor.value).toBe(`${fits} `);
    await user.click(screen.getByRole("button", { name: "Run" }));
    expect((await screen.findByRole("alert")).textContent).toBe("The query is longer than 20000 characters.");
    expect(asked).toHaveLength(1);
  });

  it("shows the api's message under the editor and keeps no stale result", async () => {
    let fail = false;
    backend(() =>
      fail ? json({ detail: { code: "explorer_not_read_only", message: "only a single SELECT query is accepted" } }, 422) : RESULT,
    );
    const user = await choose(1);
    await user.click(screen.getByRole("button", { name: "Run" }));
    await screen.findByRole("table", { name: "Result" });
    fail = true;
    fireEvent.change(screen.getByLabelText("SQL"), { target: { value: "DROP TABLE s1" } });
    await user.click(screen.getByRole("button", { name: "Run" }));
    expect((await screen.findByRole("alert")).textContent).toBe("The query did not run: only a single SELECT query is accepted");
    expect(screen.queryByRole("table", { name: "Result" })).toBeNull();
  });

  it("shows a timeout and a busy answer as the api words them", async () => {
    const answers = [
      json({ detail: { code: "explorer_timeout", message: "the query ran longer than 10 s and was stopped" } }, 408),
      json({ detail: { code: "explorer_busy", message: "too many queries are running; try again in a moment" } }, 429),
    ];
    backend(() => answers.shift());
    const user = await choose(1);
    await user.click(screen.getByRole("button", { name: "Run" }));
    expect((await screen.findByRole("alert")).textContent).toContain("the query ran longer than 10 s and was stopped");
    await user.click(screen.getByRole("button", { name: "Run" }));
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("too many queries are running"));
  });

  it("says when the result was cut", async () => {
    backend(() => ({ ...RESULT, truncated: true, row_count: 3 }));
    const user = await choose(1);
    await user.click(screen.getByRole("button", { name: "Run" }));
    await screen.findByRole("table", { name: "Result" });
    expect(screen.getByRole("status").textContent).toBe("3 rows in 41 ms · truncated: more rows exist than are shown");
  });

  it("refuses what the api would refuse before it asks", async () => {
    const asked = backend();
    const user = await choose(2);
    await user.clear(screen.getByLabelText("Table name of Level tank"));
    await user.type(screen.getByLabelText("Table name of Level tank"), "s1");
    await user.click(screen.getByRole("button", { name: "Run" }));
    expect((await screen.findByRole("alert")).textContent).toBe('Table name "s1" is used twice.');
    await user.clear(screen.getByLabelText("Table name of Level tank"));
    await user.type(screen.getByLabelText("Table name of Level tank"), "Level-2");
    await user.click(screen.getByRole("button", { name: "Run" }));
    expect(screen.getByRole("alert").textContent).toContain('Table name "Level-2"');
    await user.clear(screen.getByLabelText("Table name of Level tank"));
    await user.type(screen.getByLabelText("Table name of Level tank"), "s2");
    setWindow("2026-12-08T03:00", "2026-12-01T03:00");
    await user.click(screen.getByRole("button", { name: "Run" }));
    expect(screen.getByRole("alert").textContent).toBe("To must be later than From.");
    setWindow("2026-12-01T03:00", "");
    await user.click(screen.getByRole("button", { name: "Run" }));
    expect(screen.getByRole("alert").textContent).toBe("Enter both From and To.");
    expect(asked).toEqual([]);
    setWindow("2026-12-01T03:00", "2026-12-08T03:00");
    await user.click(screen.getByRole("button", { name: "Run" }));
    await screen.findByRole("table", { name: "Result" });
    expect(asked).toHaveLength(1);
  });

  it("keeps a table's name and layer when the series are changed", async () => {
    backend();
    const user = await choose(2);
    await user.clear(screen.getByLabelText("Table name of Flow north"));
    await user.type(screen.getByLabelText("Table name of Flow north"), "flow");
    await user.click(screen.getByRole("button", { name: "Change series" }));
    const catalogue = await screen.findByRole("list", { name: "Catalogue" });
    await user.click(within(catalogue).getByRole("checkbox", { name: /Level tank/ }));
    await user.click(within(catalogue).getByRole("checkbox", { name: /Pressure/ }));
    await user.click(screen.getByRole("button", { name: "Use these series" }));
    await screen.findByRole("list", { name: "Tables" });
    expect((screen.getByLabelText("Table name of Flow north") as HTMLInputElement).value).toBe("flow");
    expect((screen.getByLabelText("Table name of Pressure") as HTMLInputElement).value).toBe("s1");
    expect(screen.queryByLabelText("Table name of Level tank")).toBeNull();
  });

  it("downloads the shown result as CSV made in the browser", async () => {
    const asked = backend();
    const user = await choose(1);
    await user.click(screen.getByRole("button", { name: "Run" }));
    await screen.findByRole("table", { name: "Result" });
    await user.click(screen.getByRole("button", { name: "Download CSV" }));
    expect(saved).toHaveLength(1);
    expect(saved[0]!.name).toBe("explorer.csv");
    expect(saved[0]!.blob.type).toBe("text/csv;charset=utf-8");
    expect(await saved[0]!.blob.text()).toBe(
      'hour,mean,note\r\n2026-12-01T00:00:00Z,4.25,"said ""hi"", twice"\r\n2026-12-01T01:00:00Z,,\'=SUM(A1)\r\n2026-12-01T02:00:00Z,-3,\r\n',
    );
    // No second request: the file is the rows on the page.
    expect(asked).toHaveLength(1);
  });
});

describe("explorer helpers", () => {
  it("gives new tables the next free default name", () => {
    expect(freeName([])).toBe("s1");
    expect(freeName(["s1", "s3"])).toBe("s2");
    const first = tablesOf(["a", "b"], []);
    expect(first).toEqual([
      { seriesId: "a", name: "s1", layer: "raw" },
      { seriesId: "b", name: "s2", layer: "raw" },
    ]);
    const renamed = [{ seriesId: "b", name: "s1", layer: "corrected" as const }];
    expect(tablesOf(["c", "b"], renamed)).toEqual([
      { seriesId: "c", name: "s2", layer: "raw" },
      { seriesId: "b", name: "s1", layer: "corrected" },
    ]);
  });

  it("counts code points", () => {
    expect([codePoints(""), codePoints("abc"), codePoints("a😀b"), codePoints("é")]).toEqual([0, 3, 3, 1]);
    expect("a😀b".length).toBe(4);
  });

  it("checks table names as the api does", () => {
    const table = (name: string) => ({ seriesId: name, name, layer: "raw" as const });
    expect(tableNameError([table("a"), table("b_2"), table("a".repeat(31))])).toBeNull();
    for (const bad of ["", "A", "1a", "_a", "a-b", "a b", "a".repeat(32), "public", "datafusion", "information_schema"]) {
      expect(tableNameError([table(bad)]), bad).not.toBeNull();
    }
  });

  it("writes CSV with quoting, empty nulls and no formulas", () => {
    const csv = csvOf({
      columns: [
        { name: "a,b", type: "string" },
        { name: "n", type: "int64" },
      ],
      rows: [
        ["line\nbreak", 1],
        ["+1+1", -1],
        ["@cmd", null],
        ["-x", 0],
        [null, true as unknown as number],
      ],
    });
    expect(csv).toBe('"a,b",n\r\n"line\nbreak",1\r\n\'+1+1,-1\r\n\'@cmd,\r\n\'-x,0\r\n,true\r\n');
  });
});
