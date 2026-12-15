import { describe, expect, it } from "vitest";
import { ApiError } from "../api";
import { validateInboxSearch } from "../findingsInbox";
import {
  DEAD_LINK,
  EXPIRY_CHOICES,
  EXPIRY_LABELS,
  clampRange,
  daysOfText,
  doorKey,
  doorRefusal,
  expiryOf,
  expiryWords,
  findingsFilterOf,
  grantDoor,
  linkDoor,
  notCarried,
  overviewScopeOf,
  passwordError,
  REPORT_TEXT,
  resourceWords,
  retryWords,
  revokeQuestion,
  scopeText,
  shareErrorCode,
  shareErrorText,
  shareFailure,
  shareFieldError,
  shareHeading,
  sharedHeading,
  stateWords,
  validateIssueSearch,
  subjectWords,
  windowOfChoice,
} from "../shares";
import { FROM, TO, TOKEN, share } from "./sharesFake";

// The suite runs in Asia/Riyadh: local times are three hours ahead of UTC and say so.
const SERIES = "The raw values of the series with its profile and findings";

describe("shares.model: the sentence of a scope", () => {
  it("says a series share's layer and window, in local time with the zone", () => {
    expect(scopeText("series", { layer: "raw", window: { from_ns: FROM, to_ns: TO } })).toBe(
      `${SERIES}, from 2026-01-01 09:00:00 UTC+03:00 to 2026-01-01 15:00:00 UTC+03:00.`,
    );
    expect(scopeText("series", { layer: "corrected", window: { last_days: 30 } })).toBe(
      "The corrected values of the series with its profile and findings, of the last 30 days.",
    );
    expect(scopeText("series", { layer: "raw", window: { last_days: 1 } })).toBe(`${SERIES}, of the last day.`);
    expect(scopeText("series", { layer: "raw", window: null })).toBe(`${SERIES}, over all of its time.`);
    // A missing layer or window is the server's default: raw, no limit.
    expect(scopeText("series", {})).toBe(`${SERIES}, over all of its time.`);
  });

  it("adds what a relative window is now, where the door resolved it", () => {
    expect(scopeText("series", { layer: "raw", window: { last_days: 30 } }, { from_ns: FROM, to_ns: TO })).toBe(
      `${SERIES}, of the last 30 days (now 2026-01-01 09:00:00 UTC+03:00 to 2026-01-01 15:00:00 UTC+03:00).`,
    );
    // A fixed window reads the same with and without it: dialog, banner and inventory agree.
    const fixed = { layer: "raw" as const, window: { from_ns: FROM, to_ns: TO } };
    expect(scopeText("series", fixed, { from_ns: FROM, to_ns: TO })).toBe(scopeText("series", fixed));
    expect(scopeText("findings", { filter: { status: "all" }, window: { last_days: 7 } }, { from_ns: FROM, to_ns: TO })).toBe(
      "Findings of every status, of the last 7 days (now 2026-01-01 09:00:00 UTC+03:00 to 2026-01-01 15:00:00 UTC+03:00).",
    );
  });

  it("says a findings share's filter and window", () => {
    expect(scopeText("findings", { filter: { status: ["open", "acked"] }, window: null })).toBe("Findings that are open or acknowledged, of any time.");
    // Without a status the server stores open and acknowledged.
    expect(scopeText("findings", {})).toBe("Findings that are open or acknowledged, of any time.");
    expect(scopeText("findings", { filter: { status: ["resolved", "open", "muted"] }, window: { last_days: 30 } })).toBe(
      "Findings that are open, muted or resolved, of the last 30 days.",
    );
    expect(scopeText("findings", { filter: { status: ["muted"] }, window: { from_ns: FROM, to_ns: TO } })).toBe(
      "Findings that are muted, from 2026-01-01 09:00:00 UTC+03:00 to 2026-01-01 15:00:00 UTC+03:00.",
    );
    expect(
      scopeText("findings", {
        filter: { status: "all", severity: ["high", "critical"], check_id: "tby.gap", series_id: "s", asset: "plant/", source: "x" },
        window: { last_days: 7 },
      }),
    ).toBe("Findings of every status, of severity critical or high, of the check tby.gap, of one series, of assets under plant/, of one source, of the last 7 days.");
    // All four statuses listed are every status; all four severities are no narrowing.
    expect(scopeText("findings", { filter: { status: ["open", "acked", "muted", "resolved"], severity: ["low", "medium", "high", "critical"] } })).toBe(
      "Findings of every status, of any time.",
    );
  });

  it("reads the scope a dialog sends and the scope the server stores alike", () => {
    const sent = { filter: findingsFilterOf(validateInboxSearch({ severity: "critical,high", check_id: "tby.gap" })), window: { last_days: 30 } };
    // The server stores severities least severe first and always a status.
    const stored = { filter: { check_id: "tby.gap", severity: ["high" as const, "critical" as const], status: ["open" as const, "acked" as const] }, window: { last_days: 30 } };
    expect(scopeText("findings", sent)).toBe(scopeText("findings", stored));
    expect(scopeText("findings", sent)).toBe("Findings that are open or acknowledged, of severity critical or high, of the check tby.gap, of the last 30 days.");
  });

  it("says an overview share's parameters", () => {
    expect(scopeText("overview", { days: 30 })).toBe("The workspace's overview of the last 30 days.");
    expect(scopeText("overview", {})).toBe("The workspace's overview of the last 30 days.");
    expect(scopeText("overview", { days: 90, asset: "plant/", source: "aaaaaaaa-0000-0000-0000-000000000001" })).toBe(
      "The workspace's overview of the last 90 days, assets under plant/, one source.",
    );
  });

  it("says a report share in one sentence, whatever its report", () => {
    expect(scopeText("report", {})).toBe("The report with its issues, each as PDF and CSV.");
    expect(scopeText("report", {}, null)).toBe(REPORT_TEXT);
    // A list names the type; the page that reads the report goes by its name.
    expect(resourceWords("report", "Plant A, weekly")).toBe("Report: Plant A, weekly");
    expect(resourceWords("report", null)).toBe("Report");
    expect(sharedHeading("report", "Plant A, weekly")).toBe("Plant A, weekly");
    expect(sharedHeading("report", null)).toBe("A report");
    expect(sharedHeading("series", "F-12")).toBe("F-12");
    expect(sharedHeading("overview", null)).toBe("Overview");
    expect(shareHeading("report", "Plant A, weekly")).toBe("Share Plant A, weekly");
    expect(shareHeading("report", null)).toBe("Share this report");
    expect(stateWords("resource_deleted", "report")).toBe("report deleted");
    expect(stateWords("resource_deleted", "series")).toBe("series deleted");
    expect(stateWords("resource_deleted")).toBe("series deleted");
    expect(stateWords("revoked", "report")).toBe("revoked");
    expect(stateWords("active", "report")).toBe("active");
  });

  it("reads the chosen issue from a reader page's search and nothing else", () => {
    expect(validateIssueSearch({ issue: "ffffffff-0000-4000-8000-000000000001" })).toEqual({ issue: "ffffffff-0000-4000-8000-000000000001" });
    expect(validateIssueSearch({ issue: "x", token: "t", password: "p" })).toEqual({ issue: "x" });
    for (const none of [{}, { issue: "" }, { issue: 7 }, { issue: null }, { issue: ["a"] }, { other: "a" }]) {
      expect(validateIssueSearch(none)).toEqual({});
    }
  });

  it("names what is shared, to whom and until when", () => {
    expect(resourceWords("series", "F-12")).toBe("F-12");
    expect(resourceWords("series", null)).toBe("A series");
    expect(resourceWords("findings", null)).toBe("Findings");
    expect(resourceWords("overview", null)).toBe("Overview");
    expect(shareHeading("series", "F-12")).toBe("Share F-12");
    expect(shareHeading("findings", null)).toBe("Share these findings");
    expect(shareHeading("overview", null)).toBe("Share the overview");
    expect(subjectWords(share())).toBe("Link");
    expect(subjectWords(share({ has_password: true }))).toBe("Link with a password");
    expect(subjectWords(share({ subject: { type: "user", id: "u", name: "Ned" } }))).toBe("Ned");
    expect(subjectWords(share({ subject: { type: "team", id: "t", name: "Contractors" } }))).toBe("Team Contractors");
    expect(subjectWords(share({ subject: { type: "user", id: "u", name: null } }))).toBe("Somebody who is gone");
    expect(expiryWords("2027-01-01T00:00:00Z")).toBe("expires 2027-01-01 03:00:00 UTC+03:00");
    expect(expiryWords(null)).toBe("no expiry");
    expect(revokeQuestion(share({ subject: { type: "user", id: "u", name: "Ned" } }))).toBe("Stop sharing with Ned?");
    expect(revokeQuestion(share({ label: "for the contractor" }))).toBe('Revoke the link "for the contractor"? Whoever has it can no longer open it.');
    expect(revokeQuestion(share())).toBe("Revoke the link that expires 2027-01-01 03:00:00 UTC+03:00? Whoever has it can no longer open it.");
  });
});

