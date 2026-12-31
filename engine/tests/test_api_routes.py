"""The engine over HTTP, through the ASGI stack it actually runs on.

Every other engine test calls handlers as plain functions. That skips the parts
FastAPI owns: the bearer-token dependency, request-body validation, path and
query coercion, status codes, and which route a URL resolves to. None of it had
ever run under test, so a route could be unreachable, unauthenticated, or
answering 500 where it means 400 and the suite would stay green.
"""

import importlib
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parents[1]))

from grader.db import Database  # noqa: E402  (needs the path insert above)
from grader.exemplars import ExemplarStore  # noqa: E402
from grader.overrides import OverrideStore  # noqa: E402
from grader.rubrics import RubricStore  # noqa: E402


@pytest.fixture
def api(tmp_path, monkeypatch):
    """A fresh engine whose every store lives under tmp_path."""
    sys.modules.pop("api", None)
    module = importlib.import_module("api")

    monkeypatch.setattr(module, "DB_PATH", tmp_path / "engine.db")
    monkeypatch.setattr(module, "SETTINGS_FILE", tmp_path / "settings.json")
    monkeypatch.setattr(module, "_exemplar_store", ExemplarStore(Database.memory()))
    monkeypatch.setattr(module, "_override_store", OverrideStore(Database.memory()))
    monkeypatch.setattr(module, "_rubric_store", RubricStore(Database.memory()))

    yield module
    sys.modules.pop("api", None)


@pytest.fixture
def client(api):
    with TestClient(api.app) as c:
        yield c


@pytest.fixture
def auth(api):
    return {"Authorization": f"Bearer {api.ENGINE_TOKEN}"}


def test_engine_route_table(api):
    expected = Path(__file__).with_name("route_table.txt").read_text(encoding="utf-8").splitlines()
    actual = sorted(
        f"{method} {route.path}"
        for route in api.app.routes
        for method in (getattr(route, "methods", None) or {"WEBSOCKET"})
        if method not in ("HEAD", "OPTIONS")
    )
    assert actual == expected, (
        "a route was added or removed; update route_table.txt in the same commit and say why"
    )


# ---------------------------------------------------------------------------
# The bearer token — the only thing standing in front of a teacher's data
# ---------------------------------------------------------------------------

PROTECTED = [
    ("GET", "/api/settings"),
    ("GET", "/api/rubrics"),
    ("GET", "/api/queue"),
    ("GET", "/api/audit"),
    ("POST", "/api/import"),
    ("POST", "/api/grade/batch"),
    ("PUT", "/api/settings"),
]


@pytest.mark.parametrize("method,path", PROTECTED, ids=lambda v: str(v))
def test_a_request_without_a_token_is_refused(client, method, path):
    assert client.request(method, path, json={}).status_code == 401


@pytest.mark.parametrize("method,path", PROTECTED, ids=lambda v: str(v))
def test_a_request_with_the_wrong_token_is_refused(client, method, path):
    response = client.request(
        method, path, json={}, headers={"Authorization": "Bearer not-the-token"}
    )
    assert response.status_code == 403


def test_a_token_without_the_bearer_scheme_is_refused(client, api):
    response = client.get("/api/settings", headers={"Authorization": api.ENGINE_TOKEN})

    assert response.status_code == 401


def test_health_is_reachable_without_a_token(client):
    """The shell polls this to know the sidecar is up, before it has the token."""
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


# ---------------------------------------------------------------------------
# Request validation happens before a handler sees the body
# ---------------------------------------------------------------------------

def test_a_body_missing_a_required_field_is_rejected_as_unprocessable(client, auth):
    response = client.post("/api/import", json={"submissions": []}, headers=auth)

    assert response.status_code == 422


def test_an_uncapped_model_tag_is_rejected_at_the_boundary(client, auth):
    """Raw base tags default to context windows that eat tens of gigabytes."""
    response = client.post(
        "/api/grade/batch",
        json={"assignment_id": "a1", "model": "qwen3:8b"},
        headers=auth,
    )

    assert response.status_code == 422
    assert "grader-text" in response.text


def test_a_query_parameter_of_the_wrong_type_is_rejected(client, auth):
    response = client.get("/api/audit?limit=not-a-number", headers=auth)

    assert response.status_code == 422


def test_an_unknown_path_is_a_404_not_a_crash(client, auth):
    assert client.get("/api/no-such-route", headers=auth).status_code == 404


