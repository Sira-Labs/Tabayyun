import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useId, useRef, useState, type FormEvent } from "react";
import { ApiError, api } from "../../api";
import { buttonClass } from "../../components/Brand";
import { NotLicensed, useNotLicensed } from "../../components/Licence";
import { embedErrorText, embedKeyKeys, embedKeysApi, parseOrigins, type EmbedKey } from "../../embedKeys";
import { formatLocalTime } from "../../format";
import { atLeast, useWorkspaceRole } from "../../hooks/useWorkspaceRole";
import { featureNotLicensed } from "../../licence";
import { currentWorkspaceId, resolveWorkspace } from "../../workspace";
import { dangerButtonClass, dialogs, inputClass, linkButtonClass, panelClass } from "./ui";

const mutedClass = "text-slate-600 dark:text-slate-400";
const badgeClass = "rounded px-2 py-0.5 text-xs font-medium";
const liveClass = "bg-emerald-700 text-white";
const revokedClass = "bg-slate-200 text-slate-900 dark:bg-slate-700 dark:text-slate-100";
const codeClass = "block overflow-x-auto rounded bg-slate-100 p-3 text-xs dark:bg-slate-800";

/** What a customer's server signs, as the page shows it: placeholders, never a real id. */
const CLAIMS_EXAMPLE = `header   {"alg": "HS256", "kid": "<the key's id>", "typ": "JWT"}
claims   {"iat": <now>, "exp": <now + 300>, "aud": "tabayyun-embed",
          "resource": {"type": "series", "id": "<the series' id>"},
          "params": {"days": 7, "layer": "raw", "findings": false, "title": true, "theme": "light"}}`;
const IFRAME_EXAMPLE = `<iframe src="${window.location.origin}/api/embed/frame?token=<the signed token>"
        width="800" height="360" style="border:0" title="Series chart"></iframe>`;

function Refused({ error, prefix }: { error: unknown; prefix: string }) {
  if (!error) return null;
  return (
    <p role="alert" className="text-sm text-red-700 dark:text-red-400">
      {prefix}: {embedErrorText(error)}
    </p>
  );
}

function useRefresh() {
  const queryClient = useQueryClient();
  return () => void queryClient.invalidateQueries({ queryKey: embedKeyKeys.list });
}

/** The admin area's "Embeds" (spec 088): the current workspace's embed keys. Its admins make
 * a key for the origins that may frame its charts, change those origins and revoke the key.
 * A key's secret is shown once, when the key is made. */
export function Embeds() {
  const role = useWorkspaceRole();
  const canManage = atLeast(role, "admin");
  const workspaces = useQuery({ queryKey: ["workspaces"], queryFn: api.listWorkspaces, staleTime: 60_000 });
  const workspace = workspaces.data ? resolveWorkspace(workspaces.data, currentWorkspaceId()) : null;
  const keys = useQuery({ queryKey: embedKeyKeys.list, queryFn: embedKeysApi.list, enabled: canManage });
  const items = keys.data?.items ?? [];
  // Not part of the licence (spec 095): the keys are still listed and can be revoked; nothing
  // new is offered, as the api would refuse it.
  const notLicensed = useNotLicensed("embeds") ?? featureNotLicensed(keys.error);

  return (
    <div className="space-y-4">
      <section aria-labelledby="embeds-heading" className={`${panelClass} space-y-3`}>
        <h2 id="embeds-heading" className="font-semibold">
          Embeds{workspace ? ` of ${workspace.name}` : ""}
        </h2>
        <p className={`text-sm ${mutedClass}`}>
          A page of your own shows one series chart of this workspace in an iframe, without signing its viewer in. Your server signs a
          short-lived token with the secret of an embed key; the token names the series and everything about the chart. Only pages on the
          key&apos;s origins can frame it.
        </p>
        {role !== null && !canManage && <p className={`text-sm ${mutedClass}`}>Only admins of this workspace manage its embed keys.</p>}
        {notLicensed && <NotLicensed feature={notLicensed} />}
        {!featureNotLicensed(keys.error) && <Refused error={keys.error} prefix="Could not load the embed keys" />}
        {canManage &&
          (keys.isPending ? (
            <p className={`text-sm ${mutedClass}`}>Loading…</p>
          ) : items.length === 0 ? (
            !keys.error && !notLicensed && <p className={`text-sm ${mutedClass}`}>No embed keys yet.</p>
          ) : (
            <ul aria-label="Embed keys" className="space-y-3">
              {items.map((key) => (
                <KeyRow key={key.id} embedKey={key} locked={notLicensed !== null} />
              ))}
            </ul>
          ))}
      </section>
      {canManage && !notLicensed && <AddKey />}
      {!notLicensed && <HowToEmbed />}
    </div>
  );
}

