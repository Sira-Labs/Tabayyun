// The suite's YAML form on its page (spec 047): shown with Copy; editors edit and save it.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { buttonClass } from "../../components/Brand";
import { suitesApi, yamlErrorText } from "../../suites";
import { ErrorLine, inputClass, linkButtonClass, panelClass } from "../admin/ui";
import { detailKey, yamlKey } from "./keys";
import { mutedClass } from "./parts";

type CopyState = "idle" | "copied" | "failed";

/** The "YAML" section of `/suites/:id`. Saving replaces the suite's name, dataset, schedule,
 * switch and checks; a refused document is shown with its place under the text area, which
 * keeps the text. */
export function SuiteYaml({ suiteId, canWrite }: { suiteId: string; canWrite: boolean }) {
  const client = useQueryClient();
  const yaml = useQuery({ queryKey: yamlKey(suiteId), queryFn: () => suitesApi.yaml(suiteId) });
  // The text being edited; null while the section only shows the YAML.
  const [draft, setDraft] = useState<string | null>(null);
  const [copy, setCopy] = useState<CopyState>("idle");
  const save = useMutation({
    mutationFn: (text: string) => suitesApi.saveYaml(suiteId, text),
    onSuccess: (suite) => {
      client.setQueryData(detailKey(suiteId), suite);
      void client.invalidateQueries({ queryKey: yamlKey(suiteId) });
      void client.invalidateQueries({ queryKey: ["suites", "list"] });
      setDraft(null);
    },
  });
  const text = yaml.data?.yaml ?? "";
  const error = yamlErrorText(save.error);
  const copyText = () => {
    // The clipboard is absent on a page that is not served securely.
    const written = navigator.clipboard?.writeText(text) ?? Promise.reject(new Error("no clipboard"));
    written.then(
      () => setCopy("copied"),
      () => setCopy("failed"),
    );
  };
  const stop = () => {
    setDraft(null);
    save.reset();
  };

  return (
    <section aria-labelledby="suite-yaml-heading" className={`${panelClass} space-y-3`}>
      <h2 id="suite-yaml-heading" className="font-semibold">
        YAML
      </h2>
      <p className={`text-sm ${mutedClass}`}>
        The same suite as text, with its rules per series (<code>for_each</code>), to keep in a repository.
      </p>
      {yaml.isPending && <p>Loading the YAML…</p>}
      <ErrorLine error={yaml.error} prefix="Could not load the YAML" />
      {yaml.isSuccess && draft === null && (
        <>
          <pre
            tabIndex={0}
            aria-label="The suite as YAML"
            className="max-h-96 overflow-auto rounded border border-slate-200 bg-slate-50 p-3 font-mono text-xs dark:border-slate-800 dark:bg-slate-950"
          >
            {text}
          </pre>
          <div className="flex flex-wrap items-center gap-2">
            <button type="button" className={buttonClass} onClick={copyText}>
              Copy
            </button>
            {canWrite && (
              <button
                type="button"
                className={linkButtonClass}
                onClick={() => {
                  setCopy("idle");
                  setDraft(text);
                }}
              >
                Edit YAML
              </button>
            )}
            <span role="status" className={`text-sm ${mutedClass}`}>
              {copy === "copied" && "Copied."}
              {copy === "failed" && "Could not copy; select the text instead."}
            </span>
          </div>
        </>
      )}
      {draft !== null && (
        <form
          className="space-y-2"
          onSubmit={(e) => {
            e.preventDefault();
            save.mutate(draft);
          }}
        >
          <div className="flex flex-col gap-1 text-sm">
            <label htmlFor="suite-yaml-text">Suite as YAML</label>
            <textarea
              id="suite-yaml-text"
              rows={Math.min(30, Math.max(10, draft.split("\n").length + 1))}
              spellCheck={false}
              autoCapitalize="off"
              autoCorrect="off"
              className={`${inputClass} py-2 font-mono text-xs`}
              value={draft}
              // A change made while the save is under way would be thrown away when it ends.
              readOnly={save.isPending}
              aria-invalid={error ? true : undefined}
              aria-describedby={error ? "suite-yaml-error" : undefined}
              onChange={(e) => setDraft(e.target.value)}
            />
          </div>
          {error && (
            <p id="suite-yaml-error" role="alert" className="text-sm text-red-700 dark:text-red-400">
              Not saved: {error}
            </p>
          )}
          <div className="flex flex-wrap items-center gap-2">
            <button type="submit" className={buttonClass} disabled={save.isPending}>
              Save YAML
            </button>
            <button type="button" className={linkButtonClass} disabled={save.isPending} onClick={stop}>
              Cancel
            </button>
          </div>
        </form>
      )}
    </section>
  );
}
