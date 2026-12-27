import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, useNavigate, useParams } from "@tanstack/react-router";
import { useState, type FormEvent } from "react";
import { ApiError } from "../../api";
import {
  assetTypesApi,
  listKey,
  parseValue,
  typeKey,
  typeSeriesKey,
  withThreshold,
  type AssetType,
  type AssetTypeThresholds,
} from "../../assetTypes";
import { buttonClass } from "../../components/Brand";
import { atLeast, useWorkspaceRole } from "../../hooks/useWorkspaceRole";
import { valueText } from "../../suiteParams";
import { suitesApi, type CatalogueCheck } from "../../suites";
import { dangerButtonClass, dialogs, inputClass, linkButtonClass, panelClass, selectClass } from "../admin/ui";
import { mutedClass } from "../suites/parts";
import { TypeErrorLine } from "./AssetTypesList";

/** `/asset-types/:id`: an asset type's name, its thresholds by check and its series
 * (spec 089). Viewers see everything but the inputs. */
export function AssetTypeDetail() {
  const { typeId } = useParams({ from: "/_app/asset-types/$typeId" });
  const canWrite = atLeast(useWorkspaceRole(), "editor");
  const type = useQuery({ queryKey: typeKey(typeId), queryFn: () => assetTypesApi.get(typeId) });
  if (type.isPending) return <p>Loading asset type…</p>;
  if (type.isError) {
    const missing = type.error instanceof ApiError && type.error.status === 404;
    return missing ? <p role="alert">This asset type does not exist (any more).</p> : <TypeErrorLine error={type.error} prefix="Could not load the asset type" />;
  }
  const t = type.data;
  return (
    <section aria-labelledby="asset-type-heading" className="space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h1 id="asset-type-heading" className="text-lg font-semibold">
          {t.name}
        </h1>
        <Link to="/asset-types" className="text-sm underline">
          All asset types
        </Link>
      </div>
      {t.description && <p className={`text-sm ${mutedClass}`}>{t.description}</p>}
      {canWrite && <Identity type={t} />}
      <Thresholds type={t} canWrite={canWrite} />
      <SeriesOfType type={t} canWrite={canWrite} />
    </section>
  );
}

/** What to reload after a change of the type. With the type as a change answered it, the
 * page shows that at once. The promise keeps a mutation pending until the type is current,
 * so the next save starts from what the server holds. */
function useRefresh(typeId: string) {
  const client = useQueryClient();
  return (updated?: AssetType | void) => {
    void client.invalidateQueries({ queryKey: listKey });
    if (updated) {
      client.setQueryData(typeKey(typeId), updated);
      return Promise.resolve();
    }
    return client.invalidateQueries({ queryKey: typeKey(typeId) });
  };
}

/** Rename, describe and delete (editors). */
function Identity({ type }: { type: AssetType }) {
  const client = useQueryClient();
  const navigate = useNavigate();
  const refresh = useRefresh(type.id);
  const [name, setName] = useState(type.name);
  const [description, setDescription] = useState(type.description ?? "");
  const save = useMutation({
    mutationFn: () => assetTypesApi.update(type.id, { name, description: description.trim() || null }),
    onSuccess: (updated) => refresh(updated),
  });
  const remove = useMutation({
    mutationFn: () => assetTypesApi.remove(type.id),
    onSuccess: () => {
      client.removeQueries({ queryKey: typeKey(type.id) });
      void client.invalidateQueries({ queryKey: listKey });
      void navigate({ to: "/asset-types" });
    },
  });
  const submit = (event: FormEvent) => {
    event.preventDefault();
    save.mutate();
  };
  const series = type.series === 1 ? "1 series has" : `${type.series} series have`;
  return (
    <form onSubmit={submit} aria-labelledby="type-identity-heading" className={`${panelClass} space-y-2`}>
      <h2 id="type-identity-heading" className="font-semibold">
        Name and description
      </h2>
      <div className="flex flex-wrap items-end gap-2">
        <label className="flex flex-col gap-1 text-sm">
          Name
          <input className={inputClass} value={name} maxLength={100} required onChange={(e) => setName(e.target.value)} />
        </label>
        <label className="flex min-w-48 flex-1 flex-col gap-1 text-sm">
          Description
          <input className={inputClass} value={description} maxLength={500} onChange={(e) => setDescription(e.target.value)} />
        </label>
        <button type="submit" className={buttonClass} disabled={save.isPending}>
          Save
        </button>
        <button
          type="button"
          className={dangerButtonClass}
          disabled={remove.isPending}
          onClick={() => dialogs.confirm(`Delete the asset type "${type.name}"? ${series} no asset type afterwards.`) && remove.mutate()}
        >
          Delete
        </button>
      </div>
      <TypeErrorLine error={save.error} prefix="Could not save the asset type" />
      <TypeErrorLine error={remove.error} prefix="Could not delete the asset type" />
    </form>
  );
}

