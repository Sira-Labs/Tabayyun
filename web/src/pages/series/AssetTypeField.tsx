import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useState } from "react";
import { assetTypeErrorText, assetTypesApi, listKey } from "../../assetTypes";
import type { Series } from "../../types";
import { linkButtonClass, selectClass } from "../admin/ui";

/** The series' asset type in the metadata panel (spec 089): its name as a link to the type,
 * and for an editor a menu to change it or take it away. The workspace's asset types are
 * loaded when the editor asks to change it. */
export function AssetTypeField({ series, canWrite }: { series: Series; canWrite: boolean }) {
  const client = useQueryClient();
  const [editing, setEditing] = useState(false);
  const types = useQuery({ queryKey: listKey, queryFn: assetTypesApi.list, enabled: editing });
  const change = useMutation({
    // The series travels with the request: a change that waits (offline) and is sent after
    // the panel shows another series must still reach the one it was made on.
    mutationFn: (to: { seriesId: string; typeId: string | null }) => assetTypesApi.setForSeries(to.seriesId, to.typeId),
    onSuccess: (_data, to) => {
      setEditing(false);
      void client.invalidateQueries({ queryKey: ["series", to.seriesId] });
      void client.invalidateQueries({ queryKey: ["asset-types"] });
    },
  });
  const current = series.asset_type ?? null;
  return (
    <span className="flex flex-wrap items-center gap-2">
      {current ? (
        <Link to="/asset-types/$typeId" params={{ typeId: current.id }} className="underline underline-offset-2">
          {current.name}
        </Link>
      ) : (
        "none"
      )}
      {canWrite && !editing && (
        <button type="button" className={linkButtonClass} onClick={() => setEditing(true)}>
          Change asset type
        </button>
      )}
      {editing && types.isPending && <span>Loading asset types…</span>}
      {editing && types.data && (
        <select
          aria-label="Asset type"
          className={selectClass}
          value={current?.id ?? ""}
          disabled={change.isPending}
          onChange={(e) => change.mutate({ seriesId: series.id, typeId: e.target.value || null })}
        >
          <option value="">none</option>
          {types.data.items.map((t) => (
            <option key={t.id} value={t.id}>
              {t.name}
            </option>
          ))}
        </select>
      )}
      {(types.error || change.error) && (
        <span role="alert" className="text-red-700 dark:text-red-400">
          {assetTypeErrorText(types.error ?? change.error)}
        </span>
      )}
    </span>
  );
}
