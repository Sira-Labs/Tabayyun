import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AuditEvent } from "../admin";
import { actorText, describeDetails } from "../pages/admin/Audit";
import { adminRoute, adminState } from "./adminFake";
import { renderApp, stubFetch } from "./helpers";

afterEach(() => vi.restoreAllMocks());

function event(id: string, action: string, details: Record<string, unknown>): AuditEvent {
  return {
    id,
    created_at: "2026-10-03T10:00:00Z",
    actor: { user_id: "u1", email: "ana@example.org", display_name: "Ana" },
    action,
    target_type: "user",
    target_id: "u2",
    workspace_id: null,
    details,
    ip_address: "203.0.113.9",
  };
}

describe("Admin: audit log", () => {
  it("filters by area and loads more", async () => {
    const state = adminState();
    state.audit = [
      event("e3", "member.role_changed", { email: "mia@example.org", before: "member", after: "admin" }),
      event("e2", "team.created", { name: "ops" }),
      event("e1", "member.removed", { email: "bo@example.org", role: "member" }),
    ];
    stubFetch(adminRoute(state));
    const user = userEvent.setup();
    renderApp("/admin?tab=audit");

    const table = await screen.findByRole("table");
    expect(within(table).getAllByRole("row")).toHaveLength(3); // header + a page of two
    expect(table.textContent).toContain("email: mia@example.org · member → admin");
    await user.click(screen.getByRole("button", { name: "Load more" }));
    await waitFor(() => expect(within(screen.getByRole("table")).getAllByRole("row")).toHaveLength(4));

    // The areas: the admin's own, what editors decide in a workspace (spec 039), and shares
    // with their link views (spec 040).
    const areas = within(screen.getByRole("combobox", { name: "Area" })).getAllByRole("option") as HTMLOptionElement[];
    expect(areas.map((o) => [o.value, o.textContent])).toEqual([
      ["", "All changes"],
      ["member.", "Members"],
      ["invitation.", "Invitations"],
      ["team.", "Teams"],
      ["workspace.", "Workspaces"],
      ["org.", "Organisation"],
      ["correction.", "Corrections"],
      ["finding.", "Findings"],
      ["suite.", "Suites"],
      ["asset_type.", "Asset types"],
      ["publish_target.", "Publish targets"],
      ["threshold_suggestion.", "Suggestions"],
      ["share.", "Shares"],
      ["service_account.", "Service accounts"],
      ["api_token.", "API tokens"],
      ["embed_key.", "Embed keys"],
      ["access_review.", "Access reviews"],
      ["audit.", "Audit log retention"],
      ["licence.", "Licence"],
      ["auth.", "Sign-ins and refusals"],
      ["auth.signed_in", "Sign-ins: signed in"],
      ["auth.signed_out", "Sign-ins: signed out"],
      ["auth.session_revoked", "Sign-ins: session ended"],
      ["auth.sign_in_failed", "Sign-ins: failed"],
      ["auth.refused", "Sign-ins: access refused"],
    ]);

    await user.selectOptions(screen.getByRole("combobox", { name: "Area" }), "team.");
    await waitFor(() => expect(within(screen.getByRole("table")).getAllByRole("row")).toHaveLength(2));
    expect(screen.getByRole("table").textContent).toContain("team.created");
  });

  it("lists the sign-in events of spec 055 and says who acted when nobody was signed in", async () => {
    const state = adminState();
    state.audit = [
      { ...event("e5", "auth.refused", { route: "/api/series-groups/{group_id}", method: "PATCH", reason: "not allowed to write", required: "workspace editor" }), target_type: "route" },
      { ...event("e4", "auth.session_revoked", { reason: "backchannel", count: 1 }), actor: null },
      { ...event("e3", "auth.sign_in_failed", { reason: "invalid_token", method: "google" }), actor: null, target_type: "sign_in" },
      event("e2", "auth.signed_in", { method: "passkey" }),
      event("e1", "team.created", { name: "ops" }),
    ];
    stubFetch(adminRoute(state));
    const user = userEvent.setup();
    renderApp("/admin?tab=audit");
    await screen.findByRole("table");
    await user.selectOptions(screen.getByRole("combobox", { name: "Area" }), "auth.");
    await waitFor(() => expect(screen.getByRole("table").textContent).not.toContain("team.created"));
    await user.click(screen.getByRole("button", { name: "Load more" }));
    await waitFor(() => expect(within(screen.getByRole("table")).getAllByRole("row")).toHaveLength(5));
    const rows = within(screen.getByRole("table")).getAllByRole("row").slice(1).map((row) => row.textContent ?? "");
    expect(rows[0]).toContain("ana@example.org");
    expect(rows[0]).toContain("auth.refused");
    expect(rows[0]).toContain("route: /api/series-groups/{group_id} · method: PATCH · reason: not allowed to write · required: workspace editor");
    expect(rows[1]).toContain("identity provider");
    expect(rows[1]).toContain("reason: backchannel · count: 1");
    expect(rows[2]).toContain("nobody");
    expect(rows[2]).toContain("auth.sign_in_failed");
    expect(rows[3]).toContain("auth.signed_in");
    expect(rows[3]).toContain("method: passkey");

    await user.selectOptions(screen.getByRole("combobox", { name: "Area" }), "auth.sign_in_failed");
    await waitFor(() => expect(within(screen.getByRole("table")).getAllByRole("row")).toHaveLength(2));
  });

  it("names the actor of an event without one", () => {
    const who = { user_id: "u1", email: "ana@example.org", display_name: "Ana" };
    expect(actorText({ actor: who, action: "auth.signed_in", details: {} })).toBe("ana@example.org");
    // What an API token did (spec 087) is its service account's, which has a name and no email.
    const job = { user_id: "s1", email: "", display_name: "nightly export", kind: "service" as const };
    expect(actorText({ actor: job, action: "suite.run_started", details: { token_id: "k1" } })).toBe("nightly export (service account)");
    expect(actorText({ actor: { ...who, kind: "person" }, action: "auth.signed_in", details: {} })).toBe("ana@example.org");
    expect(actorText({ actor: null, action: "auth.sign_in_failed", details: { reason: "login_expired" } })).toBe("nobody");
    expect(actorText({ actor: null, action: "auth.session_revoked", details: { reason: "backchannel" } })).toBe("identity provider");
    expect(actorText({ actor: null, action: "auth.session_revoked", details: { reason: "user_disabled" } })).toBe("system");
    expect(actorText({ actor: null, action: "member.joined", details: {} })).toBe("system");
    expect(actorText({ actor: null, action: "share.viewed", details: {} })).toBe("system");
  });

  it("describes nested changes", () => {
    expect(describeDetails({ timezone: { before: "UTC", after: "Asia/Riyadh" } })).toBe("timezone: UTC → Asia/Riyadh");
    expect(describeDetails({ workspace: "North", email: "a@x.org", before: null, after: "editor" })).toBe(
      "workspace: North · email: a@x.org · none → editor",
    );
  });
});
