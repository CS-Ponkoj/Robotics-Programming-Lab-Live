"""Four-level hint policy (2026-12-13): order, leakage, records, displays.

Levels: L1 orientation, L2 conceptual, L3 diagnostic, L4 corrective (a repair
strategy and a way to test it). No level may give a directly reproducible
repair. Every hint is stored with its research context, and the app confirms
each time a card is on screen.
"""

import csv
import io
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

import tutor as tutor_module
from ai_policy import AiAccess
from app import create_app
from config import Settings
from hint_records import MAX_DISPLAYS_PER_HINT
from models import Assignment, HintDisplay, HintInteraction, Submission
from ros2_feedback import HINT_LADDERS
from tutor import _DIRECT_REPAIR, _PRESCRIBED_FIX, HINT_POLICY_VERSION, TutorService

STUDENT = ("hint-level-student", "Hint-Level-Student-5521")
OTHER = ("hint-level-other", "Hint-Level-Other-7734")


# ---------------------------------------------------------------- helpers

def _ai_output(**fields):
    output = {
        "diagnosis": "Your robot kept driving while the wall was 0.2 m away.",
        "misconception": "", "answer": "",
        "debugging_steps": ["Read the condition in your scan callback."],
        "guiding_question": "Which branch runs when the closest reading is 0.2?",
        "hint": "Look at the comparison that decides between driving and stopping.",
        "next_action": "Rerun the tests.",
    }
    output.update(fields)
    return output


def _fake_client(output, captured=None, error=None):
    def create(**kwargs):
        if captured is not None:
            captured.update(kwargs)
        if error is not None:
            raise error
        return SimpleNamespace(output_text=json.dumps(output))
    return SimpleNamespace(responses=SimpleNamespace(create=create))


def _ros_assignment(stable_id="ros2-wall-stop", version=6):
    return Assignment(
        stable_id=stable_id, version=version, title="ROS assignment",
        description="", learning_objectives=[], misconceptions=[],
        tutoring_rules={}, language="python-ros2", grader_type="ros2_topic",
    )


def _ros_submission(*failures):
    """failures: (label, hint_key) pairs, all failing, in grader order."""
    return Submission(
        code="def build_node():\n    return None\n",
        evidence={
            "execution_succeeded": True, "score": 0,
            "tests": [
                {"label": label, "passed": False, "hint_key": key,
                 "message": f"The grader saw: {label.lower()}."}
                for label, key in failures
            ],
        },
    )


def _card_text(feedback):
    return " ".join([
        feedback.diagnosis, feedback.hint, feedback.guiding_question,
        feedback.next_action, feedback.answer, *feedback.debugging_steps,
    ])


# ------------------------------------------- built-in hints, A7 and A8

A7_SIMPLE = [("Stops before the wall", "wrong-threshold-direction")]
A7_MULTI = [("Drives when the path is clear", "infinity-treated-as-obstacle"),
            ("Stops before the wall", "wrong-threshold-direction")]
A8_SIMPLE = [("Turns toward the open side", "turn-direction-swapped")]
A8_MULTI = [("Publishes a command for every scan", "not-wired"),
            ("Turns toward the open side", "turn-direction-swapped")]
CASES = [
    ("ros2-wall-stop", 6, A7_SIMPLE), ("ros2-wall-stop", 6, A7_MULTI),
    ("ros2-turn-open-side", 4, A8_SIMPLE), ("ros2-turn-open-side", 4, A8_MULTI),
]


@pytest.mark.parametrize("stable_id,version,failures", CASES)
@pytest.mark.parametrize("level", [1, 2, 3, 4])
def test_built_in_cards_stay_within_their_level(stable_id, version, failures, level):
    feedback = TutorService(Settings()).feedback(
        _ros_assignment(stable_id, version), _ros_submission(*failures),
        hint_level=level, use_ai_tutor=False)
    ladder = HINT_LADDERS[failures[0][1]]
    # The first failing check's ladder answers, one step per level.
    assert feedback.hint == ladder.levels[level - 1]
    assert feedback.hint_level == level
    text = _card_text(feedback)
    assert not _DIRECT_REPAIR.search(text), text
    if level < 4:
        assert not _PRESCRIBED_FIX.search(text), text
    # The diagnosis waits for level 3 and the ladder's next action for level 4.
    assert (feedback.diagnosis == ladder.diagnosis) is (level >= 3)
    assert (feedback.next_action == ladder.next_action) is (level == 4)


