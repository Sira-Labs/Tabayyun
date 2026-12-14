import { keepPreviousData, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useId, useRef, useState, type FormEvent, type KeyboardEvent, type ReactNode } from "react";
import { buttonClass } from "../../components/Brand";
import type { InboxSearch } from "../../findingsInbox";
import { formatLocalTime } from "../../format";
import { atLeast, useWorkspaceRole } from "../../hooks/useWorkspaceRole";
import type { OverviewSearch } from "../../overview";
import type { Range } from "../../seriesChart";
import {
  DEFAULT_LAST_DAYS,
  EXPIRY_CHOICES,
  EXPIRY_LABELS,
  LABEL_MAX,
  MAX_LAST_DAYS,
  PASSWORD_MAX,
  expiryOf,
  expiryWords,
  findingsFilterOf,
  notCarried,
  overviewScopeOf,
  passwordError,
  revokeQuestion,
  scopeText,
  shareErrorCode,
  shareErrorText,
  shareFailure,
  shareFieldError,
  shareHeading,
  sharesApi,
  sharesKeys,
  subjectWords,
  windowOfChoice,
  type ExpiryChoice,
  type NewShare,
  type ResourceType,
  type Share,
  type ShareLayer,
  type ShareScope,
  type WindowChoice,
} from "../../shares";
import { dangerButtonClass, dialogs, inputClass, linkButtonClass, selectClass } from "../admin/ui";
import { Dialog } from "../findings/Dialog";

const mutedClass = "text-slate-600 dark:text-slate-400";
const errorClass = "text-sm text-red-700 dark:text-red-400";
const fieldClass = "flex min-w-0 flex-col gap-1 text-sm";
/** How long the People search waits for the next key; tests shorten it. */
export const searchDelay = { ms: 250 };

/** What a page offers to share: itself, with the scope it has on screen. */
export type ShareTarget =
  | { type: "series"; seriesId: string; name: string; layer: ShareLayer; onScreen: Range | null }
  | { type: "findings"; search: InboxSearch }
  | { type: "overview"; search: OverviewSearch }
  | { type: "report"; reportId: string; name: string };

type Resource = { resource_type: ResourceType; resource_id?: string };

/** "Share" on a page (spec 041): admins of the workspace only; nobody else sees it. The
 * dialog is mounted, and reads anything, only once it is opened. */
export function ShareButton({ target }: { target: ShareTarget }) {
  const isAdmin = atLeast(useWorkspaceRole(), "admin");
  const [open, setOpen] = useState(false);
  if (!isAdmin) return null;
  return (
    <>
      <button type="button" className={buttonClass} aria-haspopup="dialog" onClick={() => setOpen(true)}>
        Share
      </button>
      {open && <ShareDialog target={target} onClose={() => setOpen(false)} />}
    </>
  );
}

/** The scope a target has with the chosen window; null while the choice is incomplete. */
function scopeOf(target: ShareTarget, choice: WindowChoice, daysText: string): ShareScope | null {
  if (target.type === "overview") return overviewScopeOf(target.search);
  // A report is shared whole: its scope has no key (spec 049).
  if (target.type === "report") return {};
  const chosen = windowOfChoice(choice, daysText, target.type === "series" ? target.onScreen : null);
  if (!chosen) return null;
  if (target.type === "series") return { layer: target.layer, window: chosen.window };
  return { filter: findingsFilterOf(target.search), window: chosen.window };
}

type TabId = "people" | "link";
const TABS: { id: TabId; label: string }[] = [
  { id: "people", label: "People" },
  { id: "link", label: "Link" },
];

/** The share dialog: what will be shown, in a sentence computed from the scope that will be
 * sent; People and Link; and the live shares of this resource with "Revoke". */
