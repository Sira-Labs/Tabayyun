import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api";
import { dialogs } from "../pages/admin/ui";
import { acceptErrorText, acceptQuestion, changeSentence, countsSentence, dismissErrorText, effectSentence, hasValue, valueWords } from "../suggestions";
import { SID, SUITE, backend, suggestion, valued, type Fake } from "./correctionsFake";
import { json, renderApp } from "./helpers";

// jsdom has no canvas: the uPlot wrapper is replaced.
vi.mock("../components/chart/uplot", () => ({
  createPlot: () => ({ setData: vi.fn(), redraw: vi.fn(), setSize: vi.fn(), destroy: vi.fn(), setSelect: vi.fn(), over: document.createElement("div") }),
}));

afterEach(() => vi.restoreAllMocks());

const NAME = /may be too sensitive on this series/;
const SPIKES = suggestion({
  id: "d0000000-0000-4000-8000-000000000002",
  check_id: "tby.spikes",
  evidence: { window_days: 30, false_positives: 1, rejected_corrections: 2, approved_corrections: 1, last_signal_at: null },
});

async function page(fake: Fake) {
  const user = userEvent.setup();
  const view = renderApp(`/series/${SID}`);
  await screen.findByTestId("series-chart");
  await waitFor(() => expect(fake.suggestionReads).toBeGreaterThan(0));
  return { user, ...view };
}

