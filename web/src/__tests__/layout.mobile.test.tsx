import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ME, json, makeRun, renderApp, stubFetch } from "./helpers";
import { installPrompt, stubMedia } from "./pwaFake";
import { TOKEN, door } from "./sharesFake";

// jsdom has no canvas: the uPlot wrapper is replaced (the page of a share link holds a chart).
vi.mock("../components/chart/uplot", () => ({
  createPlot: () => ({ setData: vi.fn(), redraw: vi.fn(), setSize: vi.fn(), destroy: vi.fn(), setSelect: vi.fn(), over: document.createElement("div") }),
}));

afterEach(() => {
  act(() => void window.dispatchEvent(new Event("appinstalled")));
});

/** The app on a phone, on the runs list (which is quick to answer). */
async function phone(path = "/runs", options: Parameters<typeof stubFetch>[1] = {}) {
  const setPhone = stubMedia({ phone: true });
  stubFetch((url) => {
    if (url.startsWith("/api/runs")) return { items: [], next_cursor: null };
    if (url === "/api/auth/sessions") return [];
    if (url === "/api/auth/logout") return { logout_url: "https://idp.example/logout" };
    return json({ detail: "not found" }, 404);
  }, options);
  const user = userEvent.setup();
  const app = renderApp(path);
  await screen.findByRole("button", { name: "Menu" });
  return { user, app, setPhone };
}

const EVERYWHERE = ["Overview", "Runs", "New run", "Findings", "Series", "Compare", "Explorer", "Sources", "Suites", "Asset types", "Alerts", "Reports", "Shared with me", "Admin", "Account"];

