import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useId, useState, type FormEvent } from "react";
import { ApiError, api } from "../../api";
import { buttonClass } from "../../components/Brand";
import { atLeast, useWorkspaceRole } from "../../hooks/useWorkspaceRole";
import {
  TARGET_TYPE_WORDS,
  isHistorian,
  publishErrorText,
  publishingApi,
  publishingKeys,
  targetPlace,
  type PublishTarget,
  type TargetBody,
  type TargetType,
} from "../../publishing";
import { sourcesApi } from "../../sources";
import { currentWorkspaceId, resolveWorkspace } from "../../workspace";
import { dangerButtonClass, dialogs, inputClass, linkButtonClass, panelClass, selectClass } from "./ui";

const mutedClass = "text-slate-600 dark:text-slate-400";
const TYPES: TargetType[] = ["parquet", "sql_table", "pi_web_api", "opc_ua"];
// Refusals that are put right at the source or at the suffix are said there.
const SOURCE_CODES = ["unknown_source"];
const SUFFIX_CODES = ["invalid_suffix", "no_mapping"];

/** The workspace's sources, read only while a historian target is shown or being added. */
function useSources(enabled: boolean) {
  return useQuery({ queryKey: ["sources", "list"], queryFn: sourcesApi.list, enabled });
}

function Refused({ error, prefix }: { error: unknown; prefix: string }) {
  if (!error) return null;
  return (
    <p role="alert" className="text-sm text-red-700 dark:text-red-400">
      {prefix}: {publishErrorText(error)}
    </p>
  );
}

/** The admin area's "Publish targets" (spec 038): where the current workspace's corrected
 * series are copied to. Its admins add, enable, disable and delete targets; others read. */
export function PublishTargets() {
  const canManage = atLeast(useWorkspaceRole(), "admin");
  const workspaces = useQuery({ queryKey: ["workspaces"], queryFn: api.listWorkspaces, staleTime: 60_000 });
  const workspace = workspaces.data ? resolveWorkspace(workspaces.data, currentWorkspaceId()) : null;
  const targets = useQuery({ queryKey: publishingKeys.targets, queryFn: publishingApi.targets });
  const items = targets.data?.items ?? [];
  const sources = useSources(items.some((t) => isHistorian(t.type)));
  const sourceNames = sources.data ? new Map(sources.data.items.map((s) => [s.id, s.name])) : undefined;

  return (
    <div className="space-y-4">
      <section aria-labelledby="publish-targets-heading" className={`${panelClass} space-y-3`}>
        <h2 id="publish-targets-heading" className="font-semibold">
          Publish targets{workspace ? ` of ${workspace.name}` : ""}
        </h2>
        <p className={`text-sm ${mutedClass}`}>
          Every approved correction publishes the series&apos; corrected layer to the enabled targets: a Parquet file per series in a folder under
          the server&apos;s publish root, rows in the table published_samples, or a tag of its own in a PI archive or on an OPC UA server. The
          tag a series is read from is never written.
        </p>
        <Refused error={targets.error} prefix="Could not load the targets" />
        {targets.isPending ? (
          <p className={`text-sm ${mutedClass}`}>Loading…</p>
        ) : items.length === 0 && !targets.error ? (
          <p className={`text-sm ${mutedClass}`}>No publish targets yet.</p>
        ) : (
          <ul aria-label="Publish targets" className="divide-y divide-slate-200 dark:divide-slate-800">
            {items.map((t) => (
              <TargetRow key={t.id} target={t} canManage={canManage} sourceNames={sourceNames} />
            ))}
          </ul>
        )}
        {!canManage && <p className={`text-sm ${mutedClass}`}>Only admins of this workspace change its publish targets.</p>}
      </section>
      {canManage && <AddTarget />}
    </div>
  );
}

function useRefreshTargets() {
  const queryClient = useQueryClient();
  return () => void queryClient.invalidateQueries({ queryKey: publishingKeys.targets });
}

