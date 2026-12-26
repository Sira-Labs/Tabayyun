import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api";
import { EMBED_ERROR_TEXT, embedErrorText, parseOrigins, type EmbedKey } from "../embedKeys";
import { dialogs } from "../pages/admin/ui";
import { adminRoute, adminState } from "./adminFake";
import { ME, json, renderApp, stubFetch, type Route } from "./helpers";

afterEach(() => vi.restoreAllMocks());

// Not the secret of any key: 43 characters of the shape, for the page that shows one once.
const FAKE_SECRET = "ZmFrZS1lbWJlZC1zZWNyZXQtZm9yLXdlYi10ZXN0cy0w";

type State = {
  keys: EmbedKey[];
  requests: { method: string; url: string; body: unknown }[];
  refuse?: (method: string, url: string) => Response | undefined;
};

const embedKey = (overrides: Partial<EmbedKey> = {}): EmbedKey => ({
  id: "7d2f6c1e-3b4a-4c5d-8e9f-0a1b2c3d4e5f",
  name: "operations portal",
  origins: ["https://portal.example.com", "https://ops.example.com:8443"],
  created_at: "2026-12-01T00:00:00Z",
  last_used_at: "2026-12-20T06:00:00Z",
  revoked_at: null,
  ...overrides,
});

/** The admin API with the workspace's embed keys beside it. */
function route(state: State): Route {
  const admin = adminRoute(adminState());
  return (url, init) => {
    const method = init?.method ?? "GET";
    if (!url.startsWith("/api/embed-keys")) return admin(url, init);
    const body = typeof init?.body === "string" ? (JSON.parse(init.body) as Record<string, unknown>) : undefined;
    if (method !== "GET") state.requests.push({ method, url, body });
    const refused = state.refuse?.(method, url);
    if (refused) return refused;
    const keyId = url.split("/")[3];
    if (method === "GET") return { items: state.keys };
    if (method === "POST") {
      const made = embedKey({ id: `k${state.keys.length + 1}`, name: String(body?.name), origins: body?.origins as string[], last_used_at: null });
      state.keys = [...state.keys, made];
      return json({ ...made, secret: FAKE_SECRET }, 201);
    }
    if (method === "PATCH") {
      state.keys = state.keys.map((k) => (k.id === keyId ? { ...k, ...(body as Partial<EmbedKey>) } : k));
      return state.keys.find((k) => k.id === keyId);
    }
    state.keys = state.keys.map((k) => (k.id === keyId ? { ...k, revoked_at: "2026-12-25T00:00:00Z" } : k));
    return new Response(null, { status: 204 });
  };
}

const fresh = (): State => ({
  keys: [embedKey(), embedKey({ id: "k0", name: "old portal", origins: ["https://old.example.com"], last_used_at: null, revoked_at: "2026-12-10T00:00:00Z" })],
  requests: [],
});

