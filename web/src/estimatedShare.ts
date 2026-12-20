// The monthly estimated share of a meter's interval series in the browser (spec 062,
// follow-up of spec 058): the API's types and calls, the group that has a share, and the
// text of a share.
import { allPages, apiGet } from "./api";
import { formatNumber } from "./format";
import type { Layer } from "./seriesChart";

/** `GET /api/series-groups?series_id=…` as far as the panel reads it (spec 008). */
export type SeriesGroup = {
  id: string;
  name: string;
  kind: string;
  members: { series_id: string; external_id: string; role: string }[];
};

/** One local month of the estimated share (spec 058); `share` is a fraction of `intervals`. */
export type MonthShare = {
  month: string;
  intervals: number;
  estimated: number;
  share: number;
};

/** `GET /api/series-groups/{id}/estimated-share` (spec 058). */
export type EstimatedShare = {
  group_id: string;
  group_name: string;
  series_id: string;
  external_id: string;
  year: number;
  timezone: string;
  layer: string;
  layer_version: number | null;
  months: MonthShare[];
};

const id = encodeURIComponent;

export const estimatedShareApi = {
  /** The groups a series belongs to (every page: groups come newest first, and the metering
   * group may be older than the first 100). */
  groupsOf: (seriesId: string) =>
    allPages<SeriesGroup>((cursor) => `/api/series-groups?series_id=${id(seriesId)}${cursor ? `&cursor=${id(cursor)}` : ""}`),
  /** The monthly share of a metering group's interval series. `year` null: the API's current
   * year of the workspace's timezone, which the answer names. */
  share: (groupId: string, year: number | null, layer: Layer) => {
    const q = new URLSearchParams();
    if (year !== null) q.set("year", String(year));
    if (layer !== "raw") q.set("layer", layer);
    const query = q.toString();
    return apiGet<EstimatedShare>(`/api/series-groups/${id(groupId)}/estimated-share${query ? `?${query}` : ""}`);
  },
};

/** The `metering` group whose `interval` member is `seriesId`, or null when the series is not
 * the interval series of a meter: the share of estimated intervals is a property of that series. */
export function meteringGroupOf(groups: readonly SeriesGroup[], seriesId: string): SeriesGroup | null {
  return (
    groups.find(
      (g) => g.kind === "metering" && g.members.some((m) => m.role === "interval" && m.series_id === seriesId),
    ) ?? null
  );
}

/** A share as a percentage: "0 %", "<0.1 %", "0.4 %", "12.3 %", "100 %". */
export function shareText(share: number): string {
  if (!Number.isFinite(share)) return "—";
  const percent = share * 100;
  if (percent <= 0) return "0 %";
  if (percent < 0.1) return "<0.1 %";
  return `${formatNumber(Number(percent.toFixed(1)))} %`;
}
