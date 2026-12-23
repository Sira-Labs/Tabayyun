import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { dialogs } from "../pages/admin/ui";
import { PUBLISH_ERROR_TEXT, type PublishTarget } from "../publishing";
import { adminRoute, adminState } from "./adminFake";
import { target } from "./correctionsFake";
import { ME, WORKSPACE, json, renderApp, stubFetch, type Route } from "./helpers";

afterEach(() => vi.restoreAllMocks());

type State = {
  targets: PublishTarget[];
  requests: { method: string; url: string; body: unknown }[];
  onCreate?: (body: unknown) => unknown;
  sources?: { id: string; type: string; name: string }[];
};

/** The admin API with the workspace's publish targets beside it. */
function route(state: State): Route {
  const admin = adminRoute(adminState());
  return (url, init) => {
    const method = init?.method ?? "GET";
    const [, id] = /^\/api\/publish-targets(?:\/([^/?]+))?$/.exec(url) ?? [];
    if (url === "/api/sources" && state.sources) return { items: state.sources };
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

const PI_SOURCE = "50000000-0000-4000-8000-000000000001";
const UA_SOURCE = "50000000-0000-4000-8000-000000000002";
const OTHER_PI = "50000000-0000-4000-8000-000000000004";
const SOURCES = [
  { id: PI_SOURCE, type: "pi_web_api", name: "Plant PI" },
  { id: UA_SOURCE, type: "opc_ua", name: "SCADA" },
  { id: "50000000-0000-4000-8000-000000000003", type: "upload", name: "Uploads" },
];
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

  it("adds a PI and an OPC UA target with a source of its type and a suffix", async () => {
    const state: State = { targets: [], requests: [], sources: SOURCES };
    stubFetch(route(state));
    const user = userEvent.setup();
    renderApp("/admin?tab=publish");
    expect(await screen.findByText("No publish targets yet.")).toBeTruthy();
    const form = screen.getByRole("form", { name: "Add a target" });
    const type = within(form).getByRole("combobox", { name: "Type" });
    expect(within(type).getAllByRole("option").map((o) => o.textContent)).toEqual([
      "Parquet files in a folder",
      "Table in Tabayyun's database",
      "Tags of their own in a PI archive",
      "Nodes of their own on an OPC UA server",
    ]);

    await user.type(within(form).getByRole("textbox", { name: "Name" }), "PI corrected");
    await user.selectOptions(type, "pi_web_api");
    expect(within(form).queryByRole("textbox", { name: "Folder" })).toBeNull();
    const source = await within(form).findByRole("combobox", { name: "Source" });
    // Only the sources of the target's type are offered.
    await waitFor(() => expect(within(source).getAllByRole("option").map((o) => o.textContent)).toEqual(["Choose a source…", "Plant PI"]));
    expect(screen.getByText(/never writes the tag a series is read from/)).toBeTruthy();
    await user.selectOptions(source, PI_SOURCE);
    await user.type(within(form).getByRole("textbox", { name: "Tag suffix" }), ".CORR");
    await user.click(within(form).getByRole("button", { name: "Add target" }));
    const row = await screen.findByRole("listitem", { name: "PI corrected" });
    expect(state.requests.at(-1)).toEqual({
      method: "POST",
      url: "/api/publish-targets",
      body: { name: "PI corrected", type: "pi_web_api", config: { source_id: PI_SOURCE, suffix: ".CORR" } },
    });
    expect(row.textContent).toContain("Tags of their own in a PI archive · Source Plant PI · tag of a series with the suffix .CORR");
    expect((within(form).getByRole("textbox", { name: "Tag suffix" }) as HTMLInputElement).value).toBe("");

    await user.type(within(form).getByRole("textbox", { name: "Name" }), "SCADA corrected");
    await user.selectOptions(type, "opc_ua");
    const uaSource = within(form).getByRole("combobox", { name: "Source" });
    expect(within(uaSource).getAllByRole("option").map((o) => o.textContent)).toEqual(["Choose a source…", "SCADA"]);
    expect((uaSource as HTMLSelectElement).value).toBe("");
    expect(screen.getByText(/to the identifier of a string node id/)).toBeTruthy();
    await user.selectOptions(uaSource, UA_SOURCE);
    await user.type(within(form).getByRole("textbox", { name: "Tag suffix" }), "_corr");
    await user.click(within(form).getByRole("button", { name: "Add target" }));
    expect(await screen.findByRole("listitem", { name: "SCADA corrected" })).toBeTruthy();
    expect(state.requests.at(-1)?.body).toEqual({ name: "SCADA corrected", type: "opc_ua", config: { source_id: UA_SOURCE, suffix: "_corr" } });
  });

  it("says each refusal of a historian target in words, at the field that puts it right", async () => {
    const state: State = { targets: [], requests: [], sources: SOURCES };
    stubFetch(route(state));
    const user = userEvent.setup();
    renderApp("/admin?tab=publish");
    const form = await screen.findByRole("form", { name: "Add a target" });
    await user.type(within(form).getByRole("textbox", { name: "Name" }), "PI corrected");
    await user.selectOptions(within(form).getByRole("combobox", { name: "Type" }), "pi_web_api");
    const source = await within(form).findByRole("combobox", { name: "Source" });
    await waitFor(() => expect(within(source).getAllByRole("option")).toHaveLength(2));
    await user.selectOptions(source, PI_SOURCE);
    const suffix = within(form).getByRole("textbox", { name: "Tag suffix" });
    await user.type(suffix, ".CORR");

    const answers = async (code: string) => {
      state.onCreate = () => json({ detail: code }, 422);
      await user.click(within(form).getByRole("button", { name: "Add target" }));
      const alert = await screen.findByRole("alert");
      await waitFor(() => expect(screen.getByRole("alert").textContent).toContain(PUBLISH_ERROR_TEXT[code]!));
      expect(screen.getAllByRole("alert")).toHaveLength(1);
      return alert;
    };
    // At the source.
    const unknown = await answers("unknown_source");
    expect(unknown.textContent).toBe("Choose a source of this type in the workspace. The target's source may have been deleted.");
    expect(source.getAttribute("aria-invalid")).toBe("true");
    expect(source.getAttribute("aria-describedby")!.split(" ")).toContain(unknown.id);
    // At the suffix.
    for (const code of ["invalid_suffix", "no_mapping"]) {
      const alert = await answers(code);
      expect(alert.textContent).toBe(PUBLISH_ERROR_TEXT[code]);
      expect(suffix.getAttribute("aria-invalid")).toBe("true");
      expect(suffix.getAttribute("aria-describedby")!.split(" ")).toContain(alert.id);
      expect(source.getAttribute("aria-invalid")).toBeNull();
    }
    // With the form.
    expect((await answers("maps_to_source")).textContent).toBe(
      "Could not add the target: A mapped tag is one a series is read from. Corrected values are never written to a source tag.",
    );
    expect((await answers("invalid_tags")).textContent).toBe(
      "Could not add the target: The tag map must name series of this workspace and a tag for each, at most 5000.",
    );
    expect(suffix.getAttribute("aria-invalid")).toBeNull();
    expect(state.targets).toEqual([]);
  });

  it("keeps a field's refusal until that field is edited, and no longer", async () => {
    const state: State = { targets: [], requests: [], sources: [...SOURCES, { id: OTHER_PI, type: "pi_web_api", name: "Plant PI 2" }] };
    stubFetch(route(state));
    const user = userEvent.setup();
    renderApp("/admin?tab=publish");
    const form = await screen.findByRole("form", { name: "Add a target" });
    const name = within(form).getByRole("textbox", { name: "Name" });
    await user.type(name, "PI corrected");
    await user.selectOptions(within(form).getByRole("combobox", { name: "Type" }), "pi_web_api");
    const source = await within(form).findByRole("combobox", { name: "Source" });
    await waitFor(() => expect(within(source).getAllByRole("option")).toHaveLength(3));
    await user.selectOptions(source, PI_SOURCE);
    const suffix = within(form).getByRole("textbox", { name: "Tag suffix" });
    await user.type(suffix, ".CORR");
    const add = within(form).getByRole("button", { name: "Add target" });

    // The suffix: its message stays while another field changes, and goes when it is edited.
    state.onCreate = () => json({ detail: "invalid_suffix" }, 422);
    await user.click(add);
    expect((await screen.findByRole("alert")).textContent).toBe(PUBLISH_ERROR_TEXT.invalid_suffix);
    await user.type(name, " 2");
    await user.selectOptions(source, OTHER_PI);
    expect(screen.getByRole("alert").textContent).toBe(PUBLISH_ERROR_TEXT.invalid_suffix);
    expect(suffix.getAttribute("aria-invalid")).toBe("true");
    await user.type(suffix, "2");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(suffix.getAttribute("aria-invalid")).toBeNull();
    expect(suffix.getAttribute("aria-describedby")).toBe("add-target-historian-hint");
    // Asked again with the new value, the API's answer is shown again.
    await user.click(add);
    expect((await screen.findByRole("alert")).textContent).toBe(PUBLISH_ERROR_TEXT.invalid_suffix);
    expect(suffix.getAttribute("aria-invalid")).toBe("true");

    // The source: the same, the other way round.
    state.onCreate = () => json({ detail: "unknown_source" }, 422);
    await user.click(add);
    await waitFor(() => expect(screen.getByRole("alert").textContent).toBe(PUBLISH_ERROR_TEXT.unknown_source));
    expect(source.getAttribute("aria-invalid")).toBe("true");
    await user.type(suffix, "3");
    expect(screen.getByRole("alert").textContent).toBe(PUBLISH_ERROR_TEXT.unknown_source);
    await user.selectOptions(source, PI_SOURCE);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(source.getAttribute("aria-invalid")).toBeNull();
    expect(source.getAttribute("aria-describedby")).toBe("add-target-historian-hint");

    state.onCreate = undefined;
    await user.click(add);
    expect(await screen.findByRole("listitem", { name: "PI corrected 2" })).toBeTruthy();
    expect(state.requests.at(-1)?.body).toEqual({ name: "PI corrected 2", type: "pi_web_api", config: { source_id: PI_SOURCE, suffix: ".CORR23" } });
  });

  it("lists a historian target with its source, and says when the source is gone", async () => {
    const pi = target({
      id: "70000000-0000-4000-8000-000000000003",
      name: "PI corrected",
      type: "pi_web_api",
      config: { source_id: PI_SOURCE, suffix: ".CORR", tags: { s1: "FI-101.C", s2: "FI-102.C" } },
    });
    const orphan = target({
      id: "70000000-0000-4000-8000-000000000004",
      name: "SCADA corrected",
      type: "opc_ua",
      config: { source_id: "50000000-0000-4000-8000-00000000dead", tags: { s1: "ns=2;s=FI101.CORR" } },
    });
    stubFetch(route({ targets: [pi, orphan, target()], requests: [], sources: SOURCES }));
    renderApp("/admin?tab=publish");
    const first = await screen.findByRole("listitem", { name: "PI corrected" });
    await waitFor(() =>
      expect(first.textContent).toContain("Tags of their own in a PI archive · Source Plant PI · tag of a series with the suffix .CORR · 2 mapped tags"),
    );
    expect(screen.getByRole("listitem", { name: "SCADA corrected" }).textContent).toContain(
      "Nodes of their own on an OPC UA server · Its source no longer exists · 1 mapped tag",
    );
    expect(screen.getByRole("listitem", { name: "Billing export" }).textContent).toContain("Folder billing");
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
