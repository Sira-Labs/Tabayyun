import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useId, useRef, useState, type FormEvent } from "react";
import { ApiError, api } from "../../api";
import {
  DEFAULT_TOKEN_DAYS,
  TOKEN_ROLES,
  apiTokenErrorText,
  apiTokenKeys,
  apiTokensApi,
  tokenLabel,
  type ApiToken,
  type ServiceAccount,
  type TokenRole,
} from "../../apiTokens";
import { buttonClass } from "../../components/Brand";
import { NotLicensed, useNotLicensed } from "../../components/Licence";
import { formatLocalTime } from "../../format";
import { atLeast, useWorkspaceRole } from "../../hooks/useWorkspaceRole";
import { featureNotLicensed } from "../../licence";
import { currentWorkspaceId, resolveWorkspace } from "../../workspace";
import { RoleSelect, dangerButtonClass, dialogs, inputClass, linkButtonClass, panelClass, selectClass } from "./ui";

const mutedClass = "text-slate-600 dark:text-slate-400";
const badgeClass = "rounded px-2 py-0.5 text-xs font-medium";
const STATE_CLASS: Record<ApiToken["state"], string> = {
  active: "bg-emerald-700 text-white",
  expired: "bg-slate-200 text-slate-900 dark:bg-slate-700 dark:text-slate-100",
  revoked: "bg-slate-200 text-slate-900 dark:bg-slate-700 dark:text-slate-100",
};

function Refused({ error, prefix }: { error: unknown; prefix: string }) {
  if (!error) return null;
  return (
    <p role="alert" className="text-sm text-red-700 dark:text-red-400">
      {prefix}: {apiTokenErrorText(error)}
    </p>
  );
}

function useRefreshAccounts() {
  const queryClient = useQueryClient();
  return () => void queryClient.invalidateQueries({ queryKey: apiTokenKeys.accounts });
}

/** The admin area's "API tokens" (spec 087): the current workspace's service accounts and
 * their tokens. Its admins add, disable and delete accounts, issue tokens and revoke them.
 * A token is shown once, when it is issued. */
export function ApiTokens() {
  const role = useWorkspaceRole();
  const canManage = atLeast(role, "admin");
  const workspaces = useQuery({ queryKey: ["workspaces"], queryFn: api.listWorkspaces, staleTime: 60_000 });
  const workspace = workspaces.data ? resolveWorkspace(workspaces.data, currentWorkspaceId()) : null;
  const accounts = useQuery({ queryKey: apiTokenKeys.accounts, queryFn: apiTokensApi.accounts, enabled: canManage });
  const items = accounts.data?.items ?? [];
  // Not part of the licence (spec 095): accounts and tokens are still listed and can be
  // deleted or revoked; nothing else is offered, as the api would refuse it.
  const notLicensed = useNotLicensed("api_tokens") ?? featureNotLicensed(accounts.error);

  return (
    <div className="space-y-4">
      <section aria-labelledby="api-tokens-heading" className={`${panelClass} space-y-3`}>
        <h2 id="api-tokens-heading" className="font-semibold">
          API tokens{workspace ? ` of ${workspace.name}` : ""}
        </h2>
        <p className={`text-sm ${mutedClass}`}>
          A program uses the API with a token of a service account: it acts as that account, in this workspace only, as a viewer or an
          editor, until the token expires or is revoked. It is sent as the header Authorization: Bearer followed by the token. A token never
          administers anything: members, sources, shares, publish targets and tokens themselves stay with people.
        </p>
        {role !== null && !canManage && <p className={`text-sm ${mutedClass}`}>Only admins of this workspace manage its API tokens.</p>}
        {notLicensed && <NotLicensed feature={notLicensed} />}
        {!featureNotLicensed(accounts.error) && <Refused error={accounts.error} prefix="Could not load the service accounts" />}
        {canManage &&
          (accounts.isPending ? (
            <p className={`text-sm ${mutedClass}`}>Loading…</p>
          ) : items.length === 0 ? (
            !accounts.error && !notLicensed && <p className={`text-sm ${mutedClass}`}>No service accounts yet.</p>
          ) : (
            <ul aria-label="Service accounts" className="space-y-4">
              {items.map((account) => (
                <AccountRow key={account.id} account={account} locked={notLicensed !== null} />
              ))}
            </ul>
          ))}
      </section>
      {canManage && !notLicensed && <AddAccount />}
    </div>
  );
}

