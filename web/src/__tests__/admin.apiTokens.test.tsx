import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { API_TOKEN_ERROR_TEXT, apiTokenErrorText, tokenLabel, type ApiToken, type ServiceAccount } from "../apiTokens";
import { ApiError } from "../api";
import { dialogs } from "../pages/admin/ui";
import { adminRoute, adminState } from "./adminFake";
import { ME, json, renderApp, stubFetch, type Route } from "./helpers";

afterEach(() => vi.restoreAllMocks());

// Not a token of any install: the shape of one, for the page that shows it once.
const FAKE_TOKEN = "tby_ZmFrZS10_ZmFrZS10b2tlbi1mb3ItdGhlLXdlYi10ZXN0cy0wMTIzNDU";

type State = {
  accounts: ServiceAccount[];
  tokens: Record<string, ApiToken[]>;
  requests: { method: string; url: string; body: unknown }[];
  refuse?: (method: string, url: string) => Response | undefined;
};

const account = (overrides: Partial<ServiceAccount> = {}): ServiceAccount => ({
  id: "a1",
  name: "nightly export",
  role: "editor",
  disabled: false,
  created_at: "2026-12-01T00:00:00Z",
  tokens: 1,
  ...overrides,
});
const token = (overrides: Partial<ApiToken> = {}): ApiToken => ({
  id: "k1",
  name: "export job",
  role: "viewer",
  prefix: "ZmFrZS10",
  expires_at: "2027-03-01T00:00:00Z",
  created_at: "2026-12-01T00:00:00Z",
  last_used_at: "2026-12-20T06:00:00Z",
  revoked_at: null,
  state: "active",
  ...overrides,
});

/** The admin API with the workspace's service accounts and tokens beside it. */
function route(state: State): Route {
  const admin = adminRoute(adminState());
  return (url, init) => {
    const method = init?.method ?? "GET";
    if (!url.startsWith("/api/service-accounts") && !url.startsWith("/api/api-tokens")) return admin(url, init);
    const body = typeof init?.body === "string" ? (JSON.parse(init.body) as Record<string, unknown>) : undefined;
    if (method !== "GET") state.requests.push({ method, url, body });
    const refused = state.refuse?.(method, url);
    if (refused) return refused;
    const [, accountId, tokens] = /^\/api\/service-accounts(?:\/([^/?]+))?(\/tokens)?$/.exec(url) ?? [];
    if (url.startsWith("/api/api-tokens/")) {
      const tokenId = url.split("/").at(-1);
      for (const list of Object.values(state.tokens)) for (const t of list) if (t.id === tokenId) Object.assign(t, { state: "revoked", revoked_at: "2026-12-24T00:00:00Z" });
      return new Response(null, { status: 204 });
    }
    if (tokens && accountId) {
      if (method === "GET") return { items: state.tokens[accountId] ?? [] };
      const owner = state.accounts.find((a) => a.id === accountId)!;
      const made = token({ id: `k${(state.tokens[accountId] ?? []).length + 2}`, name: String(body?.name), role: (body?.role as ApiToken["role"]) ?? owner.role, last_used_at: null });
      state.tokens[accountId] = [made, ...(state.tokens[accountId] ?? [])];
      return json({ ...made, token: FAKE_TOKEN }, 201);
    }
    if (method === "GET") return { items: state.accounts };
    if (method === "POST") {
      const made = account({ id: `a${state.accounts.length + 1}`, name: String(body?.name), role: body?.role as ServiceAccount["role"], tokens: 0 });
      state.accounts = [...state.accounts, made];
      return json(made, 201);
    }
    if (method === "PATCH") {
      state.accounts = state.accounts.map((a) => (a.id === accountId ? { ...a, ...(body as Partial<ServiceAccount>) } : a));
      return state.accounts.find((a) => a.id === accountId);
    }
    state.accounts = state.accounts.filter((a) => a.id !== accountId);
    return new Response(null, { status: 204 });
  };
}

const fresh = (): State => ({ accounts: [account()], tokens: { a1: [token(), token({ id: "k0", name: "old job", state: "revoked", revoked_at: "2026-12-10T00:00:00Z" })] }, requests: [] });

