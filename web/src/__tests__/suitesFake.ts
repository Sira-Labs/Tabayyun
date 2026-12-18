// Fixtures of the suites pages' tests (spec 027).
import type { CatalogueCheck, Dataset, Suite, SuiteCheck } from "../suites";

export const SUITE_ID = "cccccccc-0000-0000-0000-000000000001";
export const DATASET_ID = "dddddddd-0000-0000-0000-000000000001";
export const RUN_ID = "eeeeeeee-0000-0000-0000-000000000001";

/** A small catalogue with every kind of parameter: number, switch, text, list, decided at run time. */
export const CATALOGUE: CatalogueCheck[] = [
  { id: "spike", scope: "series", defaults: { threshold: 4, window: 25, two_sided: true }, auto: {}, origin: "builtin" },
  {
    id: "range",
    scope: "series",
    origin: "builtin",
    defaults: { min: null, max: null, mode: "physical", ignore: [] },
    auto: {
      min: { source: "metadata", note: "the series' physical minimum" },
      max: { source: "metadata", note: "the series' physical maximum" },
    },
  },
  {
    id: "drift",
    scope: "group",
    origin: "builtin",
    defaults: { tolerance: null },
    auto: { tolerance: { source: "baseline", note: "three times the baseline's spread" } },
  },
];

/** The catalogue entry of a plugin check (spec 046), as the API lists it after the built-in ones. */
export const PLUGIN_CHECK: CatalogueCheck = {
  id: "plugin.example.round_numbers",
  scope: "series",
  defaults: { step: 1, max_share: 0.8, severity: "medium" },
  auto: {},
  origin: "plugin",
  dimension: "plausibility",
  summary: "Flags windows where most values are whole multiples of a step.",
  plugin: { id: "example", name: "Example checks", version: "1.0.0" },
};

export const DATASETS: { items: Dataset[]; next_cursor: null } = {
  items: [
    { id: DATASET_ID, name: "Feeders", series: [{ id: "s1", external_id: "feeder-1" }], window: { last: "7d" }, created_at: "2026-10-01T00:00:00Z" },
    { id: "dddddddd-0000-0000-0000-000000000002", name: "Pumps", series: [], window: { last: "1d" }, created_at: "2026-10-02T00:00:00Z" },
  ],
  next_cursor: null,
};

const CHECKS: SuiteCheck[] = [
  {
    id: "spike",
    scope: "series",
    enabled: true,
    origin: "builtin",
    installed: true,
    params: { threshold: 6 },
    thresholds: [
      { param: "threshold", value: 6, source: "override", note: null },
      { param: "window", value: 25, source: "default", note: null },
      { param: "two_sided", value: true, source: "default", note: null },
    ],
  },
  {
    id: "range",
    scope: "series",
    enabled: true,
    origin: "builtin",
    installed: true,
    params: {},
    thresholds: [
      { param: "min", value: null, source: "metadata", note: "the series' physical minimum" },
      { param: "max", value: null, source: "metadata", note: "the series' physical maximum" },
      { param: "mode", value: "physical", source: "default", note: null },
      { param: "ignore", value: [], source: "default", note: null },
    ],
  },
  {
    id: "drift",
    scope: "group",
    enabled: false,
    origin: "builtin",
    installed: true,
    params: {},
    thresholds: [{ param: "tolerance", value: null, source: "baseline", note: "three times the baseline's spread" }],
  },
];

export function suite(overrides: Partial<Suite> = {}): Suite {
  return {
    id: SUITE_ID,
    name: "Feeders, hourly",
    dataset_id: DATASET_ID,
    dataset_name: "Feeders",
    schedule: "5 * * * *",
    enabled: true,
    checks: CHECKS,
    next_run_at: "2026-10-09T09:05:00Z",
    last_run_at: "2026-10-09T08:05:00Z",
    last_run: { id: RUN_ID, status: "succeeded", created_at: "2026-10-09T08:05:00Z" },
    created_at: "2026-10-01T00:00:00Z",
    updated_at: "2026-10-01T00:00:00Z",
    ...overrides,
  };
}

/** The body of a request, parsed. */
export const bodyOf = (init?: RequestInit): unknown => (init?.body ? JSON.parse(String(init.body)) : null);

/** The VEE rule presets (spec 056) as `GET /api/suites/presets` returns them: their checks
 * and parameters are those of the fake catalogue (and one of each that the catalogue lacks). */
export const VEE_PRESETS = {
  items: [
    {
      id: "ubp",
      name: "UBP",
      standard: "NAESB UBP (Unbundled Metering) §1.4–1.5",
      summary: "The sum within 2 meter multipliers, daily usage within 25 % of the year before.",
      checks: [
        {
          id: "spike",
          params: { threshold: 6, two_sided: false, nope: 1 },
          sources: { threshold: "UBP §1.4.3", two_sided: "UBP §1.4.3", nope: "UBP §1.4.3" },
        },
        {
          id: "range",
          params: { max: 25, mode: "operational" },
          sources: { max: "UBP §1.5.1", mode: "UBP §1.5.1" },
        },
        { id: "drift", params: { tolerance: 0.05 }, sources: { tolerance: "UBP §1.4.5" } },
        { id: "gone", params: { x: 1 }, sources: { x: "UBP §9.9" } },
      ],
    },
    {
      id: "elexon-weekly",
      name: "Elexon weekly",
      standard: "Elexon BSCP502 App. 4.1.5 (mini-MAR, weekly)",
      summary: "A weekly register reconciliation within 0.7 % of the register's advance.",
      checks: [
        { id: "spike", params: { threshold: 8 }, sources: { threshold: "BSCP502 App. 4.1.5" } },
      ],
    },
  ],
};