function TargetRow({ target, canManage, sourceNames }: { target: PublishTarget; canManage: boolean; sourceNames?: ReadonlyMap<string, string> }) {
  const refresh = useRefreshTargets();
  const toggle = useMutation({ mutationFn: () => publishingApi.updateTarget(target.id, { enabled: !target.enabled }), onSuccess: refresh });
  const remove = useMutation({ mutationFn: () => publishingApi.deleteTarget(target.id), onSuccess: refresh });
  const confirmDelete = () => {
    const question = `Delete the publish target "${target.name}"? Its publication history and its rows in published_samples are deleted; files already written stay.`;
    if (dialogs.confirm(question)) remove.mutate();
  };
  return (
    <li aria-label={target.name} className="flex flex-col gap-1 py-2 text-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="flex min-w-0 flex-wrap items-center gap-2">
          <span className="font-medium break-words">{target.name}</span>
          <span
            className={`rounded px-2 py-0.5 text-xs font-medium ${target.enabled ? "bg-emerald-700 text-white" : "bg-slate-200 text-slate-900 dark:bg-slate-700 dark:text-slate-100"}`}
          >
            {target.enabled ? "enabled" : "disabled"}
          </span>
        </span>
        {canManage && (
          <span className="flex gap-1">
            <button type="button" className={linkButtonClass} disabled={toggle.isPending} onClick={() => toggle.mutate()}>
              {target.enabled ? "Disable" : "Enable"}
            </button>
            <button type="button" className={dangerButtonClass} disabled={remove.isPending} onClick={confirmDelete}>
              Delete
            </button>
          </span>
        )}
      </div>
      <span className={`[overflow-wrap:anywhere] ${mutedClass}`}>
        {TARGET_TYPE_WORDS[target.type] ?? target.type} · {targetPlace(target, sourceNames)}
      </span>
      <Refused error={toggle.error} prefix="Could not change the target" />
      <Refused error={remove.error} prefix="Could not delete the target" />
    </li>
  );
}