# ---------------------------------------------------------------------------
# Routing: two routes that once shadowed each other
# ---------------------------------------------------------------------------

def test_updates_check_resolves_to_its_own_handler(client, auth, monkeypatch):
    """/api/audit/{entity} once swallowed /api/updates/check."""
    class Response:
        status_code = 200

        def json(self):
            return {"version": "0.1.1", "notes": "", "pub_date": ""}

    monkeypatch.setattr("httpx.get", lambda url, timeout: Response())
    monkeypatch.setenv("GRADER_APP_VERSION", "0.1.0")

    body = client.get("/api/updates/check", headers=auth).json()

    assert body["update_available"] is True


# ---------------------------------------------------------------------------
# Settings over the wire: the token must never come back out
# ---------------------------------------------------------------------------

def test_settings_round_trip_never_returns_the_raw_token(client, auth, tmp_path):
    saved = client.put("/api/settings", headers=auth, json={
        "canvas_url": "https://canvas.example.test/",
        "canvas_token": "1234567890abcdef",
        "data_dir": str(tmp_path / "attachments"),
    })

    assert saved.status_code == 200
    assert "1234567890abcdef" not in saved.text

    fetched = client.get("/api/settings", headers=auth)

    assert fetched.status_code == 200
    assert "1234567890abcdef" not in fetched.text
    assert fetched.json()["canvas_token_masked"] == "1234...cdef"
    assert fetched.json()["canvas_url"] == "https://canvas.example.test"


def test_the_high_confidence_threshold_round_trips(client, auth, tmp_path):
    saved = client.put("/api/settings", headers=auth, json={
        "high_confidence_threshold": 0.88,
        "data_dir": str(tmp_path / "attachments"),
    })

    assert saved.status_code == 200
    assert saved.json()["settings"]["high_confidence_threshold"] == 0.88

    fetched = client.get("/api/settings", headers=auth).json()

    assert fetched["high_confidence_threshold"] == 0.88
    assert "auto_approve_threshold" not in fetched


def test_an_install_sending_the_old_key_keeps_its_configuration(client, auth, tmp_path):
    """Nothing auto-approves, so the setting was renamed — but a packaged app one
    version behind still sends `auto_approve_threshold`, and must not silently
    fall back to the default."""
    saved = client.put("/api/settings", headers=auth, json={
        "auto_approve_threshold": 0.88,
        "data_dir": str(tmp_path / "attachments"),
    })

    assert saved.status_code == 200
    assert saved.json()["settings"]["high_confidence_threshold"] == 0.88

    fetched = client.get("/api/settings", headers=auth).json()

    assert fetched["high_confidence_threshold"] == 0.88


def test_settings_the_teacher_typed_wrong_come_back_as_400(client, auth):
    response = client.put("/api/settings", headers=auth, json={
        "review_first_threshold": 0.95, "high_confidence_threshold": 0.9,
    })

    assert response.status_code == 400
    assert "needs-review threshold" in response.json()["detail"]


def test_a_plaintext_canvas_url_is_refused_over_the_wire(client, auth):
    response = client.put("/api/settings", headers=auth,
                          json={"canvas_url": "http://canvas.example.edu"})

    assert response.status_code == 400


# ---------------------------------------------------------------------------
# A few handlers end to end
# ---------------------------------------------------------------------------

def test_a_pasted_rubric_is_stored_and_listed(client, auth):
    created = client.post("/api/rubrics", headers=auth, json={
        "rubric_text": "# Essay\n## Thesis (10 pts)\n- 10: Excellent\n",
    })

    assert created.status_code == 200
    assert created.json()["title"] == "Essay"
    assert created.json()["criteria_count"] == 1

    listed = client.get("/api/rubrics", headers=auth).json()
    assert [r["title"] for r in listed] == ["Essay"]


def test_an_empty_paste_is_a_400_not_a_500(client, auth):
    """A teacher clearing the box and saving must not look like an engine fault."""
    response = client.post("/api/rubrics", headers=auth, json={"rubric_text": "   "})

    assert response.status_code == 400


def test_a_rubric_that_was_never_saved_is_a_404(client, auth):
    assert client.get("/api/rubrics/Nothing", headers=auth).status_code == 404


