// The check part of the suite form (spec 027) as plain data: what the inputs hold, and the
// checks the API gets from them. Only parameters the user set become overrides.
import type { CatalogueCheck, RuleWhere, SuiteCheckInput, SuiteRule, VeePreset } from "./suites";

/** How a parameter is edited, from its default: numbers, text and switches have their own
 * input; lists, objects and parameters decided at run time (a null default) are JSON text. */
export type ParamKind = "number" | "boolean" | "string" | "json";

/** The kind of input a parameter with this default gets. */
export function paramKind(defaultValue: unknown): ParamKind {
  if (typeof defaultValue === "number") return "number";
  if (typeof defaultValue === "boolean") return "boolean";
  if (typeof defaultValue === "string") return "string";
  return "json";
}

/** One check in the form: its switch, and per parameter the input's text (empty = use the
 * default) or the checkbox's state. `pinned` names the switches the stored suite sets
 * explicitly: they stay overrides even where they equal the default. */
export type CheckDraft = {
  enabled: boolean;
  values: Record<string, string | boolean>;
  pinned?: string[];
  /** The stored check's rules per series (spec 047). The form does not edit them (the
   * suite's YAML does); it carries them, so that saving the form keeps them. */
  rules?: SuiteRule[];
};
export type ChecksDraft = Record<string, CheckDraft>;

/** The text an input shows for a stored or default value. */
export function valueText(value: unknown): string {
  if (typeof value === "string") return value;
  return value === undefined ? "" : JSON.stringify(value);
}

/** The form's state for the catalogue's checks. Without `checks` (a new suite) every built-in
 * check is on without overrides and plugin checks are off (spec 046: they are added by hand);
 * with them, a check that is not listed is off. */
export function draftOf(catalogue: CatalogueCheck[], checks: SuiteCheckInput[] | null): ChecksDraft {
  const draft: ChecksDraft = {};
  for (const info of catalogue) {
    const stored = checks?.find((c) => c.id === info.id);
    const values: Record<string, string | boolean> = {};
    const pinned: string[] = [];
    for (const [param, defaultValue] of Object.entries(info.defaults)) {
      const override = stored?.params[param];
      if (paramKind(defaultValue) === "boolean") {
        values[param] = typeof override === "boolean" ? override : defaultValue === true;
        if (typeof override === "boolean") pinned.push(param);
      } else values[param] = valueText(override);
    }
    const enabled = checks === null ? info.origin !== "plugin" : (stored?.enabled ?? false);
    draft[info.id] = stored?.rules?.length ? { enabled, values, pinned, rules: stored.rules } : { enabled, values, pinned };
  }
  return draft;
}

/** The key of a parameter's error: `check.param`. */
export const paramKey = (checkId: string, param: string) => `${checkId}.${param}`;

/** The form's state for a new suite from a VEE rule preset (spec 056): the checks' defaults
 * with the preset's values filled in, as if typed by hand. `null` is the defaults alone. A
 * check or parameter the catalogue does not have is left out: a preset newer than this bundle
 * cannot make the form show an input that does not exist. */
export function applyPreset(catalogue: CatalogueCheck[], preset: VeePreset | null): ChecksDraft {
  const draft = draftOf(catalogue, null);
  if (!preset) return draft;
  for (const presetCheck of preset.checks) {
    const info = catalogue.find((c) => c.id === presetCheck.id);
    const entry = draft[presetCheck.id];
    if (!info || !entry) continue;
    for (const [param, value] of Object.entries(presetCheck.params)) {
      if (!(param in info.defaults)) continue;
      if (paramKind(info.defaults[param]) === "boolean") {
        entry.values[param] = value === true;
        entry.pinned = [...(entry.pinned ?? []), param];
      } else {
        entry.values[param] = valueText(value);
      }
    }
  }
  return draft;
}

/** The values of a VEE rule preset as one line each for the form: the check, the parameter,
 * the value and the publication it comes from (spec 056). Only what the form can fill: a
 * check or parameter the catalogue does not have is left out, as in `applyPreset`. */
export function presetValueLines(
  preset: VeePreset,
  catalogue: CatalogueCheck[],
): { key: string; check: string; param: string; value: string; source: string }[] {
  return preset.checks.flatMap((check) => {
    const info = catalogue.find((c) => c.id === check.id);
    if (!info) return [];
    return Object.entries(check.params)
      .filter(([param]) => param in info.defaults)
      .map(([param, value]) => ({
        key: `${check.id}.${param}`,
        check: check.id,
        param,
        value: valueText(value),
        source: check.sources[param] ?? "",
      }));
  });
}

/** The checks the API gets, in the catalogue's order, with only the parameters that were set;
 * `errors` names the inputs that do not hold a value of their kind. A check that is off hides
 * its inputs, so a value of the wrong kind there is left out and does not block saving; the
 * draft keeps it for when the check is switched on again. */
export function checksOf(catalogue: CatalogueCheck[], draft: ChecksDraft): { checks: SuiteCheckInput[]; errors: Record<string, string> } {
  const checks: SuiteCheckInput[] = [];
  const errors: Record<string, string> = {};
  for (const info of catalogue) {
    const entry = draft[info.id];
    const on = entry?.enabled ?? false;
    const params: Record<string, unknown> = {};
    for (const [param, defaultValue] of Object.entries(info.defaults)) {
      const value = entry?.values[param];
      const kind = paramKind(defaultValue);
      if (kind === "boolean") {
        const explicit = value !== defaultValue || (entry?.pinned ?? []).includes(param);
        if (typeof value === "boolean" && explicit) params[param] = value;
        continue;
      }
      const text = typeof value === "string" ? value.trim() : "";
      if (text === "") continue;
      if (kind === "string") params[param] = text;
      else if (kind === "number") {
        const n = Number(text);
        if (Number.isFinite(n)) params[param] = n;
        else if (on) errors[paramKey(info.id, param)] = "Enter a number.";
      } else {
        try {
          params[param] = JSON.parse(text) as unknown;
        } catch {
          if (on) errors[paramKey(info.id, param)] = "Enter a number or valid JSON (text in double quotes).";
        }
      }
    }
    const rules = entry?.rules ?? [];
    checks.push(rules.length > 0 ? { id: info.id, enabled: on, params, rules } : { id: info.id, enabled: on, params });
  }
  return { checks, errors };
}

/** "a", "a or b", "a, b or c". */
function oneOf(values: string[]): string {
  if (values.length <= 1) return values.join("");
  return `${values.slice(0, -1).join(", ")} or ${values[values.length - 1]}`;
}

/** A rule's conditions in words: "name is feeder-*, unit is kW or MW". */
export function whereText(where: RuleWhere): string {
  const parts: string[] = [];
  if (where.name !== undefined) parts.push(`name is ${where.name}`);
  if (where.unit?.length) parts.push(`unit is ${oneOf(where.unit)}`);
  if (where.kind?.length) parts.push(`kind is ${oneOf(where.kind)}`);
  if (where.asset_type?.length) parts.push(`asset type is ${oneOf(where.asset_type)}`);
  for (const [key, value] of Object.entries(where.metadata ?? {})) parts.push(`${key} is ${valueText(value)}`);
  return parts.join(", ");
}

/** A rule as one line (spec 047): "where name is feeder-*, unit is kW or MW: threshold 8",
 * "where kind is status: not run". */
export function ruleText(rule: SuiteRule): string {
  const decision = rule.skip
    ? "not run"
    : Object.entries(rule.params ?? {})
        .map(([param, value]) => `${param} ${valueText(value)}`)
        .join(", ");
  return `where ${whereText(rule.where)}: ${decision}`;
}
