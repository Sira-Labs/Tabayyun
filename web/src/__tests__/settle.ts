import { waitFor } from "@testing-library/react";

type Loading = { state: { status: string; isLoading: boolean } };

const rendered: Loading[] = [];

/** Remember a router a test rendered, so the test's end can wait for it. */
export function track(router: Loading): void {
  rendered.push(router);
}

/** Wait until no rendered router is loading a route. A test may end while a navigation is
 * still in flight (it asserted the new path, not the page); that load would otherwise finish
 * after jsdom is gone and fail the run with "window is not defined". A router that does not
 * come to rest within the wait is left to the unmount. */
export async function settleRouters(): Promise<void> {
  const routers = rendered.splice(0);
  const busy = () => routers.some((r) => r.state.isLoading || r.state.status !== "idle");
  if (!busy()) return;
  await waitFor(() => {
    if (busy()) throw new Error("a router is still loading");
  }).catch(() => undefined);
}
