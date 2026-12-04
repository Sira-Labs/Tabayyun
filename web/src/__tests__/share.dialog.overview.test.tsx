import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { renderApp } from "./helpers";
import { PI_ID, overviewBackend } from "./overviewFake";
import { asRole } from "./sourcesFake";
import { NED, withShares } from "./sharesFake";

describe("share.dialog.overview", () => {
  it("shows the button to admins only", async () => {
    for (const role of ["viewer", "editor"] as const) {
      overviewBackend();
      withShares({ as: asRole(role) });
      const { unmount } = renderApp("/");
      await screen.findByRole("region", { name: "Scores" });
      expect(screen.queryByRole("button", { name: "Share" })).toBeNull();
      unmount();
    }
  });

  it("shares the page's days, asset and source, without a choice of time", async () => {
    overviewBackend();
    const fake = withShares({ as: asRole("admin") });
    const user = userEvent.setup();
    renderApp(`/?days=90&asset=plant%2F&source=${PI_ID}`);
    await screen.findByRole("region", { name: "Scores" });
    expect(fake.lists).toHaveLength(0);
    await user.click(screen.getByRole("button", { name: "Share" }));
    const dialog = screen.getByRole("dialog", { name: "Share the overview" });
    expect(screen.getByTestId("share-sentence").textContent).toBe("The workspace's overview of the last 90 days, assets under plant/, one source.");
    expect(within(dialog).queryByRole("group", { name: "Time" })).toBeNull();
    await waitFor(() => expect(Object.fromEntries(fake.lists[0]!)).toEqual({ resource_type: "overview", state: "active" }));

    await user.click(within(dialog).getByRole("tab", { name: "Link" }));
    await user.click(within(dialog).getByRole("button", { name: "Create link" }));
    await waitFor(() => expect(fake.created).toHaveLength(1));
    expect(fake.created[0]!.resource_type).toBe("overview");
    expect(fake.created[0]!.resource_id).toBeUndefined();
    expect(fake.created[0]!.scope).toEqual({ days: 90, asset: "plant/", source: PI_ID });
    // The list below says the same sentence of the stored scope.
    const live = await within(dialog).findByRole("list", { name: "Shared now" });
    expect(live.textContent).toContain("The workspace's overview of the last 90 days, assets under plant/, one source.");
  });

  it("shares the default 30 days with a person", async () => {
    overviewBackend();
    const fake = withShares();
    const user = userEvent.setup();
    renderApp("/");
    await screen.findByRole("region", { name: "Scores" });
    await user.click(screen.getByRole("button", { name: "Share" }));
    const dialog = screen.getByRole("dialog");
    expect(screen.getByTestId("share-sentence").textContent).toBe("The workspace's overview of the last 30 days.");
    await user.type(within(dialog).getByRole("searchbox"), "ned");
    await user.click(await within(dialog).findByRole("radio", { name: /Ned/ }));
    await user.click(within(dialog).getByRole("button", { name: "Share with Ned" }));
    await waitFor(() => expect(fake.created).toHaveLength(1));
    expect(fake.created[0]).toEqual({ resource_type: "overview", scope: { days: 30 }, subject: { type: "user", id: NED.id } });
  });
});