export function ShareDialog({ target, onClose }: { target: ShareTarget; onClose: () => void }) {
  const uid = useId();
  const queryClient = useQueryClient();
  const hasScreen = target.type === "series" && target.onScreen !== null;
  const [choice, setChoice] = useState<WindowChoice>(hasScreen ? "screen" : "days");
  const [daysText, setDaysText] = useState(String(DEFAULT_LAST_DAYS));
  const [scopeProblem, setScopeProblem] = useState<string | null>(null);
  const [tab, setTab] = useState<TabId>("people");

  const resource: Resource =
    target.type === "series"
      ? { resource_type: "series", resource_id: target.seriesId }
      : target.type === "report"
        ? { resource_type: "report", resource_id: target.reportId }
        : { resource_type: target.type };
  // A series and a findings list are shared for a time the dialog asks for; the overview and
  // a report have no such choice.
  const hasWindow = target.type === "series" || target.type === "findings";
  const scope = scopeOf(target, choice, daysText);
  const listQuery = { ...resource, state: "active" as const };
  const live = useQuery({ queryKey: sharesKeys.list(listQuery), queryFn: () => sharesApi.list(listQuery) });
  const changed = () => void queryClient.invalidateQueries({ queryKey: sharesKeys.all });
  const left = target.type === "findings" ? notCarried(target.search) : [];

  const pick = (next: WindowChoice) => {
    setChoice(next);
    setScopeProblem(null);
  };
  const onTabKey = (e: KeyboardEvent<HTMLDivElement>) => {
    const at = TABS.findIndex((t) => t.id === tab);
    const to =
      e.key === "ArrowRight" ? (at + 1) % TABS.length : e.key === "ArrowLeft" ? (at - 1 + TABS.length) % TABS.length : e.key === "Home" ? 0 : e.key === "End" ? TABS.length - 1 : -1;
    const next = TABS[to];
    if (!next) return;
    e.preventDefault();
    setTab(next.id);
    e.currentTarget.querySelector<HTMLElement>(`#${CSS.escape(`${uid}-tab-${next.id}`)}`)?.focus();
  };
  const body = (extra: Pick<NewShare, "subject" | "label" | "expires_at" | "password">): NewShare | null =>
    scope === null ? null : { ...resource, scope, ...extra };

  return (
    <Dialog wide title={shareHeading(resource.resource_type, target.type === "series" || target.type === "report" ? target.name : null)} onClose={onClose}>
      <div className="space-y-1">
        <p data-testid="share-sentence" className="[overflow-wrap:anywhere]">
          {scope ? scopeText(resource.resource_type, scope) : `Enter a number of days from 1 to ${MAX_LAST_DAYS}.`}
        </p>
        {left.length > 0 && <p className={`text-sm ${mutedClass}`}>Not part of the share: {left.join(", ")}.</p>}
        {target.type === "report" && (
          <p data-testid="share-report-note" className={`text-sm ${mutedClass}`}>
            The reader sees the report&apos;s name and window and every issue it keeps, also those made later. Not part of the share: the
            recipients, the schedule and what became of the emails.
          </p>
        )}
      </div>
      {hasWindow && (
        <fieldset className="space-y-1 text-sm">
          <legend className="font-medium">Time</legend>
          {target.type === "series" && (
            <label className="flex min-h-9 flex-wrap items-center gap-x-2">
              <input type="radio" name={`${uid}-window`} checked={choice === "screen"} disabled={!hasScreen} onChange={() => pick("screen")} />
              What is on screen
              {target.onScreen && (
                <span className={`basis-full pl-6 text-xs sm:basis-auto sm:pl-0 ${mutedClass}`}>
                  ({formatLocalTime(target.onScreen.from)} to {formatLocalTime(target.onScreen.to)})
                </span>
              )}
            </label>
          )}
          <div className="flex min-h-9 flex-wrap items-center gap-2">
            <label className="flex items-center gap-2">
              <input type="radio" name={`${uid}-window`} checked={choice === "days"} onChange={() => pick("days")} />
              The last
            </label>
            <input
              type="number"
              inputMode="numeric"
              min={1}
              max={MAX_LAST_DAYS}
              aria-label="Number of days"
              aria-invalid={choice === "days" && scope === null ? true : undefined}
              className={`${inputClass} min-h-9 w-24`}
              value={daysText}
              onChange={(e) => {
                setDaysText(e.target.value);
                pick("days");
              }}
            />
            <span>days before it is read</span>
          </div>
          <label className="flex min-h-9 items-center gap-2">
            <input type="radio" name={`${uid}-window`} checked={choice === "all"} onChange={() => pick("all")} />
            Everything
          </label>
          {scopeProblem && (
            <p role="alert" className={errorClass}>
              {scopeProblem}
            </p>
          )}
        </fieldset>
      )}
      {!hasWindow && scopeProblem && (
        <p role="alert" className={errorClass}>
          {scopeProblem}
        </p>
      )}

      <div role="tablist" aria-label="Share with" onKeyDown={onTabKey} className="flex gap-1 border-b border-slate-200 dark:border-slate-700">
        {TABS.map((t) => (
          <button
            key={t.id}
            type="button"
            role="tab"
            id={`${uid}-tab-${t.id}`}
            aria-selected={tab === t.id}
            aria-controls={`${uid}-panel-${t.id}`}
            tabIndex={tab === t.id ? 0 : -1}
            onClick={() => setTab(t.id)}
            className={`-mb-px min-h-11 rounded-t border-b-2 px-4 text-sm font-medium focus-visible:outline-2 focus-visible:outline-sky-600 ${
              tab === t.id
                ? "border-sky-700 text-slate-900 dark:border-sky-400 dark:text-white"
                : "border-transparent text-slate-600 hover:bg-slate-100 dark:text-slate-400 dark:hover:bg-slate-800"
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>
      {/* Both panels stay mounted: a link that was just made is not lost to a change of tab. */}
      <TabPanel uid={uid} id="people" current={tab}>
        <PeopleTab body={body} ready={scope !== null} onChanged={changed} onScopeProblem={setScopeProblem} />
      </TabPanel>
      <TabPanel uid={uid} id="link" current={tab}>
        <LinkTab body={body} ready={scope !== null} onChanged={changed} onScopeProblem={setScopeProblem} />
      </TabPanel>

      <LiveShares shares={live.data?.items ?? []} more={!!live.data?.next} loading={live.isPending} error={live.error} onChanged={changed} />
      <div className="flex justify-end">
        <button type="button" className={buttonClass} onClick={onClose}>
          Close
        </button>
      </div>
    </Dialog>
  );
}

function TabPanel({ uid, id, current, children }: { uid: string; id: TabId; current: TabId; children: ReactNode }) {
  return (
    <div role="tabpanel" id={`${uid}-panel-${id}`} aria-labelledby={`${uid}-tab-${id}`} hidden={current !== id} className="space-y-3">
      {children}
    </div>
  );
}

type TabProps = {
  /** The request body with the dialog's resource and scope; null while the scope is incomplete. */
  body: (extra: Pick<NewShare, "subject" | "label" | "expires_at" | "password">) => NewShare | null;
  ready: boolean;
  onChanged: () => void;
  onScopeProblem: (message: string | null) => void;
};

/** The expiry menu with its date and time, and what is wrong with it. */
function ExpiryField({
  kind,
  choice,
  at,
  problem,
  onChoice,
  onAt,
}: {
  kind: "link" | "grant";
  choice: ExpiryChoice;
  at: string;
  problem: string | null;
  onChoice: (choice: ExpiryChoice) => void;
  onAt: (at: string) => void;
}) {
  const id = useId();
  return (
    <div className="flex flex-wrap items-end gap-3">
      <div className={fieldClass}>
        <label htmlFor={id}>Expires</label>
        <select
          id={id}
          className={`${selectClass} min-h-11`}
          value={choice}
          aria-invalid={problem ? true : undefined}
          aria-describedby={problem ? `${id}-problem` : undefined}
          onChange={(e) => onChoice(e.target.value as ExpiryChoice)}
        >
          {EXPIRY_CHOICES[kind].choices.map((c) => (
            <option key={c} value={c}>
              {EXPIRY_LABELS[c]}
            </option>
          ))}
        </select>
      </div>
      {choice === "custom" && (
        <label className={fieldClass}>
          Date and time
          <input type="datetime-local" className={`${inputClass} min-w-0`} value={at} onChange={(e) => onAt(e.target.value)} />
        </label>
      )}
      {problem && (
        <p id={`${id}-problem`} role="alert" className={`basis-full ${errorClass}`}>
          {problem}
        </p>
      )}
    </div>
  );
}

type Picked = { type: "user" | "team"; id: string; name: string };

/** People: find a user or a team of the org, pick one, share. A grant can only be viewed. */
function PeopleTab({ body, ready, onChanged, onScopeProblem }: TabProps) {
  const uid = useId();
  const search = useRef<HTMLInputElement>(null);
  const [text, setText] = useState("");
  const [q, setQ] = useState("");
  const [picked, setPicked] = useState<Picked | null>(null);
  const [expiry, setExpiry] = useState<ExpiryChoice>(EXPIRY_CHOICES.grant.initial);
  const [at, setAt] = useState("");
  const [note, setNote] = useState("");
  const [expiryProblem, setExpiryProblem] = useState<string | null>(null);
  const [done, setDone] = useState("");

  // The search follows the field after a quarter of a second of quiet, from the first character.
  useEffect(() => {
    const timer = setTimeout(() => setQ(text.trim()), searchDelay.ms);
    return () => clearTimeout(timer);
  }, [text]);
  const subjects = useQuery({
    queryKey: sharesKeys.subjects(q),
    queryFn: () => sharesApi.subjects(q),
    enabled: q !== "",
    placeholderData: keepPreviousData,
  });

  const share = useMutation({
    mutationFn: ({ request }: { request: NewShare; name: string }) => sharesApi.create(request),
    onMutate: () => {
      setDone("");
      setExpiryProblem(null);
      onScopeProblem(null);
    },
    onSuccess: (_made, { name }) => {
      setDone(`Shared with ${name}.`);
      setPicked(null);
      setNote("");
      onChanged();
      search.current?.focus();
    },
    onError: (error) => {
      const code = shareErrorCode(error);
      const field = shareFieldError(error);
      if (code === "unknown_subject") setPicked(null);
      if (code === "invalid_expiry") setExpiryProblem(field?.message ?? shareErrorText(code));
      if (code === "invalid_scope") onScopeProblem(field?.message ?? shareErrorText(code));
    },
  });
  const failure = shareErrorCode(share.error);
  const atField = failure === "invalid_expiry" || failure === "invalid_scope";

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (!picked) return;
    const until = expiryOf(expiry, at);
    if (until.error) return setExpiryProblem(until.error);
    const request = body({
      subject: { type: picked.type, id: picked.id },
      ...(note.trim() ? { label: note.trim() } : {}),
      ...(until.iso ? { expires_at: until.iso } : {}),
    });
    if (request) share.mutate({ request, name: picked.name });
  };
  const users = q === "" ? [] : (subjects.data?.users ?? []);
  const teams = q === "" ? [] : (subjects.data?.teams ?? []);
  const option = (type: Picked["type"], id: string, name: string, detail?: string) => (
    <li key={id}>
      <label className="flex min-h-9 items-center gap-2">
        <input
          type="radio"
          name={`${uid}-subject`}
          checked={picked?.type === type && picked.id === id}
          onChange={() => {
            setPicked({ type, id, name });
            setDone("");
          }}
        />
        <span className="min-w-0 [overflow-wrap:anywhere]">
          {name}
          {detail && <span className={`ml-2 text-xs ${mutedClass}`}>{detail}</span>}
        </span>
      </label>
    </li>
  );

  return (
    <form onSubmit={submit} aria-label="Share with a person or a team" className="space-y-3">
      <label className={fieldClass}>
        Find a person or a team
        <input
          ref={search}
          type="search"
          autoComplete="off"
          maxLength={100}
          placeholder="Name or email"
          className={inputClass}
          value={text}
          onChange={(e) => setText(e.target.value)}
        />
      </label>
      {subjects.error ? (
        <p role="alert" className={errorClass}>
          Could not search: {shareFailure(subjects.error)}
        </p>
      ) : null}
      <div aria-busy={subjects.isFetching} className="max-h-56 space-y-2 overflow-y-auto text-sm">
        {q !== "" && subjects.isSuccess && users.length === 0 && teams.length === 0 && <p className={mutedClass}>Nobody and no team matches.</p>}
        {users.length > 0 && (
          <fieldset>
            <legend className="font-medium">People</legend>
            <ul>{users.map((u) => option("user", u.id, u.name, u.email))}</ul>
          </fieldset>
        )}
        {teams.length > 0 && (
          <fieldset>
            <legend className="font-medium">Teams</legend>
            <ul>{teams.map((t) => option("team", t.id, t.name))}</ul>
          </fieldset>
        )}
      </div>
      <p className="text-sm">
        {picked ? (
          <>
            <span className="font-medium [overflow-wrap:anywhere]">{picked.name}</span> can view.
          </>
        ) : (
          <span className={mutedClass}>Whoever you pick can view; a share cannot change anything.</span>
        )}
      </p>
      <div className="grid gap-3 sm:grid-cols-2">
      <ExpiryField
        kind="grant"
        choice={expiry}
        at={at}
        problem={expiryProblem}
        onChoice={(c) => {
          setExpiry(c);
          setExpiryProblem(null);
        }}
        onAt={(value) => {
          setAt(value);
          setExpiryProblem(null);
        }}
      />
      <label className={fieldClass}>
        Note (optional)
        <input className={inputClass} maxLength={LABEL_MAX} value={note} onChange={(e) => setNote(e.target.value)} />
      </label>
      </div>
      <button type="submit" className={buttonClass} disabled={!picked || !ready || share.isPending}>
        {picked ? `Share with ${picked.name}` : "Share"}
      </button>
      {share.error && !atField ? (
        <p role="alert" className={errorClass}>
          {shareFailure(share.error, share.variables?.name)}
        </p>
      ) : null}
      <p role="status" aria-live="polite" className={done ? "text-sm" : "sr-only"}>
        {done}
      </p>
    </form>
  );
}

/** Link: an expiry, an optional password and note; the new link's URL is shown once, here. */
function LinkTab({ body, ready, onChanged, onScopeProblem }: TabProps) {
  const uid = useId();
  const field = useRef<HTMLInputElement>(null);
  const refusal = useRef<HTMLParagraphElement>(null);
  const [expiry, setExpiry] = useState<ExpiryChoice>(EXPIRY_CHOICES.link.initial);
  const [at, setAt] = useState("");
  const [password, setPassword] = useState("");
  const [visible, setVisible] = useState(false);
  const [note, setNote] = useState("");
  const [expiryProblem, setExpiryProblem] = useState<string | null>(null);
  const [passwordProblem, setPasswordProblem] = useState<string | null>(null);
  // The link's URL, with its token: in this state only. Closing the dialog, "Create another"
  // or leaving the page drops it, and nothing can show it again.
  const [url, setUrl] = useState<string | null>(null);
  // What the link made shows, from the answer to its creation: the sentence above follows
  // the form and may have moved on.
  const [madeText, setMadeText] = useState("");
  const [copied, setCopied] = useState("");
  const [again, setAgain] = useState(false);
  const [unavailable, setUnavailable] = useState<string | null>(null);

  const create = useMutation({
    mutationFn: (request: NewShare) => sharesApi.create(request),
    onMutate: () => {
      setExpiryProblem(null);
      setPasswordProblem(null);
      onScopeProblem(null);
    },
    onSuccess: (made) => {
      setCopied("");
      setPassword("");
      setVisible(false);
      setNote("");
      if (made.token) {
        setUrl(`${window.location.origin}/share/${made.token}`);
        setMadeText(scopeText(made.resource_type, made.scope));
      }
      onChanged();
    },
    onError: (error) => {
      const code = shareErrorCode(error);
      const at = shareFieldError(error);
      if (code === "links_disabled" || code === "links_unavailable") {
        setUnavailable(shareErrorText(code));
        refusal.current?.focus();
      }
      if (code === "invalid_expiry") setExpiryProblem(at?.message ?? shareErrorText(code));
      if (code === "invalid_password") setPasswordProblem(at?.message ?? shareErrorText(code));
      if (code === "invalid_scope") onScopeProblem(at?.message ?? shareErrorText(code));
    },
  });
  const failure = shareErrorCode(create.error);
  const shownElsewhere = ["links_disabled", "links_unavailable", "invalid_expiry", "invalid_password", "invalid_scope"].includes(failure ?? "");

  const submit = (e: FormEvent) => {
    e.preventDefault();
    const until = expiryOf(expiry, at);
    if (until.error) return setExpiryProblem(until.error);
    const weak = passwordError(password);
    if (weak) return setPasswordProblem(weak);
    const request = body({
      subject: { type: "link" },
      ...(note.trim() ? { label: note.trim() } : {}),
      ...(until.iso ? { expires_at: until.iso } : {}),
      ...(password ? { password } : {}),
    });
    if (request) create.mutate(request);
  };
  const copy = async () => {
    if (!url) return;
    try {
      await navigator.clipboard.writeText(url);
      setCopied("Copied");
    } catch {
      // No clipboard (an insecure page, a refused permission): the field is selected instead.
      field.current?.focus();
      field.current?.select();
      setCopied("Press Ctrl+C to copy");
    }
  };

  if (url) {
    return (
      <div className="space-y-3">
        <div className="flex flex-wrap items-end gap-2">
          <label className={`${fieldClass} flex-1 basis-64`}>
            Link
            <input ref={field} readOnly className={`${inputClass} font-mono text-xs`} value={url} onFocus={(e) => e.currentTarget.select()} />
          </label>
          <button type="button" autoFocus className={buttonClass} onClick={() => void copy()}>
            Copy
          </button>
        </div>
        <p data-testid="share-made" className="text-sm [overflow-wrap:anywhere]">
          This link shows: {madeText}
        </p>
        <p className="text-sm font-medium">This link is shown only now.</p>
        <p role="status" aria-live="polite" className={copied ? "text-sm" : "sr-only"}>
          {copied}
        </p>
        <button
          type="button"
          className={linkButtonClass}
          onClick={() => {
            setUrl(null);
            setMadeText("");
            setCopied("");
            setAgain(true);
          }}
        >
          Create another
        </button>
      </div>
    );
  }
  return (
    <>
      {/* Always there, so that it can take the focus the moment links turn out to be off. */}
      <p ref={refusal} tabIndex={-1} role={unavailable ? "alert" : undefined} className={unavailable ? "text-sm outline-none" : "sr-only"}>
        {unavailable}
      </p>
      {!unavailable && (
        <form onSubmit={submit} aria-label="Share by link" className="space-y-3">
          <p className={`text-sm ${mutedClass}`}>Whoever has the link can view, without an account, until it expires or is revoked.</p>
          <ExpiryField
            kind="link"
            choice={expiry}
            at={at}
            problem={expiryProblem}
            onChoice={(c) => {
              setExpiry(c);
              setExpiryProblem(null);
            }}
            onAt={(value) => {
              setAt(value);
              setExpiryProblem(null);
            }}
          />
          <div className={fieldClass}>
            <label htmlFor={`${uid}-password`}>Password (optional)</label>
            <div className="flex flex-wrap items-center gap-2">
              <input
                id={`${uid}-password`}
                type={visible ? "text" : "password"}
                autoComplete="new-password"
                autoFocus={again}
                maxLength={PASSWORD_MAX}
                aria-invalid={passwordProblem ? true : undefined}
                aria-describedby={`${uid}-password-hint`}
                className={`${inputClass} min-w-0 flex-1`}
                value={password}
                onChange={(e) => {
                  setPassword(e.target.value);
                  setPasswordProblem(null);
                }}
              />
              <button type="button" className={linkButtonClass} aria-pressed={visible} onClick={() => setVisible((v) => !v)}>
                {visible ? "Hide password" : "Show password"}
              </button>
            </div>
            <p id={`${uid}-password-hint`} className={passwordProblem ? errorClass : `text-xs ${mutedClass}`} role={passwordProblem ? "alert" : undefined}>
              {passwordProblem ?? "8 to 200 characters. Send it another way than the link."}
            </p>
          </div>
          <label className={fieldClass}>
            Note (optional)
            <input className={inputClass} maxLength={LABEL_MAX} value={note} onChange={(e) => setNote(e.target.value)} />
          </label>
          <button type="submit" className={buttonClass} disabled={!ready || create.isPending}>
            Create link
          </button>
          {create.error && !shownElsewhere ? (
            <p role="alert" className={errorClass}>
              {shareFailure(create.error)}
            </p>
          ) : null}
        </form>
      )}
    </>
  );
}

/** The live shares of the resource, each with "Revoke". */
function LiveShares({ shares, more, loading, error, onChanged }: { shares: Share[]; more: boolean; loading: boolean; error: unknown; onChanged: () => void }) {
  const frame = useRef<HTMLElement>(null);
  const [done, setDone] = useState("");
  const revoke = useMutation({
    mutationFn: (share: Share) => sharesApi.revoke(share.id),
    onMutate: () => setDone(""),
    onSuccess: (_none, share) => {
      setDone(share.subject.type === "link" ? "The link was revoked." : `No longer shared with ${share.subject.name ?? "them"}.`);
      onChanged();
      // The row and its button go: the focus stays in the dialog.
      frame.current?.focus();
    },
  });
  const ask = (share: Share) => {
    if (dialogs.confirm(revokeQuestion(share))) revoke.mutate(share);
  };
  return (
    <section ref={frame} tabIndex={-1} aria-labelledby="live-shares-heading" className="space-y-2 outline-none">
      <h3 id="live-shares-heading" className="text-sm font-semibold">
        Shared now
      </h3>
      {error ? (
        <p role="alert" className={errorClass}>
          Could not load the shares: {shareFailure(error)}
        </p>
      ) : null}
      {loading ? (
        <p className={`text-sm ${mutedClass}`}>Loading…</p>
      ) : shares.length === 0 && !error ? (
        <p className={`text-sm ${mutedClass}`}>Not shared with anybody yet.</p>
      ) : (
        <ul aria-label="Shared now" className="divide-y divide-slate-200 text-sm dark:divide-slate-800">
          {shares.map((share) => (
            <li key={share.id} className="flex flex-wrap items-start justify-between gap-2 py-2">
              <div className="min-w-0 flex-1 basis-48 space-y-0.5">
                <p className="font-medium [overflow-wrap:anywhere]">
                  {subjectWords(share)}
                  {share.label && <span className={`ml-2 font-normal ${mutedClass}`}>{share.label}</span>}
                </p>
                <p className="[overflow-wrap:anywhere]">{scopeText(share.resource_type, share.scope)}</p>
                <p className={`text-xs ${mutedClass}`}>
                  {share.state} · {expiryWords(share.expires_at)}
                </p>
              </div>
              <button
                type="button"
                className={dangerButtonClass}
                disabled={revoke.isPending}
                aria-label={share.subject.type === "link" ? `Revoke the link${share.label ? ` ${share.label}` : ""}` : `Stop sharing with ${share.subject.name ?? "them"}`}
                onClick={() => ask(share)}
              >
                Revoke
              </button>
            </li>
          ))}
        </ul>
      )}
      {more && <p className={`text-xs ${mutedClass}`}>The newest 50 are listed; all of them are under Admin, Shares.</p>}
      {revoke.error ? (
        <p role="alert" className={errorClass}>
          Could not revoke: {shareFailure(revoke.error)}
        </p>
      ) : null}
      <p role="status" aria-live="polite" className={done ? "text-sm" : "sr-only"}>
        {done}
      </p>
    </section>
  );
}
