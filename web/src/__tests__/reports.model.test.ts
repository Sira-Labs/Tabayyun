import { describe, expect, it } from "vitest";
import { ApiError } from "../api";
import {
  ADMINS_ONLY,
  NAME_TAKEN,
  bodyOfForm,
  filterWords,
  formOf,
  mailInFlight,
  mailWords,
  parseRecipients,
  reportErrors,
  reportPatch,
  validateForm,
} from "../reports";
import { report } from "./reportsFake";

describe("reports.model", () => {
  it("reads recipients one per line and leaves a line with a comma for the API to refuse", () => {
    expect(parseRecipients(" a@example.org \r\n\n b@example.org\n")).toEqual(["a@example.org", "b@example.org"]);
    expect(parseRecipients("a@example.org, b@example.org")).toEqual(["a@example.org, b@example.org"]);
    expect(parseRecipients("  \n ")).toEqual([]);
  });

  it("makes the request body of a form", () => {
    const form = { ...formOf(), name: "  Weekly ", asset: " plant/ ", schedule: " 0  6 * * 1 ", recipients: "a@example.org\nb@example.org" };
    expect(bodyOfForm(form)).toEqual({
      name: "Weekly",
      days: 7,
      asset: "plant/",
      source_id: null,
      schedule: "0 6 * * 1",
      recipients: ["a@example.org", "b@example.org"],
      enabled: true,
    });
    expect(bodyOfForm({ ...formOf(), name: "x" })).toMatchObject({ asset: null, schedule: null, recipients: [] });
  });

  it("sends only what changed", () => {
    const stored = report();
    expect(reportPatch(stored, formOf(stored))).toEqual({});
    // The API stores addresses in lower case: the same address in capitals is no change.
    expect(reportPatch(stored, { ...formOf(stored), recipients: "OPS@example.org\nboss@example.org" })).toEqual({});
    expect(reportPatch(stored, { ...formOf(stored), days: 30, asset: "", schedule: "", recipients: "ops@example.org", enabled: false })).toEqual({
      days: 30,
      asset: null,
      schedule: null,
      recipients: ["ops@example.org"],
      enabled: false,
    });
  });

  it("checks what it can without the API", () => {
    expect(validateForm({ ...formOf(), name: "Weekly" })).toEqual({});
    expect(validateForm(formOf()).name).toBe("Give the report a name.");
    expect(validateForm({ ...formOf(), name: "x", schedule: "0 6 * *" }).schedule).toMatch(/five fields/);
    const eleven = Array.from({ length: 11 }, (_, i) => `a${i}@example.org`).join("\n");
    expect(validateForm({ ...formOf(), name: "x", recipients: eleven }).recipients).toBe("Give at most 10 addresses.");
  });

  it("sorts the API's refusals by field", () => {
    const refused = new ApiError(422, "unprocessable", {
      detail: [
        { field: "schedule", message: "must not fire more than once a day" },
        { field: "recipients", message: "not an email address: x" },
        { field: "send", message: "the report has no recipients" },
      ],
    });
    expect(reportErrors(refused)).toEqual({
      fields: { schedule: "must not fire more than once a day", recipients: "not an email address: x" },
      other: "send: the report has no recipients",
    });
    // FastAPI's own shape, for a body of the wrong type.
    const shape = new ApiError(422, "unprocessable", { detail: [{ loc: ["body", "days"], msg: "Input should be a valid integer" }] });
    expect(reportErrors(shape).fields.days).toBe("Input should be a valid integer");
    expect(reportErrors(new ApiError(409, "name_taken", { detail: "name_taken" })).fields.name).toBe(NAME_TAKEN);
    expect(reportErrors(new ApiError(403, "forbidden", { detail: "forbidden" })).other).toBe(ADMINS_ONLY);
    expect(reportErrors(new Error("offline")).other).toBe("offline");
    expect(reportErrors(null)).toEqual({ fields: {}, other: null });
  });

  it("puts filters and email states into words", () => {
    expect(filterWords(report({ asset: null }))).toBe("The whole workspace");
    expect(filterWords(report({ source_id: "s1", source_name: "Historian" }))).toBe("asset path starts with plant/a; source Historian");
    expect((["none", "queued", "sent", "failed", "skipped"] as const).map(mailWords)).toEqual([
      "not emailed",
      "email queued",
      "emailed",
      "email failed",
      "email skipped",
    ]);
    expect(mailInFlight({ mail_status: "queued" })).toBe(true);
    expect(mailInFlight({ mail_status: "sent" })).toBe(false);
    expect(mailInFlight(null)).toBe(false);
  });
});
