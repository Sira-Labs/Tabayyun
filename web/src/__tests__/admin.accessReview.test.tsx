import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { describeDetails } from "../pages/admin/Audit";
import { adminRoute, adminState } from "./adminFake";
import { ME, renderApp, stubFetch } from "./helpers";

afterEach(() => vi.restoreAllMocks());

/** What the browser is handed as downloads: the file names. */
function downloads(): string[] {
  const names: string[] = [];
  vi.stubGlobal("URL", Object.assign(URL, { createObjectURL: () => "blob:x", revokeObjectURL: () => undefined }));
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
    names.push(this.download);
  });
  return names;
}

describe("Admin: access review (spec 094)", () => {
  it("downloads the CSV, then records a sign-off for that export and lists it", async () => {
    const state = adminState();
    stubFetch(adminRoute(state));
    const saved = downloads();
    const user = userEvent.setup();
    renderApp("/admin?tab=review");

    await screen.findByRole("heading", { name: "Access review" });
    expect(await screen.findByText("No review has been recorded yet.")).toBeTruthy();
    // Nothing to sign off before an export was downloaded here.
    const record = screen.getByRole("button", { name: "Record review" }) as HTMLButtonElement;
    expect(record.disabled).toBe(true);
    expect(screen.getByText(/Download the CSV first/)).toBeTruthy();

    await user.click(screen.getByRole("button", { name: "Download CSV" }));
    await waitFor(() => expect(saved).toEqual(["tabayyun-access-review-20261231T093000Z.csv"]));
    expect((await screen.findAllByRole("status"))[0]!.textContent).toContain(state.exportSha);
    await waitFor(() => expect(record.disabled).toBe(false));

    const note = screen.getByRole("textbox", { name: "Note" }) as HTMLTextAreaElement;
    expect(note.maxLength).toBe(2000);
    await user.type(note, "  Q4: removed Bo from ops  ");
    await user.click(record);

    const table = await screen.findByRole("table");
    const rows = within(table).getAllByRole("row");
    expect(rows).toHaveLength(2);
    expect(rows[1]!.textContent).toContain("ana@example.org");
    expect(rows[1]!.textContent).toContain("Q4: removed Bo from ops");
    expect(rows[1]!.textContent).toContain("abababababab…");
    expect(state.requests).toEqual([
      { method: "POST", url: "/api/admin/access-review/attestations", body: { sha256: state.exportSha, note: "Q4: removed Bo from ops" } },
    ]);
    expect(note.value).toBe("");
    expect(screen.getByText(/Review recorded at/)).toBeTruthy();
  });

  it("lists past sign-offs newest first and says why one was refused", async () => {
    const state = adminState();
    state.attestations = [
      { id: "a2", created_at: "2026-12-30T08:00:00Z", actor: null, sha256: "cd".repeat(32), note: "" },
      { id: "a1", created_at: "2026-09-30T08:00:00Z", actor: { user_id: "u1", email: "ana@example.org", display_name: "Ana" }, sha256: "ef".repeat(32), note: "Q3" },
    ];
    stubFetch(adminRoute(state));
    downloads();
    const user = userEvent.setup();
    renderApp("/admin?tab=review");

    const rows = within(await screen.findByRole("table")).getAllByRole("row");
    expect(rows.slice(1).map((r) => r.textContent)).toEqual([
      expect.stringContaining("removed user—cdcdcdcdcdcd…"),
      expect.stringContaining("ana@example.orgQ3efefefefefef…"),
    ]);

    await user.click(screen.getByRole("button", { name: "Download CSV" }));
    await waitFor(() => expect((screen.getByRole("button", { name: "Record review" }) as HTMLButtonElement).disabled).toBe(false));
    // The server no longer knows the export (older than 30 days, or another org's).
    state.exported = [];
    await user.click(screen.getByRole("button", { name: "Record review" }));
    expect((await screen.findByRole("alert")).textContent).toContain("Download the CSV again");
    expect(within(screen.getByRole("table")).getAllByRole("row")).toHaveLength(3);
  });

  it("says so when the download fails and keeps the sign-off closed", async () => {
    const state = adminState();
    const route = adminRoute(state);
    stubFetch((url, init) =>
      url.startsWith("/api/admin/access-review?") ? new Response(JSON.stringify({ detail: "forbidden" }), { status: 403 }) : route(url, init),
    );
    const saved = downloads();
    const user = userEvent.setup();
    renderApp("/admin?tab=review");
    await user.click(await screen.findByRole("button", { name: "Download CSV" }));
    expect((await screen.findByRole("alert")).textContent).toBe("Could not download the access list: Your role does not allow this.");
    expect(saved).toEqual([]);
    expect((screen.getByRole("button", { name: "Record review" }) as HTMLButtonElement).disabled).toBe(true);
  });

  it("is a tab of org admins only", async () => {
    stubFetch(adminRoute(adminState()), { me: { ...ME, role: "member" } });
    renderApp("/admin?tab=review");
    const nav = await screen.findByRole("navigation", { name: "Admin sections" });
    expect(within(nav).queryByRole("link", { name: "Access review" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Access review" })).toBeNull();
  });

  it("shows the events of spec 094 in the audit log like any other", () => {
    expect(describeDetails({ format: "csv", sha256: "ab12", rows: { members: 4, teams: 2 } })).toBe(
      "format: csv · sha256: ab12 · rows: members 4, teams 2",
    );
    expect(describeDetails({ removed: 12, older_than: "2026-09-01T00:00:00.000000Z", retention_days: 120 })).toBe(
      "removed: 12 · older_than: 2026-09-01T00:00:00.000000Z · retention_days: 120",
    );
  });
});
