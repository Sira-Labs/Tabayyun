import { act, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { UpdateNotice } from "../pwa/Notices";
import { watchRegistration } from "../pwa/register";
import { json, renderApp, stubFetch } from "./helpers";
import { installPrompt, stubMedia } from "./pwaFake";
import { TOKEN, door } from "./sharesFake";

vi.mock("../components/chart/uplot", () => ({
  createPlot: () => ({ setData: vi.fn(), redraw: vi.fn(), setSize: vi.fn(), destroy: vi.fn(), setSelect: vi.fn(), over: document.createElement("div") }),
}));

const OFFLINE = "You are offline. Tabayyun shows data only with a connection.";

/** `navigator.onLine`, and the event browsers fire when it changes. */
function connection(online: boolean) {
  const spy = vi.spyOn(navigator, "onLine", "get").mockReturnValue(online);
  return (next: boolean) => {
    spy.mockReturnValue(next);
    act(() => void window.dispatchEvent(new Event(next ? "online" : "offline")));
  };
}

function account() {
  stubFetch((url) => (url === "/api/auth/sessions" ? [] : json({ detail: "not found" }, 404)));
  renderApp("/settings/account");
  return screen.findByRole("heading", { name: "Account" });
}

afterEach(() => {
  // Module state: the install prompt is let go of, and TanStack Query's online manager, which
  // hears the same events as the notice, is told the connection is back.
  act(() => {
    window.dispatchEvent(new Event("appinstalled"));
    window.dispatchEvent(new Event("online"));
  });
});

describe("the offline notice (spec 045)", () => {
  it("shows in the app while the browser is offline, above the page, and goes when it is back", async () => {
    const set = connection(true);
    await account();
    expect(screen.queryByText(OFFLINE)).toBeNull();

    set(false);
    const notice = screen.getByRole("status");
    expect(notice.textContent).toBe(OFFLINE);
    const main = screen.getByRole("main");
    expect(main.contains(notice)).toBe(false);
    expect(notice.compareDocumentPosition(main) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    // The page itself stays.
    expect(within(main).getByRole("heading", { name: "Account" })).toBeTruthy();

    set(true);
    expect(screen.queryByText(OFFLINE)).toBeNull();
  });

  it("shows over a page's own error state when the app starts offline", async () => {
    connection(false);
    stubFetch(() => {
      throw new TypeError("Failed to fetch");
    });
    renderApp("/runs");
    expect((await screen.findByRole("status")).textContent).toBe(OFFLINE);
    expect((await screen.findAllByRole("alert")).length).toBeGreaterThan(0);
  });

  it("shows over a page that asks for the session itself, which is asked for a few times and no more", async () => {
    connection(false);
    const fetch = stubFetch(() => {
      throw new TypeError("Failed to fetch");
    }, { me: () => {
      throw new TypeError("Failed to fetch");
    } });
    renderApp("/settings/account");
    expect((await screen.findByRole("status")).textContent).toBe(OFFLINE);
    await screen.findByRole("heading", { name: "Account" });
    await screen.findByText(/Could not check your session/);
    await new Promise((resolve) => setTimeout(resolve, 300));
    expect(screen.getByRole("heading", { name: "Account" })).toBeTruthy();
    expect(fetch.mock.calls.filter(([url]) => url === "/api/auth/me").length).toBeLessThanOrEqual(3);
  });

  it("shows on the sign-in page", async () => {
    connection(false);
    stubFetch(() => ({ google: true, github: false, passkey: false }));
    renderApp("/login");
    await screen.findByRole("heading", { name: "Sign in" });
    expect(screen.getByRole("status").textContent).toBe(OFFLINE);
  });

  it("shows on the page of a share link", async () => {
    const set = connection(true);
    const { route } = door(`/api/share/${TOKEN}`);
    stubFetch((url, init) => route(url, init) ?? json({ detail: "not found" }, 404));
    renderApp(`/share/${TOKEN}`);
    await screen.findByTestId("share-banner");
    expect(screen.queryByText(OFFLINE)).toBeNull();
    set(false);
    expect(screen.getByText(OFFLINE)).toBeTruthy();
  });
});

/** A registration and a container as far as the page reads them. */
function fakeWorkers({ controlled }: { controlled: boolean }) {
  const container = Object.assign(new EventTarget(), { controller: controlled ? ({} as ServiceWorker) : null });
  const registration = Object.assign(new EventTarget(), {
    waiting: null as ServiceWorker | null,
    installing: null as ServiceWorker | null,
  });
  const worker = Object.assign(new EventTarget(), { state: "installing", postMessage: vi.fn() });
  /** A new worker is found and reaches `installed`. */
  const install = () => {
    registration.installing = worker as unknown as ServiceWorker;
    registration.dispatchEvent(new Event("updatefound"));
    worker.state = "installed";
    act(() => void worker.dispatchEvent(new Event("statechange")));
  };
  /** The new worker takes over the page. */
  const takeOver = () => act(() => void container.dispatchEvent(new Event("controllerchange")));
  const reload = vi.fn();
  watchRegistration(registration as unknown as ServiceWorkerRegistration, container as unknown as ServiceWorkerContainer, reload);
  return { container, registration, worker, install, takeOver, reload };
}

describe("the update notice (spec 045)", () => {
  it("offers Reload when a new version waits; the page reloads once it has taken over", async () => {
    const workers = fakeWorkers({ controlled: true });
    render(<UpdateNotice />);
    expect(screen.queryByRole("status")).toBeNull();

    workers.install();
    expect(screen.getByRole("status").textContent).toContain("A new version of Tabayyun is ready.");
    expect(workers.worker.postMessage).not.toHaveBeenCalled();
    expect(workers.reload).not.toHaveBeenCalled();

    await userEvent.setup().click(screen.getByRole("button", { name: "Reload" }));
    expect(workers.worker.postMessage).toHaveBeenCalledWith({ type: "skip-waiting" });
    // Not before the new worker controls the page.
    expect(workers.reload).not.toHaveBeenCalled();
    workers.takeOver();
    expect(workers.reload).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("says nothing at the first install, and does not reload when that worker claims the page", () => {
    const workers = fakeWorkers({ controlled: false });
    render(<UpdateNotice />);
    workers.install();
    expect(screen.queryByRole("status")).toBeNull();
    workers.takeOver();
    expect(workers.reload).not.toHaveBeenCalled();
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("shows for a version that was already waiting when the page opened, in the app's layout", async () => {
    const container = Object.assign(new EventTarget(), { controller: {} as ServiceWorker });
    const waiting = { postMessage: vi.fn() };
    const registration = Object.assign(new EventTarget(), { waiting, installing: null });
    const reload = vi.fn();
    watchRegistration(registration as unknown as ServiceWorkerRegistration, container as unknown as ServiceWorkerContainer, reload);
    await account();
    const notice = screen.getByRole("status");
    expect(notice.textContent).toContain("A new version of Tabayyun is ready.");
    expect(screen.getByRole("main").contains(notice)).toBe(false);
    await userEvent.setup().click(within(notice).getByRole("button", { name: "Reload" }));
    expect(waiting.postMessage).toHaveBeenCalledWith({ type: "skip-waiting" });
    act(() => void container.dispatchEvent(new Event("controllerchange")));
    expect(reload).toHaveBeenCalledTimes(1);
  });

  it("shows for a version that was still installing when the page started to watch", () => {
    // Another tab found the update: this one's registration has it under `installing` already,
    // and no `updatefound` will be fired for it here.
    const container = Object.assign(new EventTarget(), { controller: {} as ServiceWorker });
    const worker = Object.assign(new EventTarget(), { state: "installing", postMessage: vi.fn() });
    const registration = Object.assign(new EventTarget(), { waiting: null, installing: worker });
    watchRegistration(registration as unknown as ServiceWorkerRegistration, container as unknown as ServiceWorkerContainer, vi.fn());
    render(<UpdateNotice />);
    expect(screen.queryByRole("status")).toBeNull();

    worker.state = "installed";
    act(() => void worker.dispatchEvent(new Event("statechange")));
    expect(screen.getByRole("status").textContent).toContain("A new version of Tabayyun is ready.");
    // Let go of the module's state.
    act(() => void container.dispatchEvent(new Event("controllerchange")));
  });

  it("shows nothing without a service worker", async () => {
    await account();
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.queryByRole("button", { name: "Reload" })).toBeNull();
  });
});

describe("Install app (spec 045)", () => {
  it("is a button on the account page while a prompt is held, and prompts once", async () => {
    await account();
    const section = screen.getByRole("region", { name: "Install app" });
    expect(within(section).queryByRole("button")).toBeNull();

    const { event, prompt } = installPrompt();
    act(() => void window.dispatchEvent(event));
    // The browser's own banner is held back.
    expect(event.defaultPrevented).toBe(true);
    const button = within(section).getByRole("button", { name: "Install app" });
    expect(within(section).queryByText(/Add to Home Screen/)).toBeNull();

    await userEvent.setup().click(button);
    expect(prompt).toHaveBeenCalledTimes(1);
    expect(within(section).queryByRole("button", { name: "Install app" })).toBeNull();
  });

  it("is gone after appinstalled", async () => {
    await account();
    act(() => void window.dispatchEvent(installPrompt().event));
    expect(screen.getByRole("button", { name: "Install app" })).toBeTruthy();
    act(() => void window.dispatchEvent(new Event("appinstalled")));
    expect(screen.queryByRole("button", { name: "Install app" })).toBeNull();
  });

  it("is gone in the installed app, with its section", async () => {
    stubMedia({ standalone: true });
    await account();
    act(() => void window.dispatchEvent(installPrompt().event));
    expect(screen.queryByRole("button", { name: "Install app" })).toBeNull();
    expect(screen.queryByRole("region", { name: "Install app" })).toBeNull();
  });

  it("says how to add the app to the home screen where there is no prompt (Safari)", async () => {
    await account();
    const section = screen.getByRole("region", { name: "Install app" });
    expect(section.textContent).toContain("In Safari on iPhone or iPad, open the Share menu and choose “Add to Home Screen”");
    expect(within(section).queryByRole("button")).toBeNull();
  });
});