describe("shares.model: the scope of a page", () => {
  it("turns the window choice into the scope's window", () => {
    const onScreen = { from: FROM + 0.4, to: TO };
    expect(windowOfChoice("screen", "30", onScreen)).toEqual({ window: { from_ns: FROM, to_ns: TO } });
    expect(windowOfChoice("screen", "30", null)).toBeNull();
    expect(windowOfChoice("days", "30", onScreen)).toEqual({ window: { last_days: 30 } });
    expect(windowOfChoice("days", " 3650 ", null)).toEqual({ window: { last_days: 3650 } });
    expect(windowOfChoice("all", "", null)).toEqual({ window: null });
    for (const bad of ["", "0", "3651", "-1", "1.5", "ten", "1e2"]) {
      expect(daysOfText(bad)).toBeNull();
      expect(windowOfChoice("days", bad, onScreen)).toBeNull();
    }
    expect(daysOfText("1")).toBe(1);
  });

  it("carries status, severity and check of the findings filter, and names the rest", () => {
    expect(findingsFilterOf({})).toEqual({ status: ["open", "acked"] });
    expect(findingsFilterOf({ status: "all" })).toEqual({ status: "all" });
    expect(findingsFilterOf({ status: "muted,resolved", severity: "critical,high", check_id: "tby.gap" })).toEqual({
      status: ["muted", "resolved"],
      severity: ["critical", "high"],
      check_id: "tby.gap",
    });
    // What a share cannot carry is not sent.
    const full = { dimension: "validity", assignee: "me", feedback: "none" as const, q: "pump", group: "check" as const, open: "tby.gap" };
    expect(findingsFilterOf(full)).toEqual({ status: ["open", "acked"] });
    expect(notCarried(full)).toEqual(["the dimension", "the assignee", "the feedback", "the search text", "the open group"]);
    expect(notCarried({ status: "all", severity: "high", check_id: "x", group: "series" })).toEqual([]);
    expect(notCarried({ group: "asset", open: "" })).toEqual(["the open group"]);
  });

  it("takes the overview's days, asset and source", () => {
    expect(overviewScopeOf({})).toEqual({ days: 30 });
    expect(overviewScopeOf({ days: 90, asset: "plant/", source: "s1" })).toEqual({ days: 90, asset: "plant/", source: "s1" });
  });
});

