import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { dialogs } from "../pages/admin/ui";
import type { PublishTarget } from "../publishing";
import { adminRoute, adminState } from "./adminFake";
import { target } from "./correctionsFake";
import { ME, WORKSPACE, json, renderApp, stubFetch, type Route } from "./helpers";

afterEach(() => vi.restoreAllMocks());

type State = { targets: PublishTarget[]; requests: { method: string; url: string; body: unknown }[]; onCreate?: (body: unknown) => unknown };

/** The admin API with the workspace's publish targets beside it. */
function route(state: State): Route {
  const admin = adminRoute(adminState());
  return (url, init) => {
    const method = init?.method ?? "GET";
    const [, id] = /^\/api\/publish-targets(?:\/([^/?]+))?$/.exec(url) ?? [];
    if (!url.startsWith("/api/publish-targets")) return admin(url, init);
    const body = typeof init?.body === "string" ? (JSON.parse(init.body) as Record<string, unknown>) : undefined;
    if (method !== "GET") state.requests.push({ method, url, body });
    if (method === "GET") return { items: state.targets };
    if (method === "POST") {
      if (state.onCreate) return state.onCreate(body);
      const made = target({ ...(body as Partial<PublishTarget>), id: `70000000-0000-4000-8000-00000000001${state.targets.length}`, enabled: true });
      state.targets = [...state.targets, made];
      return json(made, 201);
    }
    if (method === "PATCH") {
      state.targets = state.targets.map((t) => (t.id === id ? { ...t, ...(body as Partial<PublishTarget>) } : t));
      return state.targets.find((t) => t.id === id);
    }
    state.targets = state.targets.filter((t) => t.id !== id);
    return new Response(null, { status: 204 });
  };
}

const TABLE = target({ id: "70000000-0000-4000-8000-000000000002", name: "Analytics table", type: "sql_table", config: {}, enabled: false });