def test_importing_submissions_puts_them_on_the_queue(client, auth):
    imported = client.post("/api/import", headers=auth, json={
        "assignment_id": "a1",
        "submissions": [{"student_ref": "s1", "text": "first"},
                        {"student_ref": "s2", "text": "second"}],
    })

    assert imported.status_code == 200
    assert imported.json()["imported"] == 2

    audit = client.get("/api/audit?entity=a1", headers=auth).json()
    assert [e["event"] for e in audit] == ["import"]
    assert audit[0]["payload"]["count"] == 2


def test_grading_an_assignment_with_nothing_imported_is_a_400(client, auth):
    client.post("/api/rubrics", headers=auth, json={
        "rubric_text": "# Essay\n## Thesis (10 pts)\n- 10: Excellent\n",
    })

    response = client.post("/api/grade/batch", headers=auth,
                           json={"assignment_id": "a1", "rubric_title": "Essay"})

    assert response.status_code == 400
    assert "no submissions" in response.json()["detail"]


def test_approving_a_grade_that_does_not_exist_is_a_404(client, auth):
    response = client.post("/api/grades/gr_nothing/approve", headers=auth)

    assert response.status_code == 404


def test_calibration_reports_cold_start_for_an_untouched_assignment(client, auth):
    response = client.get("/api/calibration/a1", headers=auth)

    assert response.status_code == 200
    assert response.json()["cold_start"]["unlocked"] is False


# ---------------------------------------------------------------------------
# Calibration: Draft bias, measured over every approval
# ---------------------------------------------------------------------------

def _save_rubric(api, *, title="Essay", **maxes):
    from grader.schema import Rubric, RubricCriterion

    api._rubric_store.save(Rubric(
        title=title,
        criteria=[RubricCriterion(id=cid, title=cid.title(), max_points=m)
                  for cid, m in (maxes or {"c1": 5.0}).items()],
    ))


def _seed_drafted(api, n, *, ai, assignment_id="a1", rubric_title="Essay", prefix="d"):
    """n drafted-but-unapproved grades, as a grading run leaves them."""
    import json as _json

    db = api._db()
    grade_ids = []
    for i in range(n):
        sub_id, grade_id = f"sub_{prefix}{i}", f"gr_{prefix}{i}"
        db.execute(
            "INSERT INTO submissions (id, assignment_id, student_ref, text, state, "
            "created_at) VALUES (?,?,?,?,?,?)",
            (sub_id, assignment_id, f"student{i}", f"submission {i}", "graded",
             api._now()),
        )
        db.execute(
            "INSERT INTO grade_records (id, submission_id, assignment_id, rubric_version, "
            "rubric_title, ai_scores_json, ai_feedback, ai_confidence, ai_flags_json, "
            "lane, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (grade_id, sub_id, assignment_id, 1, rubric_title, _json.dumps(ai),
             "draft feedback", 0.9, "[]", "high_confidence", api._now()),
        )
        grade_ids.append(grade_id)
    db.commit()
    return grade_ids


@pytest.fixture
def no_network_embeddings(monkeypatch):
    """Overriding anchors the correction, which would otherwise reach Ollama."""
    monkeypatch.setattr("grader.exemplars.embed",
                        lambda texts, **kw: [[0.1, 0.2]] * len(texts))


def test_an_approval_with_no_override_moves_the_calibration_figures(
    client, auth, api, no_network_embeddings
):
    """The defect the ticket fixes, at the seam a teacher's app actually uses.

    Ten corrections alone sit below the evidence floor. Ten drafts accepted
    unchanged carry the assignment over it and halve the measured bias — which
    they cannot do if only the overrides are a data point.
    """
    _save_rubric(api)
    grade_ids = _seed_drafted(api, 20, ai={"c1": 4.0})

    for grade_id in grade_ids[:10]:
        corrected = client.post(f"/api/grades/{grade_id}/override", headers=auth,
                                json={"teacher_scores": {"c1": 5.0},
                                      "teacher_feedback": "raised"})
        assert corrected.status_code == 200

    on_overrides_alone = client.get("/api/calibration/a1", headers=auth).json()
    assert on_overrides_alone["n"] == 10
    assert on_overrides_alone["draft_bias"] is None

    for grade_id in grade_ids[10:]:
        assert client.post(f"/api/grades/{grade_id}/approve",
                           headers=auth).status_code == 200

    with_the_unchanged = client.get("/api/calibration/a1", headers=auth).json()
    assert with_the_unchanged["n"] == 20
    assert with_the_unchanged["draft_bias"] == pytest.approx(-0.1)