/** `locked`: the feature is not part of the licence, so an account can only be deleted and
 * its tokens revoked. */
function AccountRow({ account, locked = false }: { account: ServiceAccount; locked?: boolean }) {
  const refresh = useRefreshAccounts();
  const setRole = useMutation({ mutationFn: (role: TokenRole) => apiTokensApi.updateAccount(account.id, { role }), onSuccess: refresh });
  const toggle = useMutation({ mutationFn: () => apiTokensApi.updateAccount(account.id, { disabled: !account.disabled }), onSuccess: refresh });
  const remove = useMutation({ mutationFn: () => apiTokensApi.deleteAccount(account.id), onSuccess: refresh });
  const confirmDelete = () => {
    const question = `Delete the service account "${account.name}"? Its tokens stop working at once and cannot be brought back; what it created stays.`;
    if (dialogs.confirm(question)) remove.mutate();
  };
  return (
    <li aria-label={account.name} className="space-y-2 rounded border border-slate-200 p-3 text-sm dark:border-slate-800">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="flex min-w-0 flex-wrap items-center gap-2">
          <span className="font-medium break-words">{account.name}</span>
          <span className={`${badgeClass} ${account.disabled ? STATE_CLASS.revoked : STATE_CLASS.active}`}>
            {account.disabled ? "disabled" : "enabled"}
          </span>
        </span>
        <span className="flex flex-wrap items-center gap-1">
          {!locked && (
            <>
              <RoleSelect
                label={`Role of ${account.name}`}
                value={account.role}
                roles={TOKEN_ROLES}
                disabled={setRole.isPending}
                onChange={(role) => setRole.mutate(role)}
              />
              <button type="button" className={linkButtonClass} disabled={toggle.isPending} onClick={() => toggle.mutate()}>
                {account.disabled ? "Enable" : "Disable"}
              </button>
            </>
          )}
          <button type="button" className={dangerButtonClass} disabled={remove.isPending} onClick={confirmDelete}>
            Delete
          </button>
        </span>
      </div>
      {account.disabled && <p className={mutedClass}>Its tokens do not work while it is disabled.</p>}
      <Refused error={setRole.error} prefix="Could not change the role" />
      <Refused error={toggle.error} prefix="Could not change the account" />
      <Refused error={remove.error} prefix="Could not delete the account" />
      <Tokens account={account} locked={locked} />
    </li>
  );
}

function Tokens({ account, locked }: { account: ServiceAccount; locked: boolean }) {
  const queryClient = useQueryClient();
  const tokens = useQuery({ queryKey: apiTokenKeys.tokens(account.id), queryFn: () => apiTokensApi.tokens(account.id) });
  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: apiTokenKeys.accounts });
  };
  const revoke = useMutation({ mutationFn: (tokenId: string) => apiTokensApi.revoke(tokenId), onSuccess: refresh });
  const confirmRevoke = (token: ApiToken) => {
    const question = `Revoke the token "${token.name}" (${tokenLabel(token)})? Whatever uses it is refused from its next request.`;
    if (dialogs.confirm(question)) revoke.mutate(token.id);
  };
  const items = tokens.data?.items ?? [];
  return (
    <div className="space-y-2">
      <Refused error={tokens.error} prefix="Could not load the tokens" />
      <Refused error={revoke.error} prefix="Could not revoke the token" />
      {tokens.isSuccess && items.length === 0 && !locked && <p className={mutedClass}>No tokens yet.</p>}
      {items.length > 0 && (
        <ul aria-label={`Tokens of ${account.name}`} className="divide-y divide-slate-200 dark:divide-slate-800">
          {items.map((token) => (
            <li key={token.id} aria-label={token.name} className="flex flex-wrap items-center justify-between gap-2 py-2">
              <span className="flex min-w-0 flex-col gap-0.5">
                <span className="flex flex-wrap items-center gap-2">
                  <span className="font-medium break-words">{token.name}</span>
                  <code className="text-xs">{tokenLabel(token)}</code>
                  <span className={`${badgeClass} ${STATE_CLASS[token.state]}`}>{token.state}</span>
                </span>
                <span className={mutedClass}>
                  {token.role} · {token.state === "expired" ? "expired" : "expires"} {formatLocalTime(token.expires_at)} ·{" "}
                  {token.last_used_at ? `last used ${formatLocalTime(token.last_used_at)}` : "never used"}
                </span>
              </span>
              {token.state !== "revoked" && (
                <button type="button" className={dangerButtonClass} disabled={revoke.isPending} onClick={() => confirmRevoke(token)}>
                  Revoke
                </button>
              )}
            </li>
          ))}
        </ul>
      )}
      {!locked && <IssueToken account={account} />}
    </div>
  );
}

