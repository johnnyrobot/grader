"""Citation verification is the only part of grading that talks to the internet.

Invariant #1 says no student PII leaves the device, with one carve-out: lookups
of a *cited source's* metadata — a DOI, a title, a URL. A bibliography entry is
that metadata and may go out. The student's own prose is not, and must not.

The distinction lives in `_check_claim`, which fetches the **source's** URL and
then compares the claim against the fetched text with `_local_claim_check`, in
process. Nothing had ever tested that, in a 345-statement module sitting at 18%
coverage that makes real outbound requests.

These tests capture every request the ladder makes and assert the student's
sentence is in none of them.
"""

import importlib
import sys
from pathlib import Path

from urllib.parse import unquote_plus

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))

from grader import citations  # noqa: E402


# A phrase that would never occur in a real source, so its presence in any
# outbound request is unambiguous.
STUDENT_CLAIM = (
    "Zylphonic recursion demonstrates that quorum sensing collapses under "
    "nonlinear predation pressure, which proves my thesis."
)

CROSSREF_ITEM = {
    "DOI": "10.1234/example",
    "title": ["Quorum Sensing in Bacterial Populations"],
    "container-title": ["Journal of Microbiology"],
    "author": [{"family": "Bassler", "given": "Bonnie"}],
    "issued": {"date-parts": [[2019]]},
    "URL": "https://example.test/article",
}


