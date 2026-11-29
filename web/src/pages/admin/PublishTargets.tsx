import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useId, useState, type FormEvent } from "react";
import { ApiError, api } from "../../api";
import { buttonClass } from "../../components/Brand";
import { atLeast, useWorkspaceRole } from "../../hooks/useWorkspaceRole";
import { TARGET_TYPE_WORDS, publishErrorText, publishingApi, publishingKeys, targetPlace, type PublishTarget, type TargetType } from "../../publishing";
import { currentWorkspaceId, resolveWorkspace } from "../../workspace";
import { dangerButtonClass, dialogs, inputClass, linkButtonClass, panelClass, selectClass } from "./ui";

const mutedClass = "text-slate-600 dark:text-slate-400";
const TYPES: TargetType[] = ["parquet", "sql_table"];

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

  return (
    <div className="space-y-4">
      <section aria-labelledby="publish-targets-heading" className={`${panelClass} space-y-3`}>
        <h2 id="publish-targets-heading" className="font-semibold">
          Publish targets{workspace ? ` of ${workspace.name}` : ""}
        </h2>
        <p className={`text-sm ${mutedClass}`}>
          Every approved correction publishes the series&apos; corrected layer to the enabled targets: a Parquet file per series in a folder under
          the server&apos;s publish root, or rows in the table published_samples. The source system is never written.
        </p>
        <Refused error={targets.error} prefix="Could not load the targets" />
        {targets.isPending ? (
          <p className={`text-sm ${mutedClass}`}>Loading…</p>
        ) : items.length === 0 && !targets.error ? (
          <p className={`text-sm ${mutedClass}`}>No publish targets yet.</p>
        ) : (
          <ul aria-label="Publish targets" className="divide-y divide-slate-200 dark:divide-slate-800">
            {items.map((t) => (
              <TargetRow key={t.id} target={t} canManage={canManage} />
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

function TargetRow({ target, canManage }: { target: PublishTarget; canManage: boolean }) {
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
        {TARGET_TYPE_WORDS[target.type] ?? target.type} · {targetPlace(target)}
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
  const [added, setAdded] = useState("");
  const typeId = useId();
  const folderId = useId();
  const create = useMutation({
    mutationFn: () => publishingApi.createTarget({ name: name.trim(), type, config: type === "parquet" ? { folder: folder.trim() } : {} }),
    onMutate: () => setAdded(""),
    onSuccess: (made) => {
      setAdded(`Added ${made.name}.`);
      setName("");
      setFolder("");
      refresh();
    },
  });
  const submit = (e: FormEvent) => {
    e.preventDefault();
    create.mutate();
  };
  // A folder another target has is said at the folder, where it is put right.
  const folderTaken = type === "parquet" && create.error instanceof ApiError && create.error.message === "folder_taken";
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
          <select id={typeId} className={`${selectClass} min-h-11 min-w-0`} value={type} onChange={(e) => setType(e.target.value as TargetType)}>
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
      <p role="status" aria-live="polite" className={added ? "text-sm" : "sr-only"}>
        {added}
      </p>
      {!folderTaken && <Refused error={create.error} prefix="Could not add the target" />}
    </section>
  );
}
