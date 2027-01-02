import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { dialogs } from "../pages/admin/ui";
import { adminRoute, adminState, type AdminState } from "./adminFake";
import { WORKSPACE, renderApp, stubFetch } from "./helpers";
import { MEMBER, asRole } from "./sourcesFake";
import { FROM, NED, TO, TOKEN, refusal, share, withShares } from "./sharesFake";
import { SID, backend } from "./correctionsFake";

// jsdom has no canvas: the uPlot wrapper is replaced.
vi.mock("../components/chart/uplot", () => ({
  createPlot: () => ({ setData: vi.fn(), redraw: vi.fn(), setSize: vi.fn(), destroy: vi.fn(), setSelect: vi.fn(), over: document.createElement("div") }),
}));

const LINK = share({
  id: "50000000-0000-4000-8000-000000000001",
  label: "for the contractor",
  scope: { layer: "raw", window: { from_ns: FROM, to_ns: TO } },
  has_password: true,
  view_count: 3,
  last_viewed_at: "2026-12-03T09:30:00Z",
});
const GRANT = share({
  id: "50000000-0000-4000-8000-000000000002",
  resource_type: "findings",
  resource_id: null,
  resource_name: null,
  subject: { type: "user", id: NED.id, name: "Ned" },
  scope: { filter: { status: ["open", "acked"], severity: ["high", "critical"] }, window: { last_days: 30 } },
  expires_at: null,
  created_by: { id: "u2", name: "Mia" },
});
const ENDED = share({
  id: "50000000-0000-4000-8000-000000000003",
  resource_type: "overview",
  resource_id: null,
  resource_name: null,
  subject: { type: "team", id: "t1", name: "Contractors" },
  scope: { days: 90 },
  state: "revoked",
  ended_at: "2026-12-02T00:00:00Z",
  created_by: null,
});

function admin(shares = [LINK, GRANT, ENDED], options: Parameters<typeof stubFetch>[1] = {}, state: AdminState = adminState()) {
  stubFetch(adminRoute(state), options);
  return { fake: withShares({ shares }), state };
}

const table = async () => within(await screen.findByRole("table", { name: "Shares" }));
const cells = (row: HTMLElement) => within(row).getAllByRole("cell").map((c) => c.textContent);