function AddTarget() {
  const refresh = useRefreshTargets();
  const [name, setName] = useState("");
  const [type, setType] = useState<TargetType>("parquet");
  const [folder, setFolder] = useState("");
  const [sourceId, setSourceId] = useState("");
  const [suffix, setSuffix] = useState("");
  const [added, setAdded] = useState("");
  // Fields changed since the API was last asked: its refusal of their old value is stale and
  // stays hidden until a request carries the new one.
  const [unsent, setUnsent] = useState<ReadonlySet<"source" | "suffix">>(new Set());
  const edit = (field: "source" | "suffix") => setUnsent((seen) => new Set(seen).add(field));
  const typeId = useId();
  const folderId = useId();
  const sourceFieldId = useId();
  const suffixId = useId();
  const historian = isHistorian(type);
  const sources = useSources(historian);
  // Only a source of the target's type can be written through.
  const choices = (sources.data?.items ?? []).filter((s) => s.type === type);
  const config = (): TargetBody["config"] => {
    if (type === "parquet") return { folder: folder.trim() };
    // The suffix is sent as typed: a leading space would be part of every tag.
    return historian ? { source_id: sourceId, suffix } : {};
  };
  const create = useMutation({
    mutationFn: () => publishingApi.createTarget({ name: name.trim(), type, config: config() }),
    onMutate: () => {
      setAdded("");
      setUnsent(new Set());
    },
    onSuccess: (made) => {
      setAdded(`Added ${made.name}.`);
      setName("");
      setFolder("");
      setSuffix("");
      refresh();
    },
  });
  const submit = (e: FormEvent) => {
    e.preventDefault();
    create.mutate();
  };
  const refusal = create.error instanceof ApiError ? create.error.message : "";
  // A folder another target has is said at the folder, where it is put right.
  const folderTaken = type === "parquet" && refusal === "folder_taken";
  const ofSource = historian && SOURCE_CODES.includes(refusal);
  const ofSuffix = historian && SUFFIX_CODES.includes(refusal);
  const sourceRefused = ofSource && !unsent.has("source");
  const suffixRefused = ofSuffix && !unsent.has("suffix");
  // A refusal that belongs to a field is said there or, once the field was edited, nowhere.
  const atField = folderTaken || ofSource || ofSuffix;
  return (
    <section aria-labelledby="add-target-heading" className={`${panelClass} space-y-3`}>
      <h2 id="add-target-heading" className="font-semibold">
        Add a target
      </h2>
      <form aria-labelledby="add-target-heading" onSubmit={submit} className="flex flex-wrap items-end gap-3">
        <label className="flex min-w-0 flex-col gap-1 text-sm">
          Name
          <input required maxLength={100} className={`${inputClass} min-w-0`} value={name} onChange={(e) => setName(e.target.value)} />
        </label>
        {/* The label does not wrap the menu: its name would then include the chosen option. */}
        <div className="flex min-w-0 flex-col gap-1 text-sm">
          <label htmlFor={typeId}>Type</label>
          <select
            id={typeId}
            className={`${selectClass} min-h-11 min-w-0`}
            value={type}
            onChange={(e) => {
              setType(e.target.value as TargetType);
              setSourceId("");
              create.reset();
            }}
          >
            {TYPES.map((t) => (
              <option key={t} value={t}>
                {TARGET_TYPE_WORDS[t]}
              </option>
            ))}
          </select>
        </div>
        {type === "parquet" && (
          <div className="flex min-w-0 flex-col gap-1 text-sm">
            <label htmlFor={folderId}>Folder</label>
            <input
              id={folderId}
              required
              className={`${inputClass} min-w-0`}
              placeholder="billing"
              aria-describedby={folderTaken ? `${folderId}-error add-target-folder-hint` : "add-target-folder-hint"}
              aria-invalid={folderTaken || undefined}
              value={folder}
              onChange={(e) => setFolder(e.target.value)}
            />
            {folderTaken && (
              <p id={`${folderId}-error`} role="alert" className="text-sm text-red-700 dark:text-red-400">
                {publishErrorText(create.error)}
              </p>
            )}
          </div>
        )}
        {historian && (
          <>
            <div className="flex min-w-0 flex-col gap-1 text-sm">
              <label htmlFor={sourceFieldId}>Source</label>
              <select
                id={sourceFieldId}
                required
                className={`${selectClass} min-h-11 min-w-0`}
                aria-describedby={sourceRefused ? `${sourceFieldId}-error add-target-historian-hint` : "add-target-historian-hint"}
                aria-invalid={sourceRefused || undefined}
                value={sourceId}
                onChange={(e) => {
                  setSourceId(e.target.value);
                  edit("source");
                }}
              >
                <option value="">Choose a source…</option>
                {choices.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.name}
                  </option>
                ))}
              </select>
              {sourceRefused && (
                <p id={`${sourceFieldId}-error`} role="alert" className="text-sm text-red-700 dark:text-red-400">
                  {publishErrorText(create.error)}
                </p>
              )}
            </div>
            <div className="flex min-w-0 flex-col gap-1 text-sm">
              <label htmlFor={suffixId}>Tag suffix</label>
              <input
                id={suffixId}
                required
                maxLength={64}
                className={`${inputClass} min-w-0`}
                placeholder=".CORR"
                aria-describedby={suffixRefused ? `${suffixId}-error add-target-historian-hint` : "add-target-historian-hint"}
                aria-invalid={suffixRefused || undefined}
                value={suffix}
                onChange={(e) => {
                  setSuffix(e.target.value);
                  edit("suffix");
                }}
              />
              {suffixRefused && (
                <p id={`${suffixId}-error`} role="alert" className="text-sm text-red-700 dark:text-red-400">
                  {publishErrorText(create.error)}
                </p>
              )}
            </div>
          </>
        )}
        <button type="submit" className={buttonClass} disabled={create.isPending}>
          Add target
        </button>
      </form>
      {type === "parquet" && (
        <p id="add-target-folder-hint" className={`text-sm ${mutedClass}`}>
          The folder lies under the workspace&apos;s own folder in the publish root, e.g. billing or exports/billing. A folder belongs to one
          target; each series is one file in it, named by the series&apos; id.
        </p>
      )}
      {historian && (
        <div id="add-target-historian-hint" className={`space-y-1 text-sm ${mutedClass}`}>
          <p>
            A series of the source is written to the tag named like its own with the suffix added, e.g. FI-101 to FI-101.CORR
            {type === "opc_ua" ? " (for a node id, to the identifier of a string node id; other node ids need a tag map)" : ""}. The tag must
            exist: Tabayyun creates none, and never writes the tag a series is read from. Give the source&apos;s account write access to the
            corrected tags only.
          </p>
          <p>A tag per series, instead of or beside the suffix, is set with the API (config.tags).</p>
          {sources.isSuccess && choices.length === 0 && <p>This workspace has no source of this type yet.</p>}
          <Refused error={sources.error} prefix="Could not load the sources" />
        </div>
      )}
      <p role="status" aria-live="polite" className={added ? "text-sm" : "sr-only"}>
        {added}
      </p>
      {!atField && <Refused error={create.error} prefix="Could not add the target" />}
    </section>
  );
}