/** `locked`: the feature is not part of the licence, so a key can only be revoked. */
function KeyRow({ embedKey, locked = false }: { embedKey: EmbedKey; locked?: boolean }) {
  const refresh = useRefresh();
  const live = embedKey.revoked_at === null;
  const [editing, setEditing] = useState(false);
  const [text, setText] = useState("");
  // The origins changed since the API was last asked: its refusal of the old ones is stale.
  const [unsent, setUnsent] = useState(false);
  const originsId = useId();
  const save = useMutation({
    mutationFn: () => embedKeysApi.update(embedKey.id, { origins: parseOrigins(text) }),
    onMutate: () => setUnsent(false),
    onSuccess: () => {
      setEditing(false);
      refresh();
    },
  });
  const revoke = useMutation({ mutationFn: () => embedKeysApi.revoke(embedKey.id), onSuccess: refresh });
  const confirmRevoke = () => {
    const question = `Revoke the embed key "${embedKey.name}"? New chart requests with it are refused; a chart that is already loaded stays until its page is reloaded. The key cannot be brought back.`;
    if (dialogs.confirm(question)) revoke.mutate();
  };
  const startEditing = () => {
    setText(embedKey.origins.join("\n"));
    setUnsent(false);
    save.reset();
    setEditing(true);
  };
  const submit = (e: FormEvent) => {
    e.preventDefault();
    save.mutate();
  };
  const refusal = save.error instanceof ApiError ? save.error.message : "";
  const ofOrigins = (refusal === "invalid_origin" || refusal === "too_many") && !unsent;
  return (
    <li aria-label={embedKey.name} className="space-y-2 rounded border border-slate-200 p-3 text-sm dark:border-slate-800">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="flex min-w-0 flex-col gap-0.5">
          <span className="flex flex-wrap items-center gap-2">
            <span className="font-medium break-words">{embedKey.name}</span>
            <span className={`${badgeClass} ${live ? liveClass : revokedClass}`}>{live ? "active" : "revoked"}</span>
          </span>
          <span className={mutedClass}>
            Key id <code className="text-xs">{embedKey.id}</code> ·{" "}
            {embedKey.last_used_at ? `last used ${formatLocalTime(embedKey.last_used_at)}` : "never used"}
            {embedKey.revoked_at ? ` · revoked ${formatLocalTime(embedKey.revoked_at)}` : ""}
          </span>
        </span>
        {live && (
          <span className="flex flex-wrap items-center gap-1">
            {!editing && !locked && (
              <button type="button" className={linkButtonClass} onClick={startEditing}>
                Edit origins
              </button>
            )}
            <button type="button" className={dangerButtonClass} disabled={revoke.isPending} onClick={confirmRevoke}>
              Revoke
            </button>
          </span>
        )}
      </div>
      {(!editing || locked) && (
        <ul aria-label={`Origins of ${embedKey.name}`} className="flex flex-wrap gap-2">
          {embedKey.origins.map((origin) => (
            <li key={origin}>
              <code className="text-xs break-all">{origin}</code>
            </li>
          ))}
        </ul>
      )}
      {editing && !locked && (
        <form aria-label={`Origins of ${embedKey.name}`} onSubmit={submit} className="space-y-2">
          <div className="flex flex-col gap-1">
            <label htmlFor={originsId}>Origins, one a line</label>
            <textarea
              id={originsId}
              required
              rows={Math.max(3, text.split("\n").length)}
              className={`${inputClass} font-mono text-xs`}
              spellCheck={false}
              aria-invalid={ofOrigins || undefined}
              aria-describedby={ofOrigins ? `${originsId}-error` : undefined}
              value={text}
              onChange={(e) => {
                setText(e.target.value);
                setUnsent(true);
              }}
            />
            {ofOrigins && (
              <p id={`${originsId}-error`} role="alert" className="text-sm text-red-700 dark:text-red-400">
                {embedErrorText(save.error)}
              </p>
            )}
          </div>
          <div className="flex flex-wrap gap-2">
            <button type="submit" className={buttonClass} disabled={save.isPending}>
              Save origins
            </button>
            <button type="button" className={linkButtonClass} onClick={() => setEditing(false)}>
              Cancel
            </button>
          </div>
          {!ofOrigins && !unsent && <Refused error={save.error} prefix="Could not change the origins" />}
        </form>
      )}
      <Refused error={revoke.error} prefix="Could not revoke the key" />
    </li>
  );
}

