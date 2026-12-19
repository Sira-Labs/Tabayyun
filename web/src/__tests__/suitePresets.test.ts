import { describe, expect, it } from "vitest";
import { applyPreset, checksOf, presetValueLines } from "../suiteParams";
import type { CatalogueCheck, VeePreset } from "../suites";

// The form's side of the VEE rule presets (spec 056), without React: a preset fills the check
// inputs; a check or parameter the catalogue lacks is left out.

const CATALOGUE: CatalogueCheck[] = [
  { id: "spike", scope: "series", defaults: { threshold: 4, two_sided: true }, auto: {}, origin: "builtin" },
  {
    id: "drift",
    scope: "group",
    defaults: { tolerance: null },
    auto: { tolerance: { source: "baseline", note: "three times the baseline's spread" } },
    origin: "builtin",
  },
];

const PRESET: VeePreset = {
  id: "ubp",
  name: "UBP",
  standard: "NAESB UBP (Unbundled Metering) §1.4–1.5",
  summary: "The sum within 2 meter multipliers.",
  checks: [
    {
      id: "spike",
      params: { threshold: 6, two_sided: false, unknown: 1 },
      sources: { threshold: "UBP §1.4.3", two_sided: "UBP §1.4.3", unknown: "UBP §9.9" },
    },
    { id: "drift", params: { tolerance: 0.05 }, sources: { tolerance: "UBP §1.4.5" } },
    { id: "absent", params: { a: 1 }, sources: { a: "UBP §9.9" } },
  ],
};

describe("suiteParams (VEE rule presets, spec 056)", () => {
  it("applies the values the catalogue has and leaves the rest out", () => {
    const draft = applyPreset(CATALOGUE, PRESET);
    expect(draft.spike?.values).toEqual({ threshold: "6", two_sided: false });
    expect(draft.drift?.values).toEqual({ tolerance: "0.05" });
    expect(draft.absent).toBeUndefined();
    expect(draft.spike?.pinned).toEqual(["two_sided"]);
    const { checks, errors } = checksOf(CATALOGUE, draft);
    expect(errors).toEqual({});
    expect(checks).toEqual([
      { id: "spike", enabled: true, params: { threshold: 6, two_sided: false } },
      { id: "drift", enabled: true, params: { tolerance: 0.05 } },
    ]);
  });

  it("without a preset every check is at its default", () => {
    const draft = applyPreset(CATALOGUE, null);
    expect(checksOf(CATALOGUE, draft).checks).toEqual([
      { id: "spike", enabled: true, params: {} },
      { id: "drift", enabled: true, params: {} },
    ]);
  });

  it("starts from the defaults again, so no value of another preset stays", () => {
    const second: VeePreset = {
      ...PRESET,
      id: "elexon-weekly",
      checks: [{ id: "drift", params: { tolerance: 1 }, sources: { tolerance: "BSCP502 App. 4.1.5" } }],
    };
    const draft = applyPreset(CATALOGUE, second);
    expect(draft.spike?.values).toEqual({ threshold: "", two_sided: true });
    expect(draft.spike?.pinned).toEqual([]);
    expect(draft.drift?.values).toEqual({ tolerance: "1" });
  });

  it("lists the values it can fill, each with its citation", () => {
    expect(presetValueLines(PRESET, CATALOGUE)).toEqual([
      { key: "spike.threshold", check: "spike", param: "threshold", value: "6", source: "UBP §1.4.3" },
      { key: "spike.two_sided", check: "spike", param: "two_sided", value: "false", source: "UBP §1.4.3" },
      { key: "drift.tolerance", check: "drift", param: "tolerance", value: "0.05", source: "UBP §1.4.5" },
    ]);
  });
});
