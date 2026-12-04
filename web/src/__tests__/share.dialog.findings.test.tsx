import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it } from "vitest";
import { backend, fakeLayout, finding } from "./findingsFake";
import { renderApp } from "./helpers";
import { asRole } from "./sourcesFake";
import { share, withShares } from "./sharesFake";

beforeEach(() => fakeLayout());

async function page(path: string, role: "viewer" | "editor" | "admin" = "admin") {
  backend([finding(1)], asRole(role));
  const fake = withShares({ shares: [share({ id: "f1", resource_type: "findings", resource_id: null, resource_name: null, scope: { filter: { status: "all" }, window: null } }), share()] });
  const user = userEvent.setup();
  const view = renderApp(path);
  // The layout shows the page once the caller's role is known.
  await screen.findByRole("heading", { level: 1, name: "Findings" });
  return { user, fake, ...view };
}

const sentence = () => screen.getByTestId("share-sentence").textContent;

describe("share.dialog.findings", () => {
  it("shows the button to admins only, beside the export", async () => {
    for (const role of ["viewer", "editor"] as const) {
      const { unmount } = await page("/findings", role);
      expect(screen.getByRole("link", { name: "Export CSV" })).toBeTruthy();
      expect(screen.queryByRole("button", { name: "Share" })).toBeNull();
      unmount();
    }
  });

  it("shares the list's status, severity and check for the last 30 days or everything", async () => {
    const { user, fake } = await page("/findings?status=acked,open,muted&severity=high,critical&check_id=tby.gap");
    await user.click(screen.getByRole("button", { name: "Share" }));
    const dialog = screen.getByRole("dialog", { name: "Share these findings" });
    // No "what is on screen" for a list: the last N days, 30 by default, or everything.
    const times = within(within(dialog).getByRole("group", { name: "Time" })).getAllByRole("radio") as HTMLInputElement[];
    expect(times.map((r) => r.checked)).toEqual([true, false]);
    expect((within(dialog).getByRole("spinbutton", { name: "Number of days" }) as HTMLInputElement).value).toBe("30");
    expect(sentence()).toBe("Findings that are open, acknowledged or muted, of severity critical or high, of the check tby.gap, of the last 30 days.");
    expect(within(dialog).queryByText(/Not part of the share/)).toBeNull();
    // The live shares are the workspace's findings shares, each with what it shows.
    await waitFor(() => expect(fake.lists).toHaveLength(1));
    expect(Object.fromEntries(fake.lists[0]!)).toEqual({ resource_type: "findings", state: "active" });
    const live = within(await within(dialog).findByRole("list", { name: "Shared now" })).getAllByRole("listitem");
    expect(live).toHaveLength(1);
    expect(live[0]!.textContent).toContain("Findings of every status, of any time.");

    await user.click(within(dialog).getByRole("tab", { name: "Link" }));
    await user.click(within(dialog).getByRole("button", { name: "Create link" }));
    await waitFor(() => expect(fake.created).toHaveLength(1));
    const { expires_at, ...sent } = fake.created[0]!;
    expect(expires_at).toBeTruthy();
    expect(sent).toEqual({
      resource_type: "findings",
      scope: { filter: { status: ["open", "acked", "muted"], severity: ["critical", "high"], check_id: "tby.gap" }, window: { last_days: 30 } },
      subject: { type: "link" },
    });

    await user.click(within(dialog).getByRole("button", { name: "Create another" }));
    await user.click(within(dialog).getByRole("radio", { name: "Everything" }));
    expect(sentence()).toBe("Findings that are open, acknowledged or muted, of severity critical or high, of the check tby.gap, of any time.");
    await user.click(within(dialog).getByRole("button", { name: "Create link" }));
    await waitFor(() => expect(fake.created).toHaveLength(2));
    expect(fake.created[1]!.scope).toEqual({
      filter: { status: ["open", "acked", "muted"], severity: ["critical", "high"], check_id: "tby.gap" },
      window: null,
    });
  });

  it("names the default list as open and acknowledged, and every status as that", async () => {
    const { user, fake } = await page("/findings?status=all");
    await user.click(screen.getByRole("button", { name: "Share" }));
    const dialog = screen.getByRole("dialog");
    expect(sentence()).toBe("Findings of every status, of the last 30 days.");
    await user.click(within(dialog).getByRole("tab", { name: "Link" }));
    await user.click(within(dialog).getByRole("button", { name: "Create link" }));
    await waitFor(() => expect(fake.created).toHaveLength(1));
    expect(fake.created[0]!.scope).toEqual({ filter: { status: "all" }, window: { last_days: 30 } });
  });

  it("names the filters a share cannot carry, and does not send them", async () => {
    const { user, fake } = await page("/findings?dimension=completeness&assignee=me&feedback=none&q=pump&group=check&open=tby.spikes");
    await user.click(screen.getByRole("button", { name: "Share" }));
    const dialog = screen.getByRole("dialog");
    expect(sentence()).toBe("Findings that are open or acknowledged, of the last 30 days.");
    expect(within(dialog).getByText(/Not part of the share/).textContent).toBe(
      "Not part of the share: the dimension, the assignee, the feedback, the search text, the open group.",
    );
    await user.click(within(dialog).getByRole("tab", { name: "Link" }));
    await user.click(within(dialog).getByRole("button", { name: "Create link" }));
    await waitFor(() => expect(fake.created).toHaveLength(1));
    expect(fake.created[0]!.scope).toEqual({ filter: { status: ["open", "acked"] }, window: { last_days: 30 } });
    expect(fake.created[0]!.resource_id).toBeUndefined();
  });
});
