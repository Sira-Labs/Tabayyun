import { useQuery } from "@tanstack/react-query";
import { useNavigate, useParams, useSearch } from "@tanstack/react-router";
import { useId, useState, type FormEvent } from "react";
import { PlainFrame, buttonClass } from "../../components/Brand";
import { doorKey, doorOf, doorRefusal, linkDoor, retryWords, sharedHeading } from "../../shares";
import { inputClass, linkButtonClass } from "../admin/ui";
import { DeadShare, ShareBanner, ShareBody, useShareTitle } from "./Reader";

/** `/share/$token` (spec 041): what a link shows, to whoever has it. Outside the signed-in
 * layout: no session is asked for, no navigation is shown, and a refusal never leads to the
 * login page. The token is read from the URL and goes nowhere but into the door's requests. */
export function LinkPage() {
  const { token } = useParams({ from: "/share/$token" });
  return (
    <PlainFrame wide>
      <LinkReader key={token} token={token} />
    </PlainFrame>
  );
}

function LinkReader({ token }: { token: string }) {
  const base = linkDoor(token);
  // The password lives here, in memory, and travels with each request of the door.
  const [password, setPassword] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  // One `GET {door}` per opening (the counted view), and one more per password that is tried.
  const summary = useQuery({
    queryKey: ["share", doorKey(base), "summary", attempt],
    queryFn: () => doorOf(base, password).summary(),
    retry: false,
    staleTime: Infinity,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  const data = summary.data;
  useShareTitle(data ? sharedHeading(data.resource_type, data.resource_name) : null);
  // The chosen issue of a report share is in the URL, beside the token.
  const { issue } = useSearch({ from: "/share/$token" });
  const navigate = useNavigate({ from: "/share/$token" });

  if (data) {
    return (
      <>
        <ShareBanner summary={data} />
        <ShareBody base={base} password={password} summary={data} issue={issue} onIssue={(id) => void navigate({ search: { issue: id } })} />
      </>
    );
  }
  const refusal = summary.error ? doorRefusal(summary.error) : null;
  if (refusal?.kind === "dead") return <DeadShare />;
  if (refusal?.kind === "error") {
    return (
      <section aria-labelledby="share-error-heading" className="space-y-2">
        <h1 id="share-error-heading" className="text-lg font-semibold">
          Could not open this
        </h1>
        <p role="alert" className="text-red-700 dark:text-red-400">
          {refusal.message}
        </p>
        <button type="button" className={buttonClass} onClick={() => void summary.refetch()}>
          Try again
        </button>
      </section>
    );
  }
  const limited = refusal?.kind === "limited" ? retryWords(refusal.seconds) : null;
  if (password !== null || refusal?.kind === "password") {
    return (
      <PasswordForm
        checking={summary.isFetching}
        problem={limited ?? (refusal?.kind === "password" && refusal.wrong ? "That is not the password." : null)}
        onOpen={(value) => {
          setPassword(value);
          setAttempt((n) => n + 1);
        }}
      />
    );
  }
  if (limited) {
    return (
      <section aria-labelledby="share-limited-heading" className="space-y-2">
        <h1 id="share-limited-heading" className="text-lg font-semibold">
          Too many requests
        </h1>
        <p role="alert">{limited}</p>
        <button type="button" className={buttonClass} onClick={() => void summary.refetch()}>
          Try again
        </button>
      </section>
    );
  }
  return <p className="text-slate-600 dark:text-slate-400">Opening…</p>;
}

/** The form of a link with a password. The value is handed up and kept in memory only. */
function PasswordForm({ checking, problem, onOpen }: { checking: boolean; problem: string | null; onOpen: (password: string) => void }) {
  const [value, setValue] = useState("");
  const [visible, setVisible] = useState(false);
  const fieldId = useId();
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (value !== "") onOpen(value);
  };
  return (
    <section aria-labelledby="share-password-heading" className="max-w-md space-y-3">
      <h1 id="share-password-heading" className="text-lg font-semibold">
        This link has a password
      </h1>
      <p className="text-sm text-slate-600 dark:text-slate-400">Whoever sent you the link has the password.</p>
      <form onSubmit={submit} className="space-y-3">
        <div className="flex flex-col gap-1 text-sm">
          <label htmlFor={fieldId}>Password</label>
          <div className="flex flex-wrap items-center gap-2">
            <input
              id={fieldId}
              type={visible ? "text" : "password"}
              autoComplete="off"
              autoFocus
              required
              maxLength={200}
              aria-invalid={problem ? true : undefined}
              aria-describedby={problem ? `${fieldId}-problem` : undefined}
              className={`${inputClass} min-w-0 flex-1`}
              value={value}
              onChange={(e) => setValue(e.target.value)}
            />
            <button type="button" className={linkButtonClass} aria-pressed={visible} onClick={() => setVisible((v) => !v)}>
              {visible ? "Hide" : "Show"}
            </button>
          </div>
        </div>
        {problem && (
          <p id={`${fieldId}-problem`} role="alert" className="text-sm text-red-700 dark:text-red-400">
            {problem}
          </p>
        )}
        <button type="submit" className={buttonClass} disabled={checking || value === ""}>
          {checking ? "Opening…" : "Open"}
        </button>
      </form>
    </section>
  );
}