def test_the_calibration_payload_names_draft_bias_and_no_longer_reports_qwk(
    client, auth, api
):
    _save_rubric(api)
    for grade_id in _seed_drafted(api, 20, ai={"c1": 4.0}):
        client.post(f"/api/grades/{grade_id}/approve", headers=auth)

    payload = client.get("/api/calibration/a1", headers=auth).json()

    assert payload["draft_bias"] == 0.0     # every draft approved unchanged
    assert payload["n"] == 20
    assert payload["discloses"] is False
    assert payload["demotes"] is False
    assert "qwk" not in payload
    assert "qwk_trend" not in payload


def test_calibration_below_the_floor_reports_counts_and_no_direction(
    client, auth, api
):
    _save_rubric(api)
    for grade_id in _seed_drafted(api, 3, ai={"c1": 1.0}):
        client.post(f"/api/grades/{grade_id}/approve", headers=auth)

    payload = client.get("/api/calibration/a1", headers=auth).json()

    assert payload["n"] == 3
    assert payload["evidence_floor"] == 20
    assert payload["draft_bias"] is None
    assert payload["per_criterion"] == {}
    assert payload["discloses"] is False
    assert payload["demotes"] is False


def test_a_wide_gap_reports_that_it_clears_the_demote_threshold(
    client, auth, api, no_network_embeddings
):
    """A consumer reads the flags rather than re-deriving 0.03 and 0.10."""
    _save_rubric(api)
    for grade_id in _seed_drafted(api, 20, ai={"c1": 3.0}):
        client.post(f"/api/grades/{grade_id}/override", headers=auth,
                    json={"teacher_scores": {"c1": 5.0}, "teacher_feedback": "raised"})

    payload = client.get("/api/calibration/a1", headers=auth).json()

    assert payload["draft_bias"] == pytest.approx(-0.4)
    assert payload["discloses"] is True
    assert payload["demotes"] is True
    assert payload["per_criterion"]["c1"]["bias"] == pytest.approx(-0.4)


def test_a_grade_recorded_before_rubric_titles_were_kept_still_counts(
    client, auth, api
):
    """The fallback override already uses: one saved Rubric is safe to infer."""
    _save_rubric(api)
    for grade_id in _seed_drafted(api, 20, ai={"c1": 4.0}, rubric_title=None):
        assert client.post(f"/api/grades/{grade_id}/approve",
                           headers=auth).status_code == 200

    payload = client.get("/api/calibration/a1", headers=auth).json()

    assert payload["n"] == 20
    assert payload["draft_bias"] == 0.0


def test_a_grade_whose_rubric_cannot_be_resolved_is_not_a_data_point(
    client, auth, api
):
    """Two rubrics saved and no title recorded: nothing says which max to scale by."""
    _save_rubric(api, title="Essay")
    _save_rubric(api, title="Lab report")
    for grade_id in _seed_drafted(api, 20, ai={"c1": 4.0}, rubric_title=None):
        client.post(f"/api/grades/{grade_id}/approve", headers=auth)

    payload = client.get("/api/calibration/a1", headers=auth).json()

    assert payload["n"] == 0
    assert payload["draft_bias"] is None


def test_approving_a_draft_measures_it_without_anchoring_on_it(client, auth, api):
    """An Approval is evidence *about* the model, never evidence *for* it.

    Anchoring on AI-authored scores would encode the very bias being reported,
    so the approvals that move `n` add nothing to the exemplar store.
    """
    _save_rubric(api)
    for grade_id in _seed_drafted(api, 20, ai={"c1": 4.0}):
        client.post(f"/api/grades/{grade_id}/approve", headers=auth)

    payload = client.get("/api/calibration/a1", headers=auth).json()

    assert payload["n"] == 20
    assert payload["exemplar_count"] == 0
    assert payload["cold_start"]["unlocked"] is False


def test_calibration_counts_only_approved_grades(client, auth, api):
    """A drafted grade nobody has looked at says nothing about the teacher."""
    _save_rubric(api)
    grade_ids = _seed_drafted(api, 20, ai={"c1": 4.0})
    for grade_id in grade_ids[:5]:
        client.post(f"/api/grades/{grade_id}/approve", headers=auth)

    payload = client.get("/api/calibration/a1", headers=auth).json()

    assert payload["n"] == 5


