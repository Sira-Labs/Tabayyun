import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { dialogs } from "../pages/admin/ui";
import { searchDelay } from "../pages/share/ShareDialog";
import { END, SID, T0, backend } from "./correctionsFake";
import { renderApp } from "./helpers";
import { CONTRACTORS, NED, TOKEN, refusal, share, withShares, type SharesFake } from "./sharesFake";

// jsdom has no canvas: the uPlot wrapper is replaced.
vi.mock("../components/chart/uplot", () => ({
  createPlot: () => ({ setData: vi.fn(), redraw: vi.fn(), setSize: vi.fn(), destroy: vi.fn(), setSelect: vi.fn(), over: document.createElement("div") }),
}));

const delay = searchDelay.ms;
beforeEach(() => {
  searchDelay.ms = 15;
});
afterEach(() => {
  searchDelay.ms = delay;
});

const ON_SCREEN = "The raw values of the series with its profile and findings, from 2026-01-01 03:00:00 UTC+03:00 to 2026-01-04 03:00:00 UTC+03:00.";
const DAY_MS = 86_400_000;

async function page({ role = "admin", path = `/series/${SID}`, shares = [] }: { role?: "viewer" | "editor" | "admin"; path?: string; shares?: ReturnType<typeof share>[] } = {}) {
  backend({ role });
  const fake = withShares({ shares });
  const user = userEvent.setup();
  const view = renderApp(path);
  await screen.findByTestId("series-chart");
  return { user, fake, ...view };
}

async function open(user: ReturnType<typeof userEvent.setup>) {
  await user.click(await screen.findByRole("button", { name: "Share" }));
  return screen.getByRole("dialog", { name: "Share F-12" });
}

const sentence = () => screen.getByTestId("share-sentence").textContent;
const tab = (dialog: HTMLElement, name: string) => within(dialog).getByRole("tab", { name });
const lastBody = (fake: SharesFake) => fake.created.at(-1)!;