type AddField = "name" | "origins";
const ADD_FIELD: Record<string, AddField> = { invalid_name: "name", name_taken: "name", invalid_origin: "origins" };

function AddKey() {
  const refresh = useRefresh();
  const [name, setName] = useState("");
  const [origins, setOrigins] = useState("");
  // The secret, once: held here and nowhere else, and gone when this is closed or unmounted.
  const [shown, setShown] = useState<{ secret: string; name: string; id: string } | null>(null);
  const [copied, setCopied] = useState("");
  // Fields changed since the API was last asked: its refusal of their old value is stale.
  const [unsent, setUnsent] = useState<ReadonlySet<AddField>>(new Set());
  const edit = (field: AddField) => setUnsent((seen) => new Set(seen).add(field));
  const field = useRef<HTMLInputElement>(null);
  const nameId = useId();
  const originsId = useId();
  const create = useMutation({
    // The mutation's result is kept by the query client for a while: the secret is taken out
    // of it here, so that only this component's state ever holds it.
    mutationFn: async () => {
      const { secret, ...listed } = await embedKeysApi.create({ name: name.trim(), origins: parseOrigins(origins) });
      setShown({ secret, name: listed.name, id: listed.id });
      return listed;
    },
    onMutate: () => {
      setCopied("");
      setUnsent(new Set());
    },
    onSuccess: () => {
      setName("");
      setOrigins("");
      refresh();
    },
  });
  const submit = (e: FormEvent) => {
    e.preventDefault();
    create.mutate();
  };
  const copy = async () => {
    if (!shown) return;
    try {
      await navigator.clipboard.writeText(shown.secret);
      setCopied("Copied");
    } catch {
      // No clipboard (an insecure page, a refused permission): the field is selected instead.
      field.current?.focus();
      field.current?.select();
      setCopied("Press Ctrl+C to copy");
    }
  };
  const refusal = create.error instanceof ApiError ? create.error.message : "";
  const at = ADD_FIELD[refusal];
  const refusedAt = (f: AddField) => at === f && !unsent.has(f);
  const errorOf = (f: AddField, fieldId: string) =>
    refusedAt(f) ? (
      <p id={`${fieldId}-error`} role="alert" className="text-sm text-red-700 dark:text-red-400">
        {embedErrorText(create.error)}
      </p>
    ) : null;
  const invalid = (f: AddField, fieldId: string) => ({
    "aria-invalid": refusedAt(f) || undefined,
    "aria-describedby": refusedAt(f) ? `${fieldId}-error` : undefined,
  });

  return (
    <section aria-labelledby="add-embed-key-heading" className={`${panelClass} space-y-3`}>
      <h2 id="add-embed-key-heading" className="font-semibold">
        Add an embed key
      </h2>
      {shown ? (
        <div role="group" aria-label={`New embed key ${shown.name}`} className="space-y-2 rounded border border-amber-400 p-3 text-sm">
          <div className="flex flex-wrap items-end gap-2">
            <label className="flex min-w-0 flex-1 basis-64 flex-col gap-1">
              Secret of {shown.name}
              <input
                ref={field}
                readOnly
                className={`${inputClass} font-mono text-xs`}
                value={shown.secret}
                autoComplete="off"
                spellCheck={false}
                onFocus={(e) => e.currentTarget.select()}
              />
            </label>
            <button type="button" autoFocus className={buttonClass} onClick={() => void copy()}>
              Copy
            </button>
          </div>
          <p className="font-medium">
            This secret is shown only now. It will not be shown again: copy it and keep it on your server, where secrets are kept. It never
            belongs in a page or a browser.
          </p>
          <p className={mutedClass}>
            The key&apos;s id, for the token&apos;s <code>kid</code>: <code className="text-xs">{shown.id}</code>
          </p>
          <p role="status" aria-live="polite" className={copied ? "" : "sr-only"}>
            {copied}
          </p>
          <button
            type="button"
            className={linkButtonClass}
            onClick={() => {
              setShown(null);
              setCopied("");
            }}
          >
            Done
          </button>
        </div>
      ) : (
        <form aria-labelledby="add-embed-key-heading" onSubmit={submit} className="space-y-3 text-sm">
          <div className="flex min-w-0 flex-col gap-1">
            <label htmlFor={nameId}>Name</label>
            <input
              id={nameId}
              required
              maxLength={100}
              className={`${inputClass} min-w-0`}
              placeholder="operations portal"
              value={name}
              {...invalid("name", nameId)}
              onChange={(e) => {
                setName(e.target.value);
                edit("name");
              }}
            />
            {errorOf("name", nameId)}
          </div>
          <div className="flex min-w-0 flex-col gap-1">
            <label htmlFor={originsId}>Origins that may frame the charts, one a line</label>
            <textarea
              id={originsId}
              required
              rows={3}
              className={`${inputClass} font-mono text-xs`}
              placeholder="https://portal.example.com"
              spellCheck={false}
              value={origins}
              {...invalid("origins", originsId)}
              onChange={(e) => {
                setOrigins(e.target.value);
                edit("origins");
              }}
            />
            {errorOf("origins", originsId)}
          </div>
          <button type="submit" className={buttonClass} disabled={create.isPending}>
            Add key
          </button>
          {!at && <Refused error={create.error} prefix="Could not add the key" />}
        </form>
      )}
    </section>
  );
}