def test_calibration_is_scoped_to_one_assignment(client, auth, api):
    _save_rubric(api)
    for grade_id in _seed_drafted(api, 20, ai={"c1": 4.0}, assignment_id="a1"):
        client.post(f"/api/grades/{grade_id}/approve", headers=auth)
    for grade_id in _seed_drafted(api, 20, ai={"c1": 4.0}, assignment_id="a2",
                                  prefix="e"):
        client.post(f"/api/grades/{grade_id}/approve", headers=auth)

    assert client.get("/api/calibration/a1", headers=auth).json()["n"] == 20


class _ConfidentJudge:
    """Grades everything at 0.95 — the confidence that auto-clears."""

    def grade(self, rubric, submission, *, anchors="", materials=""):
        from grader.schema import CriterionScore, GradeDraft, GradeRun

        draft = GradeDraft(
            criterion_scores=[CriterionScore(criterion_id="c1", score=3.0,
                                             rationale="mostly right")],
            feedback="Nearly.", confidence=0.95, flags=[],
        )
        return GradeRun(draft, "tool", "fake", 0.1, 0)


def _grade_one_batch(api, assignment_id="a1", job_id="job_bias"):
    """Run a real batch on an imported submission, and return its record."""
    db = api._db()
    db.execute(
        "INSERT INTO submissions (id, assignment_id, student_ref, text, state, created_at) "
        "VALUES (?,?,?,?,?,?)",
        ("sub_next", assignment_id, "s99", "a fresh essay", "imported", api._now()),
    )
    db.commit()

    api._jobs[job_id] = {"status": "queued", "total": 1, "done": 0,
                         "assignment_id": assignment_id}
    api._run_grading_job(
        job_id, assignment_id, ["sub_next"],
        rubric=api._rubric_store.get("Essay"),
        model="grader-text:8b", materials="",
        low_confidence=0.6, high_confidence=0.9,
        embedding_model="nomic-embed-text:v1.5",
        judge=_ConfidentJudge(),
    )
    return api._jobs[job_id]["results"][0]


def test_a_measured_bias_reaches_the_lane_the_teacher_reads(
    client, auth, api, no_network_embeddings
):
    """The whole point, at the seam where it shows: twenty approvals a point above
    the draft on a 5-point criterion is a Draft bias of -0.20, past the demote
    threshold, so the next batch stops being labelled high-confidence."""
    _save_rubric(api)
    for grade_id in _seed_drafted(api, 20, ai={"c1": 3.0}):
        client.post(f"/api/grades/{grade_id}/override", headers=auth,
                    json={"teacher_scores": {"c1": 4.0}, "teacher_feedback": "raised"})
    assert client.get("/api/calibration/a1", headers=auth).json()["demotes"] is True

    record = _grade_one_batch(api)

    assert record["lane"] == "standard"
    assert record["ai_scores"] == {"c1": 3.0}   # the score itself is untouched
    assert record["confidence"] == 0.95


def test_an_assignment_with_nothing_measured_still_labels_high_confidence(api):
    """The control: nothing measured, nothing withdrawn."""
    _save_rubric(api)

    record = _grade_one_batch(api)

    assert record["lane"] == "high_confidence"


def test_an_apparent_bias_below_the_evidence_floor_changes_no_lane(
    client, auth, api, no_network_embeddings
):
    """Nineteen approvals two points below the teacher look emphatically biased and
    demote nothing: below the floor there is no direction to act on, and the floor
    reaches the queue as the absence of a figure rather than as a rule triage knows."""
    _save_rubric(api)
    for grade_id in _seed_drafted(api, 19, ai={"c1": 3.0}):
        client.post(f"/api/grades/{grade_id}/override", headers=auth,
                    json={"teacher_scores": {"c1": 5.0}, "teacher_feedback": "raised"})
    payload = client.get("/api/calibration/a1", headers=auth).json()
    assert payload["n"] == 19 and payload["draft_bias"] is None

    record = _grade_one_batch(api)

    assert record["lane"] == "high_confidence"


def test_the_queue_of_an_assignment_with_no_grades_is_empty(client, auth):
    response = client.get("/api/queue?assignment_id=a1", headers=auth)

    assert response.status_code == 200
    assert response.json()["items"] == []


