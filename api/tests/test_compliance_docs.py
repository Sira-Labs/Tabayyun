"""The SOC 2 readiness pack (spec 094, `docs/compliance/`): the documents exist with their
parts, every repository path they cite exists, every criterion in scope has a row in the
control matrix, and no document words a claim that an examination took place."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PACK = ROOT / "docs" / "compliance"
POLICIES = (
    "information-security-policy.md",
    "access-control-policy.md",
    "change-management-policy.md",
    "incident-response-policy.md",
    "logging-and-monitoring-policy.md",
    "data-retention-and-disposal-policy.md",
    "backup-and-recovery-policy.md",
    "vendor-management-policy.md",
    "risk-assessment-policy.md",
    "secure-development-policy.md",
)
DOCUMENTS = ("README.md", "control-matrix.md", "access-review-procedure.md", *POLICIES)
POLICY_SECTIONS = (
    "## Operator fill-ins",
    "## Purpose",
    "## Scope",
    "## Rules",
    "## Roles",
    "## Evidence",
    "## Known gaps",
    "## Review cadence",
)
# The common criteria of the 2017 Trust Services Criteria by series, then Availability and
# Confidentiality: the number of criteria in each.
CRITERIA_COUNTS = {
    "CC1": 5,
    "CC2": 3,
    "CC3": 4,
    "CC4": 2,
    "CC5": 3,
    "CC6": 8,
    "CC7": 5,
    "CC8": 1,
    "CC9": 2,
    "A1": 3,
    "C1": 2,
}
CRITERIA = tuple(f"{series}.{n}" for series, count in CRITERIA_COUNTS.items() for n in range(1, count + 1))
CARRIERS = {"product", "operator", "both"}

# What a cited path starts with: a directory of the repository's root, or one of its files.
TOP_DIRECTORIES = (".github", "api", "core", "deploy", "docs", "web")
TOP_FILES = tuple(sorted(p.name for p in ROOT.iterdir() if p.is_file() and not p.name.startswith(".")))
CODE_SPAN = re.compile(r"`([^`\n]+)`")
PATH_SHAPE = re.compile(r"^[A-Za-z0-9_.\-/]+$")

# Wording that says an examination, an audit or a certification happened or was passed.
# The pack may say that none took place; it may never say or suggest that one did.
FORBIDDEN = (
    re.compile(
        r"\bSOC\s*2[\s-]+(?:Type\s+(?:I{1,2}|[12])\s+)?(?:certified|compliant|attested|audited|accredited)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:is|are|was|were|been|being|become|became|remains?)\s+(?:fully\s+)?(?:SOC\s*2\s+)?(?:certified|compliant|accredited)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:passed|completed|achieved|obtained|holds?|received|earned|underwent|has undergone)\s+"
        r"(?:(?:a|an|the|its|our|their)\s+)?(?:successful\s+)?(?:independent\s+)?"
        r"(?:SOC\s*2|examination|audit|attestation|certification)\b",
        re.I,
    ),
    re.compile(
        r"\b(?:examination|audit|certification)\s+(?:was|has been|is)\s+(?:passed|completed|successful)", re.I
    ),
    re.compile(r"\bauditors?\s+(?:found|confirmed|concluded|verified|attested)\b", re.I),
    re.compile(r"\b(?:unqualified|clean)\s+(?:opinion|report)\b", re.I),
    re.compile(r"\bguarantees?\s+(?:SOC\s*2\s+)?compliance\b", re.I),
    re.compile(r"\bcompliance\s+(?:is|was)\s+(?:guaranteed|certified|assured)\b", re.I),
    re.compile(
        r"\bSOC\s*2\s+(?:Type\s+(?:I{1,2}|[12])\s+)?report\s+"
        r"(?:is available|was issued|has been issued|covers)\b",
        re.I,
    ),
)
CLAIMS = (
    "Tabayyun is SOC 2 compliant.",
    "The platform is SOC 2 Type II certified.",
    "Tabayyun is certified.",
    "We passed our SOC 2 audit in 2026.",
    "The project completed an independent examination.",
    "Tabayyun holds a SOC 2 attestation.",
    "The examination was completed without exceptions.",
    "The auditors confirmed the controls.",
    "The auditor issued an unqualified opinion.",
    "Using this pack guarantees compliance.",
    "Our SOC 2 Type 2 report is available on request.",
    "The installation has been fully compliant since March.",
)
HONEST = (
    "It is not a SOC 2 report.",
    "No examination of Tabayyun or of an installation has taken place.",
    "No penetration test by an outside party has been done.",
    "A self-assessment, not an audit.",
    "For an operator who prepares a SOC 2 examination of their installation.",
    "The sign-off is the audit event `access_review.attested`.",
    "Keep the provider's assurance report on file.",
)


def text_of(name: str) -> str:
    return (PACK / name).read_text(encoding="utf-8")


def cited_paths(text: str) -> set[str]:
    """The repository paths a document cites: code spans that start with a directory of the
    repository's root or are one of its top-level files. A test name after `::` and a
    trailing slash are not part of the path; a span with a wildcard, a placeholder or a
    space is not a path."""
    found: set[str] = set()
    for span in CODE_SPAN.findall(text):
        path = span.split("::", 1)[0].rstrip("/")
        if not PATH_SHAPE.fullmatch(path) or path.startswith("/"):
            continue
        head = path.split("/", 1)[0]
        if (head in TOP_DIRECTORIES and "/" in path) or path in TOP_FILES:
            found.add(path)
    return found


def test_the_pack_holds_exactly_its_documents():
    assert sorted(p.name for p in PACK.glob("*.md")) == sorted(DOCUMENTS)
    assert len(POLICIES) == 10
    for name in DOCUMENTS:
        assert len(text_of(name)) > 2000, name


@pytest.mark.parametrize("name", DOCUMENTS)
def test_every_cited_repository_path_exists(name):
    """A path in a code span is evidence: it has to be there. A document that cites none
    says nothing checkable about the product."""
    paths = cited_paths(text_of(name))
    assert len(paths) >= 8, name
    assert sorted(p for p in paths if not (ROOT / p).exists()) == []


def test_cited_tests_exist_by_name():
    """`file::test_name` names a test function that the file defines."""
    cited = re.compile(r"`(api/tests/[A-Za-z0-9_/]+\.py)::(test_[A-Za-z0-9_]+)`")
    found = [pair for name in DOCUMENTS for pair in cited.findall(text_of(name))]
    assert len(found) >= 2
    for path, test in found:
        assert re.search(rf"^(?:async )?def {test}\(", (ROOT / path).read_text(), re.M), (path, test)


def test_the_path_finder_sees_paths_and_only_paths():
    sample = (
        "See `api/src/tabayyun/routers/admin.py`, `docs/adr/`, `CONTRIBUTING.md`, "
        "`api/tests/db/test_audit.py::test_x`, `GET /api/admin/audit`, `audit_events`, "
        "`TABAYYUN_AUDIT_RETENTION_DAYS`, `<<operator: name>>`, `invitation.*`, `/healthz`, "
        "`docs/nowhere/missing.md`."
    )
    assert cited_paths(sample) == {
        "api/src/tabayyun/routers/admin.py",
        "docs/adr",
        "CONTRIBUTING.md",
        "api/tests/db/test_audit.py",
        "docs/nowhere/missing.md",
    }
    assert not (ROOT / "docs/nowhere/missing.md").exists()


@pytest.mark.parametrize("name", POLICIES)
def test_a_policy_has_its_parts_and_marks_what_the_operator_fills_in(name):
    text = text_of(name)
    assert text.startswith("# ") and text.splitlines()[0].lower().endswith("policy")
    positions = [text.find(section) for section in POLICY_SECTIONS]
    assert all(at > 0 for at in positions), [
        s for s, at in zip(POLICY_SECTIONS, positions, strict=True) if at < 0
    ]
    assert positions == sorted(positions)
    assert text.count("<<operator:") >= 6
    # What the product does is told apart from what the operator adds.
    assert re.search(r"^### .*\boperator\b", text, re.M)
    # The standing notice at the head of every policy.
    head = " ".join(text[:800].replace(">", " ").split())
    assert "not a SOC 2 report and not legal advice" in head
    assert "no examination of Tabayyun or of an installation has taken place" in head


def test_the_readme_says_what_the_pack_is_not():
    text = " ".join(text_of("README.md").split())
    assert "It is **not a SOC 2 report**" in text
    assert "It is **not legal advice**" in text
    assert "No examination of Tabayyun" in text
    for name in DOCUMENTS[1:]:
        assert f"`docs/compliance/{name}`" in text, name
    assert "## Known gaps of the product" in text and "## Review cadence" in text
    for gap in ("penetration test", "kernel sandbox", "Container logs", "staging install"):
        assert gap in text, gap


def test_the_matrix_has_one_row_per_criterion_in_scope():
    """CC1.1 to CC9.2, A1.1 to A1.3 and C1.1 to C1.2, each once, in order, with who carries
    it and evidence; a row of the product or of both cites a path."""
    rows = [
        [cell.strip() for cell in line.strip().strip("|").split("|")]
        for line in text_of("control-matrix.md").splitlines()
        if re.match(r"^\| (?:CC\d|A1|C1)\.\d+ \|", line)
    ]
    assert [row[0] for row in rows] == list(CRITERIA) and len(CRITERIA) == 38
    for criterion, topic, control, carried, evidence, _gap in rows:
        assert carried in CARRIERS, criterion
        assert topic and control and evidence, criterion
        if carried == "operator":
            assert "<<operator:" in evidence, criterion
        else:
            assert cited_paths(evidence), criterion
    # No criterion is met by software alone, and the matrix does not pretend one is.
    assert {row[3] for row in rows} == {"operator", "both"}


def test_the_procedure_names_the_routes_and_events_of_the_access_review():
    text = text_of("access-review-procedure.md")
    for needed in (
        "GET /api/admin/access-review?format=csv",
        "POST /api/admin/access-review/attestations",
        "GET /api/admin/access-review/attestations",
        "X-Tabayyun-Content-SHA256",
        "access_review.exported",
        "access_review.attested",
        "TABAYYUN_AUDIT_RETENTION_DAYS",
    ):
        assert needed in text, needed
    from tabayyun.services.admin import access_review

    for section in access_review.SECTIONS:
        assert f"| `{section}` |" in text, section


@pytest.mark.parametrize("name", DOCUMENTS)
def test_no_document_claims_an_examination(name):
    """Line breaks are folded first, so a claim cannot hide across two lines."""
    text = " ".join(text_of(name).split())
    found = [match.group(0) for pattern in FORBIDDEN for match in pattern.finditer(text)]
    assert found == []


def test_the_forbidden_wording_catches_claims_and_lets_honest_sentences_pass():
    for claim in CLAIMS:
        assert any(pattern.search(claim) for pattern in FORBIDDEN), claim
    for sentence in HONEST:
        assert not any(pattern.search(sentence) for pattern in FORBIDDEN), sentence
