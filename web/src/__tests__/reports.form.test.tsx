import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { json, renderApp, stubFetch } from "./helpers";
import { PI_ID, REPORT_ID, SOURCES, bodyOf, report } from "./reportsFake";
import { asRole } from "./sourcesFake";

type Sent = { method: string; url: string; body: unknown };

/** A fake backend of the form pages; `answer` decides what a write gets. */
function backend(answer: (sent: Sent) => unknown = () => json(report(), 201), stored = report()) {
  const sent: Sent[] = [];
  const route = (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    if (url === "/api/sources") return { items: SOURCES };
    if (method !== "GET") {
      const write = { method, url, body: bodyOf(init) };
      sent.push(write);
      return answer(write);
    }
    if (url === `/api/reports/${REPORT_ID}`) return stored;
    if (url === `/api/reports/${REPORT_ID}/issues`) return { items: [], next_cursor: null };
    throw new Error(`unexpected ${method} ${url}`);
  };
  return { route, sent };
}

const refusal = (detail: unknown, status = 422) => () => json({ detail }, status);

describe("reports.form (new)", () => {
  it("creates a report from the fields, then opens it", async () => {
    const { route, sent } = backend();
    stubFetch(route, asRole("admin"));
    const user = userEvent.setup();
    const { router } = renderApp("/reports/new");
    await user.type(await screen.findByLabelText("Name"), "Plant A, weekly");
    await user.selectOptions(screen.getByLabelText("Window"), "30");
    await user.type(screen.getByLabelText("Asset prefix (optional)"), "plant/a");
    await user.selectOptions(await screen.findByLabelText("Source (optional)"), await screen.findByRole("option", { name: "Historian" }));

    const cron = screen.getByLabelText("Schedule (cron, UTC, at most once a day)") as HTMLInputElement;
    expect(screen.getByText("Only on request: the report is made when someone asks for it.")).toBeTruthy();
    await user.click(screen.getByRole("button", { name: "Mondays" }));
    expect(cron.value).toBe("0 6 * * 1");
    expect(screen.getByText("Mondays at 06:00 UTC")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Mondays" }).getAttribute("aria-pressed")).toBe("true");

    await user.type(screen.getByLabelText("Recipients (one email address per line)"), "ops@example.org{Enter}boss@example.org");
    await user.click(screen.getByRole("button", { name: "Create report" }));

    await waitFor(() => expect(router.state.location.pathname).toBe(`/reports/${REPORT_ID}`));
    expect(sent).toEqual([
      {
        method: "POST",
        url: "/api/reports",
        body: {
          name: "Plant A, weekly",
          days: 30,
          asset: "plant/a",
          source_id: PI_ID,
          schedule: "0 6 * * 1",
          recipients: ["ops@example.org", "boss@example.org"],
          enabled: true,
        },
      },
    ]);
  });

  it("shows the API's 422 at each field and a taken name at the name", async () => {
    const { route, sent } = backend(
      refusal([
        { field: "schedule", message: "must not fire more than once a day" },
        { field: "recipients", message: "not an email address: a@example.org, b@example.org" },
        { field: "asset", message: "must be one line without control characters" },
        { field: "source_id", message: "unknown source" },
      ]),
    );
    stubFetch(route, asRole("admin"));
    const user = userEvent.setup();
    renderApp("/reports/new");
    await user.type(await screen.findByLabelText("Name"), "Weekly");
    const cron = screen.getByLabelText("Schedule (cron, UTC, at most once a day)");
    await user.type(cron, "0 */6 * * *");
    await user.type(screen.getByLabelText("Recipients (one email address per line)"), "a@example.org, b@example.org");
    await user.click(screen.getByRole("button", { name: "Create report" }));

    expect(await screen.findByText("must not fire more than once a day")).toBeTruthy();
    expect(cron.getAttribute("aria-invalid")).toBe("true");
    expect(cron.getAttribute("aria-describedby")).toBe("report-schedule-error report-schedule-words");
    expect(document.getElementById("report-schedule-error")?.textContent).toBe("must not fire more than once a day");
    expect(document.getElementById("report-recipients-error")?.textContent).toBe("not an email address: a@example.org, b@example.org");
    expect(document.getElementById("report-asset-error")?.textContent).toBe("must be one line without control characters");
    expect(document.getElementById("report-source-error")?.textContent).toBe("unknown source");
    expect(screen.getByLabelText("Name").getAttribute("aria-invalid")).toBeNull();
    // The line with a comma went to the API as one entry: the API decides what an address is.
    expect((sent[0]!.body as { recipients: string[] }).recipients).toEqual(["a@example.org, b@example.org"]);
  });

  it("says that a name is taken", async () => {
    stubFetch(backend(refusal("name_taken", 409)).route, asRole("admin"));
    const user = userEvent.setup();
    renderApp("/reports/new");
    await user.type(await screen.findByLabelText("Name"), "Weekly");
    await user.click(screen.getByRole("button", { name: "Create report" }));
    expect(await screen.findByText("A report with this name already exists.")).toBeTruthy();
    expect(screen.getByLabelText("Name").getAttribute("aria-describedby")).toBe("report-name-error");
  });

  it("drops a field's error when the field is changed, and keeps the others", async () => {
    stubFetch(backend(refusal("name_taken", 409)).route, asRole("admin"));
    const user = userEvent.setup();
    renderApp("/reports/new");
    const schedule = await screen.findByLabelText("Schedule (cron, UTC, at most once a day)");
    await user.type(schedule, "0 6 * *");
    await user.click(screen.getByRole("button", { name: "Create report" }));
    expect(await screen.findByText("Give the report a name.")).toBeTruthy();
    await user.type(screen.getByLabelText("Name"), "Weekly");
    expect(screen.queryByText("Give the report a name.")).toBeNull();
    expect(screen.getByLabelText("Name").getAttribute("aria-invalid")).toBeNull();
    expect(screen.getByText("A schedule has five fields: minute, hour, day of month, month, weekday.")).toBeTruthy();
    // The API's refusal goes the same way once the name is changed.
    await user.type(schedule, " *");
    await user.click(screen.getByRole("button", { name: "Create report" }));
    expect(await screen.findByText("A report with this name already exists.")).toBeTruthy();
    await user.type(screen.getByLabelText("Name"), " 2");
    expect(screen.queryByText("A report with this name already exists.")).toBeNull();
    // A submit the form itself refuses asks nothing: the answer to the old name stays away.
    await user.clear(schedule);
    await user.type(schedule, "0 6 * *");
    await user.click(screen.getByRole("button", { name: "Create report" }));
    expect(screen.getByText("A schedule has five fields: minute, hour, day of month, month, weekday.")).toBeTruthy();
    expect(screen.queryByText("A report with this name already exists.")).toBeNull();
  });

  it("checks the name, the five fields and the ten recipients before it asks the API", async () => {
    const { route, sent } = backend();
    stubFetch(route, asRole("admin"));
    const user = userEvent.setup();
    renderApp("/reports/new");
    await user.type(await screen.findByLabelText("Schedule (cron, UTC, at most once a day)"), "0 6 * *");
    await user.type(
      screen.getByLabelText("Recipients (one email address per line)"),
      Array.from({ length: 11 }, (_, i) => `a${i}@example.org`).join("{Enter}"),
    );
    await user.click(screen.getByRole("button", { name: "Create report" }));
    expect(await screen.findByText("Give the report a name.")).toBeTruthy();
    expect(screen.getByText("A schedule has five fields: minute, hour, day of month, month, weekday.")).toBeTruthy();
    expect(screen.getByText("Give at most 10 addresses.")).toBeTruthy();
    expect(sent).toEqual([]);
  });

  it("is for workspace admins", async () => {
    stubFetch(backend().route, asRole("editor"));
    renderApp("/reports/new");
    expect(await screen.findByText("Only workspace admins create reports.")).toBeTruthy();
    expect(screen.queryByLabelText("Name")).toBeNull();
  });
});

describe("reports.form (edit)", () => {
  it("shows the stored report and sends only what changed", async () => {
    const { route, sent } = backend(() => json(report({ days: 90 })));
    stubFetch(route, asRole("admin"));
    const user = userEvent.setup();
    const { router } = renderApp(`/reports/${REPORT_ID}/edit`);
    expect(((await screen.findByLabelText("Name")) as HTMLInputElement).value).toBe("Plant A, weekly");
    expect(screen.getByRole("heading", { level: 1, name: "Edit report: Plant A, weekly" })).toBeTruthy();
    expect((screen.getByLabelText("Recipients (one email address per line)") as HTMLTextAreaElement).value).toBe("ops@example.org\nboss@example.org");
    expect((screen.getByLabelText("Asset prefix (optional)") as HTMLInputElement).value).toBe("plant/a");

    await user.selectOptions(screen.getByLabelText("Window"), "90");
    await user.click(screen.getByRole("button", { name: "Only on request" }));
    await user.click(screen.getByLabelText(/^Enabled/));
    await user.click(screen.getByRole("button", { name: "Save report" }));

    await waitFor(() => expect(router.state.location.pathname).toBe(`/reports/${REPORT_ID}`));
    expect(sent).toEqual([{ method: "PATCH", url: `/api/reports/${REPORT_ID}`, body: { days: 90, schedule: null, enabled: false } }]);
  });

  it("goes back without a request when nothing changed", async () => {
    const { route, sent } = backend();
    stubFetch(route, asRole("admin"));
    const user = userEvent.setup();
    const { router } = renderApp(`/reports/${REPORT_ID}/edit`);
    await user.click(await screen.findByRole("button", { name: "Save report" }));
    await waitFor(() => expect(router.state.location.pathname).toBe(`/reports/${REPORT_ID}`));
    expect(sent).toEqual([]);
  });
});