describe("shares.model: expiry and password", () => {
  const now = new Date("2026-12-04T10:00:00Z");

  it("offers a link 1, 7, 30 and 90 days or a date, and a grant no expiry first", () => {
    expect(EXPIRY_CHOICES.link).toEqual({ choices: ["1", "7", "30", "90", "custom"], initial: "30" });
    expect(EXPIRY_CHOICES.grant).toEqual({ choices: ["none", "7", "30", "90", "custom"], initial: "none" });
    expect(EXPIRY_CHOICES.grant.choices.map((c) => EXPIRY_LABELS[c])).toEqual(["No expiry", "In 7 days", "In 30 days", "In 90 days", "At a date and time"]);
    expect(EXPIRY_LABELS["1"]).toBe("In 1 day");
  });

  it("turns a choice into an instant", () => {
    expect(expiryOf("none", "", now)).toEqual({ iso: null, error: null });
    expect(expiryOf("1", "", now)).toEqual({ iso: "2026-12-05T10:00:00.000Z", error: null });
    expect(expiryOf("30", "", now)).toEqual({ iso: "2027-01-03T10:00:00.000Z", error: null });
    expect(expiryOf("90", "", now).iso).toBe("2027-03-04T10:00:00.000Z");
    // A date and time is local: 15:30 in Riyadh is 12:30 UTC.
    expect(expiryOf("custom", "2026-12-24T15:30", now)).toEqual({ iso: "2026-12-24T12:30:00.000Z", error: null });
    expect(expiryOf("custom", "", now)).toEqual({ iso: null, error: "Enter a date and time." });
    expect(expiryOf("custom", "soon", now)).toEqual({ iso: null, error: "Enter a date and time." });
    expect(expiryOf("custom", "2026-12-04T13:00", now)).toEqual({ iso: null, error: "The expiry must lie in the future." });
  });

  it("wants a password of 8 to 200 characters, or none", () => {
    expect(passwordError("")).toBeNull();
    expect(passwordError("1234567")).toBe("8 to 200 characters.");
    expect(passwordError("12345678")).toBeNull();
    expect(passwordError("x".repeat(200))).toBeNull();
    expect(passwordError("x".repeat(201))).toBe("8 to 200 characters.");
  });
});

