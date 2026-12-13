# ADR-0026: PDF reports are drawn with ReportLab from the stored issue

- **Status:** Accepted
- **Date:** 2026-12-13
- **Deciders:** maintainers (standing decision on technical design)

## Context

Story S13-2 asks for a quality report as PDF, made on a schedule and emailed. The worker
that sends it has no browser, and the API image is a slim Python image without system
libraries for text layout. Three things had to be decided: what makes the PDF, from what,
and where.

## Decision

- **The PDF is drawn in Python with ReportLab** (BSD licence, no system libraries; it
  brings Pillow), by a pure function from the issue's stored content to bytes. The worker
  and the API call the same function, so the mailed file and the downloaded one are equal.
- **The PDF is made from the issue, not from the database**: a report issue stores its
  numbers when it is made; PDF and CSV are views of that copy and can be made again at any
  time. Files are not stored.
- **Charts are drawn with ReportLab's own graphics** (a line chart and a bar chart); no
  plotting library.
- **Text is set in Bitstream Vera**, the font ReportLab ships. A character it lacks is
  drawn as `?`. Shaping of right-to-left scripts is not attempted.

## Alternatives considered

| Option | Pros | Cons | Verdict |
|---|---|---|---|
| Print the web page with headless Chromium | The PDF looks like the app | A browser in the worker image (hundreds of MB), a second attack surface, a logged-in page to print | Rejected |
| WeasyPrint (HTML and CSS to PDF) | Layout in CSS | Needs Pango and friends in the image; a second template language beside React | Rejected |
| fpdf2 | Small, pure Python | LGPL: a licence question for the owner (ADR-0018 was one); no advantage over ReportLab here | Rejected |
| Make the PDF in the browser | No server dependency | Nothing to attach to a scheduled email | Rejected |
| ReportLab | Pure Python wheel, mature, deterministic output mode, charts included | Layout in code; Latin-centred font coverage out of the box | **Chosen** |

## Consequences

- One new runtime dependency of the API (`reportlab`, with `pillow`), and `pypdf` as a
  development dependency to read PDFs back in tests.
- Names in scripts the font lacks are not readable in the PDF; they are in the CSV and on
  the issue's page. A font with wider coverage can replace Vera later without changing the
  design; it would be a file in the image and a licence to check.
- A change of the PDF's layout changes how old issues are drawn, because they are drawn on
  request. The content carries a `version` for the day that matters.
