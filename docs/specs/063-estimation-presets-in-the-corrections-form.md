# Spec 063 — Estimation presets, the two new methods and substitution codes in the corrections form

Sprint 14, follow-up of story S14-2 (spec 057). Packages: `web/` (`corrections.ts`,
`pages/series/CorrectionForm.tsx`, `pages/series/Corrections.tsx`, `__tests__/`), `docs/`,
`TASKS.md`, `CHANGELOG.md`.

## Goal

The corrections form offers what the API has had since spec 057: the estimation presets
(`GET /api/corrections/presets`) with their steps and substitution codes, the two methods
`impute.zero` and `impute.previous_year`, and the stored `substitution` of a correction in
the list and the detail. Until now a correction proposed with an AEMO or UBP preset could
only be made by hand through the API, and a stored one read `impute.precedence` with no
sign of the codes it used.

## Interface

No API change. The web reads one existing route and two fields it already returns:

- `GET /api/corrections/presets` (spec 057): `{items: [{id, name, standard, summary,
  steps: [{method, params, code, source}]}]}`.
- `substitution` on a correction (list, detail and preview answers) and on the preview:
  `{preset: <id>, codes: [...]}` or null.
- `POST /api/series/{id}/corrections/preview` and `.../corrections` with `{preset, from, to}`
  instead of `{method, params, from, to}`; `reason` and `finding_id` as before.

New UI in the "Correct a window" form:

- a select "Estimation preset" above "Repair", with "None — choose a repair" and one option
  `{name} — {standard}` per preset; the select exists only when the presets were loaded and
  there is at least one; a failed read shows "Could not load the estimation presets" in the
  form and leaves the form usable;
- with a preset chosen the "Repair" select and its fields are hidden, and a list "Preset
  steps" shows each step in order: the operation in words (`operationWords`), its `code` and
  its `source`; the preset's `summary` is shown above the list;
- two more repair operations: **Fill gaps with zero** (`impute.zero`, no fields) and **Fill
  gaps from the same date in earlier years** (`impute.previous_year`, field "Years back",
  default 1, whole number 1 to 4);
- the correction list line shows the substitution words instead of the method words for a
  correction with a `substitution`; the detail has a "Substitution" row with the same words.

Words (`substitutionWords`): `AEMO preset, codes 17, 15`; without codes `AEMO preset`; the
name is the preset's `name` from the loaded list, else the preset id.

## Behaviour

1. The corrections section asks for the presets once (query key `["corrections", "presets"]`,
   stale for five minutes). While it loads there is no preset select; the repair select works
   as before.
2. Choosing a preset hides the repair select and its fields. Choosing "None — choose a repair"
   shows them again with the values the fields had. The form's window and reason are untouched
   by either.
3. With a preset chosen `operationErrors` checks only the window, `operationBody` is
   `{preset, from, to}` and `proposalBody` adds the trimmed reason and the finding id; no
   `method` or `params` is sent. A preview or proposal whose answer is a 422 that names
   `preset` (unknown preset; a preset and a method together) is shown at the preset select;
   with a preset chosen so is any other 422 about the repair's hidden fields — a step's
   message such as `impute.like_day needs the series' sampling interval` — while the window
   and the reason keep theirs.
4. `impute.previous_year` sends `{years: N}`; a value that is not a whole number from 1 to 4
   is refused at the field ("Enter a whole number from 1 to 4."). `impute.zero` sends `{}`.
   `operationWords` says "Fill gaps from the same date in earlier years (1 year back)" —
   plural for more years — and "Fill gaps with zero".
5. A correction whose `substitution` is `{preset: "aemo", codes: ["17", "15"]}` shows a list
   line "AEMO preset, codes 17, 15" (with the preset's name from the list; the id if the
   preset is not in it or the list could not be loaded); with `codes: []` it reads "AEMO
   preset" (a correction still being computed). The opened detail has the row "Substitution"
   with the same words.
6. A stored preset correction (method `impute.precedence`, `substitution.preset` set)
   previews with `{preset, from, to}` (its detail's preview no longer stays empty), and
   "Propose again" fills the form with the preset selected, its reason and its finding.
7. A failed presets read shows "Could not load the estimation presets" in the form and no
   preset select; preview, proposal and the list/detail (`aemo preset, codes 17, 15` with the
   id) work without the list. A form filled from a stored preset correction ("Propose again")
   still shows the preset select, the preset by its id, and "None — choose a repair" clears
   it: no chosen preset is ever hidden (spec 063, CodeRabbit).

## Acceptance criteria

- [x] The form shows the "Estimation preset" select with the presets of the API, and choosing
      one shows its summary and the "Preset steps" list with each step's words, code and
      source, hiding the repair select and its fields; "None — choose a repair" shows them
      again.
- [x] With a preset chosen the preview and the proposal bodies are `{preset, from, to}`
      (plus `width` for a preview; plus `reason` and `finding_id` for a proposal) and carry
      no `method` or `params`.
- [x] The repair select offers "Fill gaps with zero" and "Fill gaps from the same date in
      earlier years"; the second has the "Years back" field (default 1, 1 to 4, its message),
      and the bodies send `{method: "impute.zero", params: {}}` and
      `{method: "impute.previous_year", params: {years: N}}`.
- [x] List and detail show "AEMO preset, codes 17, 15" for a preset correction, "AEMO preset"
      without codes, and the preset id when the presets could not be loaded.
- [x] The detail of a stored preset correction previews with `{preset, from, to}`; "Propose
      again" fills the form with the preset, its reason and its finding.
- [x] A 422 that names the preset is shown at the preset select; a failed presets read shows
      "Could not load the estimation presets" and the form still proposes a repair.
- [x] `TASKS.md` and `CHANGELOG.md` are updated.

## Test cases

`web/src/__tests__/corrections.model.test.ts`: the operations (`impute.zero`,
`impute.previous_year` and its field), `paramsOf`, `operationErrors` of the years field and
of a preset form (window only), `operationBody`/`proposalBody` of a preset form,
`operationWords` of both methods, `formOfCorrection` and `bodyOfCorrection` of a preset
correction, `substitutionWords` with and without codes and with an unknown preset,
`presetNameOf`, `correctionErrors` at the preset field, and a preset form's step error at the
preset select.

`web/src/__tests__/series.estimation.test.tsx`: the preset select and its steps list
(preview and proposal bodies with the preset, back to None), the two new methods in the form
(their fields, bodies and words in the list), a failed presets read, a 422 at the preset, a
422 about a step of the preset at the preset select (preview and proposal),
and the list/detail of a preset correction (words, Substitution row, preview body, Propose
again). `correctionsFake.ts` answers `GET /api/corrections/presets` with a fixed list (UBP
and AEMO) unless `onPresets` replaces the answer, and `correction()` carries
`substitution: null`.

## Out of scope

- Editing the preset table, a preset for Elexon/MHHS (needs methods that do not exist yet:
  the "Elexon/MHHS estimation precedence" follow-up in `TASKS.md`).
- Showing the preview's `substitution` (the codes a preview would use) in the preview box.
- Showing the steps of a stored `impute.precedence` correction as a tree in the detail; the
  row gives the preset and the codes.
- `impute.precedence` as a hand-built operation in the form (a preset names it); repair flows
  (spec 059) have their own form.
