import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "@tanstack/react-router";
import { useState, type FormEvent } from "react";
import { assetTypeErrorText, assetTypesApi, listKey } from "../../assetTypes";
import { buttonClass } from "../../components/Brand";
import { atLeast, useWorkspaceRole } from "../../hooks/useWorkspaceRole";
import { inputClass, panelClass } from "../admin/ui";
import { mutedClass } from "../suites/parts";

/** A failed query or change of an asset type, in words, or nothing. */
export function TypeErrorLine({ error, prefix }: { error: unknown; prefix: string }) {
  if (!error) return null;
  return (
    <p role="alert" className="text-sm text-red-700 dark:text-red-400">
      {prefix}: {assetTypeErrorText(error)}
    </p>
  );
}

/** `/asset-types`: the workspace's asset types with the number of series each (spec 089).
 * Editors create one here; its thresholds and series are on its own page. */
export function AssetTypesList() {
  const canWrite = atLeast(useWorkspaceRole(), "editor");
  const types = useQuery({ queryKey: listKey, queryFn: assetTypesApi.list });
  const items = types.data?.items ?? [];
  return (
    <section aria-labelledby="asset-types-heading" className="space-y-4">
      <h1 id="asset-types-heading" className="text-lg font-semibold">
        Asset types
      </h1>
      <p className={`text-sm ${mutedClass}`}>
        An asset type carries thresholds for the series of one kind. Every suite uses them on those series, unless the suite or one of its
        rules sets the parameter itself.
      </p>
      {canWrite && <NewType />}
      {types.isPending && <p>Loading asset types…</p>}
      <TypeErrorLine error={types.error} prefix="Could not load the asset types" />
      {types.isSuccess && items.length === 0 && <p className={mutedClass}>No asset types yet.</p>}
      {items.length > 0 && (
        <div role="region" aria-label="Asset types, by name" tabIndex={0} className="overflow-x-auto rounded-lg border border-slate-200 bg-white dark:border-slate-800 dark:bg-slate-900">
          <table className="w-full text-left text-sm">
            <caption className="sr-only">Asset types, by name</caption>
            <thead className="bg-slate-100 text-xs uppercase tracking-wide text-slate-700 dark:bg-slate-800 dark:text-slate-300">
              <tr>
                <th scope="col" className="p-2">Name</th>
                <th scope="col" className="hidden p-2 sm:table-cell">Description</th>
                <th scope="col" className="p-2 text-right">Checks</th>
                <th scope="col" className="p-2 text-right">Series</th>
              </tr>
            </thead>
            <tbody>
              {items.map((t) => (
                <tr key={t.id} className="border-t border-slate-200 dark:border-slate-800">
                  <td className="p-2">
                    <Link to="/asset-types/$typeId" params={{ typeId: t.id }} className="font-medium underline-offset-2 hover:underline">
                      {t.name}
                    </Link>
                  </td>
                  <td className={`hidden p-2 sm:table-cell ${mutedClass}`}>{t.description ?? ""}</td>
                  <td className="p-2 text-right tabular-nums">{Object.keys(t.thresholds).length}</td>
                  <td className="p-2 text-right tabular-nums">{t.series}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

/** The form that creates an asset type: a name, and optionally what it is. */
function NewType() {
  const client = useQueryClient();
  const [name, setName] = useState("");
  const [description, setDescription] = useState("");
  const create = useMutation({
    mutationFn: (draft: { name: string; description: string }) =>
      assetTypesApi.create({ name: draft.name, description: draft.description.trim() || null }),
    // Only what was sent is cleared: a draft typed while the request ran stays.
    onSuccess: (_created, draft) => {
      setName((now) => (now === draft.name ? "" : now));
      setDescription((now) => (now === draft.description ? "" : now));
      void client.invalidateQueries({ queryKey: listKey });
    },
  });
  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (name.trim()) create.mutate({ name, description });
  };
  return (
    <form onSubmit={submit} aria-labelledby="new-type-heading" className={`${panelClass} space-y-2`}>
      <h2 id="new-type-heading" className="font-semibold">
        New asset type
      </h2>
      <div className="flex flex-wrap items-end gap-2">
        <label className="flex flex-col gap-1 text-sm">
          Name
          <input className={inputClass} value={name} maxLength={100} required onChange={(e) => setName(e.target.value)} />
        </label>
        <label className="flex min-w-48 flex-1 flex-col gap-1 text-sm">
          Description (optional)
          <input className={inputClass} value={description} maxLength={500} onChange={(e) => setDescription(e.target.value)} />
        </label>
        <button type="submit" className={buttonClass} disabled={create.isPending}>
          Create
        </button>
      </div>
      <TypeErrorLine error={create.error} prefix="Could not create the asset type" />
    </form>
  );
}