def test_no_built_in_ladder_step_is_a_direct_repair():
    for key, ladder in HINT_LADDERS.items():
        for text in (*ladder.levels, ladder.diagnosis, ladder.guiding_question,
                     ladder.next_action):
            assert not _DIRECT_REPAIR.search(text), (key, text)
        for text in (*ladder.levels[:3], ladder.diagnosis, ladder.guiding_question):
            assert not _PRESCRIBED_FIX.search(text), (key, text)


# ---------------------------------------------------- AI leakage checks

LEAKS = [
    "Reverse your comparison operator in the scan callback.",
    "Replace >= with <= in your stop check.",
    "Swap the signs of the two turn commands.",
    "Flip the comparison that chooses the speed.",
    "Use front_distance <= self.stop_distance as the condition.",
    "Put the minus in the second branch.",
    "Set angular.z to +self.turn_speed when the left side is open.",
    "Use self.turn_speed in the first branch.",
    "Remove the minus from the turn command.",
    "Make the comparison strict.",
    "Change the operator to less-than.",
]
ALLOWED = [
    "Your node keeps driving when the closest reading is below the stop distance.",
    "The rules say the robot stops when an obstacle is closer than the stop distance.",
    "Reconsider the direction of your comparison, then test readings below, at and above the stop distance.",
    "Rework the mapping from the side with more space to a turn command, and test both sides and a tie.",
    "The robot turned right when the left side had more space.",
]


@pytest.mark.parametrize("text", LEAKS)
@pytest.mark.parametrize("level", [1, 2, 3, 4])
def test_a_directly_reproducible_repair_is_refused_at_every_level(text, level):
    service = TutorService(Settings(), client=_fake_client(_ai_output(hint=text)))
    feedback = service.feedback(
        _ros_assignment(), _ros_submission(*A7_SIMPLE), hint_level=level)
    assert feedback.source == "fallback"
    assert feedback.hint_level == level
    assert service.last_fallback_reason == "ai_answer_rejected"
    assert "directly reproducible repair" in service.last_fallback_detail
    # The refused raw reply is still kept for review.
    assert text in service.last_model_output


@pytest.mark.parametrize("text", ALLOWED)
def test_a_diagnosis_or_public_rule_is_not_leakage(text):
    service = TutorService(Settings(), client=_fake_client(_ai_output(hint=text)))
    feedback = service.feedback(
        _ros_assignment(), _ros_submission(*A7_SIMPLE), hint_level=4)
    assert feedback.source == "openai", service.last_fallback_detail
    assert feedback.hint == text


# -------------------------------------------------------- AI fallbacks

def test_ai_off_gives_the_built_in_hint_for_the_same_level():
    service = TutorService(Settings())
    feedback = service.feedback(_ros_assignment(), _ros_submission(*A8_SIMPLE),
                                hint_level=3, use_ai_tutor=False)
    assert feedback.source == "fallback" and feedback.hint_level == 3
    assert feedback.hint == HINT_LADDERS["turn-direction-swapped"].levels[2]
    assert service.last_fallback_reason == "ai_switch_off"
    assert service.last_model_input is None


def test_provider_error_gives_the_built_in_hint_and_keeps_the_input():
    service = TutorService(Settings(), client=_fake_client(
        None, error=TimeoutError("provider timed out")))
    feedback = service.feedback(_ros_assignment(), _ros_submission(*A7_SIMPLE),
                                hint_level=2)
    assert feedback.source == "fallback" and feedback.hint_level == 2
    assert service.last_fallback_reason == "provider_error"
    assert service.last_model_input["input"]["hint_level"] == 2
    assert service.last_model_output == ""


# ------------------------------------------------- cumulative disclosure

def test_the_ai_receives_the_runs_earlier_hints():
    captured = {}
    earlier = [{"level": level, "type": "progressive_hint", "student_question": "",
                "diagnosis": "", "hint": f"Level {level} text.", "answer": "",
                "next_action": ""} for level in (1, 2, 3)]
    service = TutorService(Settings(), client=_fake_client(_ai_output(), captured))
    service.feedback(_ros_assignment(), _ros_submission(*A7_SIMPLE),
                     hint_level=4, previous_hints=earlier)
    sent = json.loads(captured["input"])
    assert sent["previous_hints"] == earlier
    assert service.last_model_input["input"]["previous_hints"] == earlier
    assert "never supply the last missing step" in captured["instructions"]


# ---------------------------------------------------- app: order, records

