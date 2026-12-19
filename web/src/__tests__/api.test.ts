import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, allPages, api, apiGet, apiSend, errorMessage, requestIdOf, setUnauthorizedHandler, shownMessage } from "../api";
import { PASSWORD_HEADER, doorOf, grantDoor, linkDoor } from "../shares";
import { WORKSPACE_HEADER, setWorkspaceId } from "../workspace";
import { json, stubFetch } from "./helpers";

afterEach(() => vi.unstubAllGlobals());

describe("errorMessage", () => {
  it("uses JSON detail, short plain text, and the fallback for HTML or empty bodies", () => {
    expect(errorMessage(JSON.stringify({ detail: "series not found" }), "404")).toBe("series not found");
    expect(errorMessage(JSON.stringify({ detail: [{ loc: ["body", "file"], msg: "required" }] }), "422")).toBe("file: required");
    expect(errorMessage("upstream timed out\n", "504 Gateway Timeout")).toBe("upstream timed out");
    expect(errorMessage("<html><body>Bad gateway</body></html>", "502 Bad Gateway")).toBe("502 Bad Gateway");
    expect(errorMessage("", "500")).toBe("500");
  });

  it("surfaces a plain-text error body through ApiError", async () => {
    stubFetch(() => new Response("proxy refused", { status: 502, statusText: "Bad Gateway" }));
    const err = await api.getRun("r").catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).status).toBe(502);
    expect((err as ApiError).message).toBe("proxy refused");
  });
});

describe("the request id of a failed request (spec 055)", () => {
  const ID = "1f3a9c2e-7b1d-4c8e-9f00-aa11bb22cc33";
  const failed = (status: number, body: unknown, headers: Record<string, string> = {}) =>
    new Response(typeof body === "string" ? body : JSON.stringify(body), { status, headers });

  it("ends a server error's text with the id, so that a user can pass it on", async () => {
    stubFetch(() => failed(500, { detail: "Internal Server Error", request_id: ID }, { "X-Request-ID": ID }));
    const err = (await api.getRun("r").catch((e: unknown) => e)) as ApiError;
    expect(err).toBeInstanceOf(ApiError);
    expect(err.message).toBe(`Internal Server Error (request ${ID})`);
    expect(err.requestId).toBe(ID);
    expect(err.body).toEqual({ detail: "Internal Server Error", request_id: ID });

    stubFetch(() => failed(503, { detail: "cache_unavailable" }, { "X-Request-ID": "abcd1234" }));
    const unavailable = (await apiGet("/api/series/s/chart").catch((e: unknown) => e)) as ApiError;
    expect(unavailable.message).toBe("cache_unavailable (request abcd1234)");
  });

  it("keeps the text of other answers as the api's code and carries the id beside it", async () => {
    for (const [status, detail] of [[409, "no_data"], [422, "window_too_large"], [403, "not allowed to write"], [429, "rate_limited"]] as const) {
      stubFetch(() => failed(status, { detail }, { "X-Request-ID": ID }));
      const err = (await apiSend("POST", "/api/x", {}).catch((e: unknown) => e)) as ApiError;
      expect([err.status, err.message, err.requestId]).toEqual([status, detail, ID]);
    }
  });

  it("shows no id for an answer that has none or a malformed one", async () => {
    stubFetch(() => failed(502, "proxy refused"));
    const noHeader = (await apiGet("/api/x").catch((e: unknown) => e)) as ApiError;
    expect([noHeader.message, noHeader.requestId]).toEqual(["proxy refused", null]);
    for (const bad of ["short", "has space in it", "<b>bold-and-long</b>", "x".repeat(65)]) {
      const res = failed(500, { detail: "Internal Server Error" }, { "X-Request-ID": bad });
      expect(requestIdOf(res)).toBeNull();
      stubFetch(() => res);
      const err = (await apiGet("/api/x").catch((e: unknown) => e)) as ApiError;
      expect([err.message, err.requestId]).toEqual(["Internal Server Error", null]);
    }
    expect(shownMessage(500, "Internal Server Error", null)).toBe("Internal Server Error");
    expect(shownMessage(404, "not found", ID)).toBe("not found");
    expect(shownMessage(500, "Internal Server Error", ID)).toBe(`Internal Server Error (request ${ID})`);
  });
});

describe("allPages", () => {
  it("follows next_cursor until the last page", async () => {
    const fetchFn = stubFetch((url) => {
      const cursor = new URL(url, "http://x").searchParams.get("cursor");
      if (!cursor) return { items: [1, 2], next_cursor: "c1" };
      if (cursor === "c1") return { items: [3], next_cursor: "c2" };
      return json({ items: [4], next_cursor: null });
    });
    const page = await allPages<number>((cursor) => `/api/findings${cursor ? `?cursor=${cursor}` : ""}`);
    expect(page).toEqual({ items: [1, 2, 3, 4], next_cursor: null });
    expect(fetchFn).toHaveBeenCalledTimes(3);
  });

  it("asks for every finding of the run across statuses", async () => {
    const fetchFn = stubFetch(() => ({ items: [], next_cursor: null }));
    await api.listRunFindings("run-1");
    const url = new URL(fetchFn.mock.calls[0]![0] as string, "http://x");
    expect(Object.fromEntries(url.searchParams)).toEqual({ run_id: "run-1", status: "all", limit: "500" });
  });
});