function HowToEmbed() {
  return (
    <section aria-labelledby="how-to-embed-heading" className={`${panelClass} space-y-3 text-sm`}>
      <h2 id="how-to-embed-heading" className="font-semibold">
        How to embed
      </h2>
      <ol className="list-decimal space-y-2 pl-5">
        <li>
          On your server, sign a JSON Web Token with HS256 and the key&apos;s secret. It lives at most an hour; a few minutes is enough,
          since the page asks for a new one each time it is loaded.
          <pre className={codeClass}>
            <code>{CLAIMS_EXAMPLE}</code>
          </pre>
        </li>
        <li>
          Put the token in the frame&apos;s address, in a page on one of the key&apos;s origins.
          <pre className={codeClass}>
            <code>{IFRAME_EXAMPLE}</code>
          </pre>
        </li>
      </ol>
      <p className={mutedClass}>
        <code>params</code> may be left out. <code>days</code> is 1 to 90; instead of it, <code>from</code> and <code>to</code> name a window
        of at most 366 days as RFC 3339 instants. <code>layer</code> is <code>raw</code> or <code>corrected</code>. Nothing in the
        frame&apos;s address other than the token changes what is shown, and a token that is changed, expired or signed with a revoked key
        shows nothing. A signing example is in the deployment guide, under &quot;Embedding a chart&quot;.
      </p>
    </section>
  );
}