type IssueField = "name" | "role" | "days";
const ISSUE_FIELD: Record<string, IssueField> = { invalid_name: "name", role_above_account: "role", invalid_role: "role", invalid_expiry: "days" };

function IssueToken({ account }: { account: ServiceAccount }) {
  const queryClient = useQueryClient();
  const [name, setName] = useState("");
  // A token starts with its account's role; a lower one is chosen here.
  const [role, setRole] = useState<TokenRole | "">("");
  const [days, setDays] = useState(String(DEFAULT_TOKEN_DAYS));
  // The token, once: held here and nowhere else, and gone when this is closed or unmounted.
  const [shown, setShown] = useState<{ token: string; name: string } | null>(null);
  const [copied, setCopied] = useState("");
  // Fields changed since the API was last asked: its refusal of their old value is stale.
  const [unsent, setUnsent] = useState<ReadonlySet<IssueField>>(new Set());
  const edit = (field: IssueField) => setUnsent((seen) => new Set(seen).add(field));
  const field = useRef<HTMLInputElement>(null);
  const nameId = useId();
  const roleId = useId();
  const daysId = useId();
  const issue = useMutation({
    // The mutation's result is kept by the query client for a while: the token is taken out
    // of it here, so that only this component's state ever holds it.
    mutationFn: async () => {
      const wanted = Number(days);
      const { token, ...listed } = await apiTokensApi.issue(account.id, {
        name: name.trim(),
        ...(role ? { role } : {}),
        ...(days.trim() ? { expires_in_days: wanted } : {}),
      });
      setShown({ token, name: listed.name });
      return listed;
    },
    onMutate: () => {
      setCopied("");
      setUnsent(new Set());
    },
    onSuccess: () => {
      setName("");
      void queryClient.invalidateQueries({ queryKey: apiTokenKeys.accounts });
    },
  });
  const submit = (e: FormEvent) => {
    e.preventDefault();
    issue.mutate();
  };
  const copy = async () => {
    if (!shown) return;
    try {
      await navigator.clipboard.writeText(shown.token);
      setCopied("Copied");
    } catch {
      // No clipboard (an insecure page, a refused permission): the field is selected instead.
      field.current?.focus();
      field.current?.select();
      setCopied("Press Ctrl+C to copy");
    }
  };
  const refusal = issue.error instanceof ApiError ? issue.error.message : "";
  const at = ISSUE_FIELD[refusal];
  const refusedAt = (f: IssueField) => at === f && !unsent.has(f);
  const errorOf = (f: IssueField, fieldId: string) =>
    refusedAt(f) ? (
      <p id={`${fieldId}-error`} role="alert" className="text-sm text-red-700 dark:text-red-400">
        {apiTokenErrorText(issue.error)}
      </p>
    ) : null;
  const invalid = (f: IssueField, fieldId: string) => ({
    "aria-invalid": refusedAt(f) || undefined,
    "aria-describedby": refusedAt(f) ? `${fieldId}-error` : undefined,
  });

  if (shown) {
    return (
      <div role="group" aria-label={`New token of ${account.name}`} className="space-y-2 rounded border border-amber-400 p-3">
        <div className="flex flex-wrap items-end gap-2">
          <label className="flex min-w-0 flex-1 basis-64 flex-col gap-1">
            Token {shown.name}
            <input
              ref={field}
              readOnly
              className={`${inputClass} font-mono text-xs`}
              value={shown.token}
              autoComplete="off"
              spellCheck={false}
              onFocus={(e) => e.currentTarget.select()}
            />
          </label>
          <button type="button" autoFocus className={buttonClass} onClick={() => void copy()}>
            Copy
          </button>
        </div>
        <p className="font-medium">This token is shown only now. It will not be shown again: copy it and keep it where secrets are kept.</p>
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
    );
  }
  return (
    <form aria-label={`Issue a token for ${account.name}`} onSubmit={submit} className="flex flex-wrap items-end gap-3">
      <div className="flex min-w-0 flex-col gap-1">
        <label htmlFor={nameId}>Token name</label>
        <input
          id={nameId}
          required
          maxLength={100}
          className={`${inputClass} min-w-0`}
          placeholder="nightly export"
          value={name}
          {...invalid("name", nameId)}
          onChange={(e) => {
            setName(e.target.value);
            edit("name");
          }}
        />
        {errorOf("name", nameId)}
      </div>
      {/* The label does not wrap the menu: its name would then include the chosen option. */}
      <div className="flex min-w-0 flex-col gap-1">
        <label htmlFor={roleId}>Token role</label>
        <select
          id={roleId}
          className={`${selectClass} min-h-11 min-w-0`}
          value={role}
          {...invalid("role", roleId)}
          onChange={(e) => {
            setRole(e.target.value as TokenRole | "");
            edit("role");
          }}
        >
          <option value="">as the account ({account.role})</option>
          {TOKEN_ROLES.map((r) => (
            <option key={r} value={r}>
              {r}
            </option>
          ))}
        </select>
        {errorOf("role", roleId)}
      </div>
      <div className="flex min-w-0 flex-col gap-1">
        <label htmlFor={daysId}>Expires after (days)</label>
        <input
          id={daysId}
          type="number"
          required
          min={1}
          step={1}
          inputMode="numeric"
          className={`${inputClass} w-28`}
          value={days}
          {...invalid("days", daysId)}
          onChange={(e) => {
            setDays(e.target.value);
            edit("days");
          }}
        />
        {errorOf("days", daysId)}
      </div>
      <button type="submit" className={buttonClass} disabled={issue.isPending || account.disabled}>
        Issue token
      </button>
      {!at && <Refused error={issue.error} prefix="Could not issue the token" />}
    </form>
  );
}