describe("share.dialog: the series page", () => {
  it("shows no Share button to editors and viewers", async () => {
    for (const role of ["viewer", "editor"] as const) {
      const { fake, unmount } = await page({ role });
      await screen.findByRole("region", { name: "Findings in this range" });
      expect(screen.queryByRole("button", { name: "Share" })).toBeNull();
      expect(fake.lists).toHaveLength(0);
      unmount();
    }
  });

  it("reads nothing until it is opened, then the live shares of this series", async () => {
    const { user, fake } = await page({
      shares: [share({ label: "for the contractor" }), share({ id: "other", resource_id: "another-series", label: "elsewhere" })],
    });
    await screen.findByRole("button", { name: "Share" });
    expect(fake.lists).toHaveLength(0);
    expect(fake.searches).toHaveLength(0);

    const dialog = await open(user);
    expect(dialog.getAttribute("aria-modal")).toBe("true");
    await waitFor(() => expect(fake.lists).toHaveLength(1));
    expect(Object.fromEntries(fake.lists[0]!)).toEqual({ resource_type: "series", resource_id: SID, state: "active" });
    const live = within(await within(dialog).findByRole("list", { name: "Shared now" })).getAllByRole("listitem");
    expect(live).toHaveLength(1);
    expect(live[0]!.textContent).toContain("Link");
    expect(live[0]!.textContent).toContain("for the contractor");
    expect(live[0]!.textContent).toContain("expires 2027-01-01 03:00:00 UTC+03:00");
    // Typing nothing searches nothing.
    expect(fake.searches).toHaveLength(0);
  });

  it("offers what is on screen, the last N days or everything, and sends the scope it says", async () => {
    const { user, fake } = await page();
    const dialog = await open(user);
    // What is on screen is the chart's window, and the default.
    expect((within(dialog).getByRole("radio", { name: /What is on screen/ }) as HTMLInputElement).checked).toBe(true);
    expect(sentence()).toBe(ON_SCREEN);
    await user.click(tab(dialog, "Link"));
    const before = Date.now();
    await user.click(within(dialog).getByRole("button", { name: "Create link" }));
    await waitFor(() => expect(fake.created).toHaveLength(1));
    const { expires_at, ...sent } = lastBody(fake);
    expect(sent).toEqual({
      resource_type: "series",
      resource_id: SID,
      scope: { layer: "raw", window: { from_ns: T0, to_ns: END } },
      subject: { type: "link" },
    });
    // 30 days is the default expiry of a link.
    const days = (Date.parse(expires_at!) - before) / DAY_MS;
    expect(days).toBeGreaterThanOrEqual(30);
    expect(days).toBeLessThan(30.01);

    // The last N days: 30 by default, 1 to 3650.
    await user.click(within(dialog).getByRole("button", { name: "Create another" }));
    await user.click(within(dialog).getByRole("radio", { name: "The last" }));
    expect(sentence()).toBe("The raw values of the series with its profile and findings, of the last 30 days.");
    const days_ = within(dialog).getByRole("spinbutton", { name: "Number of days" });
    await user.clear(days_);
    expect(sentence()).toBe("Enter a number of days from 1 to 3650.");
    expect((within(dialog).getByRole("button", { name: "Create link" }) as HTMLButtonElement).disabled).toBe(true);
    await user.type(days_, "3651");
    expect(sentence()).toBe("Enter a number of days from 1 to 3650.");
    await user.clear(days_);
    await user.type(days_, "14");
    expect(sentence()).toBe("The raw values of the series with its profile and findings, of the last 14 days.");
    await user.selectOptions(within(dialog).getByRole("combobox", { name: "Expires" }), "In 1 day");
    await user.type(within(dialog).getByLabelText("Password (optional)"), "correct horse");
    await user.type(within(within(dialog).getByRole("form", { name: "Share by link" })).getByLabelText("Note (optional)"), "  for the contractor ");
    const then = Date.now();
    await user.click(within(dialog).getByRole("button", { name: "Create link" }));
    await waitFor(() => expect(fake.created).toHaveLength(2));
    const second = lastBody(fake);
    expect(second.scope).toEqual({ layer: "raw", window: { last_days: 14 } });
    expect(second.password).toBe("correct horse");
    expect(second.label).toBe("for the contractor");
    expect((Date.parse(second.expires_at!) - then) / DAY_MS).toBeCloseTo(1, 2);

    // Everything.
    await user.click(within(dialog).getByRole("button", { name: "Create another" }));
    await user.click(within(dialog).getByRole("radio", { name: "Everything" }));
    expect(sentence()).toBe("The raw values of the series with its profile and findings, over all of its time.");
    await user.click(within(dialog).getByRole("button", { name: "Create link" }));
    await waitFor(() => expect(fake.created).toHaveLength(3));
    expect(lastBody(fake).scope).toEqual({ layer: "raw", window: null });
    // The password and the note of the link before are not carried over.
    expect(lastBody(fake).password).toBeUndefined();
    expect(lastBody(fake).label).toBeUndefined();
  });

  it("shares the layer and the window the chart shows", async () => {
    const from = T0 + 10 * 3600e9;
    const to = T0 + 20 * 3600e9;
    const { user, fake } = await page({ path: `/series/${SID}?layer=corrected%40latest&from=${from}&to=${to}` });
    const dialog = await open(user);
    expect(sentence()).toBe(
      "The corrected values of the series with its profile and findings, from 2026-01-01 13:00:00 UTC+03:00 to 2026-01-01 23:00:00 UTC+03:00.",
    );
    await user.click(tab(dialog, "Link"));
    await user.click(within(dialog).getByRole("button", { name: "Create link" }));
    await waitFor(() => expect(fake.created).toHaveLength(1));
    expect(lastBody(fake).scope).toEqual({ layer: "corrected", window: { from_ns: from, to_ns: to } });
  });

  it("shows a new link once, copies it, and falls back to selecting it", async () => {
    const { user, fake } = await page();
    const write = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined);
    const dialog = await open(user);
    await user.click(tab(dialog, "Link"));
    await user.click(within(dialog).getByRole("button", { name: "Create link" }));
    const field = (await within(dialog).findByRole("textbox", { name: "Link" })) as HTMLInputElement;
    const url = `${window.location.origin}/share/${TOKEN}`;
    expect(field.value).toBe(url);
    expect(field.readOnly).toBe(true);
    expect(within(dialog).getByText("This link is shown only now.")).toBeTruthy();
    // What the link shows stays beside it when the form above moves on.
    const made = within(dialog).getByTestId("share-made").textContent;
    expect(made).toBe(`This link shows: ${sentence()}`);
    await user.click(within(dialog).getByRole("radio", { name: "Everything" }));
    expect(within(dialog).getByTestId("share-made").textContent).toBe(made);
    expect(`This link shows: ${sentence()}`).not.toBe(made);
    // The live shares refresh and list the link, without its address.
    await waitFor(() => expect(within(within(dialog).getByRole("list", { name: "Shared now" })).getAllByRole("listitem")).toHaveLength(1));
    expect(within(dialog).getByRole("list", { name: "Shared now" }).textContent).not.toContain(TOKEN);
    expect(fake.lists.length).toBeGreaterThanOrEqual(2);

    await user.click(within(dialog).getByRole("button", { name: "Copy" }));
    await waitFor(() => expect(write).toHaveBeenCalledWith(url));
    const copied = await within(dialog).findByText("Copied");
    expect(copied.getAttribute("role")).toBe("status");
    expect(copied.getAttribute("aria-live")).toBe("polite");

    // Where the clipboard is refused, the field is selected and the line says what to press.
    write.mockRejectedValue(new DOMException("denied", "NotAllowedError"));
    await user.click(within(dialog).getByRole("button", { name: "Copy" }));
    expect((await within(dialog).findByText("Press Ctrl+C to copy")).getAttribute("role")).toBe("status");
    expect(document.activeElement).toBe(field);
    expect([field.selectionStart, field.selectionEnd]).toEqual([0, url.length]);

    // A change of tab keeps it; "Create another" drops it.
    await user.click(tab(dialog, "People"));
    await user.click(tab(dialog, "Link"));
    expect((within(dialog).getByRole("textbox", { name: "Link" }) as HTMLInputElement).value).toBe(url);
    await user.click(within(dialog).getByRole("button", { name: "Create another" }));
    expect(within(dialog).queryByRole("textbox", { name: "Link" })).toBeNull();
    expect(document.body.textContent).not.toContain(TOKEN);
    expect(within(dialog).getByRole("button", { name: "Create link" })).toBeTruthy();
  });

  it("drops the link when the dialog is closed", async () => {
    const { user } = await page();
    let dialog = await open(user);
    await user.click(tab(dialog, "Link"));
    await user.click(within(dialog).getByRole("button", { name: "Create link" }));
    await within(dialog).findByRole("textbox", { name: "Link" });
    await user.click(within(dialog).getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    dialog = await open(user);
    await user.click(tab(dialog, "Link"));
    expect(within(dialog).queryByRole("textbox", { name: "Link" })).toBeNull();
    expect(document.body.innerHTML).not.toContain(TOKEN);
  });

  it("checks the password and the date before it asks, and shows the server's word at the field", async () => {
    const { user, fake } = await page();
    const dialog = await open(user);
    await user.click(tab(dialog, "Link"));
    const password = within(dialog).getByLabelText("Password (optional)") as HTMLInputElement;
    expect(password.type).toBe("password");
    await user.type(password, "short");
    await user.click(within(dialog).getByRole("button", { name: "Show password" }));
    expect(password.type).toBe("text");
    await user.click(within(dialog).getByRole("button", { name: "Hide password" }));
    expect(password.type).toBe("password");
    await user.click(within(dialog).getByRole("button", { name: "Create link" }));
    expect((await within(dialog).findByRole("alert")).textContent).toBe("8 to 200 characters.");
    expect(password.getAttribute("aria-invalid")).toBe("true");
    expect(fake.created).toHaveLength(0);
    await user.clear(password);

    await user.selectOptions(within(dialog).getByRole("combobox", { name: "Expires" }), "At a date and time");
    await user.click(within(dialog).getByRole("button", { name: "Create link" }));
    expect((await within(dialog).findByRole("alert")).textContent).toBe("Enter a date and time.");
    await user.type(within(dialog).getByLabelText("Date and time"), "2020-01-01T10:00");
    await user.click(within(dialog).getByRole("button", { name: "Create link" }));
    expect((await within(dialog).findByRole("alert")).textContent).toBe("The expiry must lie in the future.");
    expect(fake.created).toHaveLength(0);

    // The server's refusals go to their fields.
    await user.clear(within(dialog).getByLabelText("Date and time"));
    await user.type(within(dialog).getByLabelText("Date and time"), "2099-01-01T10:00");
    fake.onCreate = () => refusal(422, "invalid_expiry", "expires_at", "beyond the longest expiry a link may have");
    await user.click(within(dialog).getByRole("button", { name: "Create link" }));
    await waitFor(() => expect(fake.created).toHaveLength(1));
    expect(lastBody(fake).expires_at).toBe("2099-01-01T07:00:00.000Z");
    expect((await within(dialog).findByRole("alert")).textContent).toBe("beyond the longest expiry a link may have");
    expect(within(dialog).getByRole("combobox", { name: "Expires" }).getAttribute("aria-invalid")).toBe("true");

    await user.selectOptions(within(dialog).getByRole("combobox", { name: "Expires" }), "In 7 days");
    await user.type(password, "long enough");
    fake.onCreate = () => refusal(422, "invalid_password", "password", "8 to 200 characters, no control characters");
    await user.click(within(dialog).getByRole("button", { name: "Create link" }));
    expect((await within(dialog).findByRole("alert")).textContent).toBe("8 to 200 characters, no control characters");

    fake.onCreate = () => refusal(422, "invalid_scope", "scope.window", "from_ns must be before to_ns");
    await user.click(within(dialog).getByRole("button", { name: "Create link" }));
    const group = within(dialog).getByRole("group", { name: "Time" });
    expect((await within(group).findByRole("alert")).textContent).toBe("from_ns must be before to_ns");
    // Another choice of time takes the refusal away.
    await user.click(within(dialog).getByRole("radio", { name: "Everything" }));
    expect(within(group).queryByRole("alert")).toBeNull();
  });

  it("finds a person or a team, shares, and says who already has it", async () => {
    const { user, fake } = await page();
    const dialog = await open(user);
    expect(tab(dialog, "People").getAttribute("aria-selected")).toBe("true");
    const form = within(within(dialog).getByRole("form", { name: "Share with a person or a team" }));
    const submit = () => form.getByRole("button", { name: /^Share/ }) as HTMLButtonElement;
    expect(submit().disabled).toBe(true);
    expect((form.getByRole("combobox", { name: "Expires" }) as HTMLSelectElement).value).toBe("none");

    // The search waits for quiet: two keys, one request, from the first character on.
    await user.type(form.getByRole("searchbox", { name: "Find a person or a team" }), "ne");
    const people = await form.findByRole("group", { name: "People" });
    expect(fake.searches).toEqual(["ne"]);
    expect(within(people).getAllByRole("radio")).toHaveLength(1);
    expect(people.textContent).toContain("ned@example.org");
    expect(form.queryByRole("group", { name: "Teams" })).toBeNull();
    await user.click(within(people).getByRole("radio", { name: /Ned/ }));
    expect(submit().textContent).toBe("Share with Ned");
    expect(form.getByText("can view.", { exact: false }).textContent).toBe("Ned can view.");

    await user.type(form.getByLabelText("Note (optional)"), "night shift");
    await user.click(submit());
    await waitFor(() => expect(fake.created).toHaveLength(1));
    expect(lastBody(fake)).toEqual({
      resource_type: "series",
      resource_id: SID,
      scope: { layer: "raw", window: { from_ns: T0, to_ns: END } },
      subject: { type: "user", id: NED.id },
      label: "night shift",
    });
    expect((await form.findByText("Shared with Ned.")).getAttribute("role")).toBe("status");
    // The live shares refresh, and the pick is gone.
    await waitFor(() => expect(within(dialog).getByRole("list", { name: "Shared now" }).textContent).toContain("Ned"));
    expect(submit().disabled).toBe(true);

    // Again: the server says they have it.
    await user.click(within(form.getByRole("group", { name: "People" })).getByRole("radio", { name: /Ned/ }));
    fake.onCreate = () => refusal(409, "already_shared");
    await user.click(submit());
    expect((await form.findByRole("alert")).textContent).toBe("Ned already has this.");

    // A team, with an expiry.
    fake.onCreate = undefined;
    await user.clear(form.getByRole("searchbox"));
    await waitFor(() => expect(form.queryByRole("group", { name: "People" })).toBeNull());
    await user.type(form.getByRole("searchbox"), "contr");
    await user.click(within(await form.findByRole("group", { name: "Teams" })).getByRole("radio", { name: "Contractors" }));
    await user.selectOptions(form.getByRole("combobox", { name: "Expires" }), "In 7 days");
    const before = Date.now();
    await user.click(submit());
    await waitFor(() => expect(fake.created).toHaveLength(3));
    expect(lastBody(fake).subject).toEqual({ type: "team", id: CONTRACTORS.id });
    expect((Date.parse(lastBody(fake).expires_at!) - before) / DAY_MS).toBeCloseTo(7, 2);
    await form.findByText("Shared with Contractors.");

    // Somebody who left meanwhile: pick again.
    await user.click(within(await form.findByRole("group", { name: "Teams" })).getByRole("radio", { name: "Contractors" }));
    fake.onCreate = () => refusal(422, "unknown_subject");
    await user.click(submit());
    expect((await form.findByRole("alert")).textContent).toBe("That person or team can no longer be picked. Pick again.");
    expect(submit().disabled).toBe(true);
    expect(submit().textContent).toBe("Share");

    // Nobody matches.
    await user.clear(form.getByRole("searchbox"));
    await user.type(form.getByRole("searchbox"), "zzz");
    expect(await form.findByText("Nobody and no team matches.")).toBeTruthy();
  });

  it("says that links are not available, and still shares with people", async () => {
    const { user, fake } = await page();
    const dialog = await open(user);
    await user.click(tab(dialog, "Link"));
    fake.onCreate = (body) => (body.subject.type === "link" ? refusal(409, "links_disabled") : undefined);
    await user.click(within(dialog).getByRole("button", { name: "Create link" }));
    const said = await within(dialog).findByRole("alert");
    expect(said.textContent).toBe("Links are not available in this workspace: they are switched off for it.");
    expect(within(dialog).queryByRole("button", { name: "Create link" })).toBeNull();
    expect(document.activeElement).toBe(said);

    await user.click(tab(dialog, "People"));
    const form = within(within(dialog).getByRole("form", { name: "Share with a person or a team" }));
    await user.type(form.getByRole("searchbox"), "mia");
    await user.click(within(await form.findByRole("group", { name: "People" })).getByRole("radio", { name: /Mia/ }));
    await user.click(form.getByRole("button", { name: "Share with Mia" }));
    await form.findByText("Shared with Mia.");
  });

  it("says so when the server has no key for links", async () => {
    const { user, fake } = await page();
    const dialog = await open(user);
    await user.click(tab(dialog, "Link"));
    fake.onCreate = () => refusal(409, "links_unavailable");
    await user.click(within(dialog).getByRole("button", { name: "Create link" }));
    expect((await within(dialog).findByRole("alert")).textContent).toBe("Links are not available in this workspace: the server is not set up for them.");
  });

  it("revokes after a question, and the share leaves the list", async () => {
    const link = share({ label: "for the contractor" });
    const granted = share({ id: "50000000-0000-4000-8000-000000000002", subject: { type: "user", id: NED.id, name: "Ned" }, expires_at: null });
    const { user, fake } = await page({ shares: [link, granted] });
    const confirm = vi.spyOn(dialogs, "confirm").mockReturnValue(false);
    const dialog = await open(user);
    const list = await within(dialog).findByRole("list", { name: "Shared now" });
    expect(within(list).getAllByRole("listitem")).toHaveLength(2);

    await user.click(within(list).getByRole("button", { name: "Revoke the link for the contractor" }));
    expect(confirm).toHaveBeenLastCalledWith('Revoke the link "for the contractor"? Whoever has it can no longer open it.');
    expect(fake.revoked).toEqual([]);

    confirm.mockReturnValue(true);
    await user.click(within(list).getByRole("button", { name: "Stop sharing with Ned" }));
    expect(confirm).toHaveBeenLastCalledWith("Stop sharing with Ned?");
    await waitFor(() => expect(fake.revoked).toEqual([granted.id]));
    await waitFor(() => expect(within(within(dialog).getByRole("list", { name: "Shared now" })).getAllByRole("listitem")).toHaveLength(1));
    expect(within(dialog).getByText("No longer shared with Ned.").getAttribute("role")).toBe("status");
    // The focus stays inside the dialog although the button is gone.
    expect(dialog.contains(document.activeElement)).toBe(true);

    await user.click(within(dialog).getByRole("button", { name: "Revoke the link for the contractor" }));
    await waitFor(() => expect(fake.revoked).toEqual([granted.id, link.id]));
    expect(await within(dialog).findByText("Not shared with anybody yet.")).toBeTruthy();
    expect(within(dialog).getByText("The link was revoked.")).toBeTruthy();
  });

  it("works with the keyboard alone: open, change tab, create, copy, close", async () => {
    const { user, fake } = await page();
    const write = vi.spyOn(navigator.clipboard, "writeText").mockResolvedValue(undefined);
    const button = await screen.findByRole("button", { name: "Share" });
    button.focus();
    await user.keyboard("{Enter}");
    const dialog = screen.getByRole("dialog", { name: "Share F-12" });
    // The focus goes into the dialog: the chosen time.
    expect(document.activeElement).toBe(within(dialog).getByRole("radio", { name: /What is on screen/ }));
    // Tab stays inside: back from the first stop is the last one.
    await user.tab({ shift: true });
    expect(document.activeElement).toBe(within(dialog).getByRole("button", { name: "Close" }));
    await user.tab();
    expect(document.activeElement).toBe(within(dialog).getByRole("radio", { name: /What is on screen/ }));
    await user.tab();
    expect(document.activeElement).toBe(within(dialog).getByRole("spinbutton", { name: "Number of days" }));
    // Passing the field does not change the choice.
    expect((within(dialog).getByRole("radio", { name: /What is on screen/ }) as HTMLInputElement).checked).toBe(true);

    // The tabs: one stop, arrows move and select.
    await user.tab();
    expect(document.activeElement).toBe(tab(dialog, "People"));
    expect(tab(dialog, "Link").tabIndex).toBe(-1);
    await user.keyboard("{ArrowRight}");
    expect(document.activeElement).toBe(tab(dialog, "Link"));
    expect(tab(dialog, "Link").getAttribute("aria-selected")).toBe("true");
    expect(tab(dialog, "People").getAttribute("aria-selected")).toBe("false");
    const panel = within(dialog).getByRole("tabpanel", { name: "Link" });
    expect(panel.id).toBe(tab(dialog, "Link").getAttribute("aria-controls"));
    await user.keyboard("{ArrowRight}");
    expect(document.activeElement).toBe(tab(dialog, "People"));
    await user.keyboard("{ArrowLeft}");
    expect(document.activeElement).toBe(tab(dialog, "Link"));
    await user.keyboard("{Home}");
    expect(document.activeElement).toBe(tab(dialog, "People"));
    await user.keyboard("{End}");
    expect(document.activeElement).toBe(tab(dialog, "Link"));

    // Into the panel, to "Create link", Enter.
    for (let i = 0; i < 8 && document.activeElement !== within(dialog).getByRole("button", { name: "Create link" }); i++) await user.tab();
    expect(document.activeElement).toBe(within(dialog).getByRole("button", { name: "Create link" }));
    await user.keyboard("{Enter}");
    await waitFor(() => expect(fake.created).toHaveLength(1));
    // The focus is on "Copy".
    const copy = await within(dialog).findByRole("button", { name: "Copy" });
    await waitFor(() => expect(document.activeElement).toBe(copy));
    await user.keyboard("{Enter}");
    await within(dialog).findByText("Copied");
    expect(write).toHaveBeenCalledTimes(1);

    // Escape closes, and the focus is back on "Share".
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(button);
  });
});