describe("the layout on a phone (spec 045)", () => {
  it("shows a bottom bar instead of the row of links, with the current destination marked", async () => {
    await phone("/runs");
    expect(screen.queryByRole("navigation", { name: "Main" })).toBeNull();
    const bar = screen.getByRole("navigation", { name: "Primary" });
    expect(within(bar).getAllByRole("link").map((a) => a.textContent)).toEqual(["Overview", "Findings", "Series", "Runs"]);
    expect(within(bar).getByRole("button", { name: "More" })).toBeTruthy();
    expect(within(bar).getByRole("link", { name: "Runs" }).getAttribute("aria-current")).toBe("page");
    for (const name of ["Overview", "Findings", "Series"]) {
      expect(within(bar).getByRole("link", { name }).getAttribute("aria-current")).toBeNull();
    }
    // Fixed to the bottom above the home indicator, and the page ends above it.
    expect(bar.className).toContain("fixed");
    expect(bar.className).toContain("bottom-0");
    expect(bar.className).toContain("pb-[env(safe-area-inset-bottom)]");
    expect(bar.parentElement?.className).toContain("pb-[calc(3.5rem+1px+env(safe-area-inset-bottom))]");
    // 44 px and more: the bar's items are 56 px, the header's button and brand link 44 px.
    for (const item of [...within(bar).getAllByRole("link"), within(bar).getByRole("button")]) expect(item.className).toContain("min-h-14");
    expect(screen.getByRole("button", { name: "Menu" }).className).toContain("min-h-11");
    // The workspace and who is signed in stay in the header.
    expect(within(screen.getByRole("banner")).getByText(`${ME.user.display_name} · ${ME.org.name}`)).toBeTruthy();
  });

  it("marks a destination's sub-pages too, and the overview only on the overview", async () => {
    const { app } = await phone("/runs/new");
    const bar = screen.getByRole("navigation", { name: "Primary" });
    expect(within(bar).getByRole("link", { name: "Runs" }).getAttribute("aria-current")).toBe("page");
    expect(within(bar).getByRole("link", { name: "Overview" }).getAttribute("aria-current")).toBeNull();
    await act(() => app.router.navigate({ to: "/settings/account" }));
    await screen.findByRole("heading", { name: "Account" });
    expect(within(bar).queryAllByRole("link", { current: "page" })).toEqual([]);
  });

  it("opens a menu with every destination, the account and sign-out", async () => {
    const { user } = await phone();
    const button = screen.getByRole("button", { name: "Menu" });
    expect(button.getAttribute("aria-expanded")).toBe("false");
    expect(screen.queryByRole("dialog")).toBeNull();

    await user.click(button);
    const menu = screen.getByRole("dialog", { name: "Menu" });
    expect(button.getAttribute("aria-expanded")).toBe("true");
    expect(button.getAttribute("aria-controls")).toBe(menu.id);
    expect(within(menu).getAllByRole("link").map((a) => a.textContent)).toEqual(EVERYWHERE);
    expect(within(menu).getByRole("link", { name: "Runs" }).getAttribute("aria-current")).toBe("page");
    expect(within(menu).getByRole("button", { name: `Sign out ${ME.user.display_name}` })).toBeTruthy();
    expect(within(menu).getByText(`${ME.user.display_name} · ${ME.org.name}`)).toBeTruthy();
    // No install prompt is held: no "Install app".
    expect(within(menu).queryByRole("button", { name: "Install app" })).toBeNull();
    for (const item of [...within(menu).getAllByRole("link"), ...within(menu).getAllByRole("button")]) expect(item.className).toContain("min-h-11");
  });

  it("leaves the admin panel and sign-out out where the desktop navigation does", async () => {
    const { user } = await phone("/runs", { me: { ...ME, role: "member", sign_in_method: "dev" }, workspaces: [{ id: "w1", name: "default", timezone: "UTC", created_at: "2026-10-01T00:00:00Z", role: "viewer" }] });
    await user.click(screen.getByRole("button", { name: "Menu" }));
    const menu = screen.getByRole("dialog", { name: "Menu" });
    expect(within(menu).getAllByRole("link").map((a) => a.textContent)).toEqual(EVERYWHERE.filter((name) => name !== "Admin"));
    expect(within(menu).queryByRole("button", { name: /Sign out/ })).toBeNull();
  });

  it("keeps focus inside the menu, closes on Escape and returns focus to the Menu button", async () => {
    const { user } = await phone();
    const button = screen.getByRole("button", { name: "Menu" });
    await user.click(button);
    const menu = screen.getByRole("dialog", { name: "Menu" });
    const first = within(menu).getByRole("button", { name: "Close" });
    const last = within(menu).getByRole("button", { name: /Sign out/ });
    expect(document.activeElement).toBe(first);

    await user.tab({ shift: true });
    expect(document.activeElement).toBe(last);
    await user.tab();
    expect(document.activeElement).toBe(first);
    await user.tab();
    expect(document.activeElement).toBe(within(menu).getByRole("link", { name: "Overview" }));
    expect(menu.contains(document.activeElement)).toBe(true);

    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(button);
    expect(button.getAttribute("aria-expanded")).toBe("false");
  });

  it("closes on a choice, goes there and returns focus to the Menu button", async () => {
    const { user, app } = await phone();
    const button = screen.getByRole("button", { name: "Menu" });
    await user.click(button);
    await user.click(within(screen.getByRole("dialog")).getByRole("link", { name: "Account" }));
    await screen.findByRole("heading", { name: "Account" });
    expect(app.router.state.location.pathname).toBe("/settings/account");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(button);

    // The page it is already on: a choice all the same.
    await user.click(button);
    await user.click(within(screen.getByRole("dialog")).getByRole("link", { name: "Account" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(button);

    // Close, and a tap beside the panel.
    await user.click(button);
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Close" }));
    expect(screen.queryByRole("dialog")).toBeNull();
    await user.click(button);
    await user.click(screen.getByRole("dialog").parentElement!);
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("closes on a navigation that was not a choice in it", async () => {
    const { user, app } = await phone();
    await user.click(screen.getByRole("button", { name: "Menu" }));
    expect(screen.getByRole("dialog")).toBeTruthy();
    await act(() => app.router.navigate({ to: "/settings/account" }));
    await screen.findByRole("heading", { name: "Account" });
    expect(screen.queryByRole("dialog")).toBeNull();
    // Coming back does not open it again.
    await act(() => app.router.navigate({ to: "/runs" }));
    await screen.findByRole("heading", { name: "Runs" });
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("opens the same menu from More, and returns focus there", async () => {
    const { user } = await phone();
    const more = screen.getByRole("button", { name: "More" });
    expect(more.getAttribute("aria-expanded")).toBe("false");
    await user.click(more);
    const menu = screen.getByRole("dialog", { name: "Menu" });
    expect(more.getAttribute("aria-controls")).toBe(menu.id);
    expect(within(menu).getByRole("link", { name: "Sources" })).toBeTruthy();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(document.activeElement).toBe(more);
  });

  it("returns focus to the button that opened it even when the click did not focus it (Safari)", async () => {
    await phone();
    for (const name of ["Menu", "More"]) {
      const opener = screen.getByRole("button", { name });
      // A click as Safari makes it: the button is not focused by it.
      act(() => (document.activeElement as HTMLElement | null)?.blur());
      expect(document.activeElement).toBe(document.body);
      fireEvent.click(opener);
      const menu = screen.getByRole("dialog", { name: "Menu" });
      expect(menu.contains(document.activeElement)).toBe(true);
      fireEvent.keyDown(document.activeElement!, { key: "Escape" });
      expect(screen.queryByRole("dialog")).toBeNull();
      expect(document.activeElement).toBe(opener);
    }
  });

  it("does not open the menu again by itself after the window was wide in between", async () => {
    const { user, setPhone } = await phone();
    await user.click(screen.getByRole("button", { name: "Menu" }));
    expect(screen.getByRole("dialog", { name: "Menu" })).toBeTruthy();

    act(() => setPhone(false));
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(screen.getByRole("navigation", { name: "Main" })).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Menu" })).toBeNull();

    act(() => setPhone(true));
    const button = screen.getByRole("button", { name: "Menu" });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(button.getAttribute("aria-expanded")).toBe("false");
    expect(screen.getByRole("button", { name: "More" }).getAttribute("aria-expanded")).toBe("false");
    // It still opens when asked.
    await user.click(button);
    expect(screen.getByRole("dialog", { name: "Menu" })).toBeTruthy();
  });

  it("signs out from the menu", async () => {
    const { browser } = await import("../auth");
    const assign = vi.spyOn(browser, "assign").mockImplementation(() => {});
    const { user } = await phone();
    await user.click(screen.getByRole("button", { name: "Menu" }));
    await user.click(screen.getByRole("button", { name: /Sign out/ }));
    await waitFor(() => expect(assign).toHaveBeenCalledWith("https://idp.example/logout"));
    expect(screen.queryByRole("dialog")).toBeNull();
  });

  it("offers Install app in the menu while the browser holds a prompt", async () => {
    const { user } = await phone();
    const { event, prompt } = installPrompt();
    act(() => void window.dispatchEvent(event));
    expect(event.defaultPrevented).toBe(true);
    await user.click(screen.getByRole("button", { name: "Menu" }));
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Install app" }));
    expect(prompt).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("dialog")).toBeNull();
    // A prompt is used once.
    await user.click(screen.getByRole("button", { name: "Menu" }));
    expect(within(screen.getByRole("dialog")).queryByRole("button", { name: "Install app" })).toBeNull();
  });

  it("puts a wide table in a region of its own that is named and can be focused", async () => {
    stubMedia({ phone: true });
    stubFetch((url) => (url.startsWith("/api/runs") ? { items: [makeRun()], next_cursor: null } : json({ detail: "not found" }, 404)));
    renderApp("/runs");
    const region = await screen.findByRole("region", { name: "Runs, newest first" });
    expect(region.tabIndex).toBe(0);
    expect(region.className).toContain("overflow-x-auto");
    expect(within(region).getByRole("table", { name: "Runs, newest first" })).toBeTruthy();
  });

  it("shows the page of a share link without bar or menu", async () => {
    stubMedia({ phone: true });
    const { route } = door(`/api/share/${TOKEN}`);
    stubFetch((url, init) => route(url, init) ?? json({ detail: "not found" }, 404));
    renderApp(`/share/${TOKEN}`);
    await screen.findByTestId("share-banner");
    expect(screen.queryByRole("navigation")).toBeNull();
    expect(screen.queryByRole("button", { name: "Menu" })).toBeNull();
    expect(screen.queryByRole("button", { name: "More" })).toBeNull();
  });

  it("leaves the desktop as it was: the row of links, no bar, no Menu button", async () => {
    stubMedia({ phone: false });
    stubFetch(() => ({ items: [], next_cursor: null }));
    renderApp("/runs");
    await screen.findByRole("heading", { name: "Runs" });
    const nav = screen.getByRole("navigation", { name: "Main" });
    expect([...nav.children].map((el) => el.textContent)).toEqual([...EVERYWHERE, `Sign out ${ME.user.display_name}`]);
    expect(screen.getAllByRole("navigation")).toEqual([nav]);
    expect(screen.queryByRole("button", { name: "Menu" })).toBeNull();
    expect(screen.queryByRole("button", { name: "More" })).toBeNull();
    expect(screen.getByText("Verify time series before you act on them")).toBeTruthy();
    expect(nav.parentElement?.parentElement?.parentElement?.className).not.toContain("safe-area-inset-bottom");
  });
});