@pytest.fixture()
def client(tmp_path):
    accounts = tmp_path / "study_accounts.json"
    accounts.write_text(json.dumps({"version": 1, "accounts": [
        {"login_id": login, "temporary_password": password, "role": "student",
         "participant_code": code, "active": True, "demo": False}
        for (login, password), code in ((STUDENT, "P-101"), (OTHER, "P-102"))
    ]}), encoding="utf-8")
    settings = Settings(database_url="sqlite://", openai_api_key=None,
                        admin_api_token="test-admin", study_accounts_file=accounts)
    app = create_app(settings=settings, database_url="sqlite://")
    with TestClient(app) as test_client:
        test_client.app_ref = app
        yield test_client


def _login(client, login, password):
    response = client.post("/auth/login", json={"login_id": login, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['token']}"}, response.json()["user"]


def _ai_mode(client, user):
    assert client.patch(f"/admin/students/{user['id']}",
                        headers={"X-Admin-Token": "test-admin"},
                        json={"feedback_mode": "tdd_ai"}).status_code == 200


def _run(client, headers):
    starter = client.get("/assignments/1", headers=headers).json()["starter_code"]
    response = client.post("/assignments/1/submit", headers=headers,
                           json={"code": starter, "use_ai_tutor": False})
    assert response.status_code == 200, response.text
    return response.json()["submission_id"]


def _hint(client, headers, submission_id, level, use_ai=False):
    return client.post("/assignments/1/hint", headers=headers, json={
        "submission_id": submission_id, "hint_level": level, "use_ai_tutor": use_ai})


def _rows(client, submission_id=None):
    session_factory = client.app_ref.state.SessionLocal
    with session_factory() as session:
        query = select(HintInteraction).order_by(HintInteraction.created_at)
        if submission_id:
            query = query.where(HintInteraction.submission_id == submission_id)
        return list(session.scalars(query))


def _display_count(client, hint_id):
    with client.app_ref.state.SessionLocal() as session:
        return session.scalar(select(func.count()).select_from(HintDisplay)
                              .where(HintDisplay.hint_interaction_id == hint_id))


def test_hints_go_up_one_level_at_a_time_per_run(client):
    headers, user = _login(client, *STUDENT)
    _ai_mode(client, user)
    run = _run(client, headers)
    skipped = _hint(client, headers, run, 2)
    assert skipped.status_code == 409
    assert "level 1" in skipped.json()["error"]
    assert _rows(client, run) == []  # a refused request stores nothing
    for level in (1, 2, 1, 3, 4):  # asking again at a reached level is fine
        response = _hint(client, headers, run, level)
        assert response.status_code == 200, (level, response.text)
        assert response.json()["hint_level"] == level
    assert _hint(client, headers, run, 5).status_code == 400
    # A new run starts at level 1 again.
    second = _run(client, headers)
    assert _hint(client, headers, second, 2).status_code == 409
    assert _hint(client, headers, second, 1).status_code == 200


def test_fast_escalation_fits_the_rate_limit(client):
    """All four levels on one run in quick succession (study definition)."""
    headers, user = _login(client, *STUDENT)
    _ai_mode(client, user)
    run = _run(client, headers)
    for level in (1, 2, 3, 4):
        assert _hint(client, headers, run, level).status_code == 200


def test_each_hint_record_keeps_its_research_context(client):
    headers, user = _login(client, *STUDENT)
    _ai_mode(client, user)
    run = _run(client, headers)
    ids = []
    for level in (1, 2):
        body = _hint(client, headers, run, level).json()
        assert body["hint_id"]
        ids.append(body["hint_id"])
    first, second = _rows(client, run)
    assert [first.id, second.id] == ids
    stored = second.feedback
    assert second.data_schema_version == 3
    assert stored["requested_level"] == 2 and stored["displayed_level"] == 2
    assert stored["hint_policy_version"] == HINT_POLICY_VERSION
    assert stored["previous_hint_ids"] == [first.id]
    assert stored["requested_at"] <= stored["responded_at"]
    assert stored["interaction_type"] == "progressive_hint"
    # AI was not called (no key): no model input, and the reason is kept.
    assert stored["model_input"] is None and stored["model_output_raw"] == ""
    assert stored["source"] == "fallback" and stored["fallback_reason"]
    assert "hint_id" not in stored


def test_an_ai_hint_stores_the_exact_input_with_earlier_hints(client, monkeypatch):
    headers, user = _login(client, *STUDENT)
    _ai_mode(client, user)
    monkeypatch.setattr("app.ai_access", lambda *args, **kwargs: AiAccess(allowed=True))
    captured = {}
    monkeypatch.setattr(tutor_module, "OpenAI",
                        lambda **kwargs: _fake_client(_ai_output(), captured))
    client.app_ref.state.settings.openai_api_key = "test-key"
    run = _run(client, headers)
    _hint(client, headers, run, 1, use_ai=True)
    response = _hint(client, headers, run, 2, use_ai=True)
    assert response.status_code == 200 and response.json()["source"] == "openai"
    first, second = _rows(client, run)
    stored = second.feedback
    assert stored["model_input"]["input"] == json.loads(captured["input"])
    assert stored["model_input"]["input"]["previous_hints"][0]["level"] == 1
    assert stored["model_input"]["input"]["previous_hints"][0]["hint"] == first.feedback["hint"]
    assert stored["model_output_raw"] == json.dumps(_ai_output())
    assert stored["prompt_version"] and stored["ai_model"]


# --------------------------------------------------- display confirmations

def test_only_the_owner_confirms_a_display_and_repeats_are_kept(client):
    headers, user = _login(client, *STUDENT)
    _ai_mode(client, user)
    hint_id = _hint(client, headers, _run(client, headers), 1).json()["hint_id"]
    assert client.post(f"/hints/{hint_id}/displayed").status_code == 401
    other_headers, _ = _login(client, *OTHER)
    assert client.post(f"/hints/{hint_id}/displayed",
                       headers=other_headers).status_code == 404
    assert client.post("/hints/no-such-hint/displayed",
                       headers=headers).status_code == 404
    for _ in range(2):  # shown, then shown again after reopening Results
        assert client.post(f"/hints/{hint_id}/displayed",
                           headers=headers).status_code == 204
    assert _display_count(client, hint_id) == 2


def test_display_confirmations_are_capped_per_hint(client, monkeypatch):
    import hint_records
    monkeypatch.setattr(hint_records, "MAX_DISPLAYS_PER_HINT", 3)
    headers, user = _login(client, *STUDENT)
    _ai_mode(client, user)
    hint_id = _hint(client, headers, _run(client, headers), 1).json()["hint_id"]
    for _ in range(5):
        assert client.post(f"/hints/{hint_id}/displayed",
                           headers=headers).status_code == 204
    assert _display_count(client, hint_id) == 3
    assert MAX_DISPLAYS_PER_HINT == 50


def test_demo_hints_have_no_id_no_order_check_and_store_nothing(client):
    login = client.post("/auth/demo")
    assert login.status_code == 200
    headers = {"Authorization": f"Bearer {login.json()['token']}"}
    starter = client.get("/assignments/1", headers=headers).json()["starter_code"]
    run = client.post("/assignments/1/run", headers=headers,
                      json={"code": starter}).json()["submission_id"]
    response = _hint(client, headers, run, 2)
    assert response.status_code == 200 and response.json()["hint_id"] == ""
    assert client.post("/hints/anything/displayed", headers=headers).status_code == 204
    assert _rows(client) == []
    with client.app_ref.state.SessionLocal() as session:
        assert session.scalar(select(func.count()).select_from(HintDisplay)) == 0


# ------------------------------------------------------- export privacy

def test_study_data_export_has_the_new_columns_but_never_the_model_input(client, monkeypatch):
    headers, user = _login(client, *STUDENT)
    _ai_mode(client, user)
    monkeypatch.setattr("app.ai_access", lambda *args, **kwargs: AiAccess(allowed=True))
    monkeypatch.setattr(tutor_module, "OpenAI",
                        lambda **kwargs: _fake_client(_ai_output()))
    client.app_ref.state.settings.openai_api_key = "test-key"
    run = _run(client, headers)
    first = _hint(client, headers, run, 1, use_ai=True).json()["hint_id"]
    second = _hint(client, headers, run, 2, use_ai=True).json()["hint_id"]
    client.post(f"/hints/{second}/displayed", headers=headers)
    client.post(f"/hints/{second}/displayed", headers=headers)
    instructor = _login(client, "instructor", "instructor")[0]
    response = client.get("/admin/study-data/ai_questions_and_hints",
                          params={"format": "csv"}, headers=instructor)
    assert response.status_code == 200, response.text
    text = response.content.decode("utf-8-sig")
    rows = {row["hint_id"]: row for row in csv.DictReader(io.StringIO(text))}
    assert rows[second]["requested_level"] == "2"
    assert rows[second]["displayed_level"] == "2"
    assert rows[second]["levels_match"] == "yes"
    assert rows[second]["previous_hint_ids"] == first
    assert rows[second]["display_count"] == "2"
    assert rows[second]["first_displayed_at"]
    assert rows[first]["display_count"] == "0"
    assert rows[second]["hint_policy_version"] == HINT_POLICY_VERSION
    starter = client.get("/assignments/1", headers=headers).json()["starter_code"]
    assert "model_input" not in text and "instructions_sha256" not in text
    assert "previous_hints" not in text
    assert starter.strip().splitlines()[0] not in text