describe("admin.shares", () => {
  it("lists the workspace's live shares: what, to whom, the scope's sentence, expiry, views, who, state", async () => {
    const { fake } = admin();
    renderApp("/admin?tab=shares");
    const nav = await screen.findByRole("navigation", { name: "Admin sections" });
    expect(within(nav).getByRole("link", { name: "Shares" }).getAttribute("aria-current")).toBe("page");
    expect(await screen.findByRole("heading", { name: "Shares of default" })).toBeTruthy();
    const rows = (await table()).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(2);
    expect(cells(rows[0]!)).toEqual([
      "F-12for the contractor",
      "Link with a password",
      "The raw values of the series with its profile and findings, from 2026-01-01 09:00:00 UTC+03:00 to 2026-01-01 15:00:00 UTC+03:00.",
      "2027-01-01 03:00:00 UTC+03:00",
      "3 views, last 2026-12-03 12:30:00 UTC+03:00",
      "Ana",
      "active",
      "Revoke",
    ]);
    expect(cells(rows[1]!)).toEqual([
      "Findings",
      "Ned",
      "Findings that are open or acknowledged, of severity critical or high, of the last 30 days.",
      "never",
      "—",
      "Mia",
      "active",
      "Revoke",
    ]);
    expect(Object.fromEntries(fake.lists[0]!)).toEqual({ state: "active" });
    // Below 640 px the same shares are a list of cards.
    const cards = within(screen.getByRole("list", { name: "Shares" })).getAllByRole("listitem");
    expect(cards).toHaveLength(2);
    expect(cards[0]!.textContent).toContain("Link with a password · active");
    expect(screen.getByRole("list", { name: "Shares" }).className).toContain("sm:hidden");
    expect(screen.getByRole("table", { name: "Shares" }).className).toContain("hidden");
    expect(screen.getByRole("table", { name: "Shares" }).className).toContain("sm:table");
    // A link's address is not in the inventory.
    expect(document.body.innerHTML).not.toContain("/share/");
  });

  it("filters by state", async () => {
    const { fake } = admin();
    const user = userEvent.setup();
    renderApp("/admin?tab=shares");
    await table();
    const filter = screen.getByRole("combobox", { name: "Show" }) as HTMLSelectElement;
    expect([...filter.options].map((o) => o.textContent)).toEqual(["Active", "Ended", "All"]);

    await user.selectOptions(filter, "Ended");
    await waitFor(async () => expect((await table()).getAllByRole("row").slice(1)).toHaveLength(1));
    const [ended] = (await table()).getAllByRole("row").slice(1);
    expect(cells(ended!)).toEqual(["Overview", "Team Contractors", "The workspace's overview of the last 90 days.", "2027-01-01 03:00:00 UTC+03:00", "—", "—", "revoked", ""]);
    expect(within(ended!).queryByRole("button")).toBeNull();
    expect(fake.lists.at(-1)!.get("state")).toBe("ended");

    await user.selectOptions(filter, "All");
    await waitFor(async () => expect((await table()).getAllByRole("row").slice(1)).toHaveLength(3));
    expect(fake.lists.at(-1)!.get("state")).toBe("all");
    // Only live ones can be revoked.
    expect((await table()).getAllByRole("button", { name: /^Revoke/ })).toHaveLength(2);
  });

  it("loads more, 50 at a time", async () => {
    const many = Array.from({ length: 120 }, (_, i) => share({ id: `s-${i}`, label: `link ${i}` }));
    const { fake } = admin(many);
    const user = userEvent.setup();
    renderApp("/admin?tab=shares");
    await waitFor(async () => expect((await table()).getAllByRole("row").slice(1)).toHaveLength(50));
    await user.click(screen.getByRole("button", { name: "Show more" }));
    await waitFor(async () => expect((await table()).getAllByRole("row").slice(1)).toHaveLength(100));
    await user.click(screen.getByRole("button", { name: "Show more" }));
    await waitFor(async () => expect((await table()).getAllByRole("row").slice(1)).toHaveLength(120));
    expect(screen.queryByRole("button", { name: "Show more" })).toBeNull();
    expect(fake.lists.map((q) => q.get("cursor"))).toEqual([null, "50", "100"]);
  });

  it("revokes after a confirmation", async () => {
    const { fake } = admin();
    const user = userEvent.setup();
    const confirm = vi.spyOn(dialogs, "confirm").mockReturnValue(false);
    renderApp("/admin?tab=shares");
    const t = await table();
    await user.click(t.getByRole("button", { name: "Revoke: F-12, Link with a password" }));
    expect(confirm).toHaveBeenLastCalledWith('Revoke the link "for the contractor"? Whoever has it can no longer open it.');
    expect(fake.revoked).toEqual([]);

    confirm.mockReturnValue(true);
    await user.click(t.getByRole("button", { name: "Revoke: Findings, Ned" }));
    expect(confirm).toHaveBeenLastCalledWith("Stop sharing with Ned?");
    await waitFor(() => expect(fake.revoked).toEqual([GRANT.id]));
    await waitFor(async () => expect((await table()).getAllByRole("row").slice(1)).toHaveLength(1));
    expect(screen.getByText("No longer shared with Ned.").getAttribute("role")).toBe("status");
    // It is among the ended ones now.
    await user.selectOptions(screen.getByRole("combobox", { name: "Show" }), "Ended");
    await waitFor(async () => expect((await table()).getAllByRole("row").slice(1).map((r) => cells(r)[1])).toEqual(["Ned", "Team Contractors"]));
  });

  it("says so when nothing is shared", async () => {
    admin([]);
    const user = userEvent.setup();
    renderApp("/admin?tab=shares");
    expect(await screen.findByText("Nothing is shared at the moment.")).toBeTruthy();
    await user.selectOptions(screen.getByRole("combobox", { name: "Show" }), "Ended");
    expect(await screen.findByText("No shares here.")).toBeTruthy();
  });

  it("is a tab for org admins and workspace admins, and for nobody else", async () => {
    // A workspace admin who is not an org admin.
    admin([LINK], { me: MEMBER, workspaces: [{ ...WORKSPACE, role: "admin" }] });
    let view = renderApp("/admin?tab=shares");
    let nav = await screen.findByRole("navigation", { name: "Admin sections" });
    expect(within(nav).getAllByRole("link").map((a) => a.textContent)).toEqual(["Workspaces", "Publish targets", "Shares", "API tokens", "Embeds", "Audit log"]);
    expect((await table()).getAllByRole("row").slice(1)).toHaveLength(1);
    view.unmount();

    // An org admin: every tab, Shares among them.
    admin([LINK]);
    view = renderApp("/admin");
    nav = await screen.findByRole("navigation", { name: "Admin sections" });
    expect(within(nav).getAllByRole("link").map((a) => a.textContent)).toEqual(["Members", "Workspaces", "Teams", "Publish targets", "Shares", "API tokens", "Embeds", "Access review", "Licence", "Audit log"]);
    view.unmount();

    // Editors and viewers have no Admin in the navigation, and the server refuses the list.
    for (const role of ["editor", "viewer"] as const) {
      const { fake } = admin([LINK], asRole(role));
      view = renderApp("/");
      await screen.findByRole("navigation", { name: "Main" });
      await waitFor(() => expect(screen.getByRole("navigation", { name: "Main" }).textContent).toContain("Account"));
      expect(within(screen.getByRole("navigation", { name: "Main" })).queryByRole("link", { name: "Admin" })).toBeNull();
      expect(fake.lists).toHaveLength(0);
      view.unmount();
    }
  });

  it("switches links off for a workspace, and the dialog says so", async () => {
    const state = adminState();
    state.workspaces = [{ ...state.workspaces[0]!, public_links: true }];
    admin([], {}, state);
    const user = userEvent.setup();
    const view = renderApp("/admin?tab=workspaces");
    const card = await screen.findByRole("region", { name: /default/ });
    await user.click(within(card).getByRole("button", { name: "Edit" }));
    const box = within(card).getByRole("checkbox", { name: "Allow links without login" }) as HTMLInputElement;
    expect(box.checked).toBe(true);

    // Saving without touching the switch does not send it.
    await user.click(within(card).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(state.requests).toHaveLength(1));
    expect(state.requests[0]!.body).toEqual({ name: "default", timezone: "UTC" });

    await user.click(within(card).getByRole("button", { name: "Edit" }));
    await user.click(within(card).getByRole("checkbox", { name: "Allow links without login" }));
    await user.click(within(card).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(state.requests).toHaveLength(2));
    expect(state.requests[1]).toEqual({ method: "PATCH", url: "/api/admin/workspaces/w1", body: { name: "default", timezone: "UTC", public_links: false } });
    expect(await within(card).findByText(/links without login are off/)).toBeTruthy();
    // Opened again, the form shows what is stored.
    await user.click(within(card).getByRole("button", { name: "Edit" }));
    expect((within(card).getByRole("checkbox", { name: "Allow links without login" }) as HTMLInputElement).checked).toBe(false);
    // Somebody else switches links on again; the list is read again while the form is open.
    // The untouched checkbox follows, and saving the name does not send the switch.
    state.workspaces = [{ ...state.workspaces[0]!, public_links: true }];
    const fresh = screen.getByRole("region", { name: "New workspace" });
    await user.type(within(fresh).getByRole("textbox", { name: "Name" }), "second");
    await user.type(within(fresh).getByRole("textbox", { name: "Time zone" }), "UTC");
    await user.click(within(fresh).getByRole("button", { name: "Create" }));
    await waitFor(() => expect(within(card).queryByText(/links without login are off/)).toBeNull());
    expect((within(card).getByRole("checkbox", { name: "Allow links without login" }) as HTMLInputElement).checked).toBe(true);
    await user.click(within(card).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(state.requests.at(-1)!.body).toEqual({ name: "default", timezone: "UTC" }));
    view.unmount();

    // With links off the server refuses a link, and the dialog's Link tab says so.
    backend({ role: "admin" });
    const fake = withShares();
    fake.onCreate = () => refusal(409, "links_disabled");
    renderApp(`/series/${SID}`);
    await screen.findByTestId("series-chart");
    await user.click(await screen.findByRole("button", { name: "Share" }));
    const dialog = screen.getByRole("dialog");
    await user.click(within(dialog).getByRole("tab", { name: "Link" }));
    await user.click(within(dialog).getByRole("button", { name: "Create link" }));
    expect((await within(dialog).findByRole("alert")).textContent).toBe("Links are not available in this workspace: they are switched off for it.");
    expect(document.body.innerHTML).not.toContain(TOKEN);
  });
});