describe("admin.embeds", () => {
  it("lists the workspace's keys with their origins and when each was last used, and never a secret", async () => {
    stubFetch(route(fresh()));
    renderApp("/admin?tab=embeds");
    const nav = await screen.findByRole("navigation", { name: "Admin sections" });
    expect(within(nav).getByRole("link", { name: "Embeds" }).getAttribute("aria-current")).toBe("page");
    expect(await screen.findByRole("heading", { name: "Embeds of default" })).toBeTruthy();
    const rows = within(await screen.findByRole("list", { name: "Embed keys" })).getAllByRole("listitem", { name: /portal/ });
    expect(rows.map((r) => r.getAttribute("aria-label"))).toEqual(["operations portal", "old portal"]);
    const [live, revoked] = rows as [HTMLElement, HTMLElement];
    expect(live.textContent).toContain("active");
    expect(live.textContent).toContain("Key id 7d2f6c1e-3b4a-4c5d-8e9f-0a1b2c3d4e5f");
    expect(live.textContent).toContain("last used 2026-12-20");
    const origins = within(within(live).getByRole("list", { name: "Origins of operations portal" })).getAllByRole("listitem");
    expect(origins.map((o) => o.textContent)).toEqual(["https://portal.example.com", "https://ops.example.com:8443"]);
    expect(within(live).getByRole("button", { name: "Edit origins" })).toBeTruthy();
    expect(within(live).getByRole("button", { name: "Revoke" })).toBeTruthy();
    expect(revoked.textContent).toContain("revoked");
    expect(revoked.textContent).toContain("never used");
    expect(revoked.textContent).toContain("revoked 2026-12-10");
    expect(within(revoked).queryByRole("button")).toBeNull();
    expect(document.body.innerHTML).not.toContain(FAKE_SECRET);
    // The short how-to: the claims and the iframe line, with placeholders only.
    const how = screen.getByRole("region", { name: "How to embed" });
    expect(how.textContent).toContain('"aud": "tabayyun-embed"');
    expect(how.textContent).toContain('"alg": "HS256"');
    expect(how.textContent).toContain("/api/embed/frame?token=<the signed token>");
    expect(how.textContent).toContain("Embedding a chart");
  });

  it("creates a key, shows its secret once with Copy, and forgets it", async () => {
    const state: State = { keys: [], requests: [] };
    stubFetch(route(state));
    const user = userEvent.setup();
    const writeText = vi.fn<(text: string) => Promise<void>>(async () => undefined);
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
    const view = renderApp("/admin?tab=embeds");
    expect(await screen.findByText("No embed keys yet.")).toBeTruthy();
    const form = screen.getByRole("form", { name: "Add an embed key" });
    await user.type(within(form).getByRole("textbox", { name: "Name" }), "operations portal");
    await user.type(
      within(form).getByRole("textbox", { name: "Origins that may frame the charts, one a line" }),
      "https://portal.example.com\n\n  http://localhost:5173 ",
    );
    await user.click(within(form).getByRole("button", { name: "Add key" }));

    const shown = await screen.findByRole("group", { name: "New embed key operations portal" });
    expect(state.requests.at(-1)).toEqual({
      method: "POST",
      url: "/api/embed-keys",
      body: { name: "operations portal", origins: ["https://portal.example.com", "http://localhost:5173"] },
    });
    const field = within(shown).getByRole("textbox", { name: "Secret of operations portal" }) as HTMLInputElement;
    expect(field.value).toBe(FAKE_SECRET);
    expect(field.readOnly).toBe(true);
    expect(shown.textContent).toContain("This secret is shown only now. It will not be shown again");
    expect(shown.textContent).toContain("k1");
    await user.click(within(shown).getByRole("button", { name: "Copy" }));
    expect(writeText).toHaveBeenCalledWith(FAKE_SECRET);
    expect(within(shown).getByRole("status").textContent).toBe("Copied");
    // The new key is in the list, without its secret.
    const listed = await screen.findByRole("listitem", { name: "operations portal" });
    expect(listed.textContent).toContain("never used");
    expect(listed.textContent).not.toContain(FAKE_SECRET);

    // The secret is in this component's state and nowhere else: not in the query cache, not
    // in the mutation cache, not in storage, not in the address.
    const cached = JSON.stringify([
      view.client.getQueryCache().getAll().map((q) => q.state.data),
      view.client.getMutationCache().getAll().map((m) => [m.state.data, m.state.variables]),
    ]);
    expect(cached).not.toContain(FAKE_SECRET);
    expect(cached).toContain("operations portal");
    expect(JSON.stringify({ ...localStorage }) + JSON.stringify({ ...sessionStorage })).not.toContain(FAKE_SECRET);
    expect(view.router.state.location.href).not.toContain(FAKE_SECRET);

    await user.click(within(shown).getByRole("button", { name: "Done" }));
    expect(screen.queryByRole("group", { name: "New embed key operations portal" })).toBeNull();
    expect(document.body.innerHTML).not.toContain(FAKE_SECRET);
    // The form is back, empty, for the next key.
    const again = screen.getByRole("form", { name: "Add an embed key" });
    expect((within(again).getByRole("textbox", { name: "Name" }) as HTMLInputElement).value).toBe("");
  });

  it("selects the secret for copying by hand when there is no clipboard", async () => {
    const state: State = { keys: [], requests: [] };
    stubFetch(route(state));
    const user = userEvent.setup();
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText: async () => Promise.reject(new Error("denied")) } });
    renderApp("/admin?tab=embeds");
    const form = await screen.findByRole("form", { name: "Add an embed key" });
    await user.type(within(form).getByRole("textbox", { name: "Name" }), "portal");
    await user.type(within(form).getByRole("textbox", { name: /Origins/ }), "https://portal.example.com");
    await user.click(within(form).getByRole("button", { name: "Add key" }));
    const shown = await screen.findByRole("group", { name: "New embed key portal" });
    await user.click(within(shown).getByRole("button", { name: "Copy" }));
    expect(within(shown).getByRole("status").textContent).toBe("Press Ctrl+C to copy");
    expect(document.activeElement).toBe(within(shown).getByRole("textbox", { name: "Secret of portal" }));
  });

  it("says a refused key in words, at the field it belongs to", async () => {
    const state: State = { keys: [], requests: [] };
    stubFetch(route(state));
    const user = userEvent.setup();
    renderApp("/admin?tab=embeds");
    const form = await screen.findByRole("form", { name: "Add an embed key" });
    const name = within(form).getByRole("textbox", { name: "Name" });
    const origins = within(form).getByRole("textbox", { name: /Origins/ });
    await user.type(name, "portal");
    await user.type(origins, "https://*.example.com");
    state.refuse = (method) => (method === "POST" ? json({ detail: "invalid_origin" }, 422) : undefined);
    await user.click(within(form).getByRole("button", { name: "Add key" }));
    const refused = await within(form).findByRole("alert");
    expect(refused.textContent).toBe(EMBED_ERROR_TEXT.invalid_origin);
    expect(origins.getAttribute("aria-invalid")).toBe("true");
    expect(origins.getAttribute("aria-describedby")).toBe(refused.id);
    expect(name.getAttribute("aria-invalid")).toBeNull();
    // Editing the origins takes their refusal away before anything is sent again.
    await user.type(origins, "x");
    expect(screen.queryByRole("alert")).toBeNull();
    state.refuse = (method) => (method === "POST" ? json({ detail: "name_taken" }, 422) : undefined);
    await user.click(within(form).getByRole("button", { name: "Add key" }));
    const taken = await within(form).findByRole("alert");
    expect(taken.textContent).toBe(EMBED_ERROR_TEXT.name_taken);
    expect(name.getAttribute("aria-describedby")).toBe(taken.id);
    // A refusal that belongs to no field is said under the form.
    for (const [code, status] of [["too_many", 422], ["embeds_unavailable", 409], ["second-factor-required", 403]] as const) {
      state.refuse = (method) => (method === "POST" ? json({ detail: code }, status) : undefined);
      await user.type(name, "x");
      await user.click(within(form).getByRole("button", { name: "Add key" }));
      await waitFor(() => expect(within(form).getByRole("alert").textContent).toBe(`Could not add the key: ${embedErrorText(new ApiError(status, code))}`));
    }
    expect(document.body.innerHTML).not.toContain(FAKE_SECRET);
  });

  it("edits a key's origins", async () => {
    const state = fresh();
    stubFetch(route(state));
    const user = userEvent.setup();
    renderApp("/admin?tab=embeds");
    const row = await screen.findByRole("listitem", { name: "operations portal" });
    await user.click(within(row).getByRole("button", { name: "Edit origins" }));
    const form = within(row).getByRole("form", { name: "Origins of operations portal" });
    const field = within(form).getByRole("textbox", { name: "Origins, one a line" }) as HTMLTextAreaElement;
    expect(field.value).toBe("https://portal.example.com\nhttps://ops.example.com:8443");
    await user.clear(field);
    await user.type(field, "https://portal.example.com/app");
    state.refuse = (method) => (method === "PATCH" ? json({ detail: "invalid_origin" }, 422) : undefined);
    await user.click(within(form).getByRole("button", { name: "Save origins" }));
    const refused = await within(form).findByRole("alert");
    expect(refused.textContent).toBe(EMBED_ERROR_TEXT.invalid_origin);
    expect(field.getAttribute("aria-describedby")).toBe(refused.id);
    await user.clear(field);
    expect(within(form).queryByRole("alert")).toBeNull();
    await user.type(field, "https://new.example.com, http://localhost:5173");
    state.refuse = undefined;
    await user.click(within(form).getByRole("button", { name: "Save origins" }));
    await waitFor(() =>
      expect(state.requests.at(-1)).toEqual({
        method: "PATCH",
        url: "/api/embed-keys/7d2f6c1e-3b4a-4c5d-8e9f-0a1b2c3d4e5f",
        body: { origins: ["https://new.example.com", "http://localhost:5173"] },
      }),
    );
    const origins = await within(row).findByRole("list", { name: "Origins of operations portal" });
    await waitFor(() => expect(within(origins).getAllByRole("listitem").map((o) => o.textContent)).toEqual(["https://new.example.com", "http://localhost:5173"]));
    // Cancel leaves the key as it is.
    const before = state.requests.length;
    await user.click(within(row).getByRole("button", { name: "Edit origins" }));
    await user.click(within(row).getByRole("button", { name: "Cancel" }));
    expect(within(row).queryByRole("form")).toBeNull();
    expect(state.requests).toHaveLength(before);
  });

  it("revokes a key after a confirmation, and says a failed change in words", async () => {
    const state = fresh();
    stubFetch(route(state));
    const confirm = vi.spyOn(dialogs, "confirm").mockReturnValue(false);
    const user = userEvent.setup();
    renderApp("/admin?tab=embeds");
    const row = await screen.findByRole("listitem", { name: "operations portal" });
    await user.click(within(row).getByRole("button", { name: "Revoke" }));
    expect(confirm.mock.calls[0]![0]).toContain('Revoke the embed key "operations portal"?');
    expect(state.requests).toEqual([]);
    confirm.mockReturnValue(true);
    state.refuse = (method) => (method === "GET" ? undefined : json({ detail: "second-factor-required" }, 403));
    await user.click(within(row).getByRole("button", { name: "Revoke" }));
    expect((await within(row).findByRole("alert")).textContent).toBe(
      "Could not revoke the key: Sign in with a passkey again: admin actions need one from the last 12 hours.",
    );
    state.refuse = undefined;
    await user.click(within(row).getByRole("button", { name: "Revoke" }));
    await waitFor(() => expect(state.requests.at(-1)).toEqual({ method: "DELETE", url: "/api/embed-keys/7d2f6c1e-3b4a-4c5d-8e9f-0a1b2c3d4e5f", body: undefined }));
    await waitFor(() => expect(within(screen.getByRole("listitem", { name: "operations portal" })).queryByRole("button")).toBeNull());
    expect(screen.getByRole("listitem", { name: "operations portal" }).textContent).toContain("revoked 2026-12-25");
  });

  it("tells someone who is no admin of the workspace that its admins manage the keys", async () => {
    const fetch = stubFetch(route(fresh()), {
      me: { ...ME, role: "member" },
      workspaces: [
        { id: "w1", name: "default", timezone: "UTC", created_at: "2026-10-01T00:00:00Z", role: "viewer" },
        { id: "w2", name: "other", timezone: "UTC", created_at: "2026-10-01T00:00:00Z", role: "admin" },
      ],
    });
    renderApp("/admin?tab=embeds");
    expect(await screen.findByText("Only admins of this workspace manage its embed keys.")).toBeTruthy();
    expect(screen.queryByRole("form")).toBeNull();
    expect(fetch.mock.calls.map(([input]) => String(input)).filter((url) => url.startsWith("/api/embed"))).toEqual([]);
  });

  it("has words for every code of the API, and reads origins as they are typed", () => {
    for (const code of ["name_taken", "invalid_name", "invalid_origin", "too_many", "embeds_unavailable", "token_not_allowed"]) {
      const text = embedErrorText(new ApiError(422, code));
      expect(text).not.toBe(code);
      expect(text.length).toBeGreaterThan(20);
    }
    // The admin API's own codes keep their words, and an unknown code is shown as it is.
    expect(embedErrorText(new ApiError(404, "not found"))).toBe("It no longer exists, or you cannot see it.");
    expect(embedErrorText(new ApiError(429, "rate_limited"))).toContain("Too many changes");
    expect(embedErrorText(new ApiError(400, "something_new"))).toBe("something_new");
    expect(parseOrigins(" https://a.example\n\nhttps://b.example ,http://localhost:5173\t")).toEqual([
      "https://a.example",
      "https://b.example",
      "http://localhost:5173",
    ]);
    expect(parseOrigins("  \n ")).toEqual([]);
    // What is typed is sent as it is: the API decides what an origin is.
    expect(parseOrigins("HTTPS://Example.com/")).toEqual(["HTTPS://Example.com/"]);
  });
});