function AddAccount() {
  const refresh = useRefreshAccounts();
  const [name, setName] = useState("");
  const [role, setRole] = useState<TokenRole>("viewer");
  const [added, setAdded] = useState("");
  // The name changed since the API was last asked: its refusal of the old one is stale.
  const [nameUnsent, setNameUnsent] = useState(false);
  const nameId = useId();
  const roleId = useId();
  const create = useMutation({
    mutationFn: () => apiTokensApi.createAccount({ name: name.trim(), role }),
    onMutate: () => {
      setAdded("");
      setNameUnsent(false);
    },
    onSuccess: (made) => {
      setAdded(`Added ${made.name}.`);
      setName("");
      refresh();
    },
  });
  const submit = (e: FormEvent) => {
    e.preventDefault();
    create.mutate();
  };
  const refusal = create.error instanceof ApiError ? create.error.message : "";
  const ofName = refusal === "name_taken" || refusal === "invalid_name";
  const nameRefused = ofName && !nameUnsent;
  return (
    <section aria-labelledby="add-account-heading" className={`${panelClass} space-y-3`}>
      <h2 id="add-account-heading" className="font-semibold">
        Add a service account
      </h2>
      <form aria-labelledby="add-account-heading" onSubmit={submit} className="flex flex-wrap items-end gap-3">
        <div className="flex min-w-0 flex-col gap-1 text-sm">
          <label htmlFor={nameId}>Name</label>
          <input
            id={nameId}
            required
            maxLength={100}
            className={`${inputClass} min-w-0`}
            placeholder="nightly export job"
            aria-invalid={nameRefused || undefined}
            aria-describedby={nameRefused ? `${nameId}-error` : undefined}
            value={name}
            onChange={(e) => {
              setName(e.target.value);
              setNameUnsent(true);
            }}
          />
          {nameRefused && (
            <p id={`${nameId}-error`} role="alert" className="text-sm text-red-700 dark:text-red-400">
              {apiTokenErrorText(create.error)}
            </p>
          )}
        </div>
        <div className="flex min-w-0 flex-col gap-1 text-sm">
          <label htmlFor={roleId}>Role</label>
          <select id={roleId} className={`${selectClass} min-h-11 min-w-0`} value={role} onChange={(e) => setRole(e.target.value as TokenRole)}>
            {TOKEN_ROLES.map((r) => (
              <option key={r} value={r}>
                {r}
              </option>
            ))}
          </select>
        </div>
        <button type="submit" className={buttonClass} disabled={create.isPending}>
          Add account
        </button>
      </form>
      <p className={`text-sm ${mutedClass}`}>
        A viewer reads the workspace&apos;s data; an editor also uploads, runs suites and changes findings. An account&apos;s role is the most
        any of its tokens can do.
      </p>
      <p role="status" aria-live="polite" className={added ? "text-sm" : "sr-only"}>
        {added}
      </p>
      {!ofName && <Refused error={create.error} prefix="Could not add the account" />}
    </section>
  );
}