describe("series.suggestions", () => {
  it("says the counts in a sentence, singular and plural", () => {
    expect(countsSentence(suggestion().evidence)).toBe("3 false positives and 1 rejected correction in 90 days, 0 approved corrections");
    expect(countsSentence(SPIKES.evidence)).toBe("1 false positive and 2 rejected corrections in 30 days, 1 approved correction");
    expect(countsSentence({ window_days: 1, false_positives: 0, rejected_corrections: 0, approved_corrections: 2, last_signal_at: null })).toBe(
      "0 false positives and 0 rejected corrections in 1 day, 2 approved corrections",
    );
    expect(dismissErrorText(new ApiError(409, "not_open"))).toBe("This suggestion was already dismissed or accepted.");
    expect(dismissErrorText(new ApiError(403, "not allowed to write"))).toBe("Only editors of the workspace dismiss suggestions.");
  });

  it("shows a notice above the findings that names each check with its counts", async () => {
    const fake = backend({ suggestions: [suggestion(), SPIKES] });
    await page(fake);
    const notice = await screen.findByRole("region", { name: "Checks may be too sensitive on this series" });
    const lines = within(notice).getAllByRole("listitem");
    expect(lines.map((l) => l.querySelector(".font-mono")?.textContent)).toEqual(["tby.flatline", "tby.spikes"]);
    expect(within(lines[0]!).getByText("3 false positives and 1 rejected correction in 90 days, 0 approved corrections")).toBeTruthy();
    expect(within(lines[1]!).getByText("1 false positive and 2 rejected corrections in 30 days, 1 approved correction")).toBeTruthy();
    // Above the findings of the range.
    const findings = await screen.findByRole("region", { name: "Findings in this range" });
    expect(notice.compareDocumentPosition(findings) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("shows nothing when the series has no open suggestion", async () => {
    const fake = backend();
    await page(fake);
    await screen.findByRole("region", { name: "Findings in this range" });
    expect(screen.queryByRole("region", { name: NAME })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Dismiss/ })).toBeNull();
  });

  it("lets an editor dismiss a suggestion with an optional note", async () => {
    const fake = backend({ role: "editor", suggestions: [suggestion(), SPIKES] });
    const { user } = await page(fake);
    const notice = await screen.findByRole("region", { name: NAME });
    const [flat, spikes] = within(notice).getAllByRole("listitem");
    const note = within(flat!).getByLabelText("Note (optional)") as HTMLInputElement;
    expect(note.maxLength).toBe(500);
    await user.type(note, "  idles at night ");
    await user.click(within(flat!).getByRole("button", { name: "Dismiss tby.flatline" }));
    await waitFor(() => expect(fake.dismissals).toEqual([{ id: suggestion().id, body: { note: "idles at night" } }]));
    // The list is read again: one is left, and the dismissal is announced.
    await waitFor(() => expect(within(screen.getByRole("region", { name: NAME })).getAllByRole("listitem")).toHaveLength(1));
    expect(screen.getByRole("region", { name: "A check may be too sensitive on this series" }).textContent).toContain("tby.spikes");
    expect(screen.getByText("Dismissed the suggestion for tby.flatline.").getAttribute("role")).toBe("status");
    expect(spikes!.isConnected).toBe(true);

    // Without a note the body says so; when none is left the notice goes.
    await user.click(screen.getByRole("button", { name: "Dismiss tby.spikes" }));
    await waitFor(() => expect(fake.dismissals[1]).toEqual({ id: SPIKES.id, body: { note: null } }));
    await waitFor(() => expect(screen.queryByRole("region", { name: NAME })).toBeNull());
    expect(screen.getByText("Dismissed the suggestion for tby.spikes.").getAttribute("role")).toBe("status");
  });

  it("says why a dismissal was refused and reads the list again", async () => {
    const fake = backend({ suggestions: [suggestion()] });
    fake.onDismiss = () => json({ detail: "not_open" }, 409);
    const { user } = await page(fake);
    const notice = await screen.findByRole("region", { name: NAME });
    const reads = fake.suggestionReads;
    await user.click(within(notice).getByRole("button", { name: "Dismiss tby.flatline" }));
    expect((await within(notice).findByRole("alert")).textContent).toBe("Could not dismiss the suggestion for tby.flatline: This suggestion was already dismissed or accepted.");
    await waitFor(() => expect(fake.suggestionReads).toBeGreaterThan(reads));
  });

  it("shows a viewer the notice without a Dismiss button", async () => {
    const fake = backend({ role: "viewer", suggestions: [suggestion()] });
    await page(fake);
    const notice = await screen.findByRole("region", { name: "A check may be too sensitive on this series" });
    expect(within(notice).getByText(/3 false positives and 1 rejected correction in 90 days/)).toBeTruthy();
    expect(within(notice).queryByRole("button")).toBeNull();
    expect(within(notice).queryByLabelText("Note (optional)")).toBeNull();
    expect(fake.dismissals).toEqual([]);
  });

  it("says the change and its effect in words", () => {
    const s = valued();
    if (!hasValue(s)) throw new Error("the fixture has a value");
    expect(changeSentence(s)).toBe("Change t from 5 to 6.3 for this series");
    expect(effectSentence(s.effect!, 90)).toBe(
      "silences 4 of its 9 findings of this check from the suite's runs in the last 90 days, none of them confirmed by an approved correction",
    );
    expect(effectSentence({ findings: 1, silenced: 1, silenced_confirmed: 1, capped: false }, 1)).toBe(
      "silences 1 of its 1 finding of this check from the suite's runs in the last 1 day, 1 of them confirmed by an approved correction",
    );
    expect(effectSentence({ findings: 5, silenced: 2, silenced_confirmed: 0, capped: true }, 30)).toBe(
      "silences 2 of its 5 findings of this check from the suite's runs in the last 30 days, none of them confirmed by an approved correction. " +
        "A suggestion moves a value no further than this: some findings marked as false positives would still be raised",
    );
    // A duration is text, a number is written as the suite writes it.
    expect([valueWords("auto"), valueWords("84m"), valueWords(0.0132), valueWords(13)]).toEqual(["auto", "84m", "0.0132", "13"]);
    expect(hasValue(suggestion())).toBe(false);
    expect(acceptQuestion(s)).toBe(
      'Add a rule to the suite "Plant, hourly"? It sets t of tby.spikes to 6.3 for the series "F-12" only (now 5). ' +
        "Other series keep their value, and no finding changes until the suite runs again.",
    );
  });

  it("has words for every refusal of an accept", () => {
    const said = (status: number, code: string) => acceptErrorText(new ApiError(status, code));
    expect(said(409, "not_open")).toBe("This suggestion was already dismissed or accepted.");
    expect(said(422, "no_value")).toBe("This suggestion has no value to accept.");
    expect(said(409, "suite_gone")).toBe("The suite it was computed for was deleted.");
    expect(said(409, "stale")).toMatch(/^The suggestion or its suite changed since this page read it, so nothing was written\./);
    expect(said(422, "too_many_rules")).toMatch(/^The check already has 50 rules in the suite/);
    expect(said(422, "ambiguous_series")).toMatch(/^A rule for this series would also apply to others/);
    expect(said(422, "rule_refused")).toMatch(/^The suite would not be valid with the new rule\./);
    expect(said(404, "not found")).toBe("It no longer exists, or you cannot see it.");
    expect(said(403, "not allowed to write")).toBe("Only editors of the workspace accept suggestions.");
    expect(acceptErrorText(new Error("offline"))).toBe("offline");
  });

  it("shows the parameter, both values, the suite and the effect; a suggestion without a value reads as before", async () => {
    const fake = backend({ suggestions: [valued(), suggestion()] });
    await page(fake);
    const notice = await screen.findByRole("region", { name: NAME });
    const [spikes, flat] = within(notice).getAllByRole("listitem");
    expect(within(spikes!).getByTestId("suggested-change").textContent).toBe(
      "Change t from 5 to 6.3 for this series in the suite Plant, hourly: it silences 4 of its 9 findings of this check from the suite's runs in the last 90 days, " +
        "none of them confirmed by an approved correction.",
    );
    expect(within(spikes!).getByRole("link", { name: "Plant, hourly" }).getAttribute("href")).toBe(`/suites/${SUITE.id}`);
    expect(within(spikes!).getByRole("button", { name: "Accept tby.spikes" })).toBeTruthy();
    // No value: the counts and Dismiss only.
    expect(within(flat!).queryByTestId("suggested-change")).toBeNull();
    expect(within(flat!).queryByRole("button", { name: /^Accept/ })).toBeNull();
    expect(within(flat!).getByRole("button", { name: "Dismiss tby.flatline" })).toBeTruthy();
  });

  it("accepts after a confirmation that names the suite and says the rule is for this series only", async () => {
    const fake = backend({ role: "editor", suggestions: [valued(), suggestion()] });
    const confirm = vi.spyOn(dialogs, "confirm").mockReturnValueOnce(false).mockReturnValueOnce(true);
    const { user } = await page(fake);
    const notice = await screen.findByRole("region", { name: NAME });
    const [spikes] = within(notice).getAllByRole("listitem");
    await user.type(within(spikes!).getByLabelText("Note (optional)"), " noisy feeder ");
    // Declined: nothing is sent.
    await user.click(within(spikes!).getByRole("button", { name: "Accept tby.spikes" }));
    expect(confirm).toHaveBeenLastCalledWith(expect.stringContaining('Add a rule to the suite "Plant, hourly"?'));
    expect(confirm).toHaveBeenLastCalledWith(expect.stringContaining('for the series "F-12" only'));
    expect(fake.accepts).toEqual([]);
    await user.click(within(spikes!).getByRole("button", { name: "Accept tby.spikes" }));
    await waitFor(() => expect(fake.accepts).toEqual([{ id: valued().id, body: { suite_id: SUITE.id, param: "t", current_value: 5, suggested_value: 6.3, note: "noisy feeder" } }]));
    // It leaves the list, and the accept is announced with the suite.
    await waitFor(() => expect(within(screen.getByRole("region", { name: NAME })).getAllByRole("listitem")).toHaveLength(1));
    expect(screen.getByText('Accepted the suggestion for tby.spikes: the suite "Plant, hourly" has a rule for this series. The next run uses it.').getAttribute("role")).toBe(
      "status",
    );
    expect(fake.dismissals).toEqual([]);
  });

  it.each([
    ["not_open", 409, "This suggestion was already dismissed or accepted."],
    ["no_value", 422, "This suggestion has no value to accept."],
    ["suite_gone", 409, "The suite it was computed for was deleted."],
    [
      "stale",
      409,
      "The suggestion or its suite changed since this page read it, so nothing was written. The list was read again: check the value and accept again. " +
        "If it is refused once more, the suite changed and the suggestion is brought up to date within a day.",
    ],
    ["too_many_rules", 422, "The check already has 50 rules in the suite, the most a suite keeps. Remove one in the suite first."],
    [
      "ambiguous_series",
      422,
      "A rule for this series would also apply to others: its external id holds * or ?, or another series of the dataset has it as its name. Add the rule in the suite by hand.",
    ],
    ["rule_refused", 422, "The suite would not be valid with the new rule. Add the rule in the suite by hand to see what is wrong."],
  ])("says why an accept was refused (%s), reads the list again and drops the words once the note is edited", async (code, status, words) => {
    const fake = backend({ suggestions: [valued()] });
    fake.onAccept = () => json({ detail: code }, status);
    vi.spyOn(dialogs, "confirm").mockReturnValue(true);
    const { user } = await page(fake);
    const notice = await screen.findByRole("region", { name: NAME });
    const reads = fake.suggestionReads;
    await user.click(within(notice).getByRole("button", { name: "Accept tby.spikes" }));
    expect((await within(notice).findByRole("alert")).textContent).toBe(`Could not accept the suggestion for tby.spikes: ${words}`);
    await waitFor(() => expect(fake.suggestionReads).toBeGreaterThan(reads));
    // The suggestion is still there; the refusal goes when the note changes.
    await user.type(within(notice).getByLabelText("Note (optional)"), "x");
    expect(within(notice).queryByRole("alert")).toBeNull();
    expect(within(notice).getByRole("button", { name: "Accept tby.spikes" })).toBeTruthy();
  });

  it("offers no Accept to a viewer, nor for a value whose suite is gone", async () => {
    const fake = backend({ role: "viewer", suggestions: [valued()] });
    const view = await page(fake);
    const notice = await screen.findByRole("region", { name: NAME });
    expect(within(notice).getByTestId("suggested-change").textContent).toContain("Change t from 5 to 6.3 for this series");
    expect(within(notice).queryByRole("button")).toBeNull();
    view.unmount();

    const gone = backend({ role: "editor", suggestions: [valued({ suite: null, acceptable: false })] });
    await page(gone);
    const again = await screen.findByRole("region", { name: NAME });
    expect(within(again).getByTestId("suggested-change").textContent).toBe(
      "Change t from 5 to 6.3 for this series: it silences 4 of its 9 findings of this check from the suite's runs in the last 90 days, " +
        "none of them confirmed by an approved correction. The suite it was computed for was deleted, so it cannot be accepted.",
    );
    expect(within(again).queryByRole("button", { name: /^Accept/ })).toBeNull();
    expect(within(again).getByRole("button", { name: "Dismiss tby.spikes" })).toBeTruthy();
  });

  it("keeps a refusal when the suggestion left the list, and until a decision succeeds", async () => {
    // Somebody else decided both meanwhile: the answers are `not_open` and the list no longer has them.
    const fake = backend({ suggestions: [valued(), suggestion(), SPIKES] });
    const gone = (id: string) => {
      fake.suggestions = fake.suggestions.filter((s) => s.id !== id);
      return json({ detail: "not_open" }, 409);
    };
    fake.onAccept = gone;
    fake.onDismiss = gone;
    vi.spyOn(dialogs, "confirm").mockReturnValue(true);
    const { user } = await page(fake);
    const notice = await screen.findByRole("region", { name: NAME });
    await user.click(within(notice).getByRole("button", { name: "Accept tby.spikes" }));
    await waitFor(() => expect(within(screen.getByRole("region", { name: NAME })).getAllByRole("listitem")).toHaveLength(2));
    // The line is gone; what happened to it is still said, with the check it was about.
    expect(screen.getByRole("alert").textContent).toBe("Could not accept the suggestion for tby.spikes: This suggestion was already dismissed or accepted.");
    await user.click(screen.getByRole("button", { name: "Dismiss tby.flatline" }));
    await waitFor(() => expect(within(screen.getByRole("region", { name: NAME })).getAllByRole("listitem")).toHaveLength(1));
    expect(screen.getByRole("alert").textContent).toBe("Could not dismiss the suggestion for tby.flatline: This suggestion was already dismissed or accepted.");
    // A decision that works takes the refusal away.
    fake.onDismiss = undefined;
    await user.click(screen.getByRole("button", { name: "Dismiss tby.spikes" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: NAME })).toBeNull());
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByText("Dismissed the suggestion for tby.spikes.").getAttribute("role")).toBe("status");
  });

  it("says a refusal also when it emptied the list", async () => {
    const fake = backend({ suggestions: [suggestion()] });
    fake.onDismiss = () => {
      fake.suggestions = [];
      return json({ detail: "not_open" }, 409);
    };
    const { user } = await page(fake);
    await user.click(await screen.findByRole("button", { name: "Dismiss tby.flatline" }));
    await waitFor(() => expect(screen.queryByRole("region", { name: NAME })).toBeNull());
    expect(screen.getByRole("alert").textContent).toBe("Could not dismiss the suggestion for tby.flatline: This suggestion was already dismissed or accepted.");
  });

  it("locks the note and both buttons while a decision is on its way, and sends the value it showed", async () => {
    const fake = backend({ suggestions: [valued()] });
    let answer: (response: Response) => void = () => undefined;
    fake.onAccept = () => new Promise<Response>((resolve) => (answer = resolve));
    vi.spyOn(dialogs, "confirm").mockReturnValue(true);
    const { user } = await page(fake);
    const notice = await screen.findByRole("region", { name: NAME });
    const note = () => within(notice).getByLabelText("Note (optional)") as HTMLInputElement;
    const accept = () => within(notice).getByRole("button", { name: "Accept tby.spikes" }) as HTMLButtonElement;
    const dismiss = () => within(notice).getByRole("button", { name: "Dismiss tby.spikes" }) as HTMLButtonElement;
    await user.type(note(), "first");
    await user.click(accept());
    await waitFor(() => expect(fake.accepts).toHaveLength(1));
    // In flight: the note cannot be edited, so nothing re-enables the buttons.
    expect([note().disabled, accept().disabled, dismiss().disabled]).toEqual([true, true, true]);
    await user.type(note(), " more");
    await user.click(dismiss());
    expect(note().value).toBe("first");
    expect(fake.dismissals).toEqual([]);
    expect(fake.accepts).toHaveLength(1);

    // The job wrote another value meanwhile: `stale`, and the list read again shows it.
    fake.suggestions = [valued({ suggested_value: 6.5 })];
    answer(json({ detail: "stale" }, 409));
    expect((await within(notice).findByRole("alert")).textContent).toMatch(
      /^Could not accept the suggestion for tby\.spikes: The suggestion or its suite changed since this page read it, so nothing was written\. The list was read again/,
    );
    await waitFor(() => expect(within(notice).getByTestId("suggested-change").textContent).toContain("Change t from 5 to 6.5 for this series"));
    expect([note().disabled, accept().disabled, dismiss().disabled]).toEqual([false, false, false]);
    // Editing the note after the answer takes the refusal away; the next accept names the new value.
    await user.type(note(), "!");
    expect(within(notice).queryByRole("alert")).toBeNull();
    fake.onAccept = undefined;
    await user.click(accept());
    expect(dialogs.confirm).toHaveBeenLastCalledWith(expect.stringContaining("to 6.5 for the series"));
    await waitFor(() => expect(fake.accepts[1]).toEqual({ id: valued().id, body: { suite_id: SUITE.id, param: "t", current_value: 5, suggested_value: 6.5, note: "first!" } }));
  });
});