describe("anonymous requests (spec 041)", () => {
  const headersOf = (call: unknown[]) => new Headers((call[1] as RequestInit | undefined)?.headers);

  it("sends the workspace with a signed-in request and not with an anonymous one", async () => {
    const fetchFn = stubFetch(() => ({ ok: true }));
    setWorkspaceId("w1");
    await apiGet("/api/series");
    await apiGet("/api/share/t", { anonymous: true });
    await apiSend("POST", "/api/share/t/x", { a: 1 }, { anonymous: true, headers: { "X-Extra": "1" } });
    await apiGet("/api/series", { headers: { "X-Extra": "2" } });
    const [signedIn, anonymous, sent, extra] = fetchFn.mock.calls.map(headersOf);
    expect(signedIn!.get(WORKSPACE_HEADER)).toBe("w1");
    expect(anonymous!.get(WORKSPACE_HEADER)).toBeNull();
    // The CSRF header stays: the door is the app's own API.
    expect(anonymous!.get("X-Tabayyun-Request")).toBe("1");
    expect(anonymous!.get("Accept")).toBe("application/json");
    expect(sent!.get(WORKSPACE_HEADER)).toBeNull();
    expect(sent!.get("X-Extra")).toBe("1");
    expect(sent!.get("Content-Type")).toBe("application/json");
    expect((fetchFn.mock.calls[2]![1] as RequestInit).body).toBe('{"a":1}');
    // More headers alone leave the request signed in.
    expect(extra!.get(WORKSPACE_HEADER)).toBe("w1");
    expect(extra!.get("X-Extra")).toBe("2");
    setWorkspaceId(null);
  });

  it("leaves an anonymous 401 to the caller and sends every other one to the handler", async () => {
    stubFetch(() => json({ detail: "password_required" }, 401));
    const handler = vi.fn();
    setUnauthorizedHandler(handler);
    try {
      const refused = await apiGet("/api/share/t", { anonymous: true }).catch((e: unknown) => e);
      expect(refused).toBeInstanceOf(ApiError);
      expect((refused as ApiError).status).toBe(401);
      expect((refused as ApiError).message).toBe("password_required");
      expect((refused as ApiError).body).toEqual({ detail: "password_required" });
      expect(handler).not.toHaveBeenCalled();
      await apiSend("POST", "/api/share/t", {}, { anonymous: true }).catch(() => undefined);
      expect(handler).not.toHaveBeenCalled();
      await apiGet("/api/series").catch(() => undefined);
      expect(handler).toHaveBeenCalledTimes(1);
    } finally {
      setUnauthorizedHandler(null);
    }
  });

  it("carries the seconds of a Retry-After header", async () => {
    stubFetch((url) =>
      url.endsWith("/limited")
        ? new Response(JSON.stringify({ detail: "rate_limited" }), { status: 429, headers: { "Retry-After": "17" } })
        : json({ detail: "share not found" }, 404),
    );
    const limited = (await apiGet("/api/share/t/limited", { anonymous: true }).catch((e: unknown) => e)) as ApiError;
    expect([limited.status, limited.message, limited.retryAfter]).toEqual([429, "rate_limited", 17]);
    const missing = (await apiGet("/api/share/t", { anonymous: true }).catch((e: unknown) => e)) as ApiError;
    expect(missing.retryAfter).toBeNull();
  });

  it("reads a link's door anonymously with its password percent-encoded, and a grant's door signed in", async () => {
    const fetchFn = stubFetch(() => ({}));
    setWorkspaceId("w1");
    const link = doorOf(linkDoor("to/ken"), "pässwört 100%");
    await link.summary();
    await link.chart({ from: 10, to: 20 }, 800);
    await link.findings("c1");
    await doorOf(linkDoor("to/ken")).profile();
    await doorOf(grantDoor("g1"), "ignored").overview();
    const calls = fetchFn.mock.calls;
    expect(calls.map((c) => c[0])).toEqual([
      "/api/share/to%2Fken",
      "/api/share/to%2Fken/chart?from=10&to=20&width_px=800",
      "/api/share/to%2Fken/findings?cursor=c1&limit=50",
      "/api/share/to%2Fken/profile",
      "/api/shared/g1/overview",
    ]);
    for (const call of calls.slice(0, 3)) {
      expect(headersOf(call).get(PASSWORD_HEADER)).toBe("p%C3%A4ssw%C3%B6rt%20100%25");
      expect(headersOf(call).get(WORKSPACE_HEADER)).toBeNull();
    }
    expect(headersOf(calls[3]!).get(PASSWORD_HEADER)).toBeNull();
    expect(headersOf(calls[3]!).get(WORKSPACE_HEADER)).toBeNull();
    // The grant door is the signed-in app's: the workspace header as on any call, no password.
    expect(headersOf(calls[4]!).get(PASSWORD_HEADER)).toBeNull();
    expect(headersOf(calls[4]!).get(WORKSPACE_HEADER)).toBe("w1");
    setWorkspaceId(null);
  });
});
