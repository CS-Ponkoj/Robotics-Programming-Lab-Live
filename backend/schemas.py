from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from data_contracts import (
    CURRENT_DATA_SCHEMA_VERSION,
    ClientLearningEventType,
    ExecutionStatus,
    normalize_assignment_structured_data,
)


class AssignmentProjectFile(BaseModel):
    path: str
    content: str = ""
    editable: bool = False


class AssignmentStudent(BaseModel):
    id: int
    stable_id: str
    version: int
    data_schema_version: Literal[CURRENT_DATA_SCHEMA_VERSION]
    title: str
    description: str
    assignment_html: str
    starter_code: str
    language: str
    learning_objectives: list[str] = Field(default_factory=list)
    public_tests: list[dict[str, Any]] = Field(default_factory=list)
    rubric: list[dict[str, Any]] = Field(default_factory=list)
    simulation_config: dict[str, Any] = Field(default_factory=dict)
    project_files: list[AssignmentProjectFile] = Field(default_factory=list)
    editable_file_path: str | None = None
    has_solution: bool = False
    # Home-page grouping: "old" assignments are earlier test tasks shown in
    # their own panel. They stay fully usable; grading is unchanged.
    collection: Literal["current", "old"] = "current"
    # The number students see for this course (catalog.json course_numbers);
    # None shows the ID. The ID stays the identity for all records.
    display_number: int | None = None
    solution_html: str = ""
    vals: dict[str, Any] = Field(default_factory=dict)
    # Required function name when the ungraded input playground is available.
    playground_function: str | None = None
    # True when this student has saved work for the current version, so the
    # home page can say "Continue" on any computer.
    has_saved_draft: bool = False
    # True only when the server has an AI provider configured. It reveals no
    # key or provider detail; the workspace uses it to offer the AI switch.
    ai_tutor_available: bool = False
    # Why the AI tutor is unavailable, in student words; empty when available.
    ai_tutor_message: str = ""


class AssignmentListResponse(BaseModel):
    assignments: list[AssignmentStudent]


class CodeDraftUpsert(BaseModel):
    assignment_version: int = Field(ge=1)
    code: str = Field(max_length=100_000)


class CodeDraftResponse(BaseModel):
    assignment_id: int
    assignment_version: int
    code: str | None = None
    saved: bool = False
    updated_at: datetime | None = None


class CodeFormatRequest(BaseModel):
    code: str = Field(min_length=1, max_length=100_000)


class CodeFormatResponse(BaseModel):
    code: str
    changed: bool


class SubmissionRequest(BaseModel):
    code: str = Field(min_length=1)
    student_id: str = Field(default="anonymous", max_length=120)
    use_ai_tutor: bool = False
    study_session_id: str | None = Field(default=None, max_length=36)


TestFailureReason = Literal[
    "passed",
    "wrong_all_inputs",
    "wrong_some_inputs",
    "error_on_some_inputs",
    "unsupported_type",
    "not_checked",
]


class TestEvidence(BaseModel):
    test_id: str
    label: str
    passed: bool
    message: str
    visibility: Literal["public", "hidden"] = "hidden"
    # Optional, additive detail; older stored evidence omits these fields.
    reason: TestFailureReason | None = None
    weight: float | None = None
    # Points actually counted when they differ from passed-times-weight,
    # such as supplied-scaffold credit held back until a behavior passes.
    earned_weight: float | None = None
    # The assignment's configured misconception tag for a failed check.
    misconception_tag: str | None = None
    # The observed pattern behind a failed check; selects a built-in hint
    # ladder. Not a research label unless it is also a configured tag.
    hint_key: str | None = None


class TutorFeedback(BaseModel):
    diagnosis: str = ""
    misconception: str = ""
    answer: str = ""
    debugging_steps: list[str] = Field(default_factory=list)
    hint_level: int = 1
    guiding_question: str = ""
    hint: str = ""
    next_action: str = ""
    solution_revealed: bool = False
    source: Literal["openai", "fallback"] = "fallback"
    # The stored hint record, so the app can confirm the card was displayed.
    # Empty for demo sessions, which keep no records.
    hint_id: str = ""


class TutorGeneratedContent(BaseModel):
    """Strict provider output contract before it reaches the student UI."""

    model_config = ConfigDict(extra="forbid")

    diagnosis: str = Field(min_length=1, max_length=500)
    misconception: str = Field(max_length=300)
    answer: str = Field(max_length=700)
    debugging_steps: list[str] = Field(min_length=1, max_length=3)
    guiding_question: str = Field(min_length=1, max_length=400)
    hint: str = Field(min_length=1, max_length=400)
    next_action: str = Field(min_length=1, max_length=300)


class ErrorFrame(BaseModel):
    """One step of the student's own call stack when their code raised."""

    line: int = Field(ge=1)
    name: str