def test_the_offline_post_queue_is_empty_on_a_fresh_engine(client, auth, api, monkeypatch):
    from grader.canvas import OfflinePostQueue

    monkeypatch.setattr(api, "_post_queue", OfflinePostQueue(Database.memory()))

    response = client.get("/api/canvas/post-queue", headers=auth)

    assert response.status_code == 200
    assert response.json() == {"pending": 0, "items": []}


def test_flushing_an_empty_queue_reports_nothing_to_do(client, auth, api, monkeypatch):
    from grader.canvas import OfflinePostQueue

    monkeypatch.setattr(api, "_post_queue", OfflinePostQueue(Database.memory()))

    response = client.post("/api/canvas/flush", headers=auth)

    assert response.status_code == 200
    assert response.json() == {
        "posted": 0, "failed": 0, "abandoned": 0,
        "attachments_abandoned": 0, "remaining": 0,
    }


def test_posting_with_canvas_unreachable_queues_over_the_wire(
    client, auth, api, monkeypatch
):
    """The offline path, through the ASGI stack rather than a direct call.

    A direct handler call supplies its own Settings; this proves the route
    resolves, authenticates, and queues with the injected ones.
    """
    import json as _json

    from grader.canvas import OfflinePostQueue

    monkeypatch.setattr(api, "_post_queue", OfflinePostQueue(Database.memory()))
    client.post("/api/settings", headers=auth, json={
        "canvas_url": "https://canvas.example.test",
        "canvas_token": "1234567890abcdef",
    })
    monkeypatch.setattr(
        "grader.canvas.post_grades_batch",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("connection refused")),
    )

    db = api._db()
    db.execute(
        "INSERT INTO submissions (id, assignment_id, student_ref, text, state, created_at) "
        "VALUES (?,?,?,?,?,?)",
        ("sub_1", "canvas_10_20", "98765", "text", "graded", api._now()),
    )
    db.execute(
        "INSERT INTO grade_records (id, submission_id, assignment_id, ai_scores_json, "
        "ai_feedback, ai_confidence, ai_flags_json, lane, approved_at, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        ("gr_1", "sub_1", "canvas_10_20", _json.dumps({"Thesis": 4}), "fb", 0.8,
         "[]", "standard", api._now(), api._now()),
    )
    db.commit()

    response = client.post("/api/canvas/post", headers=auth, json={
        "course_id": 10, "assignment_id": 20, "grade_ids": ["gr_1"],
    })

    assert response.status_code == 200
    assert response.json()["queued"] == 1
    assert client.get("/api/canvas/post-queue", headers=auth).json()["pending"] == 1


def _seed_grade(api):
    import json as _json
    db = api._db()
    db.execute(
        "INSERT INTO submissions (id, assignment_id, student_ref, text, state, created_at) "
        "VALUES (?,?,?,?,?,?)",
        ("sub_a", "canvas_10_20", "98765", "text", "graded", api._now()),
    )
    db.execute(
        "INSERT INTO grade_records (id, submission_id, assignment_id, ai_scores_json, "
        "ai_feedback, ai_confidence, ai_flags_json, lane, created_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        ("gr_a", "sub_a", "canvas_10_20", _json.dumps({"T": 4}), "fb", 0.8,
         "[]", "standard", api._now()),
    )
    db.commit()


def test_attaching_a_file_to_a_grade_lists_it_back(client, auth, api, tmp_path, monkeypatch):
    from grader.attachments import AttachmentStore

    monkeypatch.setattr(
        api, "_attachments", AttachmentStore(Database.memory(), tmp_path)
    )
    _seed_grade(api)
    doc = tmp_path / "feedback.docx"
    doc.write_text("annotated")

    posted = client.post("/api/grades/gr_a/attachments", headers=auth,
                         json={"path": str(doc)})
    assert posted.status_code == 200

    listed = client.get("/api/grades/gr_a/attachments", headers=auth)
    assert listed.status_code == 200
    assert [a["path"] for a in listed.json()["attachments"]] == [str(doc.resolve())]
    assert listed.json()["attachments"][0]["exists"] is True


def test_attaching_to_a_grade_that_does_not_exist_is_a_404(
    client, auth, api, tmp_path, monkeypatch
):
    from grader.attachments import AttachmentStore

    monkeypatch.setattr(
        api, "_attachments", AttachmentStore(Database.memory(), tmp_path)
    )
    doc = tmp_path / "feedback.docx"
    doc.write_text("annotated")

    response = client.post("/api/grades/gr_nothing/attachments", headers=auth,
                           json={"path": str(doc)})

    assert response.status_code == 404