describe("shares.model: refusals", () => {
  it("words each code", () => {
    expect(shareErrorText("already_shared", "Ned")).toBe("Ned already has this.");
    expect(shareErrorText("already_shared")).toBe("This person or team already has this.");
    expect(shareErrorText("links_disabled")).toBe("Links are not available in this workspace: they are switched off for it.");
    expect(shareErrorText("links_unavailable")).toBe("Links are not available in this workspace: the server is not set up for them.");
    expect(shareErrorText("unknown_subject")).toBe("That person or team can no longer be picked. Pick again.");
    expect(shareErrorText("invalid_label")).toBe("The note can have at most 120 characters.");
    expect(shareErrorText("ended")).toBe("This share has ended.");
    expect(shareErrorText("something_new")).toBe("something_new");
    expect(shareErrorText(null)).toBe("The request failed.");
  });

  it("reads the code and the refused field from the answer", () => {
    const refused = new ApiError(422, "invalid_expiry", { detail: "invalid_expiry", errors: [{ field: "expires_at", message: "must be in the future" }] });
    expect(shareErrorCode(refused)).toBe("invalid_expiry");
    expect(shareFieldError(refused)).toEqual({ field: "expires_at", message: "must be in the future" });
    expect(shareFieldError(new ApiError(409, "already_shared", { detail: "already_shared" }))).toBeNull();
    expect(shareErrorCode(new Error("offline"))).toBeNull();
    expect(shareErrorCode(new ApiError(422, "q: too long", { detail: [{ loc: ["query", "q"], msg: "too long" }] }))).toBeNull();
    expect(shareFailure(new ApiError(409, "already_shared", { detail: "already_shared" }), "Ned")).toBe("Ned already has this.");
    expect(shareFailure(new Error("offline"))).toBe("offline");
    expect(shareFailure(new ApiError(502, "502 Bad Gateway"))).toBe("502 Bad Gateway");
  });

  it("sorts what a door answers", () => {
    expect(doorRefusal(new ApiError(401, "password_required", { detail: "password_required" }))).toEqual({ kind: "password", wrong: false });
    expect(doorRefusal(new ApiError(401, "password_wrong", { detail: "password_wrong" }))).toEqual({ kind: "password", wrong: true });
    expect(doorRefusal(new ApiError(404, "share not found", { detail: "share not found" }))).toEqual({ kind: "dead" });
    // Any other refusal is the same page: a 401 that is not about a password, a 403, a 422.
    expect(doorRefusal(new ApiError(401, "not signed in", { detail: "not signed in" }))).toEqual({ kind: "dead" });
    expect(doorRefusal(new ApiError(403, "no"))).toEqual({ kind: "dead" });
    expect(doorRefusal(new ApiError(429, "rate_limited", { detail: "rate_limited" }, 42))).toEqual({ kind: "limited", seconds: 42 });
    expect(doorRefusal(new ApiError(502, "502 Bad Gateway"))).toEqual({ kind: "error", message: "502 Bad Gateway" });
    expect(doorRefusal(new TypeError("Failed to fetch"))).toEqual({ kind: "error", message: "Failed to fetch" });
    expect(retryWords(42)).toBe("Too many attempts. Try again in 42 seconds.");
    expect(retryWords(1)).toBe("Too many attempts. Try again in 1 second.");
    expect(retryWords(null)).toBe("Too many attempts. Try again in a minute.");
    expect(DEAD_LINK).toBe("This link does not work. It may have expired or been revoked.");
  });
});

describe("shares.model: the doors", () => {
  it("stands in for a door in query keys without its token", () => {
    const link = linkDoor(TOKEN);
    expect(link).toBe(`/api/share/${TOKEN}`);
    expect(grantDoor("a b")).toBe("/api/shared/a%20b");
    const key = doorKey(link);
    expect(key).toMatch(/^door-\d+$/);
    expect(key).not.toContain(TOKEN);
    expect(doorKey(link)).toBe(key);
    expect(doorKey(linkDoor(`${TOKEN}x`))).not.toBe(key);
  });

  it("keeps a reader's range inside what is shared", () => {
    // Small numbers: near the epoch in nanoseconds a step of 100 is below what a number holds.
    const limit = { from: 1000, to: 1100 };
    expect(clampRange({ from: 1010, to: 1020 }, limit)).toEqual({ from: 1010, to: 1020 });
    // Sticking out: the width stays and the range moves in.
    expect(clampRange({ from: 950, to: 1000 }, limit)).toEqual({ from: 1000, to: 1050 });
    expect(clampRange({ from: 1090, to: 1150 }, limit)).toEqual({ from: 1040, to: 1100 });
    expect(clampRange({ from: 1500, to: 1560 }, limit)).toEqual({ from: 1040, to: 1100 });
    // As wide as the limit or wider: the limit.
    expect(clampRange({ from: 500, to: 1500 }, limit)).toEqual(limit);
    expect(clampRange({ from: 1500, to: 1600 }, limit)).toEqual(limit);
  });
});