class SubmissionResponse(BaseModel):
    id: int
    submission_id: str
    assignment_version: int
    tested_vals: list[str]
    pass_: bool = Field(serialization_alias="pass")
    unittest_results: list[str]
    unittest_pass_results: list[bool]
    code_exec_result: str
    code_output: str
    ex_success: bool
    execution_status: ExecutionStatus
    score: int
    hint: str = ""
    evidence: list[TestEvidence] = Field(default_factory=list)
    # Outermost call first, like a Python traceback; empty for older runs.
    error_frames: list[ErrorFrame] = Field(default_factory=list)
    tutor_feedback: TutorFeedback | None = None
    feedback_mode: str = "tdd"
    # Hints are given only when the student asks (Hint button or a typed
    # question); this says whether this failed run may ask for one.
    hints_available: bool = False


class SimulationScan(BaseModel):
    angle_min_deg: float
    angle_increment_deg: float
    range_max: float


class SimulationFrame(BaseModel):
    t: float
    x: float
    y: float
    theta: float
    linear: float
    angular: float
    # None means nothing in range (positive infinity on the robot's scan).
    front: float | None = None
    ranges: list[float | None] = Field(default_factory=list, max_length=31)


class SimulationEvent(BaseModel):
    t: float
    type: Literal["started", "stopped", "wall_moved", "resumed", "collided", "finished"]
    front: float | None = None
    walls: list[list[float]] | None = None


class SimulationSensitivity(BaseModel):
    """Drawn beam indices the student's node stopped for in the beam probe."""

    status: Literal["complete", "incomplete", "latched", "not_driving", "no_reply"]
    beams: list[int] = Field(default_factory=list, max_length=31)


class SimulationReplay(BaseModel):
    sensitivity: SimulationSensitivity | None = None
    scan: SimulationScan
    robot_radius: float
    walls: list[list[float]] = Field(max_length=20)
    frames: list[SimulationFrame] = Field(max_length=200)
    events: list[SimulationEvent] = Field(max_length=50)
    outcome: Literal["collided", "never_moved", "stopped", "stopped_and_resumed", "kept_driving"]
    duration_seconds: float


class SimulationResponse(BaseModel):
    """A visual replay only: no submission, score, or test evidence."""

    assignment_version: int
    success: bool
    error: str = ""
    output: str = ""
    simulation: SimulationReplay | None = None


class PlaygroundRequest(BaseModel):
    code: str = Field(min_length=1)
    arguments: str = Field(default="", max_length=2_000)


class PlaygroundValue(BaseModel):
    label: str
    value: Any = None
    display: str = ""


class PlaygroundResponse(BaseModel):
    """Ungraded result of calling the student's function with their inputs."""

    assignment_version: int
    graded: Literal[False] = False
    success: bool
    execution_status: ExecutionStatus
    call: str
    returned: str = ""
    return_count: int | None = None
    expected_return_count: int
    values: list[PlaygroundValue] = Field(default_factory=list)
    arguments: list[Any] = Field(default_factory=list)
    output: str = ""
    error: str = ""


class HintRequest(BaseModel):
    submission_id: str
    hint_level: int = Field(default=1, ge=1, le=4)
    use_ai_tutor: bool = False


class WorkloadSurveySubmission(BaseModel):
    """A Raw NASA-TLX response; ratings are checked in workload_survey."""

    model_config = ConfigDict(extra="forbid")

    ratings: dict[str, Any] = Field(max_length=6)
    trigger: Literal["finished_button", "full_pass_prompt"]
    opened_at: datetime | None = None


class TutorQuestionRequest(BaseModel):
    submission_id: str = Field(min_length=1, max_length=36)
    question: str = Field(min_length=3, max_length=500)
    hint_level: int = Field(default=1, ge=1, le=4)

    @field_validator("question")
    @classmethod
    def normalize_question(cls, value: str) -> str:
        normalized = value.strip()
        if len(normalized) < 3:
            raise ValueError("Question must contain at least 3 visible characters.")
        return normalized


class SolutionRequest(BaseModel):
    submission_id: str