/** The type's thresholds by check: every parameter of a check that is listed, with the value
 * the type sets (empty: not set) beside the check's default. */
function Thresholds({ type, canWrite }: { type: AssetType; canWrite: boolean }) {
  const refresh = useRefresh(type.id);
  const catalogue = useQuery({ queryKey: ["checks", "catalogue"], queryFn: suitesApi.catalogue, staleTime: 300_000 });
  // Checks added here and not saved yet: they have no parameter set, so the server holds none.
  const [added, setAdded] = useState<string[]>([]);
  const [choice, setChoice] = useState("");
  const save = useMutation({
    // With the version the thresholds were read at: the server replaces the whole object and
    // refuses a copy that another change has overtaken (409), instead of undoing that change.
    // The version travels with the thresholds: a save that waits (offline) must not pick up
    // a newer version for its older copy.
    mutationFn: (change: { thresholds: AssetTypeThresholds; version: number }) => assetTypesApi.update(type.id, change),
    onSuccess: (updated) => refresh(updated),
    onError: () => refresh(),
  });
  const single = (catalogue.data ?? []).filter((c) => c.scope === "series");
  const listed = [...Object.keys(type.thresholds), ...added.filter((id) => !(id in type.thresholds))];
  const free = single.filter((c) => !listed.includes(c.id));
  const add = (event: FormEvent) => {
    event.preventDefault();
    if (choice) setAdded((ids) => [...ids, choice]);
    setChoice("");
  };
  return (
    <section aria-labelledby="type-thresholds-heading" className={`${panelClass} space-y-4`}>
      <h2 id="type-thresholds-heading" className="font-semibold">
        Thresholds
      </h2>
      <p className={`text-sm ${mutedClass}`}>
        A value set here applies to the type's series in every suite's next run, unless the suite or one of its rules sets the parameter.
        Version {type.version}.
      </p>
      <TypeErrorLine error={catalogue.error} prefix="Could not load the checks" />
      {listed.length === 0 && <p className={`text-sm ${mutedClass}`}>No thresholds yet: every check runs with the suite's values.</p>}
      {listed.map((id) => (
        <CheckThresholds
          key={id}
          checkId={id}
          info={single.find((c) => c.id === id)}
          params={type.thresholds[id] ?? {}}
          canWrite={canWrite}
          busy={save.isPending}
          onSet={(param, value) => save.mutate({ thresholds: withThreshold(type.thresholds, id, param, value), version: type.version })}
          gone={catalogue.isSuccess && !single.some((c) => c.id === id)}
          onRemove={() => {
            setAdded((ids) => ids.filter((other) => other !== id));
            if (id in type.thresholds) save.mutate({ thresholds: Object.fromEntries(Object.entries(type.thresholds).filter(([other]) => other !== id)), version: type.version });
          }}
        />
      ))}
      <TypeErrorLine error={save.error} prefix="Could not save the threshold" />
      {canWrite && free.length > 0 && (
        <form onSubmit={add} className="flex flex-wrap items-end gap-2">
          <label className="flex flex-col gap-1 text-sm">
            Add a check
            <select className={selectClass} value={choice} onChange={(e) => setChoice(e.target.value)}>
              <option value="">Choose a check…</option>
              {free.map((c) => (
                <option key={c.id} value={c.id}>
                  {c.id}
                </option>
              ))}
            </select>
          </label>
          <button type="submit" className={buttonClass} disabled={!choice}>
            Add
          </button>
        </form>
      )}
    </section>
  );
}

type CheckProps = {
  checkId: string;
  info: CatalogueCheck | undefined;
  params: Record<string, unknown>;
  canWrite: boolean;
  busy: boolean;
  onSet: (param: string, value: unknown) => void;
  onRemove: () => void;
  /** The catalogue is loaded and does not list the check. */
  gone: boolean;
};

/** One check's parameters: the type's value and the check's default. */
function CheckThresholds({ checkId, info, params, canWrite, busy, onSet, onRemove, gone }: CheckProps) {
  // The check's parameters, then what is stored and the check no longer has (a parameter a
  // later version dropped, or every one of a plugin that was removed): they can be cleared.
  const known = info ? Object.keys(info.defaults) : [];
  const names = [...known, ...Object.keys(params).filter((param) => !known.includes(param))];
  return (
    <div className="space-y-1">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="font-mono text-sm font-medium">{checkId}</h3>
        {canWrite && (
          <button type="button" className={linkButtonClass} disabled={busy} aria-label={`Remove ${checkId}`} onClick={onRemove}>
            Remove check
          </button>
        )}
      </div>
      {gone && <p className={`text-sm ${mutedClass}`}>This check is not installed (any more). Remove it to save other thresholds.</p>}
      <div role="region" aria-label={`Thresholds of ${checkId}`} tabIndex={0} className="overflow-x-auto">
        <table className="w-full text-left text-sm">
          <caption className="sr-only">Thresholds of {checkId}</caption>
          <thead className={`text-xs uppercase tracking-wide ${mutedClass}`}>
            <tr>
              <th scope="col" className="w-1/4 p-1">Parameter</th>
              <th scope="col" className="p-1">Value of the type</th>
              <th scope="col" className="w-1/4 p-1">Default</th>
            </tr>
          </thead>
          <tbody>
            {names.map((param) => (
              <ParamRow
                key={`${param} ${valueText(params[param])}`}
                checkId={checkId}
                param={param}
                stored={params[param]}
                fallback={info && param in info.defaults ? defaultText(info, param) : "—"}
                canWrite={canWrite}
                busy={busy}
                onSet={(value) => onSet(param, value)}
              />
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

/** A parameter's default in words: its value, or where the core takes it from at run time. */
function defaultText(info: CatalogueCheck, param: string): string {
  const value = info.defaults[param];
  if (value === null || value === undefined) return info.auto[param] ? `from the ${info.auto[param].source}` : "—";
  return valueText(value);
}

type RowProps = {
  checkId: string;
  param: string;
  stored: unknown;
  fallback: string;
  canWrite: boolean;
  busy: boolean;
  onSet: (value: unknown) => void;
};

function ParamRow({ checkId, param, stored, fallback, canWrite, busy, onSet }: RowProps) {
  const [text, setText] = useState(stored === undefined ? "" : valueText(stored));
  const label = `${checkId} ${param}`;
  const submit = (event: FormEvent) => {
    event.preventDefault();
    onSet(parseValue(text));
  };
  return (
    <tr className="border-t border-slate-200 dark:border-slate-800">
      <td className="p-1 font-mono text-xs">{param}</td>
      <td className="p-1">
        {canWrite ? (
          <form onSubmit={submit} className="flex flex-wrap items-center gap-1">
            <input
              aria-label={`Value of ${label}`}
              className={`${inputClass} min-h-9 w-32 font-mono text-xs`}
              value={text}
              placeholder="not set"
              onChange={(e) => setText(e.target.value)}
            />
            <button type="submit" className={linkButtonClass} disabled={busy} aria-label={`Set ${label}`}>
              Set
            </button>
            {stored !== undefined && (
              <button type="button" className={linkButtonClass} disabled={busy} aria-label={`Clear ${label}`} onClick={() => onSet(undefined)}>
                Clear
              </button>
            )}
          </form>
        ) : (
          <span className="font-mono text-xs tabular-nums">{stored === undefined ? "—" : valueText(stored)}</span>
        )}
      </td>
      <td className={`p-1 font-mono text-xs ${mutedClass}`}>{fallback}</td>
    </tr>
  );
}

/** The type's series, with a picker over the catalogue to add some and a button to remove one. */
function SeriesOfType({ type, canWrite }: { type: AssetType; canWrite: boolean }) {
  const client = useQueryClient();
  const refreshType = useRefresh(type.id);
  const refresh = () => {
    refreshType();
    void client.invalidateQueries({ queryKey: typeSeriesKey(type.id) });
  };
  const series = useQuery({ queryKey: typeSeriesKey(type.id), queryFn: () => assetTypesApi.series(type.id) });
  const [filter, setFilter] = useState("");
  const [asked, setAsked] = useState("");
  const found = useQuery({
    queryKey: ["asset-types", "picker", asked],
    queryFn: () => assetTypesApi.search(asked),
    enabled: asked !== "",
  });
  const assign = useMutation({ mutationFn: (id: string) => assetTypesApi.assign(type.id, [id]), onSuccess: refresh });
  const remove = useMutation({ mutationFn: (id: string) => assetTypesApi.unassign(type.id, [id]), onSuccess: refresh });
  const items = series.data?.items ?? [];
  const mine = new Set(items.map((s) => s.id));
  const search = (event: FormEvent) => {
    event.preventDefault();
    setAsked(filter.trim());
  };
  return (
    <section aria-labelledby="type-series-heading" className={`${panelClass} space-y-3`}>
      <h2 id="type-series-heading" className="font-semibold">
        Series ({type.series})
      </h2>
      {series.isPending && <p>Loading series…</p>}
      <TypeErrorLine error={series.error} prefix="Could not load the series" />
      {series.isSuccess && items.length === 0 && <p className={`text-sm ${mutedClass}`}>No series is of this type yet.</p>}
      {items.length > 0 && (
        <ul aria-label="Series of this type" className="divide-y divide-slate-200 text-sm dark:divide-slate-800">
          {items.map((s) => (
            <li key={s.id} className="flex flex-wrap items-center justify-between gap-2 py-1">
              <Link to="/series/$seriesId" params={{ seriesId: s.id }} className="underline-offset-2 hover:underline">
                {s.name}
              </Link>
              {canWrite && (
                <button type="button" className={linkButtonClass} disabled={remove.isPending} aria-label={`Remove ${s.name}`} onClick={() => remove.mutate(s.id)}>
                  Remove
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
      {series.data?.next_cursor && <p className={`text-xs ${mutedClass}`}>The first 200 series are listed.</p>}
      <TypeErrorLine error={remove.error} prefix="Could not remove the series" />
      {canWrite && (
        <div className="space-y-2">
          <form onSubmit={search} className="flex flex-wrap items-end gap-2">
            <label className="flex flex-col gap-1 text-sm">
              Add series: filter by name
              <input className={inputClass} value={filter} onChange={(e) => setFilter(e.target.value)} />
            </label>
            <button type="submit" className={buttonClass} disabled={!filter.trim()}>
              Search
            </button>
          </form>
          <TypeErrorLine error={found.error} prefix="Could not search the series" />
          {found.isSuccess && found.data.items.length === 0 && <p className={`text-sm ${mutedClass}`}>No series matches.</p>}
          {found.isSuccess && found.data.items.length > 0 && (
            <ul aria-label="Series found" className="divide-y divide-slate-200 text-sm dark:divide-slate-800">
              {found.data.items.map((s) => (
                <li key={s.id} className="flex flex-wrap items-center justify-between gap-2 py-1">
                  <span>
                    {s.name} <span className={`text-xs ${mutedClass}`}>{s.external_id}</span>
                  </span>
                  {mine.has(s.id) ? (
                    <span className={`text-xs ${mutedClass}`}>of this type</span>
                  ) : (
                    <button type="button" className={linkButtonClass} disabled={assign.isPending} aria-label={`Add ${s.name}`} onClick={() => assign.mutate(s.id)}>
                      Add
                    </button>
                  )}
                </li>
              ))}
            </ul>
          )}
          <TypeErrorLine error={assign.error} prefix="Could not add the series" />
        </div>
      )}
    </section>
  );
}