describe("admin.apiTokens", () => {
  it("lists the workspace's service accounts with their tokens' state, and never a token", async () => {
    const state = fresh();
    state.tokens.a1!.push(token({ id: "k9", name: "last year", state: "expired", expires_at: "2026-01-01T00:00:00Z", last_used_at: null }));
    stubFetch(route(state));
    renderApp("/admin?tab=tokens");
    const nav = await screen.findByRole("navigation", { name: "Admin sections" });
    expect(within(nav).getByRole("link", { name: "API tokens" }).getAttribute("aria-current")).toBe("page");
    expect(await screen.findByRole("heading", { name: "API tokens of default" })).toBeTruthy();
    const row = await screen.findByRole("listitem", { name: "nightly export" });
    expect(row.textContent).toContain("enabled");
    expect((within(row).getByRole("combobox", { name: "Role of nightly export" }) as HTMLSelectElement).value).toBe("editor");
    const tokens = within(await within(row).findByRole("list", { name: "Tokens of nightly export" })).getAllByRole("listitem");
    expect(tokens.map((t) => t.getAttribute("aria-label"))).toEqual(["export job", "old job", "last year"]);
    expect(tokens[0]!.textContent).toContain("tby_ZmFrZS10…");
    expect(tokens[0]!.textContent).toContain("active");
    expect(tokens[0]!.textContent).toContain("viewer · expires 2027-03-01");
    expect(tokens[0]!.textContent).toContain("last used 2026-12-20");
    expect(tokens[1]!.textContent).toContain("revoked");
    expect(tokens[2]!.textContent).toContain("expired 2026-01-01");
    expect(tokens[2]!.textContent).toContain("never used");
    // An expired token still counts towards the account's limit, so it can be revoked too.
    expect(within(tokens[0]!).getByRole("button", { name: "Revoke" })).toBeTruthy();
    expect(within(tokens[1]!).queryByRole("button")).toBeNull();
    expect(within(tokens[2]!).getByRole("button", { name: "Revoke" })).toBeTruthy();
    expect(document.body.innerHTML).not.toContain(FAKE_TOKEN);
  });

  it("adds a service account, saying a taken name at its field", async () => {
    const state: State = { accounts: [], tokens: {}, requests: [] };
    stubFetch(route(state));
    const user = userEvent.setup();
    renderApp("/admin?tab=tokens");
    expect(await screen.findByText("No service accounts yet.")).toBeTruthy();
    const form = screen.getByRole("form", { name: "Add a service account" });
    const roles = within(within(form).getByRole("combobox", { name: "Role" })).getAllByRole("option");
    expect(roles.map((o) => o.textContent)).toEqual(["viewer", "editor"]);
    const name = within(form).getByRole("textbox", { name: "Name" });
    await user.type(name, "nightly export");
    state.refuse = (method) => (method === "POST" ? json({ detail: "name_taken" }, 422) : undefined);
    await user.click(within(form).getByRole("button", { name: "Add account" }));
    const taken = await within(form).findByRole("alert");
    expect(taken.textContent).toBe(API_TOKEN_ERROR_TEXT.name_taken);
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    expect(name.getAttribute("aria-invalid")).toBe("true");
    expect(name.getAttribute("aria-describedby")).toBe(taken.id);
    // Editing the name takes its refusal away before anything is sent again.
    await user.type(name, " 2");
    expect(screen.queryByRole("alert")).toBeNull();
    expect(name.getAttribute("aria-invalid")).toBeNull();
    state.refuse = undefined;
    await user.selectOptions(within(form).getByRole("combobox", { name: "Role" }), "editor");
    await user.click(within(form).getByRole("button", { name: "Add account" }));
    expect(await screen.findByRole("listitem", { name: "nightly export 2" })).toBeTruthy();
    expect(state.requests.at(-1)).toEqual({ method: "POST", url: "/api/service-accounts", body: { name: "nightly export 2", role: "editor" } });
    expect(screen.getByText("Added nightly export 2.")).toBeTruthy();
    expect((name as HTMLInputElement).value).toBe("");
    // A refusal that belongs to no field is said under the form.
    await user.type(name, "one more");
    state.refuse = (method) => (method === "POST" ? json({ detail: "too_many" }, 422) : undefined);
    await user.click(within(form).getByRole("button", { name: "Add account" }));
    expect((await screen.findByRole("alert")).textContent).toBe(`Could not add the account: ${API_TOKEN_ERROR_TEXT.too_many}`);
  });

  it("issues a token, shows it once with Copy, and forgets it", async () => {
    const state = fresh();
    stubFetch(route(state));
    const user = userEvent.setup();
    const writeText = vi.fn<(text: string) => Promise<void>>(async () => undefined);
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText } });
    const view = renderApp("/admin?tab=tokens");
    const row = await screen.findByRole("listitem", { name: "nightly export" });
    const form = within(row).getByRole("form", { name: "Issue a token for nightly export" });
    expect((within(form).getByRole("spinbutton", { name: "Expires after (days)" }) as HTMLInputElement).value).toBe("90");
    const role = within(form).getByRole("combobox", { name: "Token role" });
    expect(within(role).getAllByRole("option").map((o) => o.textContent)).toEqual(["as the account (editor)", "viewer", "editor"]);
    await user.type(within(form).getByRole("textbox", { name: "Token name" }), "weekly report");
    await user.selectOptions(role, "viewer");
    await user.clear(within(form).getByRole("spinbutton", { name: "Expires after (days)" }));
    await user.type(within(form).getByRole("spinbutton", { name: "Expires after (days)" }), "30");
    await user.click(within(form).getByRole("button", { name: "Issue token" }));

    const shown = await within(row).findByRole("group", { name: "New token of nightly export" });
    expect(state.requests.at(-1)).toEqual({
      method: "POST",
      url: "/api/service-accounts/a1/tokens",
      body: { name: "weekly report", role: "viewer", expires_in_days: 30 },
    });
    const field = within(shown).getByRole("textbox", { name: "Token weekly report" }) as HTMLInputElement;
    expect(field.value).toBe(FAKE_TOKEN);
    expect(field.readOnly).toBe(true);
    expect(shown.textContent).toContain("This token is shown only now. It will not be shown again");
    await user.click(within(shown).getByRole("button", { name: "Copy" }));
    expect(writeText).toHaveBeenCalledWith(FAKE_TOKEN);
    expect(within(shown).getByRole("status").textContent).toBe("Copied");
    // The new token is in the list by its name and prefix only.
    const listed = await within(row).findByRole("listitem", { name: "weekly report" });
    expect(listed.textContent).toContain("tby_ZmFrZS10…");
    expect(listed.textContent).not.toContain(FAKE_TOKEN);

    // The token is in this component's state and nowhere else: not in the query cache, not
    // in the mutation cache, not in storage, not in the address.
    const cached = JSON.stringify([
      view.client.getQueryCache().getAll().map((q) => q.state.data),
      view.client.getMutationCache().getAll().map((m) => [m.state.data, m.state.variables]),
    ]);
    expect(cached).not.toContain(FAKE_TOKEN);
    expect(cached).toContain("weekly report");
    expect(JSON.stringify({ ...localStorage }) + JSON.stringify({ ...sessionStorage })).not.toContain("tby_");
    expect(view.router.state.location.href).not.toContain("tby_");

    await user.click(within(shown).getByRole("button", { name: "Done" }));
    expect(within(row).queryByRole("group", { name: "New token of nightly export" })).toBeNull();
    expect(document.body.innerHTML).not.toContain(FAKE_TOKEN);
    // The form is back, empty, for the next token.
    const again = within(row).getByRole("form", { name: "Issue a token for nightly export" });
    expect((within(again).getByRole("textbox", { name: "Token name" }) as HTMLInputElement).value).toBe("");
  });

  it("selects the token for copying by hand when there is no clipboard", async () => {
    const state = fresh();
    stubFetch(route(state));
    const user = userEvent.setup();
    vi.stubGlobal("navigator", { ...navigator, clipboard: { writeText: vi.fn(async () => Promise.reject(new Error("denied"))) } });
    renderApp("/admin?tab=tokens");
    const row = await screen.findByRole("listitem", { name: "nightly export" });
    await user.type(within(row).getByRole("textbox", { name: "Token name" }), "job");
    await user.click(within(row).getByRole("button", { name: "Issue token" }));
    const shown = await within(row).findByRole("group", { name: "New token of nightly export" });
    await user.click(within(shown).getByRole("button", { name: "Copy" }));
    expect(await within(shown).findByText("Press Ctrl+C to copy")).toBeTruthy();
    expect(document.activeElement).toBe(within(shown).getByRole("textbox", { name: "Token job" }));
    // Without a role chosen the account's is used: none is sent.
    expect(state.requests.at(-1)?.body).toEqual({ name: "job", expires_in_days: 90 });
  });

  it("says a refused token in words, at the field it belongs to", async () => {
    const state = fresh();
    stubFetch(route(state));
    const user = userEvent.setup();
    renderApp("/admin?tab=tokens");
    const row = await screen.findByRole("listitem", { name: "nightly export" });
    const form = within(row).getByRole("form", { name: "Issue a token for nightly export" });
    const days = within(form).getByRole("spinbutton", { name: "Expires after (days)" });
    await user.type(within(form).getByRole("textbox", { name: "Token name" }), "job");
    await user.clear(days);
    await user.type(days, "500");
    let code = "invalid_expiry";
    state.refuse = (method) => (method === "POST" ? json({ detail: code }, code === "tokens_unavailable" ? 409 : 422) : undefined);
    await user.click(within(form).getByRole("button", { name: "Issue token" }));
    const refused = await within(form).findByRole("alert");
    expect(refused.textContent).toBe(API_TOKEN_ERROR_TEXT.invalid_expiry);
    expect(days.getAttribute("aria-invalid")).toBe("true");
    expect(days.getAttribute("aria-describedby")).toBe(refused.id);
    expect(within(row).getAllByRole("alert")).toHaveLength(1);
    // Editing the days takes the refusal away; the other fields were never marked.
    await user.clear(days);
    expect(within(row).queryByRole("alert")).toBeNull();
    await user.type(days, "30");
    code = "role_above_account";
    await user.click(within(form).getByRole("button", { name: "Issue token" }));
    const role = within(form).getByRole("combobox", { name: "Token role" });
    await waitFor(() => expect(role.getAttribute("aria-invalid")).toBe("true"));
    expect(within(form).getByRole("alert").textContent).toBe(API_TOKEN_ERROR_TEXT.role_above_account);
    expect(days.getAttribute("aria-invalid")).toBeNull();
    // A refusal of no field is said under the form, in words.
    for (code of ["account_disabled", "too_many", "tokens_unavailable"]) {
      await user.click(within(form).getByRole("button", { name: "Issue token" }));
      await waitFor(() => expect(within(form).getByRole("alert").textContent).toBe(`Could not issue the token: ${API_TOKEN_ERROR_TEXT[code]}`));
    }
    // What was typed stays for the correction, and no token was shown.
    expect((within(form).getByRole("textbox", { name: "Token name" }) as HTMLInputElement).value).toBe("job");
    expect(within(row).queryByRole("group")).toBeNull();
  });

  it("revokes a token after a confirmation", async () => {
    const state = fresh();
    stubFetch(route(state));
    const confirm = vi.spyOn(dialogs, "confirm").mockReturnValueOnce(false).mockReturnValue(true);
    const user = userEvent.setup();
    renderApp("/admin?tab=tokens");
    const row = await screen.findByRole("listitem", { name: "nightly export" });
    const live = await within(row).findByRole("listitem", { name: "export job" });
    await user.click(within(live).getByRole("button", { name: "Revoke" }));
    expect(confirm).toHaveBeenCalledWith('Revoke the token "export job" (tby_ZmFrZS10…)? Whatever uses it is refused from its next request.');
    expect(state.requests).toEqual([]);
    await user.click(within(live).getByRole("button", { name: "Revoke" }));
    await waitFor(() => expect(state.requests.at(-1)).toEqual({ method: "DELETE", url: "/api/api-tokens/k1", body: undefined }));
    await waitFor(() => expect(within(row).getByRole("listitem", { name: "export job" }).textContent).toContain("revoked"));
    expect(within(within(row).getByRole("listitem", { name: "export job" })).queryByRole("button")).toBeNull();
  });

  it("changes an account's role, disables, enables and deletes it", async () => {
    const state = fresh();
    stubFetch(route(state));
    vi.spyOn(dialogs, "confirm").mockReturnValue(true);
    const user = userEvent.setup();
    renderApp("/admin?tab=tokens");
    const row = await screen.findByRole("listitem", { name: "nightly export" });
    await user.selectOptions(within(row).getByRole("combobox", { name: "Role of nightly export" }), "viewer");
    await waitFor(() => expect(state.requests.at(-1)).toEqual({ method: "PATCH", url: "/api/service-accounts/a1", body: { role: "viewer" } }));
    await user.click(within(row).getByRole("button", { name: "Disable" }));
    expect(await within(row).findByText("Its tokens do not work while it is disabled.")).toBeTruthy();
    expect(state.requests.at(-1)?.body).toEqual({ disabled: true });
    // A disabled account issues nothing.
    expect((within(row).getByRole("button", { name: "Issue token" }) as HTMLButtonElement).disabled).toBe(true);
    await user.click(within(row).getByRole("button", { name: "Enable" }));
    await waitFor(() => expect(state.requests.at(-1)?.body).toEqual({ disabled: false }));
    await waitFor(() => expect(within(row).queryByText("Its tokens do not work while it is disabled.")).toBeNull());
    await user.click(within(row).getByRole("button", { name: "Delete" }));
    expect(dialogs.confirm).toHaveBeenLastCalledWith(
      'Delete the service account "nightly export"? Its tokens stop working at once and cannot be brought back; what it created stays.',
    );
    expect(await screen.findByText("No service accounts yet.")).toBeTruthy();
    expect(state.requests.at(-1)).toEqual({ method: "DELETE", url: "/api/service-accounts/a1", body: undefined });
  });

  it("says a failed change in words", async () => {
    const state = fresh();
    stubFetch(route(state));
    vi.spyOn(dialogs, "confirm").mockReturnValue(true);
    const user = userEvent.setup();
    renderApp("/admin?tab=tokens");
    const row = await screen.findByRole("listitem", { name: "nightly export" });
    state.refuse = (method) => (method === "GET" ? undefined : json({ detail: "second-factor-required" }, 403));
    await user.click(within(row).getByRole("button", { name: "Disable" }));
    expect((await within(row).findByRole("alert")).textContent).toBe(
      "Could not change the account: Sign in with a passkey again: admin actions need one from the last 12 hours.",
    );
    const live = within(row).getByRole("listitem", { name: "export job" });
    await user.click(within(live).getByRole("button", { name: "Revoke" }));
    await waitFor(() =>
      expect(within(row).getAllByRole("alert").map((a) => a.textContent)).toContain(
        "Could not revoke the token: Sign in with a passkey again: admin actions need one from the last 12 hours.",
      ),
    );
  });

  it("tells someone who is no admin of the workspace that its admins manage the tokens", async () => {
    const state = fresh();
    const fetch = stubFetch(route(state), {
      me: { ...ME, role: "member" },
      workspaces: [
        { id: "w1", name: "default", timezone: "UTC", created_at: "2026-10-01T00:00:00Z", role: "viewer" },
        { id: "w2", name: "other", timezone: "UTC", created_at: "2026-10-01T00:00:00Z", role: "admin" },
      ],
    });
    renderApp("/admin?tab=tokens");
    expect(await screen.findByText("Only admins of this workspace manage its API tokens.")).toBeTruthy();
    expect(screen.queryByRole("form")).toBeNull();
    expect(fetch.mock.calls.map(([input]) => String(input)).filter((url) => url.startsWith("/api/service-accounts"))).toEqual([]);
  });

  it("has words for every code of the API", () => {
    const codes = ["name_taken", "invalid_name", "invalid_role", "role_above_account", "invalid_expiry", "account_disabled", "too_many", "tokens_unavailable", "token_not_allowed"];
    for (const code of codes) {
      const text = apiTokenErrorText(new ApiError(422, code));
      expect(text).not.toBe(code);
      expect(text.length).toBeGreaterThan(20);
    }
    // The admin API's own codes keep their words, and an unknown code is shown as it is.
    expect(apiTokenErrorText(new ApiError(404, "not found"))).toBe("It no longer exists, or you cannot see it.");
    expect(apiTokenErrorText(new ApiError(429, "rate_limited"))).toContain("Too many changes");
    expect(apiTokenErrorText(new ApiError(400, "something_new"))).toBe("something_new");
    expect(tokenLabel({ prefix: "abcdefgh" })).toBe("tby_abcdefgh…");
  });
});