class AdminAssignmentPayload(BaseModel):
    id: int | None = None
    stable_id: str
    version: int = Field(default=1, ge=1)
    data_schema_version: Literal[CURRENT_DATA_SCHEMA_VERSION] = (
        CURRENT_DATA_SCHEMA_VERSION
    )
    title: str
    description: str = ""
    assignment_html: str = ""
    starter_code: str = ""
    language: str = "python"
    status: Literal["draft", "published", "archived"] = "draft"
    learning_objectives: list[str] = Field(default_factory=list)
    execution_settings: dict[str, Any] = Field(default_factory=dict)
    public_tests: list[dict[str, Any]] = Field(default_factory=list)
    rubric: list[dict[str, Any]] = Field(default_factory=list)
    misconceptions: list[dict[str, Any] | str] = Field(default_factory=list)
    tutoring_rules: dict[str, Any] = Field(default_factory=dict)
    simulation_config: dict[str, Any] = Field(default_factory=dict)
    asset_manifest: list[dict[str, Any] | str] = Field(default_factory=list)
    grader_type: str = "python_variables"
    grader_config: dict[str, Any] = Field(default_factory=dict)
    solution_html: str = ""
    reference_solution_path: str | None = None

    @model_validator(mode="after")
    def validate_structured_assignment_fields(self):
        normalized = normalize_assignment_structured_data(self.model_dump())
        for field_name in (
            "learning_objectives",
            "execution_settings",
            "public_tests",
            "rubric",
            "misconceptions",
            "tutoring_rules",
            "simulation_config",
            "asset_manifest",
            "grader_config",
        ):
            setattr(self, field_name, normalized[field_name])
        return self


class LoginRequest(BaseModel):
    login_id: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=1, max_length=128)


class AuthenticatedUser(BaseModel):
    id: str
    login_id: str
    role: Literal["student", "instructor"]
    email: str | None = None
    participant_code: str | None = None
    is_demo: bool = False
    must_change_password: bool = False
    feedback_mode: Literal["traditional", "tdd", "tdd_ai"] = "tdd"


class LoginResponse(BaseModel):
    token: str
    expires_at: datetime
    user: AuthenticatedUser


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


class ForgotPasswordRequest(BaseModel):
    identifier: str = Field(min_length=1, max_length=320)


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=20, max_length=500)
    new_password: str = Field(min_length=8, max_length=128)


class EmailTestRequest(BaseModel):
    recipient: str = Field(min_length=3, max_length=320)


class AdminStudentCreate(BaseModel):
    login_id: str = Field(min_length=1, max_length=120)
    temporary_password: str | None = Field(default=None, min_length=8, max_length=128)
    email: str | None = Field(default=None, max_length=320)
    participant_code: str | None = Field(default=None, max_length=120)
    active: bool = True
    send_invitation_email: bool = False
    feedback_mode: Literal["traditional", "tdd", "tdd_ai"] = "tdd"


class AdminStudentUpdate(BaseModel):
    email: str | None = Field(default=None, max_length=320)
    participant_code: str | None = Field(default=None, max_length=120)
    active: bool | None = None
    feedback_mode: Literal["traditional", "tdd", "tdd_ai"] | None = None


class AdminPasswordReset(BaseModel):
    temporary_password: str | None = Field(default=None, min_length=8, max_length=128)
    send_email: bool = False


class AdminUserResponse(AuthenticatedUser):
    is_active: bool
    created_at: datetime
    last_login_at: datetime | None = None


class AdminStudentCreated(BaseModel):
    user: AdminUserResponse
    temporary_password: str | None = None
    email_sent: bool = False


class StudySessionStartRequest(BaseModel):
    client_session_id: str = Field(min_length=8, max_length=120)


class StudySessionResponse(BaseModel):
    id: str
    participant_code: str | None = None
    started_at: datetime
    last_active_at: datetime
    ended_at: datetime | None = None
    active_seconds: int


class StudyHeartbeatRequest(BaseModel):
    active_seconds: int = Field(ge=1, le=60)
    assignment_id: int | None = Field(default=None, ge=1)
    assignment_version: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def require_assignment_version_pair(self):
        if (self.assignment_id is None) != (self.assignment_version is None):
            raise ValueError(
                "assignment_id and assignment_version must be provided together"
            )
        return self


class LearningEventRequest(BaseModel):
    event_type: ClientLearningEventType
    assignment_id: int | None = Field(default=None, ge=1)
    assignment_version: int | None = Field(default=None, ge=1)
    event_data: dict[str, Any] = Field(default_factory=dict)
    client_occurred_at: datetime | None = None

    @model_validator(mode="after")
    def validate_event_contract(self):
        if (self.assignment_id is None) != (self.assignment_version is None):
            raise ValueError(
                "assignment_id and assignment_version must be provided together"
            )
        return self


FeedbackCategory = Literal["bug", "suggestion", "content", "other"]


class PageFeedbackCreate(BaseModel):
    page: str = Field(min_length=1, max_length=200)
    category: FeedbackCategory
    message: str = Field(min_length=1, max_length=2000)

    @field_validator("page", "message")
    @classmethod
    def strip_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("must not be blank")
        return value


class PageFeedbackStatusUpdate(BaseModel):
    status: Literal["new", "resolved"]


class PageFeedbackResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    page: str
    category: str
    message: str
    status: str
    sender_role: str
    sender_login_id: str | None = None
    created_at: datetime
    resolved_at: datetime | None = None