describe("admin.publishTargets", () => {
  it("lists the workspace's targets with type, place and state", async () => {
    const state: State = { targets: [TABLE, target()], requests: [] };
    stubFetch(route(state));
    renderApp("/admin?tab=publish");
    const nav = await screen.findByRole("navigation", { name: "Admin sections" });
    expect(within(nav).getByRole("link", { name: "Publish targets" }).getAttribute("aria-current")).toBe("page");
    expect(await screen.findByRole("heading", { name: "Publish targets of default" })).toBeTruthy();
    const list = await screen.findByRole("list", { name: "Publish targets" });
    const [table, billing] = within(list).getAllByRole("listitem");
    expect(table!.textContent).toContain("Analytics table");
    expect(table!.textContent).toContain("disabled");
    expect(table!.textContent).toContain("Table in Tabayyun's database · Table published_samples");
    expect(billing!.textContent).toContain("Billing export");
    expect(billing!.textContent).toContain("enabled");
    expect(billing!.textContent).toContain("Parquet files in a folder · Folder billing");
  });

  it("adds a target, saying a refused folder or name in words", async () => {
    const state: State = { targets: [], requests: [] };
    stubFetch(route(state));
    const user = userEvent.setup();
    renderApp("/admin?tab=publish");
    expect(await screen.findByText("No publish targets yet.")).toBeTruthy();
    const form = screen.getByRole("form", { name: "Add a target" });
    await user.type(within(form).getByRole("textbox", { name: "Name" }), "Billing export");
    await user.type(within(form).getByRole("textbox", { name: "Folder" }), "../billing");
    state.onCreate = () => json({ detail: "invalid_folder" }, 422);
    await user.click(within(form).getByRole("button", { name: "Add target" }));
    expect((await screen.findByRole("alert")).textContent).toBe(
      "Could not add the target: Use one to four folder names of letters, digits, '.', '_' and '-', separated by '/'.",
    );
    expect(state.requests.at(-1)).toEqual({
      method: "POST",
      url: "/api/publish-targets",
      body: { name: "Billing export", type: "parquet", config: { folder: "../billing" } },
    });
    // What was typed stays for the correction.
    expect((within(form).getByRole("textbox", { name: "Name" }) as HTMLInputElement).value).toBe("Billing export");

    state.onCreate = undefined;
    await user.clear(within(form).getByRole("textbox", { name: "Folder" }));
    await user.type(within(form).getByRole("textbox", { name: "Folder" }), "billing");
    await user.click(within(form).getByRole("button", { name: "Add target" }));
    expect(await screen.findByRole("listitem", { name: "Billing export" })).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByText("Added Billing export.")).toBeTruthy();
    expect((within(form).getByRole("textbox", { name: "Name" }) as HTMLInputElement).value).toBe("");

    // A folder another target has is said at the folder field, once.
    await user.type(within(form).getByRole("textbox", { name: "Name" }), "Second export");
    await user.type(within(form).getByRole("textbox", { name: "Folder" }), "billing");
    state.onCreate = () => json({ detail: "folder_taken" }, 422);
    await user.click(within(form).getByRole("button", { name: "Add target" }));
    const taken = await within(form).findByRole("alert");
    expect(taken.textContent).toBe("Another target already writes to this folder.");
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    const field = within(form).getByRole("textbox", { name: "Folder" });
    expect(field.getAttribute("aria-invalid")).toBe("true");
    expect(field.getAttribute("aria-describedby")!.split(" ")).toContain(taken.id);
    expect(state.requests.at(-1)?.body).toEqual({ name: "Second export", type: "parquet", config: { folder: "billing" } });
    // Another folder is taken; the message goes with the refusal.
    state.onCreate = undefined;
    await user.type(field, "/second");
    await user.click(within(form).getByRole("button", { name: "Add target" }));
    expect(await screen.findByRole("listitem", { name: "Second export" })).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(within(form).getByRole("textbox", { name: "Folder" }).getAttribute("aria-invalid")).toBeNull();

    // A table target has no folder.
    await user.type(within(form).getByRole("textbox", { name: "Name" }), "Billing export");
    await user.selectOptions(within(form).getByRole("combobox", { name: "Type" }), "sql_table");
    expect(within(form).queryByRole("textbox", { name: "Folder" })).toBeNull();
    state.onCreate = () => json({ detail: "name_taken" }, 422);
    await user.click(within(form).getByRole("button", { name: "Add target" }));
    expect((await screen.findByRole("alert")).textContent).toBe("Could not add the target: Another target of this workspace has that name.");
    expect(state.requests.at(-1)?.body).toEqual({ name: "Billing export", type: "sql_table", config: {} });
  });

  it("disables and enables a target", async () => {
    const state: State = { targets: [target()], requests: [] };
    stubFetch(route(state));
    const user = userEvent.setup();
    renderApp("/admin?tab=publish");
    const row = await screen.findByRole("listitem", { name: "Billing export" });
    await user.click(within(row).getByRole("button", { name: "Disable" }));
    expect(await within(row).findByText("disabled")).toBeTruthy();
    expect(state.requests.at(-1)).toEqual({ method: "PATCH", url: `/api/publish-targets/${target().id}`, body: { enabled: false } });
    await user.click(await within(row).findByRole("button", { name: "Enable" }));
    expect(await within(row).findByText("enabled")).toBeTruthy();
    expect(state.requests.at(-1)?.body).toEqual({ enabled: true });
  });

  it("deletes a target only after a confirmation", async () => {
    const state: State = { targets: [target(), TABLE], requests: [] };
    stubFetch(route(state));
    const user = userEvent.setup();
    const confirm = vi.spyOn(dialogs, "confirm").mockReturnValue(false);
    renderApp("/admin?tab=publish");
    const row = await screen.findByRole("listitem", { name: "Billing export" });
    await user.click(within(row).getByRole("button", { name: "Delete" }));
    expect(confirm.mock.calls[0]![0]).toContain('Delete the publish target "Billing export"?');
    expect(confirm.mock.calls[0]![0]).toContain("files already written stay");
    expect(state.requests).toEqual([]);

    confirm.mockReturnValue(true);
    await user.click(within(row).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(screen.queryByRole("listitem", { name: "Billing export" })).toBeNull());
    expect(state.requests).toEqual([{ method: "DELETE", url: `/api/publish-targets/${target().id}`, body: undefined }]);
    expect(screen.getByRole("listitem", { name: "Analytics table" })).toBeTruthy();
  });

  it("shows the targets read-only to someone who is not admin of the current workspace", async () => {
    const state: State = { targets: [target()], requests: [] };
    // Admin of another workspace (so the admin area opens), editor of the current one.
    const workspaces = [
      { ...WORKSPACE, role: "editor" as const },
      { ...WORKSPACE, id: "w2", name: "north", role: "admin" as const },
    ];
    stubFetch(route(state), { me: { ...ME, role: "member" }, workspaces });
    renderApp("/admin?tab=publish");
    const row = await screen.findByRole("listitem", { name: "Billing export" });
    expect(within(row).queryByRole("button")).toBeNull();
    expect(screen.getByText("Only admins of this workspace change its publish targets.")).toBeTruthy();
    expect(screen.queryByRole("form", { name: "Add a target" })).toBeNull();
  });
});