@pytest.fixture
def captured(monkeypatch):
    """Record every outbound request the citation ladder makes."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if "crossref.org" in request.url.host:
            return httpx.Response(200, json={"message": {"items": [CROSSREF_ITEM]}})
        if "doi.org" in request.url.host:
            return httpx.Response(200, json=CROSSREF_ITEM)
        # The source itself: plain text that does not contain the claim.
        return httpx.Response(
            200,
            text="<html><body><p>Bacteria coordinate gene expression by "
                 "population density.</p></body></html>",
            headers={"content-type": "text/html"},
        )

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    return seen


def _requests_mention(seen: list[httpx.Request], needle: str) -> bool:
    """Did any request carry `needle` in its URL, headers, or body?

    Percent-decoded first, and `+` treated as a space. A query string sends
    "Quorum+Sensing", so a raw substring search would answer False for text
    that is plainly being transmitted — which would make every negative
    assertion here pass whether or not the claim leaked.
    """
    for request in seen:
        parts = [
            unquote_plus(str(request.url)),
            "\n".join(f"{k}: {unquote_plus(v)}" for k, v in request.headers.items()),
            unquote_plus((request.content or b"").decode("utf-8", errors="replace")),
        ]
        haystack = "\n".join(parts).lower()
        if needle.lower() in haystack:
            return True
    return False


# -- The invariant -----------------------------------------------------------


def test_a_students_claim_is_never_sent_anywhere_on_the_doi_path(captured):
    citations.verify(
        "Bassler, B. (2019). Quorum Sensing. doi:10.1234/example",
        claim=STUDENT_CLAIM,
    )

    assert captured, "the test is meaningless if nothing was requested"
    assert not _requests_mention(captured, "Zylphonic recursion")
    assert not _requests_mention(captured, "proves my thesis")


def test_a_students_claim_is_never_sent_anywhere_on_the_bibliographic_path(captured):
    """The path that does send text out — the reference — must send only that."""
    citations.verify(
        "Bassler, B. (2019). Quorum Sensing. Journal of Microbiology.",
        claim=STUDENT_CLAIM,
    )

    assert captured
    assert not _requests_mention(captured, "Zylphonic recursion")
    # The bibliography entry is the carve-out and is expected to go out.
    assert _requests_mention(captured, "Quorum Sensing")


def test_a_students_claim_is_never_sent_anywhere_on_the_url_path(captured):
    citations.verify(
        "Bassler, B. (2019). Quorum Sensing. https://example.test/article",
        claim=STUDENT_CLAIM,
    )

    assert captured
    assert not _requests_mention(captured, "Zylphonic recursion")


def test_only_allowlisted_hosts_are_contacted(captured):
    """Every host reached must be one docs/FERPA.md already accounts for."""
    citations.verify(
        "Bassler, B. (2019). Quorum Sensing. doi:10.1234/example",
        claim=STUDENT_CLAIM,
    )

    hosts = {request.url.host for request in captured}
    allowed = {
        "doi.org", "api.crossref.org", "api.openalex.org",
        "api.semanticscholar.org", "example.test",
    }
    assert hosts <= allowed, f"unexpected hosts contacted: {hosts - allowed}"


# -- The claim check is local ------------------------------------------------


def test_the_claim_comparison_happens_in_process():
    """No network at all: the claim never leaves, so this needs no transport."""
    supported = citations._local_claim_check(
        "quorum sensing depends on population density",
        "Bacteria coordinate gene expression by population density in quorum sensing.",
    )

    assert supported is True


def test_a_claim_absent_from_the_source_is_reported_unsupported():
    supported = citations._local_claim_check(
        "quorum sensing collapses under nonlinear predation pressure",
        "This paper concerns the migratory patterns of arctic terns.",
    )

    assert supported is False


def test_an_empty_claim_is_inconclusive_rather_than_unsupported():
    """Nothing asserted is not the same as something contradicted."""
    assert citations._local_claim_check("", "any source text") is None
    assert citations._local_claim_check("a claim", "") is None


# -- The operator's contact address -------------------------------------------


@pytest.fixture
def contact_email(monkeypatch):
    """Load the module as it would start with, or without, GRADER_CONTACT_EMAIL."""

    def start_with(email: str | None) -> None:
        if email is None:
            monkeypatch.delenv("GRADER_CONTACT_EMAIL", raising=False)
        else:
            monkeypatch.setenv("GRADER_CONTACT_EMAIL", email)
        importlib.reload(citations)

    yield start_with
    monkeypatch.undo()
    importlib.reload(citations)


def test_no_contact_address_is_sent_unless_the_operator_sets_one(captured, contact_email):
    contact_email(None)

    citations.verify("Bassler, B. (2019). Quorum Sensing. Journal of Microbiology.")
    citations._check_retracted_crossref("10.1234/example")

    assert captured, "the test is meaningless if nothing was requested"
    assert not _requests_mention(captured, "mailto")
    assert all("@" not in request.headers["user-agent"] for request in captured)


def test_the_operators_contact_address_goes_only_to_crossref(captured, contact_email):
    """A paper can cite any site, so the address must not ride along to the sites it cites."""
    contact_email("operator@example.org")

    citations.verify(
        "Bassler, B. (2019). Quorum Sensing. doi:10.1234/example",
        claim=STUDENT_CLAIM,
    )
    citations.verify("Bassler, B. (2019). Quorum Sensing. Journal of Microbiology.")
    citations._check_retracted_crossref("10.1234/example")

    crossref = [r for r in captured if r.url.host == "api.crossref.org"]
    elsewhere = [r for r in captured if r.url.host != "api.crossref.org"]
    assert crossref and elsewhere, "the test needs requests of both kinds"
    for request in crossref:
        assert request.url.params["mailto"] == "operator@example.org"
        assert "mailto:operator@example.org" in request.headers["user-agent"]
    assert not _requests_mention(elsewhere, "operator@example.org")


# -- A busy lookup service is not evidence about the citation ------------------


@pytest.fixture
def lookups(monkeypatch):
    """Answer doi.org and Crossref from a script of status codes, without waiting."""
    script: dict[str, list[int]] = {}
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        statuses = script.get(request.url.host, [])
        status = statuses.pop(0) if statuses else 200
        if status != 200:
            return httpx.Response(status, headers={"Retry-After": "1"})
        if "crossref.org" in request.url.host:
            return httpx.Response(200, json={"message": {"items": [CROSSREF_ITEM]}})
        return httpx.Response(200, json=CROSSREF_ITEM)

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )
    monkeypatch.setattr(citations.time, "sleep", lambda _seconds: None)
    return script, seen


DOI_REFERENCE = "Bassler, B. (2019). Quorum Sensing in Bacterial Populations. doi:10.1234/example"
PLAIN_REFERENCE = (
    "Bassler, B. (2019). Quorum Sensing in Bacterial Populations. Journal of Microbiology."
)


def test_a_doi_is_looked_up_again_when_doi_org_is_busy(lookups):
    script, seen = lookups
    script["doi.org"] = [429, 503]

    check = citations.verify(DOI_REFERENCE, check_claim=False)

    assert check.resolved_metadata["title"] == CROSSREF_ITEM["title"][0], "the third try got through"
    assert check.verdict not in ("unreachable", "not_found")
    assert [r.url.host for r in seen[:3]] == ["doi.org"] * 3


def test_a_real_doi_is_not_called_fabricated_when_doi_org_stays_busy(lookups):
    script, _seen = lookups
    script["doi.org"] = [503] * citations.LOOKUP_ATTEMPTS

    check = citations.verify(DOI_REFERENCE, check_claim=False)

    assert check.verdict == "unreachable"
    assert "503" in check.error


def test_a_doi_that_doi_org_says_does_not_exist_is_still_not_found(lookups):
    script, seen = lookups
    script["doi.org"] = [404]

    check = citations.verify(DOI_REFERENCE, check_claim=False)

    assert check.verdict == "not_found"
    assert len(seen) == 1, "a plain 404 is an answer, not a reason to ask again"


def test_a_real_doi_is_not_called_fabricated_when_doi_org_refuses_the_request(lookups):
    script, seen = lookups
    script["doi.org"] = [403]

    check = citations.verify(DOI_REFERENCE, check_claim=False)

    assert check.verdict == "unreachable"
    assert len(seen) == 1, "a refusal is not retried"


def test_a_reference_is_not_called_fabricated_when_crossref_stays_busy(lookups):
    script, _seen = lookups
    script["api.crossref.org"] = [429] * citations.LOOKUP_ATTEMPTS

    check = citations.verify(PLAIN_REFERENCE, check_claim=False)

    assert check.verdict == "unreachable"
    assert "429" in check.error


def test_a_reference_is_not_called_fabricated_when_the_network_is_down(monkeypatch):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host", request=request)

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(refuse), **kw),
    )
    monkeypatch.setattr(citations.time, "sleep", lambda _seconds: None)

    assert citations.verify(PLAIN_REFERENCE, check_claim=False).verdict == "unreachable"
    assert citations.verify(DOI_REFERENCE, check_claim=False).verdict == "unreachable"


def _answer_every_request_with(monkeypatch, handler) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client",
        lambda **kw: real_client(transport=httpx.MockTransport(record), **kw),
    )
    monkeypatch.setattr(citations.time, "sleep", lambda _seconds: None)
    return seen


def test_a_success_page_that_is_not_metadata_is_not_an_answer(monkeypatch):
    """A block page or a proxy error can arrive with status 200."""
    _answer_every_request_with(
        monkeypatch, lambda request: httpx.Response(200, text="<html>Please wait...</html>")
    )

    assert citations.verify(DOI_REFERENCE, check_claim=False).verdict == "unreachable"
    assert citations.verify(PLAIN_REFERENCE, check_claim=False).verdict == "unreachable"


def test_a_timeout_is_not_tried_again(monkeypatch):
    def stall(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    seen = _answer_every_request_with(monkeypatch, stall)

    assert citations.verify(DOI_REFERENCE, check_claim=False).verdict == "unreachable"
    assert len(seen) == 1
