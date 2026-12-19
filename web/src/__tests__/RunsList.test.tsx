import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { makeRun, renderApp, stubFetch } from "./helpers";

/** Run number `n` of a list page. */
function run(n: number) {
  return makeRun({ id: `00000000-0000-0000-0000-00000000000${n}`, series: [{ id: "s", external_id: `series-${n}`, score: 90 + n }] });
}

describe("RunsList", () => {
  it("lists the runs and appends the next page on load more", async () => {
    stubFetch((url) => {
      if (url === "/api/runs?limit=25") return { items: [run(1), run(2)], next_cursor: "c1" };
      if (url === "/api/runs?cursor=c1&limit=25") return { items: [run(3)], next_cursor: null };
      throw new Error(`unexpected ${url}`);
    });
    const user = userEvent.setup();
    const { router } = renderApp("/runs");

    const table = await screen.findByRole("table");
    expect(router.state.location.pathname).toBe("/runs");
    expect(within(table).getAllByRole("link").map((a) => a.textContent)).toEqual(["series-1", "series-2"]);

    await user.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByText("series-3");
    expect(within(table).getAllByRole("link").map((a) => a.textContent)).toEqual(["series-1", "series-2", "series-3"]);
    expect(screen.queryByRole("button", { name: "Load more" })).toBeNull();
    expect(within(table).getAllByRole("link")[0]?.getAttribute("href")).toBe(`/runs/${run(1).id}`);
  });

  it("shows the request id with a server error, where the error is shown (spec 055)", async () => {
    const id = "1f3a9c2e-7b1d-4c8e-9f00-aa11bb22cc33";
    stubFetch((url) => {
      if (!url.startsWith("/api/runs")) throw new Error(`unexpected ${url}`);
      const body = JSON.stringify({ detail: "Internal Server Error", request_id: id });
      return new Response(body, { status: 500, headers: { "Content-Type": "application/json", "X-Request-ID": id } });
    });
    renderApp("/runs");
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain(`Could not load runs: Internal Server Error (request ${id})`);
  });
});