def test_attaching_a_missing_file_is_a_404(client, auth, api, tmp_path, monkeypatch):
    from grader.attachments import AttachmentStore

    monkeypatch.setattr(
        api, "_attachments", AttachmentStore(Database.memory(), tmp_path)
    )
    _seed_grade(api)

    response = client.post("/api/grades/gr_a/attachments", headers=auth,
                           json={"path": str(tmp_path / "gone.docx")})

    assert response.status_code == 404


def test_attaching_a_file_outside_the_data_directory_is_refused(
    client, auth, api, tmp_path, monkeypatch
):
    """400, not 404: the file exists, it is just not one this app may send."""
    from grader.attachments import AttachmentStore

    monkeypatch.setattr(
        api, "_attachments", AttachmentStore(Database.memory(), tmp_path)
    )
    _seed_grade(api)
    outside = tmp_path.parent / "id_rsa"
    outside.write_text("ssh-rsa AAAA...")

    response = client.post("/api/grades/gr_a/attachments", headers=auth,
                           json={"path": str(outside)})

    assert response.status_code == 400
    assert client.get("/api/grades/gr_a/attachments",
                      headers=auth).json()["attachments"] == []


def receive_frame(ws):
    import anyio

    async def receive():
        with anyio.fail_after(2):
            return await ws._send_rx.receive()

    return ws.portal.call(receive)


def test_job_done_delivery(api, client, monkeypatch):
    monkeypatch.setattr(api, "ENGINE_TOKEN", "fixture-key")

    done = {"type": "job_done", "job_id": "x", "results": []}
    with client.websocket_connect("/ws/jobs") as ws:
        authenticate(ws)
        progress = {"type": "job_progress", "job_id": "x", "done": 1, "total": 1}
        api._broadcast(progress)
        api._broadcast(done)
        assert receive_event(ws) == progress
        assert receive_event(ws) == done
    assert not api._ws_clients


@pytest.mark.parametrize(
    "frame",
    [None, "{", "[]", '{"type":"auth"}', '{"type":"auth","token":"wrong"}', "ping"],
    ids=["silent", "malformed", "array", "missing", "incorrect", "ping"],
)
def test_jobs_refuses_unauthenticated_frames(api, client, monkeypatch, frame):
    monkeypatch.setattr(api, "ENGINE_TOKEN", "fixture-key")
    monkeypatch.setattr(api, "_AUTH_TIMEOUT", 0.25)
    with client.websocket_connect("/ws/jobs") as ws:
        api._broadcast({"type": "job_done", "job_id": "x", "results": [{}]})
        if frame is not None:
            ws.send_text(frame)
        response = receive_frame(ws)
        assert response["type"] == "websocket.close"
        assert response["code"] == 1008


def test_jobs_never_replays_pending_auth_events(api, client, monkeypatch):
    monkeypatch.setattr(api, "ENGINE_TOKEN", "fixture-key")
    with client.websocket_connect("/ws/jobs") as ws:
        api._broadcast({"type": "job_done", "job_id": "x", "results": [{}]})
        authenticate(ws)
        ws.send_text("ping")
        assert receive_event(ws) == {"type": "pong"}


def receive_event(ws):
    import json

    return json.loads(receive_frame(ws)["text"])


def authenticate(ws):
    ws.send_json({"type": "auth", "token": "fixture-key"})
    assert receive_event(ws) == {"type": "ready"}


@pytest.mark.parametrize("stall", [True, False])
def test_failed_job_socket_is_dropped_without_interrupting_others(api, client, monkeypatch, stall):
    import asyncio

    monkeypatch.setattr(api, "ENGINE_TOKEN", "fixture-key")
    monkeypatch.setattr(api, "_SEND_TIMEOUT", 0.25)

    async def fail(message):
        if stall:
            await asyncio.Event().wait()
        raise OSError

    with client.websocket_connect("/ws/jobs") as slow, client.websocket_connect("/ws/jobs") as live:
        authenticate(slow)
        monkeypatch.setattr(next(iter(api._ws_clients)), "send_json", fail)
        authenticate(live)
        done = {"type": "job_done", "job_id": "x", "results": []}
        api._broadcast(done)
        assert receive_event(live) == done
        assert receive_frame(slow)["type"] == "websocket.close"
        assert len(api._ws_clients) == 1
