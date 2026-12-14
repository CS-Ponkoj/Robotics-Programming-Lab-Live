import logging
import os
import secrets
import threading
import time
from contextlib import asynccontextmanager
from datetime import date, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from pydantic import BaseModel

from course_content_repository import CourseContentRepository

from account_sync import (
    active_instructor_count,
    seed_demo_accounts,
    sync_accounts_from_json,
)
from assignment_repository import (
    AssignmentRepository,
    old_assignment_ids,
    to_admin_payload,
    to_student_assignment,
)
from auth_service import (
    device_category,
    authenticate_user,
    change_password,
    consume_password_reset_token,
    create_password_reset_token,
    create_session,
    create_user,
    generate_temporary_password,
    hash_token,
    normalize_email,
    normalize_login_id,
    normalize_participant_code,
    record_audit,
    revoke_session_token,
    revoke_user_sessions,
    user_for_session_token,
    verify_password,
)
from config import Settings, get_settings
from code_formatting import CodeFormattingError, format_python_code
from data_contracts import (
    classify_execution_status,
    normalize_event_data,
)
from database import Base, build_engine
from email_service import EmailService
from graders import PythonFunctionGrader, PythonVariableGrader, Ros2TopicGrader
from graders.python_function import PlaygroundInputError, parse_playground_arguments
from playground_inputs import parameter_problems
from progress_service import student_assignment_progress
import study_data
import participant_sessions
from models import (
    Assignment,
    AuthSession,
    CodeDraft,
    CourseQuizAttempt,
    HintInteraction,
    PageFeedback,
    StudySession,
    Submission,
    User,
    WorkloadSurvey,
    utc_now,
)
import workload_survey
from research_service import (
    build_research_dataset,
    csv_bytes,
    get_user_study_session,
    participant_label,
    record_learning_event,
    student_research_payload,
    xlsx_bytes,
)
from sandbox import build_sandbox
from simulation_service import run_simulation, simulation_world
from ros2_executor import DockerRos2Executor
from schemas import (
    PageFeedbackCreate,
    PageFeedbackResponse,
    PageFeedbackStatusUpdate,
    AdminAssignmentPayload,
    AdminPasswordReset,
    AdminStudentCreate,
    AdminStudentCreated,
    AdminStudentUpdate,
    AdminUserResponse,
    AssignmentListResponse,
    AssignmentStudent,
    AuthenticatedUser,
    ChangePasswordRequest,
    CodeDraftResponse,
    CodeDraftUpsert,
    CodeFormatRequest,
    CodeFormatResponse,
    EmailTestRequest,
    ForgotPasswordRequest,
    HintRequest,
    LoginRequest,
    LoginResponse,
    LearningEventRequest,
    PlaygroundRequest,
    PlaygroundResponse,
    ResetPasswordRequest,
    SolutionRequest,
    StudyHeartbeatRequest,
    StudySessionResponse,
    StudySessionStartRequest,
    SubmissionRequest,
    SimulationResponse,
    SubmissionResponse,
    TutorQuestionRequest,
    WorkloadSurveySubmission,
)
from metric_catalog import implemented_metric_catalog
from analytics_service import (
    add_assignment_active_time,
    assignment_catalog,
    classroom_analytics_payload,
    current_assignment_active_seconds,
    mark_first_completion,
    paginated_attempts,
)
from tutor import TutorService
from hint_records import (
    confirm_display,
    earlier_hints,
    model_history,
    next_level_error,
    record_hint,
)
from ai_policy import ai_access, approved_assignments
from feedback_modes import (
    NO_HINTS_MESSAGE,
    NO_SIMULATION_MESSAGE,
    NO_TUTOR_MESSAGE,
    SOLUTION_UNAVAILABLE_MESSAGE,
    allows_ai,
    allows_hints,
    allows_simulation,
    feedback_mode_for,
    shape_simulation_response,
    shape_submission_response,
    shows_check_names,
)
from assignment_insights import assignment_insights
from course_settings import (
    AiTutorSettings,
    CatalogSettings,
    get_setting,
    set_setting,
)
from validation import validate_assignment


logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)
BASE_DIR = Path(__file__).resolve().parent
# Extra seconds a study session may report beyond its wall-clock age, so one
# normal heartbeat is never lost to clock or network jitter.
HEARTBEAT_GRACE_SECONDS = 60
# Upper bounds for in-memory security state so it cannot grow without limit.
MAX_TRACKED_LOGIN_KEYS = 10_000
MAX_RATE_LIMIT_KEYS = 50_000
STATIC_DIR = BASE_DIR / "static"
COURSE_CONTENT = CourseContentRepository()


class RequestBodyTooLarge(HTTPException):
    def __init__(self):
        super().__init__(413, "Request body is too large.")


class BodySizeLimitMiddleware:
    """Enforce the body limit on the bytes actually received.

    A Content-Length check alone is bypassed by chunked uploads.
    """

    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        received = 0

        async def limited_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise RequestBodyTooLarge()
            return message

        await self.app(scope, limited_receive, send)


class QuizSubmission(BaseModel):
    quiz_version: str
    choices: dict[str, str]


def create_app(
    settings: Settings | None = None,
    database_url: str | None = None,
    ros2_executor_factory=None,
) -> FastAPI:
    configured = settings or get_settings()
    configured.validate_runtime()
    selected_database_url = database_url or configured.application_database_url
    engine = build_engine(selected_database_url)
    local_session = sessionmaker(bind=engine, expire_on_commit=False)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        if configured.auto_create_schema:
            Base.metadata.create_all(engine)
        with local_session() as session:
            AssignmentRepository(session).sync_seed_assignments()
            seed_demo_accounts(
                session,
                configured.enable_demo_accounts,
                student_password=configured.demo_student_password,
                instructor_password=configured.demo_instructor_password,
            )
            application.state.account_import_report = sync_accounts_from_json(
                session, configured.study_accounts_file
            )
        yield
        engine.dispose()

    application = FastAPI(
        title="Robotics Programming Lab API",
        version="5.0.0",
        lifespan=lifespan,
        docs_url=None if configured.environment.lower() == "production" else "/docs",
        redoc_url=None if configured.environment.lower() == "production" else "/redoc",
        openapi_url=(
            None
            if configured.environment.lower() == "production"
            else "/openapi.json"
        ),
    )
    application.state.settings = configured
    application.state.SessionLocal = local_session
    application.state.email_outbox = []
    application.state.login_failures = {}
    application.state.login_failure_lock = threading.Lock()
    application.state.demo_sessions = {}
    application.state.demo_submissions = {}
    application.state.demo_session_lock = threading.Lock()
    application.state.rate_limits = {}
    application.state.rate_limit_lock = threading.Lock()
    application.state.execution_slots = threading.BoundedSemaphore(
        configured.max_concurrent_executions
    )
    application.state.ros2_executor_factory = ros2_executor_factory or (
        lambda timeout: DockerRos2Executor(
            image=configured.ros2_grader_image,
            timeout_seconds=timeout,
        )
    )
    application.add_middleware(
        CORSMiddleware,
        allow_origins=configured.cors_origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    application.add_middleware(
        BodySizeLimitMiddleware, max_bytes=configured.max_request_bytes
    )

    @application.middleware("http")
    async def security_headers(request: Request, call_next):
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                request_bytes = int(content_length)
            except ValueError:
                return JSONResponse(
                    status_code=400,
                    content={"error": "Invalid Content-Length header."},
                )
            if request_bytes > configured.max_request_bytes:
                return JSONResponse(
                    status_code=413,
                    content={"error": "Request body is too large."},
                )
        response = await call_next(request)
        # Without a charset, browser clients decode JSON as Latin-1 and show
        # printed text such as "→" as mojibake.
        if response.headers.get("content-type") == "application/json":
            response.headers["content-type"] = "application/json; charset=utf-8"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = (
            "camera=(), microphone=(), geolocation=()"
        )
        return response

    @application.exception_handler(HTTPException)
    async def http_error(_request: Request, error: HTTPException):
        return JSONResponse(
            status_code=error.status_code,
            content={"error": str(error.detail)},
            headers=error.headers,
        )

    @application.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, error: RequestValidationError):
        safe_details = [
            {
                "type": item.get("type", "validation_error"),
                "location": [str(part) for part in item.get("loc", ())],
                "message": item.get("msg", "Invalid value."),
            }
            for item in error.errors()
        ]
        return JSONResponse(
            status_code=400,
            content={"error": "Invalid request.", "details": safe_details},
        )

    def session_dependency(request: Request):
        with request.app.state.SessionLocal() as session:
            yield session

    def bearer_token(request: Request) -> str | None:
        authorization = request.headers.get("Authorization", "")
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return None
        return token.strip()

    def demo_session_record(request: Request, token: str | None = None):
        raw_token = token or bearer_token(request)
        if not raw_token:
            return None
        token_hash = hash_token(raw_token)
        now = utc_now()
        with request.app.state.demo_session_lock:
            expired = [
                key
                for key, value in request.app.state.demo_sessions.items()
                if value["expires_at"] <= now
            ]
            for key in expired:
                request.app.state.demo_sessions.pop(key, None)
                stale_submissions = [
                    submission_id
                    for submission_id, entry in request.app.state.demo_submissions.items()
                    if entry["token_hash"] == key
                ]
                for submission_id in stale_submissions:
                    request.app.state.demo_submissions.pop(submission_id, None)
            record = request.app.state.demo_sessions.get(token_hash)
        if record is None:
            return None
        return token_hash, record

    def demo_user_for_token(
        request: Request,
        session: Session,
        token: str | None,
    ) -> User | None:
        record = demo_session_record(request, token)
        if record is None:
            return None
        user = session.get(User, record[1]["user_id"])
        if user is None or not user.is_active or user.role != "student":
            return None
        return user

    def is_ephemeral_demo(request: Request, user: User) -> bool:
        record = demo_session_record(request)
        return bool(record is not None and record[1]["user_id"] == user.id)

    def is_study_student(request: Request, user: User) -> bool:
        """A real student account; the public demo and instructors are not."""
        return user.role == "student" and not is_ephemeral_demo(request, user)

    def shape_student_assignment(
        payload: AssignmentStudent, request: Request, user: User
    ) -> AssignmentStudent:
        """Hide what this account's feedback does not include.

        Study students never get the solution approach (owner decision), so
        has_solution is False for them. Traditional accounts see counts only,
        so the public check labels are left out as well.
        """
        update: dict = {}
        if is_study_student(request, user):
            update["has_solution"] = False
            update["solution_html"] = ""
        mode = feedback_mode_for(user, demo=is_ephemeral_demo(request, user))
        if not shows_check_names(mode):
            update["public_tests"] = []
        return payload.model_copy(update=update) if update else payload

    def reject_demo_research_write(request: Request, user: User) -> None:
        # Demo sessions share the seeded student row, so they must never
        # touch that account's persistent study sessions.
        if is_ephemeral_demo(request, user):
            raise HTTPException(
                409,
                "Demo progress is kept only in this browser session.",
            )

    def create_demo_session(request: Request, user: User):
        raw_token = secrets.token_urlsafe(32)
        token_hash = hash_token(raw_token)
        expires_at = utc_now() + timedelta(
            hours=max(1, request.app.state.settings.auth_session_hours)
        )
        with request.app.state.demo_session_lock:
            if (
                len(request.app.state.demo_sessions)
                >= request.app.state.settings.max_demo_sessions
            ):
                raise HTTPException(
                    503,
                    "The demo is busy. Please try again later.",
                    headers={"Retry-After": "60"},
                )
            request.app.state.demo_sessions[token_hash] = {
                "user_id": user.id,
                "expires_at": expires_at,
            }
        return raw_token, expires_at

    def revoke_demo_session(request: Request, token: str | None) -> bool:
        if not token:
            return False
        token_hash = hash_token(token)
        with request.app.state.demo_session_lock:
            removed = request.app.state.demo_sessions.pop(token_hash, None)
            submission_ids = [
                submission_id
                for submission_id, entry in request.app.state.demo_submissions.items()
                if entry["token_hash"] == token_hash
            ]
            for submission_id in submission_ids:
                request.app.state.demo_submissions.pop(submission_id, None)
        return removed is not None

    def current_user(
        request: Request,
        session: Session = Depends(session_dependency),
    ) -> User:
        token = bearer_token(request)
        user = demo_user_for_token(request, session, token)
        if user is None:
            user = user_for_session_token(session, token)
        if user is None:
            raise HTTPException(401, "Authentication required.")
        return user

    def instructor_user(
        user: User = Depends(current_user),
    ) -> User:
        if user.role != "instructor":
            raise HTTPException(403, "Instructor access required.")
        return user

    def enforce_rate_limit(
        request: Request,
        user: User,
        *,
        bucket: str,
        requests_per_minute: int,
    ) -> None:
        if requests_per_minute <= 0:
            return
        # Authenticated quotas follow the account. Client-controlled forwarding
        # headers must not allow a student to bypass the execution limit.
        demo_record = demo_session_record(request)
        identity = demo_record[0] if demo_record is not None else user.id
        consume_rate_limit(
            request,
            key=f"{bucket}:{identity}",
            requests_per_minute=requests_per_minute,
        )

    def client_address(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    def enforce_client_rate_limit(
        request: Request, *, bucket: str, requests_per_minute: int
    ) -> None:
        """Throttle unauthenticated endpoints by the connecting address."""
        if requests_per_minute <= 0:
            return
        consume_rate_limit(
            request,
            key=f"{bucket}:ip:{client_address(request)}",
            requests_per_minute=requests_per_minute,
        )

    def consume_rate_limit(
        request: Request, *, key: str, requests_per_minute: int
    ) -> None:
        if requests_per_minute <= 0:
            return
        now = time.monotonic()
        cutoff = now - 60.0
        with request.app.state.rate_limit_lock:
            limits = request.app.state.rate_limits
            if len(limits) >= MAX_RATE_LIMIT_KEYS:
                for stale in [
                    name
                    for name, stamps in limits.items()
                    if not stamps or stamps[-1] < cutoff
                ]:
                    limits.pop(stale, None)
            recent = [
                timestamp
                for timestamp in request.app.state.rate_limits.get(key, [])
                if timestamp >= cutoff
            ]
            if len(recent) >= requests_per_minute:
                retry_after = max(1, int(60 - (now - recent[0])))
                request.app.state.rate_limits[key] = recent
                raise HTTPException(
                    429,
                    "Too many requests. Please wait and try again.",
                    headers={"Retry-After": str(retry_after)},
                )
            recent.append(now)
            request.app.state.rate_limits[key] = recent

    def execute_with_capacity(request: Request, operation):
        slots = request.app.state.execution_slots
        if not slots.acquire(blocking=False):
            raise HTTPException(
                503,
                "The grader is busy. Please try again shortly.",
                headers={"Retry-After": "2"},
            )
        try:
            return operation()
        finally:
            slots.release()

    def admin_dependency(
        request: Request,
        x_admin_token: str | None = Header(default=None),
        session: Session = Depends(session_dependency),
    ) -> User | None:
        settings = request.app.state.settings
        token = settings.admin_api_token
        if (
            token
            and x_admin_token
            and secrets.compare_digest(
                x_admin_token.encode("utf-8"), token.encode("utf-8")
            )
        ):
            consume_rate_limit(
                request,
                key="admin:token",
                requests_per_minute=settings.admin_requests_per_minute,
            )
            return None
        if x_admin_token:
            enforce_client_rate_limit(
                request,
                bucket="admin-token-failure",
                requests_per_minute=settings.auth_requests_per_minute,
            )
        bearer = bearer_token(request)
        user = demo_user_for_token(request, session, bearer)
        if user is None:
            user = user_for_session_token(session, bearer)
        if user is not None:
            if user.role == "instructor":
                enforce_rate_limit(
                    request,
                    user,
                    bucket="admin",
                    requests_per_minute=settings.admin_requests_per_minute,
                )
                return user
            raise HTTPException(403, "Instructor access required.")
        if x_admin_token:
            raise HTTPException(401, "Invalid instructor token.")
        raise HTTPException(401, "Instructor authentication required.")

    def user_payload(user: User, *, is_demo: bool | None = None) -> dict:
        return AuthenticatedUser(
            id=user.id,
            login_id=user.login_id,
            role=user.role,
            email=user.email,
            participant_code=user.participant_code,
            is_demo=user.is_demo if is_demo is None else is_demo,
            must_change_password=user.must_change_password,
            feedback_mode=feedback_mode_for(user),
        ).model_dump()

    def demo_user_payload(user: User) -> dict:
        # Never expose the shared seeded account's identifiers to demo users.
        return AuthenticatedUser(
            id="demo",
            login_id=user.login_id,
            role=user.role,
            is_demo=True,
        ).model_dump()

    def admin_user_payload(user: User) -> dict:
        return AdminUserResponse(
            **user_payload(user),
            is_active=user.is_active,
            created_at=user.created_at,
            last_login_at=user.last_login_at,
        ).model_dump()

    def send_password_email(
        request: Request,
        session: Session,
        user: User,
        *,
        purpose: str,
    ) -> bool:
        if not user.email:
            return False
        settings = request.app.state.settings
        raw_token = create_password_reset_token(
            session,
            user,
            duration_minutes=(
                settings.invitation_link_hours * 60
                if purpose == "account_activation"
                else settings.password_reset_minutes
            ),
            purpose=purpose,
        )
        return EmailService(
            request.app.state.settings, request.app.state.email_outbox
        ).send_password_link(
            email=user.email,
            login_id=user.login_id,
            token=raw_token,
            purpose=purpose,
        )

    def get_assignment_or_404(
        session: Session, assignment_id: int, include_drafts: bool = False
    ) -> Assignment:
        assignment = AssignmentRepository(session).get(
            assignment_id, include_drafts=include_drafts
        )
        if assignment is None:
            raise HTTPException(404, "Assignment not found.")
        return assignment

    def grader_for(assignment: Assignment, request: Request):
        settings_value = request.app.state.settings
        timeout = float(
            (assignment.execution_settings or {}).get(
                "timeout_seconds", settings_value.execution_timeout_seconds
            )
        )
        if assignment.grader_type == "ros2_topic":
            return Ros2TopicGrader(
                request.app.state.ros2_executor_factory(timeout)
            )
        if assignment.grader_type not in {"python_function", "python_variables"}:
            raise HTTPException(422, f"Unsupported grader: {assignment.grader_type}.")
        sandbox = build_sandbox(
            settings_value.sandbox_backend,
            settings_value.sandbox_image,
            timeout,
            remote_url=settings_value.sandbox_url,
            remote_api_token=settings_value.sandbox_api_token,
            remote_http_timeout_seconds=(
                settings_value.sandbox_http_timeout_seconds
            ),
        )
        if assignment.grader_type == "python_function":
            return PythonFunctionGrader(sandbox)
        return PythonVariableGrader(sandbox)

    def require_code(request_body: SubmissionRequest, request: Request) -> None:
        if not request_body.code.strip():
            raise HTTPException(400, "A non-empty code string is required.")

    def reject_oversized_submission(
        request: Request,
        session: Session,
        assignment: Assignment,
        body: SubmissionRequest,
        mode: str,
        user: User,
        study_session: StudySession | None,
    ) -> None:
        if len(body.code) <= request.app.state.settings.max_submission_chars:
            return
        submission = Submission(
            id=str(uuid4()),
            assignment_id=assignment.id,
            assignment_version=assignment.version,
            data_schema_version=assignment.data_schema_version,
            student_id=user.login_id,
            user_id=user.id,
            study_session_id=study_session.id if study_session else None,
            mode=mode,
            feedback_mode=feedback_mode_for(
                user, demo=is_ephemeral_demo(request, user)
            ),
            code="",
            execution_succeeded=False,
            execution_status="rejected",
            passed=False,
            score=0,
            active_seconds_at_attempt=(
                None
                if is_ephemeral_demo(request, user)
                else current_assignment_active_seconds(
                    session,
                    user=user,
                    assignment_id=assignment.id,
                    assignment_version=assignment.version,
                )
            ),
            evidence={
                "data_schema_version": assignment.data_schema_version,
                "execution_succeeded": False,
                "execution_status": "rejected",
                "passed": False,
                "score": 0,
                "rejection_reason": "size_limit",
                "tests": [],
            },
        )
        if not is_ephemeral_demo(request, user):
            session.add(submission)
            session.commit()
            session.refresh(submission)
            record_submission_event(
                session,
                study_session=study_session,
                user=user,
                assignment=assignment,
                submission=submission,
                ai_tutor_requested=False,
            )
        raise HTTPException(413, "Submitted code is too large.")

    def store_submission(
        request: Request,
        session: Session,
        assignment: Assignment,
        body: SubmissionRequest,
        mode: str,
        result,
        user: User,
        study_session: StudySession | None,
    ) -> Submission:
        evidence = {
            "data_schema_version": assignment.data_schema_version,
            "execution_succeeded": result.execution_succeeded,
            "execution_status": result.execution_status.value,
            "passed": result.passed,
            "score": result.score,
            "execution_error": result.execution_error,
            "code_output": result.code_output,
            "tested_names": result.tested_names,
            "tests": [item.model_dump() for item in result.evidence],
            # Line numbers and function names from the student's own code.
            "error_frames": result.error_frames,
        }
        submission = Submission(
            id=str(uuid4()),
            assignment_id=assignment.id,
            assignment_version=assignment.version,
            data_schema_version=assignment.data_schema_version,
            student_id=user.login_id,
            user_id=user.id,
            study_session_id=study_session.id if study_session else None,
            mode=mode,
            feedback_mode=feedback_mode_for(
                user, demo=is_ephemeral_demo(request, user)
            ),
            code=body.code,
            execution_succeeded=result.execution_succeeded,
            execution_status=result.execution_status.value,
            passed=result.passed,
            score=result.score,
            active_seconds_at_attempt=(
                None
                if is_ephemeral_demo(request, user)
                else current_assignment_active_seconds(
                    session,
                    user=user,
                    assignment_id=assignment.id,
                    assignment_version=assignment.version,
                )
            ),
            evidence=evidence,
        )
        if is_ephemeral_demo(request, user):
            token_record = demo_session_record(request)
            if token_record is None:
                raise HTTPException(401, "Demo session has expired.")
            with request.app.state.demo_session_lock:
                request.app.state.demo_submissions[submission.id] = {
                    "token_hash": token_record[0],
                    "submission": submission,
                }
            return submission
        session.add(submission)
        session.commit()
        session.refresh(submission)
        return submission

    def study_session_for_submission(
        request: Request,
        session: Session,
        body: SubmissionRequest,
        user: User,
    ) -> StudySession | None:
        if is_ephemeral_demo(request, user):
            return None
        value = get_user_study_session(session, body.study_session_id, user)
        if body.study_session_id and value is None:
            raise HTTPException(404, "Study session not found.")
        return value

    def submission_for_request(
        request: Request,
        session: Session,
        user: User,
        submission_id: str,
        assignment_id: int,
        assignment_version: int | None = None,
    ) -> Submission | None:
        if is_ephemeral_demo(request, user):
            token_record = demo_session_record(request)
            if token_record is None:
                return None
            with request.app.state.demo_session_lock:
                entry = request.app.state.demo_submissions.get(submission_id)
            if entry is None or entry["token_hash"] != token_record[0]:
                return None
            submission = entry["submission"]
            if submission.assignment_id != assignment_id:
                return None
            if (
                assignment_version is not None
                and submission.assignment_version != assignment_version
            ):
                return None
            return submission
        conditions = [
            Submission.id == submission_id,
            Submission.assignment_id == assignment_id,
        ]
        if assignment_version is not None:
            conditions.append(Submission.assignment_version == assignment_version)
        return session.scalar(select(Submission).where(*conditions))

    def record_submission_event(
        session: Session,
        *,
        study_session: StudySession | None,
        user: User,
        assignment: Assignment,
        submission: Submission,
        ai_tutor_requested: bool,
    ) -> None:
        mark_first_completion(session, user=user, submission=submission)
        if study_session is None:
            session.commit()
            return
        record_learning_event(
            session,
            study_session=study_session,
            user=user,
            event_type=(
                "assignment_run" if submission.mode == "run" else "assignment_submitted"
            ),
            assignment_id=assignment.id,
            assignment_version=assignment.version,
            event_data={
                "submission_id": submission.id,
                "execution_succeeded": submission.execution_succeeded,
                "execution_status": submission.execution_status,
                "passed": submission.passed,
                "score": submission.score,
                "ai_tutor_requested": ai_tutor_requested,
                "feedback_mode": submission.feedback_mode,
            },
        )

    def response_for(
        assignment: Assignment,
        submission: Submission,
        tutor_feedback=None,
        *,
        demo: bool = False,
    ) -> dict:
        evidence = submission.evidence
        tests = evidence.get("tests", [])
        mode = submission.feedback_mode or "tdd"
        response = SubmissionResponse(
            id=assignment.id,
            submission_id=submission.id,
            assignment_version=submission.assignment_version,
            tested_vals=evidence.get("tested_names", []),
            pass_=submission.passed,
            unittest_results=[item.get("message", "") for item in tests],
            unittest_pass_results=[
                bool(item.get("passed", False)) for item in tests
            ],
            code_exec_result=evidence.get("execution_error", ""),
            code_output=evidence.get("code_output", ""),
            ex_success=submission.execution_succeeded,
            execution_status=submission.execution_status,
            score=submission.score,
            hint=tutor_feedback.hint if tutor_feedback else "",
            evidence=tests,
            error_frames=evidence.get("error_frames", []),
            tutor_feedback=tutor_feedback,
            # Hints only on request: a run never shows one by itself.
            hints_available=(
                not submission.passed and allows_hints(mode, demo=demo)
            ),
        )
        return shape_submission_response(
            response.model_dump(by_alias=True), mode, demo=demo
        )

    @application.get("/health")
    def health():
        try:
            with engine.connect() as connection:
                connection.execute(select(1))
        except Exception as error:
            logger.exception("Database health check failed.")
            raise HTTPException(503, "Database unavailable.") from error
        response = {
            "status": "ok",
            "api_version": "5.0.0",
        }
        if configured.environment.lower() == "production":
            response["release"] = os.getenv("RENDER_GIT_COMMIT", "unknown")[:12]
        else:
            response.update(
                {
                    "database": engine.dialect.name,
                    "sandbox": configured.sandbox_backend,
                }
            )
        return response

    @application.post("/auth/login", response_model=LoginResponse)
    def login(
        body: LoginRequest,
        request: Request,
        session: Session = Depends(session_dependency),
    ):
        enforce_client_rate_limit(
            request,
            bucket="auth",
            requests_per_minute=request.app.state.settings.auth_requests_per_minute,
        )
        login_id = normalize_login_id(body.login_id)
        # Lock out an account only for the address that keeps failing, so a
        # stranger cannot lock the real owner out of their account.
        failure_key = f"{login_id}|{client_address(request)}"
        failures = request.app.state.login_failures
        cutoff = utc_now() - timedelta(minutes=15)
        with request.app.state.login_failure_lock:
            recent_failures = [
                value for value in failures.get(failure_key, []) if value >= cutoff
            ]
        if len(recent_failures) >= 5:
            raise HTTPException(429, "Too many login attempts. Try again later.")
        user = authenticate_user(session, login_id, body.password)
        with request.app.state.login_failure_lock:
            if user is None:
                if len(failures) >= MAX_TRACKED_LOGIN_KEYS:
                    for stale in [
                        key
                        for key, stamps in failures.items()
                        if not stamps or stamps[-1] < cutoff
                    ]:
                        failures.pop(stale, None)
                    while len(failures) >= MAX_TRACKED_LOGIN_KEYS:
                        failures.pop(next(iter(failures)))
                failures[failure_key] = [*recent_failures, utc_now()]
            else:
                failures.pop(failure_key, None)
        if user is None:
            raise HTTPException(401, "Invalid login ID or password.")
        raw_token, auth_session = create_session(
            session,
            user,
            duration_hours=request.app.state.settings.auth_session_hours,
            device=device_category(request.headers.get("user-agent")),
        )
        record_audit(
            session,
            action="auth.login",
            resource_type="user",
            resource_id=user.id,
            actor_user_id=user.id,
        )
        return {
            "token": raw_token,
            "expires_at": auth_session.expires_at,
            "user": user_payload(user, is_demo=False),
        }

    @application.post("/auth/demo", response_model=LoginResponse)
    def demo_login(
        request: Request,
        session: Session = Depends(session_dependency),
    ):
        if not request.app.state.settings.enable_demo_accounts:
            raise HTTPException(404, "Demo access is not available.")
        enforce_client_rate_limit(
            request,
            bucket="auth",
            requests_per_minute=request.app.state.settings.auth_requests_per_minute,
        )
        user = session.scalar(
            select(User)
            .where(
                User.login_id == "student",
                User.role == "student",
                User.is_active.is_(True),
            )
        )
        if user is None:
            raise HTTPException(503, "Demo student account is unavailable.")
        raw_token, expires_at = create_demo_session(request, user)
        return {
            "token": raw_token,
            "expires_at": expires_at,
            "user": demo_user_payload(user),
        }

    @application.get("/auth/me", response_model=AuthenticatedUser)
    def auth_me(request: Request, user: User = Depends(current_user)):
        if is_ephemeral_demo(request, user):
            return demo_user_payload(user)
        return user_payload(user, is_demo=False)

    @application.post("/auth/logout")
    def logout(
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        token = bearer_token(request)
        if revoke_demo_session(request, token):
            return {"logged_out": True}
        revoke_session_token(session, token)
        record_audit(
            session,
            action="auth.logout",
            resource_type="user",
            resource_id=user.id,
            actor_user_id=user.id,
        )
        return {"logged_out": True}

    @application.post("/auth/change-password")
    def auth_change_password(
        body: ChangePasswordRequest,
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        if is_ephemeral_demo(request, user):
            raise HTTPException(403, "Demo accounts cannot change passwords.")
        if not verify_password(body.current_password, user.password_hash):
            raise HTTPException(400, "Current password is incorrect.")
        change_password(session, user, body.new_password)
        record_audit(
            session,
            action="auth.password_changed",
            resource_type="user",
            resource_id=user.id,
            actor_user_id=user.id,
        )
        return {"password_changed": True, "login_required": True}

    @application.post("/auth/forgot-password", status_code=202)
    def forgot_password(
        body: ForgotPasswordRequest,
        request: Request,
        session: Session = Depends(session_dependency),
    ):
        if not request.app.state.settings.enable_password_reset:
            raise HTTPException(404, "Not found.")
        enforce_client_rate_limit(
            request,
            bucket="auth",
            requests_per_minute=request.app.state.settings.auth_requests_per_minute,
        )
        identifier = body.identifier.strip().lower()
        user = session.scalar(
            select(User).where(
                (User.login_id == normalize_login_id(identifier))
                | (User.email == normalize_email(identifier))
            )
        )
        if user is not None and user.is_active and user.email:
            try:
                send_password_email(
                    request, session, user, purpose="password_reset"
                )
                record_audit(
                    session,
                    action="auth.password_reset_requested",
                    resource_type="user",
                    resource_id=user.id,
                    actor_user_id=None,
                )
            except Exception:
                logger.exception("Password reset email delivery failed.")
        return {
            "message": (
                "If an account matches that information, "
                "a password reset link has been sent."
            )
        }

    @application.post("/auth/reset-password")
    def reset_password(
        body: ResetPasswordRequest,
        request: Request,
        session: Session = Depends(session_dependency),
    ):
        settings = request.app.state.settings
        # Instructor invitations work with email features alone; ordinary
        # self-service reset links still require the password-reset flag.
        if not (settings.enable_password_reset or settings.enable_email_features):
            raise HTTPException(404, "Not found.")
        enforce_client_rate_limit(
            request,
            bucket="auth",
            requests_per_minute=settings.auth_requests_per_minute,
        )
        consumed = consume_password_reset_token(session, body.token)
        if consumed is None:
            raise HTTPException(400, "The password reset link is invalid or expired.")
        reset_token, user = consumed
        activation = reset_token.purpose == "account_activation"
        if not (
            (activation and settings.enable_email_features)
            or (not activation and settings.enable_password_reset)
        ):
            raise HTTPException(400, "The password reset link is invalid or expired.")
        change_password(session, user, body.new_password)
        record_audit(
            session,
            action="auth.password_reset_completed",
            resource_type="user",
            resource_id=user.id,
            actor_user_id=user.id,
            details={"purpose": reset_token.purpose},
        )
        return {"password_reset": True, "login_required": True}

    @application.post(
        "/research/sessions",
        response_model=StudySessionResponse,
        status_code=201,
    )
    def start_study_session(
        body: StudySessionStartRequest,
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        if user.role != "student":
            raise HTTPException(403, "Student access required.")
        if is_ephemeral_demo(request, user):
            raise HTTPException(
                409,
                "Demo progress is kept only in this browser session.",
            )
        client_session_id = body.client_session_id.strip()
        existing = session.scalar(
            select(StudySession).where(
                StudySession.user_id == user.id,
                StudySession.client_session_id == client_session_id,
            )
        )
        if existing is not None:
            return existing
        study_session = StudySession(
            user_id=user.id,
            client_session_id=client_session_id,
            participant_code=user.participant_code,
        )
        session.add(study_session)
        session.commit()
        session.refresh(study_session)
        return study_session

    @application.post(
        "/research/sessions/{study_session_id}/heartbeat",
        response_model=StudySessionResponse,
    )
    def study_heartbeat(
        study_session_id: str,
        body: StudyHeartbeatRequest,
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        reject_demo_research_write(request, user)
        study_session = get_user_study_session(session, study_session_id, user)
        if study_session is None:
            raise HTTPException(404, "Study session not found.")
        if study_session.ended_at is not None:
            raise HTTPException(409, "Study session has ended.")
        if body.assignment_id is not None:
            assignment = get_assignment_or_404(session, body.assignment_id)
            if (
                body.assignment_version is not None
                and body.assignment_version != assignment.version
            ):
                raise HTTPException(409, "Assignment version is no longer current.")
        now = utc_now()
        started_at = study_session.started_at
        if started_at.tzinfo is None:
            started_at = started_at.replace(tzinfo=timezone.utc)
        # Total reported activity can never exceed the session's real age.
        budget = (
            int((now - started_at).total_seconds())
            + HEARTBEAT_GRACE_SECONDS
            - (study_session.active_seconds or 0)
        )
        credited = max(0, min(body.active_seconds, budget))
        study_session.active_seconds = (study_session.active_seconds or 0) + credited
        study_session.last_active_at = now
        if body.assignment_id is not None and body.assignment_version is not None:
            add_assignment_active_time(
                session,
                user=user,
                assignment_id=body.assignment_id,
                assignment_version=body.assignment_version,
                active_seconds=credited,
                occurred_at=study_session.last_active_at,
            )
        session.commit()
        session.refresh(study_session)
        return study_session

    @application.post(
        "/research/sessions/{study_session_id}/events",
        status_code=201,
    )
    def create_learning_event(
        study_session_id: str,
        body: LearningEventRequest,
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        import json

        reject_demo_research_write(request, user)
        study_session = get_user_study_session(session, study_session_id, user)
        if study_session is None:
            raise HTTPException(404, "Study session not found.")
        if study_session.ended_at is not None:
            raise HTTPException(409, "Study session has ended.")
        if len(json.dumps(body.event_data)) > 4_000:
            raise HTTPException(413, "Learning event data is too large.")
        try:
            event_data = normalize_event_data(body.event_type.value, body.event_data)
        except ValueError as error:
            raise HTTPException(400, "Learning event data is invalid.") from error
        if body.assignment_id is not None:
            assignment = get_assignment_or_404(session, body.assignment_id)
            if body.assignment_version not in {None, assignment.version}:
                raise HTTPException(409, "Assignment version is no longer current.")
        event = record_learning_event(
            session,
            study_session=study_session,
            user=user,
            event_type=body.event_type,
            assignment_id=body.assignment_id,
            assignment_version=body.assignment_version,
            event_data=event_data,
            client_occurred_at=body.client_occurred_at,
        )
        return {"event_id": event.id, "recorded": True}

    @application.post(
        "/research/sessions/{study_session_id}/end",
        response_model=StudySessionResponse,
    )
    def end_study_session(
        study_session_id: str,
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        reject_demo_research_write(request, user)
        study_session = get_user_study_session(session, study_session_id, user)
        if study_session is None:
            raise HTTPException(404, "Study session not found.")
        if study_session.ended_at is None:
            study_session.ended_at = utc_now()
            study_session.last_active_at = utc_now()
            session.commit()
            session.refresh(study_session)
        return study_session

    @application.get("/research/me")
    def my_research_data(
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        if user.role != "student":
            raise HTTPException(403, "Student access required.")
        if is_ephemeral_demo(request, user):
            raise HTTPException(
                409,
                "Demo progress is temporary and has no saved research data.",
            )
        return student_research_payload(session, user)

    @application.get("/research/metrics")
    def research_metric_catalog(
        _user: User = Depends(current_user),
    ):
        return implemented_metric_catalog()

    @application.get("/research/me/attempts")
    def my_attempt_history(
        request: Request,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=100),
        assignment_id: int | None = Query(default=None, ge=1),
        assignment_version: int | None = Query(default=None, ge=1),
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        if user.role != "student":
            raise HTTPException(403, "Student access required.")
        if is_ephemeral_demo(request, user):
            raise HTTPException(
                409,
                "Demo progress is temporary and has no saved research data.",
            )
        return paginated_attempts(
            session,
            user=user,
            page=page,
            page_size=page_size,
            assignment_id=assignment_id,
            assignment_version=assignment_version,
        )

    @application.get("/me/assignment-progress")
    def my_assignment_progress(
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        # Identity comes from the session; no student ID is accepted.
        if user.role != "student":
            raise HTTPException(403, "Student access required.")
        if is_ephemeral_demo(request, user):
            raise HTTPException(
                409,
                "Demo progress is temporary and is not saved on the server.",
            )
        return {"assignments": student_assignment_progress(session, user)}

    def feedback_payload(feedback: PageFeedback, login_id: str | None) -> dict:
        return PageFeedbackResponse.model_validate(feedback).model_copy(
            update={"sender_login_id": login_id}
        ).model_dump()

    @application.post("/feedback", status_code=201)
    def submit_page_feedback(
        body: PageFeedbackCreate,
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        enforce_rate_limit(
            request, user, bucket="feedback", requests_per_minute=5
        )
        demo = is_ephemeral_demo(request, user)
        feedback = PageFeedback(
            # Demo visitors share one seeded account, so their feedback is
            # stored without a sender instead of being credited to it.
            user_id=None if demo else user.id,
            sender_role="demo" if demo else user.role,
            page=body.page,
            category=body.category,
            message=body.message,
        )
        session.add(feedback)
        session.commit()
        return {"id": feedback.id, "status": "received"}

    @application.get("/admin/feedback")
    def admin_list_feedback(
        status: str | None = Query(default=None, pattern="^(new|resolved)$"),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=100),
        session: Session = Depends(session_dependency),
        _actor: User | None = Depends(admin_dependency),
    ):
        filters = [PageFeedback.status == status] if status else []
        total = session.scalar(
            select(func.count()).select_from(PageFeedback).where(*filters)
        )
        new_count = session.scalar(
            select(func.count())
            .select_from(PageFeedback)
            .where(PageFeedback.status == "new")
        )
        rows = session.execute(
            select(PageFeedback, User.login_id)
            .outerjoin(User, User.id == PageFeedback.user_id)
            .where(*filters)
            .order_by(PageFeedback.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        return {
            "items": [feedback_payload(row[0], row[1]) for row in rows],
            "total": total or 0,
            "new_count": new_count or 0,
            "page": page,
            "page_size": page_size,
        }

    @application.patch("/admin/feedback/{feedback_id}")
    def admin_update_feedback(
        feedback_id: str,
        body: PageFeedbackStatusUpdate,
        session: Session = Depends(session_dependency),
        _actor: User | None = Depends(admin_dependency),
    ):
        feedback = session.get(PageFeedback, feedback_id)
        if feedback is None:
            raise HTTPException(404, "Feedback not found.")
        feedback.status = body.status
        feedback.resolved_at = utc_now() if body.status == "resolved" else None
        session.commit()
        sender = session.get(User, feedback.user_id) if feedback.user_id else None
        return feedback_payload(feedback, sender.login_id if sender else None)

    @application.get("/admin/sign-in-history")
    def admin_sign_in_history(
        user_id: str | None = Query(default=None, max_length=36),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=100),
        session: Session = Depends(session_dependency),
        _actor: User | None = Depends(admin_dependency),
    ):
        filters = [AuthSession.user_id == user_id] if user_id else []
        total = session.scalar(
            select(func.count()).select_from(AuthSession).where(*filters)
        )
        rows = session.execute(
            select(AuthSession, User.login_id, User.role)
            .join(User, User.id == AuthSession.user_id)
            .where(*filters)
            .order_by(AuthSession.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        now = utc_now()

        def as_utc(value):
            # SQLite returns naive datetimes; stored values are always UTC.
            return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value

        items = []
        for auth_session, login_id, role in rows:
            if auth_session.revoked_at is not None:
                state = "signed_out"
            elif as_utc(auth_session.expires_at) <= now:
                state = "expired"
            else:
                state = "active"
            items.append(
                {
                    "session_id": auth_session.id,
                    "user_id": auth_session.user_id,
                    "login_id": login_id,
                    "role": role,
                    "signed_in_at": as_utc(auth_session.created_at),
                    "last_active_at": as_utc(auth_session.last_used_at),
                    "signed_out_at": (
                        as_utc(auth_session.revoked_at)
                        if auth_session.revoked_at
                        else None
                    ),
                    "expires_at": as_utc(auth_session.expires_at),
                    "device": auth_session.device,
                    "state": state,
                }
            )
        return {
            "items": items,
            "total": total or 0,
            "page": page,
            "page_size": page_size,
        }

    @application.get("/admin/research/summary")
    def admin_research_summary(
        session: Session = Depends(session_dependency),
        _actor: User | None = Depends(admin_dependency),
    ):
        return classroom_analytics_payload(session)

    @application.get("/admin/research/assignments")
    def admin_assignment_research_summary(
        assignment_id: int | None = Query(default=None, ge=1),
        assignment_version: int | None = Query(default=None, ge=1),
        session: Session = Depends(session_dependency),
        _actor: User | None = Depends(admin_dependency),
    ):
        rows = assignment_catalog(session)
        if assignment_id is not None:
            rows = [row for row in rows if row["assignment_id"] == assignment_id]
        if assignment_version is not None:
            rows = [
                row
                for row in rows
                if row["assignment_version"] == assignment_version
            ]
        return {"assignments": rows}

    @application.get("/admin/research/students/{student_id}")
    def admin_student_research_data(
        student_id: str,
        session: Session = Depends(session_dependency),
        _actor: User | None = Depends(admin_dependency),
    ):
        student = session.get(User, student_id)
        if student is None or student.role != "student" or student.is_demo:
            raise HTTPException(404, "Student account not found.")
        return student_research_payload(session, student)

    @application.get("/admin/research/students/{student_id}/attempts")
    def admin_student_attempt_history(
        student_id: str,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=100),
        assignment_id: int | None = Query(default=None, ge=1),
        assignment_version: int | None = Query(default=None, ge=1),
        session: Session = Depends(session_dependency),
        _actor: User | None = Depends(admin_dependency),
    ):
        student = session.get(User, student_id)
        if student is None or student.role != "student" or student.is_demo:
            raise HTTPException(404, "Student account not found.")
        return paginated_attempts(
            session,
            user=student,
            page=page,
            page_size=page_size,
            assignment_id=assignment_id,
            assignment_version=assignment_version,
        )

    @application.get("/admin/research/export")
    def admin_research_export(
        dataset_name: str = "student_summary",
        format: str = "csv",
        session: Session = Depends(session_dependency),
        _actor: User | None = Depends(admin_dependency),
    ):
        dataset = build_research_dataset(session)
        if format == "xlsx":
            content = xlsx_bytes(dataset)
            return Response(
                content=content,
                media_type=(
                    "application/vnd.openxmlformats-officedocument."
                    "spreadsheetml.sheet"
                ),
                headers={
                    "Content-Disposition": (
                        'attachment; filename="robotics_study_dataset.xlsx"'
                    )
                },
            )
        if format != "csv" or dataset_name not in dataset:
            raise HTTPException(400, "Choose a supported research export.")
        content = csv_bytes(dataset[dataset_name])
        return Response(
            content=content,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="{dataset_name}.csv"'
                )
            },
        )

    @application.get("/admin/study-data")
    def admin_study_data_catalog(
        include_test_accounts: bool = False,
        session: Session = Depends(session_dependency),
        _actor: User | None = Depends(admin_dependency),
    ):
        return study_data.catalog_payload(session, include_test_accounts)

    @application.get("/admin/study-data/attempts/{attempt_id}/code")
    def admin_study_data_attempt_code(
        attempt_id: str,
        session: Session = Depends(session_dependency),
        actor: User | None = Depends(admin_dependency),
    ):
        """One attempt's code, for viewing in the app only (never exported)."""
        submission = session.get(Submission, attempt_id)
        student = session.get(User, submission.user_id) if submission else None
        if (
            submission is None
            or student is None
            or student.role != "student"
            or student.is_demo
        ):
            raise HTTPException(404, "Attempt not found.")
        record_audit(
            session,
            action="study_data.code_viewed",
            resource_type="submission",
            resource_id=submission.id,
            actor_user_id=actor.id if actor else None,
        )
        return {
            "attempt_id": submission.id,
            "participant_code": study_data.participant_label(student),
            "assignment_id": submission.assignment_id,
            "assignment_version": submission.assignment_version,
            "score": submission.score,
            "created_at": study_data.iso_utc(submission.created_at),
            "code": submission.code,
        }

    @application.get("/admin/study-data/participants/{student_id}/sessions")
    def admin_study_data_participant_sessions(
        student_id: str,
        format: str = Query(default="json", pattern="^(json|csv)$"),
        session: Session = Depends(session_dependency),
        actor: User | None = Depends(admin_dependency),
    ):
        """One student's study sessions, each as a timeline (no code)."""
        student = session.get(User, student_id[:36])
        if student is None or student.role != "student" or student.is_demo:
            raise HTTPException(404, "Participant not found.")
        payload = participant_sessions.participant_sessions(session, student)
        if format == "json":
            return payload
        record_audit(
            session,
            action="study_data.exported",
            resource_type="study_data_table",
            resource_id="participant_sessions",
            actor_user_id=actor.id if actor else None,
            details={"one_participant": True},
        )
        name = "".join(
            char if char.isalnum() or char in "-_" else "_"
            for char in student.login_id
        )[:60]
        return Response(
            content=participant_sessions.participant_sessions_csv(payload),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="sessions_{name}.csv"'
                )
            },
        )

    @application.get("/admin/study-data/{table_name}")
    def admin_study_data_table(
        table_name: str,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=50, ge=1, le=200),
        sort: str | None = Query(default=None, pattern="^[a-z_]{1,60}$"),
        order: str = Query(default="desc", pattern="^(asc|desc)$"),
        student_id: str | None = Query(default=None, max_length=36),
        assignment_id: int | None = Query(default=None, ge=1),
        feedback_mode: str | None = Query(
            default=None, pattern="^(traditional|tdd|tdd_ai)$"
        ),
        date_from: date | None = None,
        date_to: date | None = None,
        include_test_accounts: bool = False,
        format: str = Query(default="json", pattern="^(json|csv)$"),
        session: Session = Depends(session_dependency),
        actor: User | None = Depends(admin_dependency),
    ):
        table = study_data.TABLES_BY_NAME.get(table_name)
        if table is None:
            raise HTTPException(404, "Choose one of the study data tables.")
        if date_from and date_to and date_from > date_to:
            raise HTTPException(400, "The start date must be on or before the end date.")
        filters = study_data.Filters(
            student_id=student_id or None,
            assignment_id=assignment_id,
            feedback_mode=feedback_mode,
            date_from=date_from,
            date_to=date_to,
            include_test_accounts=include_test_accounts,
        )
        descending = order == "desc"
        if format == "csv":
            try:
                content = study_data.csv_payload(
                    session, table, filters, sort, descending
                )
            except study_data.TableTooLarge:
                raise HTTPException(
                    413,
                    "This table is too large for one CSV. Narrow the filters "
                    "(for example by date or assignment) and download again.",
                ) from None
            record_audit(
                session,
                action="study_data.exported",
                resource_type="study_data_table",
                resource_id=table.name,
                actor_user_id=actor.id if actor else None,
                details={
                    "assignment_id": assignment_id,
                    "feedback_mode": feedback_mode,
                    "date_from": date_from.isoformat() if date_from else None,
                    "date_to": date_to.isoformat() if date_to else None,
                    "one_participant": bool(student_id),
                    "include_test_accounts": include_test_accounts,
                },
            )
            return Response(
                content=content,
                media_type="text/csv; charset=utf-8",
                headers={
                    "Content-Disposition": (
                        f'attachment; filename="{table.name}.csv"'
                    )
                },
            )
        return study_data.page_payload(
            session,
            table,
            filters,
            page=page,
            page_size=page_size,
            sort=sort,
            descending=descending,
        )

    @application.get(
        "/assignments",
        response_model=AssignmentListResponse,
    )
    @application.get(
        "/assignments/",
        response_model=AssignmentListResponse,
        include_in_schema=False,
    )
    def list_assignments(
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        assignments = AssignmentRepository(session).list_published()
        # One query for every draft this student owns. Demo sessions run as the
        # shared seeded student row, so they must never see that account's
        # saved drafts; demo drafts themselves are never stored.
        drafts = {} if is_ephemeral_demo(request, user) else {
            (row.assignment_id, row.assignment_version): row.code
            for row in session.execute(
                select(
                    CodeDraft.assignment_id,
                    CodeDraft.assignment_version,
                    CodeDraft.code,
                ).where(CodeDraft.user_id == user.id)
            )
        }

        old_ids = current_old_ids(session)

        def with_draft_flag(assignment: Assignment) -> AssignmentStudent:
            payload = shape_student_assignment(
                to_student_assignment(assignment, old_ids), request, user
            )
            code = drafts.get((assignment.id, assignment.version))
            saved = bool(code and code.strip() and code != assignment.starter_code)
            return payload.model_copy(update={"has_saved_draft": saved})

        return {"assignments": [with_draft_flag(item) for item in assignments]}

    @application.get(
        "/assignments/{assignment_id}",
        response_model=AssignmentStudent,
    )
    def get_assignment(
        assignment_id: int,
        request: Request,
        session: Session = Depends(session_dependency),
        _user: User = Depends(current_user),
    ):
        assignment = get_assignment_or_404(session, assignment_id)
        payload = shape_student_assignment(
            to_student_assignment(assignment, current_old_ids(session)),
            request,
            _user,
        )
        access = ai_access(
            request.app.state.settings, session, assignment, _user,
            demo=is_ephemeral_demo(request, _user), count_quota=False,
        )
        return payload.model_copy(update={
            "ai_tutor_available": access.allowed,
            "ai_tutor_message": access.message,
        })

    @application.get(
        "/assignments/{assignment_id}/draft",
        response_model=CodeDraftResponse,
    )
    def get_code_draft(
        assignment_id: int,
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        assignment = get_assignment_or_404(session, assignment_id)
        if is_ephemeral_demo(request, user):
            return CodeDraftResponse(
                assignment_id=assignment.id,
                assignment_version=assignment.version,
            )
        draft = session.scalar(
            select(CodeDraft).where(
                CodeDraft.user_id == user.id,
                CodeDraft.assignment_id == assignment.id,
                CodeDraft.assignment_version == assignment.version,
            )
        )
        return CodeDraftResponse(
            assignment_id=assignment.id,
            assignment_version=assignment.version,
            code=draft.code if draft is not None else None,
            saved=draft is not None,
            updated_at=draft.updated_at if draft is not None else None,
        )

    @application.put(
        "/assignments/{assignment_id}/draft",
        response_model=CodeDraftResponse,
    )
    def upsert_code_draft(
        assignment_id: int,
        body: CodeDraftUpsert,
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        assignment = get_assignment_or_404(session, assignment_id)
        if body.assignment_version != assignment.version:
            raise HTTPException(
                409,
                "The assignment changed. Reload before saving this draft.",
            )
        if is_ephemeral_demo(request, user):
            return CodeDraftResponse(
                assignment_id=assignment.id,
                assignment_version=assignment.version,
                code=body.code,
            )
        draft = session.scalar(
            select(CodeDraft).where(
                CodeDraft.user_id == user.id,
                CodeDraft.assignment_id == assignment.id,
                CodeDraft.assignment_version == assignment.version,
            )
        )
        if draft is None:
            draft = CodeDraft(
                user_id=user.id,
                assignment_id=assignment.id,
                assignment_version=assignment.version,
                code=body.code,
            )
            session.add(draft)
        else:
            draft.code = body.code
            draft.updated_at = utc_now()
        session.commit()
        session.refresh(draft)
        return CodeDraftResponse(
            assignment_id=assignment.id,
            assignment_version=assignment.version,
            code=draft.code,
            saved=True,
            updated_at=draft.updated_at,
        )

    @application.delete(
        "/assignments/{assignment_id}/draft",
        status_code=204,
    )
    def delete_code_draft(
        assignment_id: int,
        request: Request,
        assignment_version: int = Query(ge=1),
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        assignment = get_assignment_or_404(session, assignment_id)
        if assignment_version != assignment.version:
            raise HTTPException(
                409,
                "The assignment changed. Reload before clearing this draft.",
            )
        if is_ephemeral_demo(request, user):
            return Response(status_code=204)
        draft = session.scalar(
            select(CodeDraft).where(
                CodeDraft.user_id == user.id,
                CodeDraft.assignment_id == assignment.id,
                CodeDraft.assignment_version == assignment.version,
            )
        )
        if draft is not None:
            session.delete(draft)
            session.commit()
        return Response(status_code=204)

    @application.post(
        "/assignments/{assignment_id}/format",
        response_model=CodeFormatResponse,
    )
    def format_assignment_code(
        assignment_id: int,
        body: CodeFormatRequest,
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        enforce_rate_limit(
            request,
            user,
            bucket="format",
            requests_per_minute=request.app.state.settings.general_requests_per_minute,
        )
        assignment = get_assignment_or_404(session, assignment_id)
        if not assignment.language.lower().startswith("python"):
            raise HTTPException(400, "Formatting is available only for Python.")
        try:
            formatted = format_python_code(body.code)
        except CodeFormattingError as error:
            raise HTTPException(422, str(error)) from error
        return CodeFormatResponse(code=formatted, changed=formatted != body.code)

    @application.post("/assignments/{assignment_id}/run")
    def run_assignment(
        assignment_id: int,
        body: SubmissionRequest,
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        enforce_rate_limit(
            request,
            user,
            bucket="execution",
            requests_per_minute=request.app.state.settings.execution_requests_per_minute,
        )
        require_code(body, request)
        assignment = get_assignment_or_404(session, assignment_id)
        study_session = study_session_for_submission(request, session, body, user)
        reject_oversized_submission(
            request, session, assignment, body, "run", user, study_session
        )
        grader = grader_for(assignment, request)
        result = execute_with_capacity(
            request,
            lambda: grader.grade(assignment, body.code),
        )
        submission = store_submission(
            request,
            session,
            assignment,
            body,
            "run",
            result,
            user=user,
            study_session=study_session,
        )
        record_submission_event(
            session,
            study_session=study_session,
            user=user,
            assignment=assignment,
            submission=submission,
            ai_tutor_requested=body.use_ai_tutor,
        )
        return response_for(
            assignment, submission, demo=is_ephemeral_demo(request, user)
        )

    @application.post(
        "/assignments/{assignment_id}/simulate", response_model=SimulationResponse
    )
    def simulate_assignment(
        assignment_id: int,
        body: SubmissionRequest,
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        """Replay the node in a 2D world; visual only, so no submission is stored."""
        enforce_rate_limit(
            request,
            user,
            bucket="execution",
            requests_per_minute=request.app.state.settings.execution_requests_per_minute,
        )
        require_code(body, request)
        mode = feedback_mode_for(user, demo=is_ephemeral_demo(request, user))
        if not allows_simulation(mode):
            raise HTTPException(403, NO_SIMULATION_MESSAGE)
        assignment = get_assignment_or_404(session, assignment_id)
        world = simulation_world(assignment)
        if world is None:
            raise HTTPException(409, "This assignment has no robot simulation.")
        if len(body.code) > request.app.state.settings.max_submission_chars:
            raise HTTPException(413, "The submitted code is too large.")
        study_session = study_session_for_submission(request, session, body, user)
        timeout = float(
            (assignment.execution_settings or {}).get(
                "timeout_seconds", request.app.state.settings.execution_timeout_seconds
            )
        )
        executor = request.app.state.ros2_executor_factory(timeout)
        result = execute_with_capacity(
            request, lambda: run_simulation(assignment, body.code, executor, world)
        )
        if study_session is not None:
            replay = result["simulation"]
            record_learning_event(
                session,
                study_session=study_session,
                user=user,
                event_type="simulation_run",
                assignment_id=assignment.id,
                assignment_version=assignment.version,
                event_data={
                    "outcome": replay["outcome"] if replay else "error",
                    "duration_seconds": replay["duration_seconds"] if replay else 0.0,
                    "feedback_mode": mode,
                },
            )
        return shape_simulation_response(result, mode)

    def playground_input_error(problems: list[dict], error_type: str) -> JSONResponse:
        """Use the API's standard validation shape; parameter_index is additive."""
        return JSONResponse(
            status_code=400,
            content={
                "error": problems[0]["message"],
                "details": [
                    {
                        "type": error_type,
                        "location": (
                            ["arguments"]
                            if item["parameter_index"] is None
                            else ["arguments", str(item["parameter_index"])]
                        ),
                        "message": item["message"],
                        "parameter_index": item["parameter_index"],
                    }
                    for item in problems
                ],
            },
        )

    @application.post(
        "/assignments/{assignment_id}/playground",
        response_model=PlaygroundResponse,
    )
    def try_assignment_inputs(
        assignment_id: int,
        body: PlaygroundRequest,
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        """Run the student's function on their own inputs without grading.

        Playground calls are practice only: they never create submission,
        attempt, hint, or learning-event rows and never use protected cases.
        """
        enforce_rate_limit(
            request,
            user,
            bucket="execution",
            requests_per_minute=request.app.state.settings.execution_requests_per_minute,
        )
        if not body.code.strip():
            raise HTTPException(400, "A non-empty code string is required.")
        if len(body.code) > request.app.state.settings.max_submission_chars:
            raise HTTPException(413, "The code is too large to run.")
        assignment = get_assignment_or_404(session, assignment_id)
        if assignment.grader_type != "python_function":
            raise HTTPException(
                422, "Trying your own inputs is available for function assignments only."
            )
        try:
            arguments = parse_playground_arguments(body.arguments)
        except PlaygroundInputError as error:
            return playground_input_error(
                [{"parameter_index": None, "message": str(error)}], "parse"
            )
        playground_config = (assignment.simulation_config or {}).get("playground") or {}
        problems = parameter_problems(arguments, playground_config.get("parameters") or [])
        if problems:
            # Check input shapes before running so errors name the exact field.
            return playground_input_error(problems, "parameter_kind")
        grader = grader_for(assignment, request)
        try:
            outcome = execute_with_capacity(
                request,
                lambda: grader.try_arguments(assignment, body.code, arguments),
            )
        except ValueError as error:
            logger.warning("Playground configuration is invalid for assignment %s.", assignment.id)
            raise HTTPException(
                503, "Trying your own inputs is unavailable for this assignment."
            ) from error
        return PlaygroundResponse(
            assignment_version=assignment.version,
            success=outcome.success,
            execution_status=classify_execution_status(outcome.success, outcome.error),
            call=outcome.call,
            returned=outcome.returned,
            return_count=outcome.return_count,
            expected_return_count=outcome.expected_return_count,
            values=outcome.values,
            arguments=outcome.arguments,
            output=outcome.output,
            error=outcome.error,
        )

    def submit_core(
        assignment_id: int,
        body: SubmissionRequest,
        request: Request,
        session: Session,
        user: User,
    ):
        enforce_rate_limit(
            request,
            user,
            bucket="execution",
            requests_per_minute=request.app.state.settings.execution_requests_per_minute,
        )
        require_code(body, request)
        assignment = get_assignment_or_404(session, assignment_id)
        study_session = study_session_for_submission(request, session, body, user)
        reject_oversized_submission(
            request, session, assignment, body, "submit", user, study_session
        )
        grader = grader_for(assignment, request)
        result = execute_with_capacity(
            request,
            lambda: grader.grade(assignment, body.code),
        )
        submission = store_submission(
            request,
            session,
            assignment,
            body,
            "submit",
            result,
            user=user,
            study_session=study_session,
        )
        # Hints are given only when the student asks (owner decision
        # 2026-11-24, study RQ4): a run never generates or stores a hint.
        tutor_feedback = None
        record_submission_event(
            session,
            study_session=study_session,
            user=user,
            assignment=assignment,
            submission=submission,
            ai_tutor_requested=body.use_ai_tutor,
        )
        return response_for(
            assignment, submission, tutor_feedback,
            demo=is_ephemeral_demo(request, user),
        )

    @application.post("/assignments/{assignment_id}/submit")
    def submit_assignment(
        assignment_id: int,
        body: SubmissionRequest,
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        return submit_core(assignment_id, body, request, session, user)

    @application.post("/grade/{assignment_id}", include_in_schema=False)
    def legacy_grade(
        assignment_id: int,
        body: SubmissionRequest,
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        return submit_core(assignment_id, body, request, session, user)

    @application.post("/assignments/{assignment_id}/hint")
    def request_hint(
        assignment_id: int,
        body: HintRequest,
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        enforce_rate_limit(
            request,
            user,
            bucket="tutor",
            requests_per_minute=request.app.state.settings.tutor_requests_per_minute,
        )
        assignment = get_assignment_or_404(session, assignment_id)
        submission = submission_for_request(
            request,
            session,
            user,
            body.submission_id,
            assignment_id,
        )
        if submission is None:
            raise HTTPException(404, "Submission not found.")
        if submission.student_id != user.login_id:
            raise HTTPException(404, "Submission not found.")
        demo = is_ephemeral_demo(request, user)
        # Both the mode the attempt ran under and the account's current mode
        # must include hints: an instructor may have changed the mode since.
        if not (
            allows_hints(submission.feedback_mode or "tdd", demo=demo)
            and allows_hints(feedback_mode_for(user, demo=demo), demo=demo)
        ):
            raise HTTPException(403, NO_HINTS_MESSAGE)
        requested_at = utc_now()
        # Demo hints keep no rows, so a demo has no history to order by.
        previous = [] if demo else earlier_hints(session, submission.id)
        order_error = "" if demo else next_level_error(
            previous, body.hint_level, assignment)
        if order_error:
            raise HTTPException(409, order_error)
        access = ai_access(
            request.app.state.settings, session, assignment, user,
            demo=is_ephemeral_demo(request, user),
        ) if body.use_ai_tutor else None
        tutor = TutorService(request.app.state.settings)
        feedback = tutor.feedback(
            assignment,
            submission,
            hint_level=body.hint_level,
            use_ai_tutor=bool(access and access.allowed),
            ai_unavailable_message=access.message if access else "",
            previous_hints=model_history(previous),
        )
        if not demo:
            row = record_hint(
                session,
                submission=submission,
                assignment=assignment,
                tutor=tutor,
                feedback=feedback,
                requested_level=body.hint_level,
                interaction_type="progressive_hint",
                previous=previous,
                requested_at=requested_at,
            )
            feedback = feedback.model_copy(update={"hint_id": row.id})
        study_session = get_user_study_session(
            session, submission.study_session_id, user
        )
        if study_session is not None:
            record_learning_event(
                session,
                study_session=study_session,
                user=user,
                event_type="hint_requested",
                assignment_id=assignment.id,
                assignment_version=submission.assignment_version,
                event_data={
                    "submission_id": submission.id,
                    "hint_level": body.hint_level,
                    "source": feedback.source,
                },
            )
        return feedback

    @application.post("/assignments/{assignment_id}/tutor")
    def ask_tutor(
        assignment_id: int,
        body: TutorQuestionRequest,
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        enforce_rate_limit(
            request,
            user,
            bucket="tutor",
            requests_per_minute=request.app.state.settings.tutor_requests_per_minute,
        )
        assignment = get_assignment_or_404(session, assignment_id)
        submission = submission_for_request(
            request,
            session,
            user,
            body.submission_id,
            assignment_id,
        )
        if submission is None or submission.student_id != user.login_id:
            raise HTTPException(404, "Submission not found.")
        if not allows_ai(
            feedback_mode_for(user, demo=is_ephemeral_demo(request, user))
        ):
            raise HTTPException(403, NO_TUTOR_MESSAGE)

        requested_at = utc_now()
        demo = is_ephemeral_demo(request, user)
        previous = [] if demo else earlier_hints(session, submission.id)
        access = ai_access(
            request.app.state.settings, session, assignment, user,
            demo=demo,
        )
        tutor = TutorService(request.app.state.settings)
        feedback = tutor.feedback(
            assignment,
            submission,
            hint_level=body.hint_level,
            student_question=body.question,
            use_ai_tutor=access.allowed,
            ai_unavailable_message=access.message,
            previous_hints=model_history(previous),
        )
        if not demo:
            row = record_hint(
                session,
                submission=submission,
                assignment=assignment,
                tutor=tutor,
                feedback=feedback,
                requested_level=body.hint_level,
                interaction_type="student_question",
                previous=previous,
                requested_at=requested_at,
                student_question=body.question,
            )
            feedback = feedback.model_copy(update={"hint_id": row.id})

        study_session = get_user_study_session(
            session, submission.study_session_id, user
        )
        if study_session is not None:
            record_learning_event(
                session,
                study_session=study_session,
                user=user,
                event_type="hint_requested",
                assignment_id=assignment.id,
                assignment_version=submission.assignment_version,
                event_data={
                    "submission_id": submission.id,
                    "hint_level": body.hint_level,
                    "source": feedback.source,
                    "interaction_type": "student_question",
                    "question_length": len(body.question),
                },
            )
        return feedback

    @application.post("/hints/{hint_id}/displayed", status_code=204)
    def confirm_hint_displayed(
        hint_id: str,
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        """The app confirms a hint card was on screen (study RQ4c)."""
        enforce_rate_limit(
            request,
            user,
            bucket="hint_display",
            requests_per_minute=request.app.state.settings.tutor_requests_per_minute * 4,
        )
        if is_ephemeral_demo(request, user):
            # Demo hints are memory-only and have no record to confirm.
            return Response(status_code=204)
        hint = session.get(HintInteraction, hint_id) if len(hint_id) <= 36 else None
        submission = session.get(Submission, hint.submission_id) if hint else None
        # Only the student who received the hint can confirm it.
        if submission is None or submission.student_id != user.login_id:
            raise HTTPException(404, "Hint not found.")
        confirm_display(session, hint, user.id)
        return Response(status_code=204)

    @application.post("/assignments/{assignment_id}/solution")
    def reveal_solution(
        assignment_id: int,
        body: SolutionRequest,
        request: Request,
        session: Session = Depends(session_dependency),
        user: User = Depends(current_user),
    ):
        assignment = get_assignment_or_404(session, assignment_id)
        if is_study_student(request, user):
            # Owner decision: the solution approach is hidden from study
            # students in every feedback mode; the demo and instructors keep it.
            raise HTTPException(403, SOLUTION_UNAVAILABLE_MESSAGE)
        submission = submission_for_request(
            request,
            session,
            user,
            body.submission_id,
            assignment_id,
            assignment.version,
        )
        if submission is None:
            raise HTTPException(
                403,
                "Run or submit this assignment version before revealing its solution.",
            )
        if submission.student_id != user.login_id:
            raise HTTPException(
                403,
                "Run or submit this assignment version before revealing its solution.",
            )
        study_session = get_user_study_session(
            session, submission.study_session_id, user
        )
        if study_session is not None:
            record_learning_event(
                session,
                study_session=study_session,
                user=user,
                event_type="solution_revealed",
                assignment_id=assignment.id,
                assignment_version=submission.assignment_version,
                event_data={"submission_id": submission.id},
            )
        return {
            "assignment_id": assignment.id,
            "assignment_version": assignment.version,
            "solution_html": assignment.solution_html,
        }

    @application.get("/contents")
    def list_contents(
        request: Request,
        user: User = Depends(current_user),
        session: Session = Depends(session_dependency),
    ):
        summaries = {}
        pretests: dict[str, int] = {}
        demo = demo_session_record(request)
        if demo is not None:
            with request.app.state.demo_session_lock:
                summaries = dict(demo[1].get("quiz_progress", {}))
                pretests = dict(demo[1].get("pretests", {}))
        elif user.role == "student":
            rows = session.execute(
                select(
                    CourseQuizAttempt.topic_id,
                    CourseQuizAttempt.quiz_version,
                    func.count(CourseQuizAttempt.id),
                    func.max(CourseQuizAttempt.score_percent),
                ).where(CourseQuizAttempt.user_id == user.id,
                        CourseQuizAttempt.assessment == "quiz")
                .group_by(CourseQuizAttempt.topic_id, CourseQuizAttempt.quiz_version)
            ).all()
            for topic_id, version, count, best in rows:
                ordered = (
                    select(CourseQuizAttempt.score_percent)
                    .where(CourseQuizAttempt.user_id == user.id,
                           CourseQuizAttempt.assessment == "quiz",
                           CourseQuizAttempt.topic_id == topic_id,
                           CourseQuizAttempt.quiz_version == version)
                )
                latest = session.scalar(ordered.order_by(
                    CourseQuizAttempt.submitted_at.desc(), CourseQuizAttempt.id.desc()
                ).limit(1))
                first = session.scalar(ordered.order_by(
                    CourseQuizAttempt.submitted_at, CourseQuizAttempt.id
                ).limit(1))
                summaries[(topic_id, version)] = {
                    "attempt_count": count, "best_score": best, "latest_score": latest,
                    "first_score": first,
                }
            for topic_id, score in session.execute(
                select(CourseQuizAttempt.topic_id, CourseQuizAttempt.score_percent)
                .where(CourseQuizAttempt.user_id == user.id,
                       CourseQuizAttempt.assessment == "pretest")
            ).all():
                pretests[topic_id] = score
        topics = []
        for topic in COURSE_CONTENT.topics():
            quiz = COURSE_CONTENT.section(topic["id"], "quiz")
            version = quiz["version"] if quiz else None
            progress = summaries.get((topic["id"], version), {})
            topics.append({**topic, "quiz_progress": {
                "quiz_version": version,
                "attempt_count": progress.get("attempt_count", 0),
                "best_score": progress.get("best_score"),
                "latest_score": progress.get("latest_score"),
                # The first submitted attempt is the topic's quiz score.
                "first_score": progress.get("first_score"),
                "pretest_score": pretests.get(topic["id"]),
                "temporary": demo is not None,
            }})
        return {"topics": topics}

    @application.get("/contents/{topic_id}")
    def get_content(topic_id: str, _user: User = Depends(current_user)):
        topic = COURSE_CONTENT.topic(topic_id)
        if topic is None:
            raise HTTPException(404, "Content not found.")
        return topic

    @application.get("/contents/{topic_id}/sections/{section_id}")
    def get_content_section(
        topic_id: str, section_id: str, _user: User = Depends(current_user)
    ):
        section = COURSE_CONTENT.section(topic_id, section_id)
        if section is None:
            raise HTTPException(404, "Section not found.")
        return section

    @application.get("/contents/{topic_id}/sections/{section_id}/answer")
    def get_content_worked_answer(
        topic_id: str, section_id: str, _user: User = Depends(current_user)
    ):
        """The worked answer of a practice page, shown when a student asks."""
        answer = COURSE_CONTENT.worked_answer(topic_id, section_id)
        if answer is None:
            raise HTTPException(404, "This page has no worked answer.")
        return {"topic_id": topic_id, "section_id": section_id, "html": answer}

    @application.post("/contents/{topic_id}/quiz/submit")
    def submit_content_quiz(
        topic_id: str,
        submission: QuizSubmission,
        request: Request,
        user: User = Depends(current_user),
        session: Session = Depends(session_dependency),
    ):
        enforce_rate_limit(
            request,
            user,
            bucket="quiz",
            requests_per_minute=request.app.state.settings.general_requests_per_minute,
        )
        try:
            result = COURSE_CONTENT.grade_quiz(
                topic_id, submission.quiz_version, submission.choices
            )
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        if result is None:
            raise HTTPException(404, "Quiz not found.")
        answers = result.pop("answers")
        demo = demo_session_record(request)
        if demo is not None:
            with request.app.state.demo_session_lock:
                progress = demo[1].setdefault("quiz_progress", {})
                key = (topic_id, result["quiz_version"])
                previous = progress.get(key, {})
                first = previous.get("first_score", result["score_percent"])
                progress[key] = {
                    "attempt_count": previous.get("attempt_count", 0) + 1,
                    "latest_score": result["score_percent"],
                    "best_score": max(previous.get("best_score", 0), result["score_percent"]),
                    "first_score": first,
                }
            return {**result, "saved": False, "scored": not previous,
                    "learning_score": first}
        if user.role == "instructor":
            return {**result, "saved": False, "scored": False, "learning_score": None}
        earlier = session.scalar(
            select(CourseQuizAttempt)
            .where(CourseQuizAttempt.user_id == user.id,
                   CourseQuizAttempt.assessment == "quiz",
                   CourseQuizAttempt.topic_id == topic_id,
                   CourseQuizAttempt.quiz_version == result["quiz_version"])
            .order_by(CourseQuizAttempt.submitted_at, CourseQuizAttempt.id)
            .limit(1)
        )
        stored = {key: value for key, value in result.items() if key != "results"}
        attempt = CourseQuizAttempt(
            user_id=user.id, **stored, assessment="quiz",
            feedback_mode=user.feedback_mode, answers=answers, data_schema_version=1,
        )
        session.add(attempt)
        session.commit()
        return {
            **result, "saved": True, "attempt_id": attempt.id,
            # Only the first submitted attempt counts; later ones are practice.
            "scored": earlier is None,
            "learning_score": (earlier or attempt).score_percent,
        }

    @application.get("/contents/{topic_id}/quiz/attempts")
    def content_quiz_attempts(
        topic_id: str,
        request: Request,
        user: User = Depends(current_user),
        session: Session = Depends(session_dependency),
    ):
        if COURSE_CONTENT.section(topic_id, "quiz") is None:
            raise HTTPException(404, "Quiz not found.")
        if user.role == "instructor" or is_ephemeral_demo(request, user):
            return {"attempts": [], "learning_score": None}
        mine = (
            select(CourseQuizAttempt)
            .where(CourseQuizAttempt.user_id == user.id)
            .where(CourseQuizAttempt.topic_id == topic_id)
            .where(CourseQuizAttempt.assessment == "quiz")
        )
        rows = session.scalars(
            mine.order_by(CourseQuizAttempt.submitted_at.desc(), CourseQuizAttempt.id.desc())
            .limit(20)
        ).all()
        firsts = {}
        for row in session.scalars(
            mine.order_by(CourseQuizAttempt.submitted_at, CourseQuizAttempt.id)
        ).all():
            firsts.setdefault(row.quiz_version, row.id)
        current = COURSE_CONTENT.section(topic_id, "quiz")["version"]
        first_current = session.get(CourseQuizAttempt, firsts[current]) if current in firsts else None
        return {
            # The first submitted attempt of the current quiz is the score.
            "learning_score": first_current.score_percent if first_current else None,
            "attempts": [
                {
                    "quiz_version": row.quiz_version,
                    "correct_count": row.correct_count,
                    "total_questions": row.total_questions,
                    "score_percent": row.score_percent,
                    "submitted_at": row.submitted_at.isoformat(),
                    "scored": firsts.get(row.quiz_version) == row.id,
                }
                for row in rows
            ],
        }

    @application.get("/contents/{topic_id}/pretest")
    def content_pretest_status(
        topic_id: str,
        request: Request,
        user: User = Depends(current_user),
        session: Session = Depends(session_dependency),
    ):
        """Whether this student has taken the topic's pre-test, and the score."""
        if COURSE_CONTENT.section(topic_id, "pretest") is None:
            raise HTTPException(404, "This topic has no pre-test.")
        demo = demo_session_record(request)
        if demo is not None:
            with request.app.state.demo_session_lock:
                score = demo[1].get("pretests", {}).get(topic_id)
            return {"taken": score is not None, "score_percent": score}
        if user.role == "instructor":
            return {"taken": False, "score_percent": None}
        row = session.scalar(
            select(CourseQuizAttempt)
            .where(CourseQuizAttempt.user_id == user.id,
                   CourseQuizAttempt.topic_id == topic_id,
                   CourseQuizAttempt.assessment == "pretest")
            .limit(1)
        )
        return {"taken": row is not None, "score_percent": row.score_percent if row else None}

    @application.post("/contents/{topic_id}/pretest/submit")
    def submit_content_pretest(
        topic_id: str,
        submission: QuizSubmission,
        request: Request,
        user: User = Depends(current_user),
        session: Session = Depends(session_dependency),
    ):
        """One attempt per student; graded on the server, no answers returned."""
        enforce_rate_limit(
            request,
            user,
            bucket="quiz",
            requests_per_minute=request.app.state.settings.general_requests_per_minute,
        )
        try:
            result = COURSE_CONTENT.grade_quiz(
                topic_id, submission.quiz_version, submission.choices, section_id="pretest"
            )
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        if result is None:
            raise HTTPException(404, "This topic has no pre-test.")
        summary = {key: result[key] for key in (
            "topic_id", "quiz_version", "correct_count", "total_questions", "score_percent",
        )}
        demo = demo_session_record(request)
        if demo is not None:
            with request.app.state.demo_session_lock:
                pretests = demo[1].setdefault("pretests", {})
                if topic_id in pretests:
                    raise HTTPException(409, "You have already taken this pre-test.")
                pretests[topic_id] = result["score_percent"]
            return {**summary, "saved": False}
        if user.role == "instructor":
            return {**summary, "saved": False}
        taken = session.scalar(
            select(CourseQuizAttempt.id)
            .where(CourseQuizAttempt.user_id == user.id,
                   CourseQuizAttempt.topic_id == topic_id,
                   CourseQuizAttempt.assessment == "pretest")
            .limit(1)
        )
        if taken is not None:
            raise HTTPException(409, "You have already taken this pre-test.")
        attempt = CourseQuizAttempt(
            user_id=user.id, **summary, assessment="pretest",
            feedback_mode=user.feedback_mode, answers=result["answers"],
            data_schema_version=1,
        )
        session.add(attempt)
        session.commit()
        return {**summary, "saved": True, "attempt_id": attempt.id}

    def workload_survey_target(
        request: Request, session: Session, user: User, assignment_id: int
    ) -> tuple[Assignment, bool]:
        """The assignment, and whether this account may store a survey.

        Demo sessions and instructors never create survey records.
        """
        assignment = get_assignment_or_404(session, assignment_id)
        if assignment.stable_id not in workload_survey.SURVEY_ASSIGNMENTS:
            raise HTTPException(404, "This assignment has no workload survey.")
        storable = user.role == "student" and not is_ephemeral_demo(request, user)
        return assignment, storable

    def latest_attempt_id(session: Session, user: User, assignment: Assignment):
        return session.scalar(
            select(Submission.id)
            .where(Submission.user_id == user.id,
                   Submission.assignment_id == assignment.id,
                   Submission.assignment_version == assignment.version)
            .order_by(Submission.created_at.desc(), Submission.id.desc())
            .limit(1)
        )

    @application.get("/assignments/{assignment_id}/workload-survey")
    def workload_survey_status(
        assignment_id: int,
        request: Request,
        user: User = Depends(current_user),
        session: Session = Depends(session_dependency),
    ):
        """The Raw NASA-TLX form for a study assignment, the same in every mode."""
        assignment, storable = workload_survey_target(
            request, session, user, assignment_id
        )
        if not storable:
            return {"offered": False, "completed": False, "has_attempt": False,
                    "form": None}
        completed = session.scalar(
            select(WorkloadSurvey.id)
            .where(WorkloadSurvey.user_id == user.id,
                   WorkloadSurvey.assignment_id == assignment.id,
                   WorkloadSurvey.assignment_version == assignment.version)
            .limit(1)
        ) is not None
        return {
            "offered": True,
            "completed": completed,
            "has_attempt": latest_attempt_id(session, user, assignment) is not None,
            "form": None if completed else workload_survey.form_payload(),
        }

    @application.post("/assignments/{assignment_id}/workload-survey", status_code=201)
    def submit_workload_survey(
        assignment_id: int,
        body: WorkloadSurveySubmission,
        request: Request,
        user: User = Depends(current_user),
        session: Session = Depends(session_dependency),
    ):
        """One response per student per assignment version; never changes scores."""
        enforce_rate_limit(
            request,
            user,
            bucket="survey",
            requests_per_minute=request.app.state.settings.general_requests_per_minute,
        )
        assignment, storable = workload_survey_target(
            request, session, user, assignment_id
        )
        if not storable:
            raise HTTPException(403, "Only study students answer the workload survey.")
        try:
            ratings = workload_survey.validate_ratings(body.ratings)
        except ValueError as error:
            raise HTTPException(400, str(error)) from error
        final_attempt = latest_attempt_id(session, user, assignment)
        if final_attempt is None:
            raise HTTPException(409, "Run your code at least once before the survey.")
        exists = session.scalar(
            select(WorkloadSurvey.id)
            .where(WorkloadSurvey.user_id == user.id,
                   WorkloadSurvey.assignment_id == assignment.id,
                   WorkloadSurvey.assignment_version == assignment.version)
            .limit(1)
        )
        if exists is not None:
            raise HTTPException(409, "You have already answered this survey.")
        submitted_at = utc_now()
        survey = WorkloadSurvey(
            user_id=user.id,
            assignment_id=assignment.id,
            assignment_version=assignment.version,
            feedback_mode=feedback_mode_for(user),
            final_attempt_id=final_attempt,
            trigger=body.trigger,
            form_version=workload_survey.FORM_VERSION,
            opened_at=workload_survey.bounded_opened_at(body.opened_at, submitted_at),
            submitted_at=submitted_at,
            data_schema_version=1,
            **ratings,
        )
        session.add(survey)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            raise HTTPException(409, "You have already answered this survey.") from None
        return {"saved": True, "survey_id": survey.id,
                "answered": sum(value is not None for value in ratings.values())}

    @application.get("/content-assets/{asset_name}")
    def serve_content_asset(asset_name: str):
        asset = COURSE_CONTENT.asset(asset_name)
        if asset is None:
            raise HTTPException(404, "Content image not found.")
        return FileResponse(asset)

    @application.get("/images/{image_id}")
    def serve_image(image_id: int):
        image = STATIC_DIR / f"image{image_id}.png"
        if not image.is_file():
            raise HTTPException(404, "Image not found.")
        return FileResponse(image, media_type="image/png", headers={"Cache-Control": "no-cache"})

    @application.get(
        "/admin/assignments",
        dependencies=[Depends(admin_dependency)],
    )
    def admin_list(session: Session = Depends(session_dependency)):
        return {
            "assignments": [
                to_admin_payload(item).model_dump()
                for item in AssignmentRepository(session).list_all()
            ]
        }

    @application.get(
        "/admin/course-settings/ai-tutor",
        dependencies=[Depends(admin_dependency)],
    )
    def admin_ai_tutor_settings(
        request: Request, session: Session = Depends(session_dependency)
    ):
        return ai_tutor_status(request, session)

    @application.put("/admin/course-settings/ai-tutor")
    def admin_update_ai_tutor_settings(
        body: AiTutorSettings,
        request: Request,
        session: Session = Depends(session_dependency),
        actor: User | None = Depends(admin_dependency),
    ):
        set_setting(session, body, actor)
        record_audit(
            session,
            action="ai_tutor_settings_changed",
            resource_type="course_setting",
            resource_id="ai_tutor",
            actor_user_id=actor.id if actor else None,
            details={"enabled": body.enabled, "daily_limit": body.daily_limit},
        )
        return ai_tutor_status(request, session)

    @application.get(
        "/admin/assignments/{assignment_id}/insights",
        dependencies=[Depends(admin_dependency)],
    )
    def admin_assignment_insights(
        assignment_id: int,
        version: int | None = Query(default=None, ge=1),
        session: Session = Depends(session_dependency),
    ):
        assignment = session.get(Assignment, assignment_id)
        if assignment is None:
            raise HTTPException(404, "Assignment not found.")
        return assignment_insights(session, assignment, version)

    def current_old_ids(session: Session) -> frozenset[str]:
        """The instructor's Old assignments list, or catalog.json until set."""
        chosen = get_setting(session, CatalogSettings).old_stable_ids
        return old_assignment_ids() if chosen is None else frozenset(chosen)

    @application.get(
        "/admin/course-settings/catalog",
        dependencies=[Depends(admin_dependency)],
    )
    def admin_catalog_settings(session: Session = Depends(session_dependency)):
        chosen = get_setting(session, CatalogSettings).old_stable_ids
        return {
            "old_stable_ids": sorted(current_old_ids(session)),
            "source": "file" if chosen is None else "instructor",
        }

    @application.put("/admin/course-settings/catalog")
    def admin_update_catalog_settings(
        body: CatalogSettings,
        session: Session = Depends(session_dependency),
        actor: User | None = Depends(admin_dependency),
    ):
        if body.old_stable_ids is not None:
            known = {item.stable_id for item in AssignmentRepository(session).list_all()}
            unknown = sorted(set(body.old_stable_ids) - known)
            if unknown:
                raise HTTPException(422, f"Unknown assignment IDs: {', '.join(unknown)}")
            body = CatalogSettings(old_stable_ids=sorted(set(body.old_stable_ids)))
        set_setting(session, body, actor)
        record_audit(
            session,
            action="catalog_settings_changed",
            resource_type="course_setting",
            resource_id="catalog",
            actor_user_id=actor.id if actor else None,
            details={"old_stable_ids": body.old_stable_ids},
        )
        return admin_catalog_settings(session)

    def ai_tutor_status(request: Request, session: Session) -> dict:
        course = get_setting(session, AiTutorSettings)
        approved = approved_assignments()
        return {
            **course.model_dump(),
            # Whether a key is configured, never the key.
            "key_configured": bool(request.app.state.settings.openai_api_key),
            "assignments": [
                {
                    "id": item.id,
                    "title": item.title,
                    "version": item.version,
                    "reviewed": (item.id, item.version) in approved,
                }
                for item in AssignmentRepository(session).list_published()
            ],
        }

    @application.post(
        "/admin/assignments",
        dependencies=[Depends(admin_dependency)],
        status_code=201,
    )
    def admin_create(
        payload: AdminAssignmentPayload,
        session: Session = Depends(session_dependency),
    ):
        existing = session.scalar(
            select(Assignment).where(Assignment.stable_id == payload.stable_id)
        )
        if existing is not None or (
            payload.id is not None and session.get(Assignment, payload.id) is not None
        ):
            raise HTTPException(409, "Assignment ID or stable ID already exists.")
        if payload.status == "published":
            payload = payload.model_copy(update={"status": "draft"})
        assignment = AssignmentRepository(session).create(payload)
        return to_admin_payload(assignment)

    @application.put(
        "/admin/assignments/{assignment_id}",
        dependencies=[Depends(admin_dependency)],
    )
    def admin_update(
        assignment_id: int,
        payload: AdminAssignmentPayload,
        session: Session = Depends(session_dependency),
    ):
        assignment = get_assignment_or_404(
            session, assignment_id, include_drafts=True
        )
        duplicate = session.scalar(
            select(Assignment).where(
                Assignment.stable_id == payload.stable_id,
                Assignment.id != assignment_id,
            )
        )
        if duplicate is not None:
            raise HTTPException(409, "Assignment stable ID already exists.")
        updated = AssignmentRepository(session).update(assignment, payload)
        return to_admin_payload(updated)

    @application.post(
        "/admin/assignments/{assignment_id}/validate",
        dependencies=[Depends(admin_dependency)],
    )
    def admin_validate(
        assignment_id: int,
        request: Request,
        session: Session = Depends(session_dependency),
    ):
        assignment = get_assignment_or_404(
            session, assignment_id, include_drafts=True
        )
        errors = validate_assignment(
            assignment, grader_for(assignment, request)
        )
        return {"valid": not errors, "errors": errors}

    @application.post(
        "/admin/assignments/{assignment_id}/publish",
        dependencies=[Depends(admin_dependency)],
    )
    def admin_publish(
        assignment_id: int,
        request: Request,
        session: Session = Depends(session_dependency),
    ):
        assignment = get_assignment_or_404(
            session, assignment_id, include_drafts=True
        )
        errors = validate_assignment(
            assignment, grader_for(assignment, request)
        )
        if errors:
            raise HTTPException(422, " ".join(errors))
        assignment.status = "published"
        session.commit()
        return {"published": True, "id": assignment.id, "version": assignment.version}

    @application.get("/admin/students")
    def admin_students(
        session: Session = Depends(session_dependency),
        _actor: User | None = Depends(admin_dependency),
    ):
        students = session.scalars(
            select(User).where(User.role == "student").order_by(User.login_id)
        ).all()
        return {"students": [admin_user_payload(user) for user in students]}

    @application.post(
        "/admin/students",
        response_model=AdminStudentCreated,
        status_code=201,
    )
    def admin_create_student(
        body: AdminStudentCreate,
        request: Request,
        session: Session = Depends(session_dependency),
        actor: User | None = Depends(admin_dependency),
    ):
        if body.send_invitation_email and not request.app.state.settings.enable_email_features:
            raise HTTPException(404, "Not found.")
        email = normalize_email(body.email)
        if email and ("@" not in email or email.startswith("@") or email.endswith("@")):
            raise HTTPException(400, "Enter a valid email address.")
        if body.send_invitation_email and not email:
            raise HTTPException(400, "An email address is required for invitations.")
        email_service = EmailService(
            request.app.state.settings, request.app.state.email_outbox
        )
        if body.send_invitation_email and not email_service.configured:
            raise HTTPException(
                503,
                "Real email delivery is not configured. Add SMTP settings "
                "to the repository root .env and restart the backend.",
            )
        temporary_password = body.temporary_password or generate_temporary_password()
        try:
            user = create_user(
                session,
                login_id=body.login_id,
                password=temporary_password,
                role="student",
                email=email,
                participant_code=body.participant_code,
                is_active=body.active,
                must_change_password=body.send_invitation_email,
                created_by=actor.id if actor else None,
            )
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        user.feedback_mode = body.feedback_mode
        session.commit()

        email_sent = False
        if body.send_invitation_email:
            try:
                email_sent = send_password_email(
                    request, session, user, purpose="account_activation"
                )
            except Exception as error:
                user.is_active = False
                session.commit()
                raise HTTPException(
                    502,
                    "The account was created but the invitation email failed. "
                    "The account was disabled.",
                ) from error
        record_audit(
            session,
            action="student.created",
            resource_type="user",
            resource_id=user.id,
            actor_user_id=actor.id if actor else None,
            details={
                "login_id": user.login_id,
                "participant_code": user.participant_code,
                "invitation_email": email_sent,
                "feedback_mode": user.feedback_mode,
            },
        )
        return {
            "user": admin_user_payload(user),
            "temporary_password": (
                None if body.send_invitation_email else temporary_password
            ),
            "email_sent": email_sent,
        }

    @application.patch(
        "/admin/students/{student_id}",
        response_model=AdminUserResponse,
    )
    def admin_update_student(
        student_id: str,
        body: AdminStudentUpdate,
        session: Session = Depends(session_dependency),
        actor: User | None = Depends(admin_dependency),
    ):
        user = session.get(User, student_id)
        if user is None or user.role != "student":
            raise HTTPException(404, "Student account not found.")
        if "email" in body.model_fields_set:
            email = normalize_email(body.email)
            if email and ("@" not in email or email.startswith("@") or email.endswith("@")):
                raise HTTPException(400, "Enter a valid email address.")
            duplicate = (
                session.scalar(
                    select(User).where(User.email == email, User.id != user.id)
                )
                if email
                else None
            )
            if duplicate is not None:
                raise HTTPException(409, "Email address already exists.")
            user.email = email
        if "participant_code" in body.model_fields_set:
            participant_code = normalize_participant_code(body.participant_code)
            duplicate_participant = (
                session.scalar(
                    select(User).where(
                        User.role == "student",
                        User.participant_code == participant_code,
                        User.id != user.id,
                    )
                )
                if participant_code
                else None
            )
            if duplicate_participant is not None:
                raise HTTPException(409, "Participant code already exists.")
            user.participant_code = participant_code
        if body.active is not None:
            user.is_active = body.active
        previous_mode = user.feedback_mode
        if body.feedback_mode is not None:
            user.feedback_mode = body.feedback_mode
        session.commit()
        if body.active is False:
            revoke_user_sessions(session, user.id)
        if previous_mode != user.feedback_mode:
            # Append-only history: past attempts keep the mode they ran under.
            record_audit(
                session,
                action="student.feedback_mode_changed",
                resource_type="user",
                resource_id=user.id,
                actor_user_id=actor.id if actor else None,
                details={
                    "login_id": user.login_id,
                    "from": previous_mode,
                    "to": user.feedback_mode,
                },
            )
        record_audit(
            session,
            action="student.updated",
            resource_type="user",
            resource_id=user.id,
            actor_user_id=actor.id if actor else None,
            details={
                "login_id": user.login_id,
                "active": user.is_active,
                "participant_code": user.participant_code,
            },
        )
        session.refresh(user)
        return admin_user_payload(user)

    @application.post(
        "/admin/students/{student_id}/reset-password",
        response_model=AdminStudentCreated,
    )
    def admin_reset_student_password(
        student_id: str,
        body: AdminPasswordReset,
        request: Request,
        session: Session = Depends(session_dependency),
        actor: User | None = Depends(admin_dependency),
    ):
        user = session.get(User, student_id)
        if user is None or user.role != "student":
            raise HTTPException(404, "Student account not found.")
        if body.send_email:
            if not request.app.state.settings.enable_email_features:
                raise HTTPException(404, "Not found.")
            if not user.email:
                raise HTTPException(400, "The student has no email address.")
            email_service = EmailService(
                request.app.state.settings, request.app.state.email_outbox
            )
            if not email_service.configured:
                raise HTTPException(
                    503,
                    "Real email delivery is not configured. Add SMTP settings "
                    "to the repository root .env and restart the backend.",
                )
            try:
                email_sent = send_password_email(
                    request, session, user, purpose="password_reset"
                )
            except Exception as error:
                raise HTTPException(502, "Password reset email delivery failed.") from error
            temporary_password = None
        else:
            temporary_password = (
                body.temporary_password or generate_temporary_password()
            )
            change_password(session, user, temporary_password)
            email_sent = False
        record_audit(
            session,
            action="student.password_reset",
            resource_type="user",
            resource_id=user.id,
            actor_user_id=actor.id if actor else None,
            details={"login_id": user.login_id, "email_sent": email_sent},
        )
        session.refresh(user)
        return {
            "user": admin_user_payload(user),
            "temporary_password": temporary_password,
            "email_sent": email_sent,
        }

    @application.get("/admin/instructors")
    def admin_instructors(
        session: Session = Depends(session_dependency),
        _actor: User | None = Depends(admin_dependency),
    ):
        instructors = session.scalars(
            select(User).where(User.role == "instructor").order_by(User.login_id)
        ).all()
        return {
            "instructors": [admin_user_payload(user) for user in instructors]
        }

    @application.post(
        "/admin/instructors",
        response_model=AdminStudentCreated,
        status_code=201,
    )
    def admin_create_instructor(
        body: AdminStudentCreate,
        request: Request,
        session: Session = Depends(session_dependency),
        actor: User | None = Depends(admin_dependency),
    ):
        if body.participant_code:
            raise HTTPException(400, "Instructor accounts cannot have participant codes.")
        if body.send_invitation_email and not request.app.state.settings.enable_email_features:
            raise HTTPException(404, "Not found.")
        email = normalize_email(body.email)
        if email and ("@" not in email or email.startswith("@") or email.endswith("@")):
            raise HTTPException(400, "Enter a valid email address.")
        if body.send_invitation_email and not email:
            raise HTTPException(400, "An email address is required for invitations.")
        email_service = EmailService(
            request.app.state.settings, request.app.state.email_outbox
        )
        if body.send_invitation_email and not email_service.configured:
            raise HTTPException(
                503,
                "Real email delivery is not configured. Add SMTP settings "
                "to the repository root .env and restart the backend.",
            )
        temporary_password = body.temporary_password or generate_temporary_password()
        try:
            user = create_user(
                session,
                login_id=body.login_id,
                password=temporary_password,
                role="instructor",
                email=email,
                participant_code=None,
                is_active=body.active,
                must_change_password=body.send_invitation_email,
                created_by=actor.id if actor else None,
            )
        except ValueError as error:
            raise HTTPException(409, str(error)) from error

        email_sent = False
        if body.send_invitation_email:
            try:
                email_sent = send_password_email(
                    request, session, user, purpose="account_activation"
                )
            except Exception as error:
                user.is_active = False
                session.commit()
                raise HTTPException(
                    502,
                    "The account was created but the invitation email failed. "
                    "The account was disabled.",
                ) from error
        record_audit(
            session,
            action="instructor.created",
            resource_type="user",
            resource_id=user.id,
            actor_user_id=actor.id if actor else None,
            details={"login_id": user.login_id, "invitation_email": email_sent},
        )
        return {
            "user": admin_user_payload(user),
            "temporary_password": (
                None if body.send_invitation_email else temporary_password
            ),
            "email_sent": email_sent,
        }

    @application.patch(
        "/admin/instructors/{instructor_id}",
        response_model=AdminUserResponse,
    )
    def admin_update_instructor(
        instructor_id: str,
        body: AdminStudentUpdate,
        session: Session = Depends(session_dependency),
        actor: User | None = Depends(admin_dependency),
    ):
        user = session.get(User, instructor_id)
        if user is None or user.role != "instructor":
            raise HTTPException(404, "Instructor account not found.")
        if body.participant_code:
            raise HTTPException(400, "Instructor accounts cannot have participant codes.")
        if body.active is False:
            if actor is not None and actor.id == user.id:
                raise HTTPException(
                    409, "Sign in with another instructor account to deactivate this account."
                )
            if active_instructor_count(session) <= 1:
                raise HTTPException(409, "The last active instructor cannot be disabled.")
        if "email" in body.model_fields_set:
            email = normalize_email(body.email)
            if email and ("@" not in email or email.startswith("@") or email.endswith("@")):
                raise HTTPException(400, "Enter a valid email address.")
            duplicate = (
                session.scalar(
                    select(User).where(User.email == email, User.id != user.id)
                )
                if email
                else None
            )
            if duplicate is not None:
                raise HTTPException(409, "Email address already exists.")
            user.email = email
        if body.active is not None:
            user.is_active = body.active
        session.commit()
        if body.active is False:
            revoke_user_sessions(session, user.id)
        record_audit(
            session,
            action="instructor.updated",
            resource_type="user",
            resource_id=user.id,
            actor_user_id=actor.id if actor else None,
            details={"login_id": user.login_id, "active": user.is_active},
        )
        session.refresh(user)
        return admin_user_payload(user)

    @application.post(
        "/admin/instructors/{instructor_id}/reset-password",
        response_model=AdminStudentCreated,
    )
    def admin_reset_instructor_password(
        instructor_id: str,
        body: AdminPasswordReset,
        request: Request,
        session: Session = Depends(session_dependency),
        actor: User | None = Depends(admin_dependency),
    ):
        user = session.get(User, instructor_id)
        if user is None or user.role != "instructor":
            raise HTTPException(404, "Instructor account not found.")
        if body.send_email:
            if not request.app.state.settings.enable_email_features:
                raise HTTPException(404, "Not found.")
            if not user.email:
                raise HTTPException(400, "The instructor has no email address.")
            email_service = EmailService(
                request.app.state.settings, request.app.state.email_outbox
            )
            if not email_service.configured:
                raise HTTPException(
                    503,
                    "Real email delivery is not configured. Add SMTP settings "
                    "to the repository root .env and restart the backend.",
                )
            try:
                email_sent = send_password_email(
                    request, session, user, purpose="password_reset"
                )
            except Exception as error:
                raise HTTPException(502, "Password reset email delivery failed.") from error
            temporary_password = None
        else:
            temporary_password = (
                body.temporary_password or generate_temporary_password()
            )
            change_password(session, user, temporary_password)
            email_sent = False
        record_audit(
            session,
            action="instructor.password_reset",
            resource_type="user",
            resource_id=user.id,
            actor_user_id=actor.id if actor else None,
            details={"login_id": user.login_id, "email_sent": email_sent},
        )
        session.refresh(user)
        return {
            "user": admin_user_payload(user),
            "temporary_password": temporary_password,
            "email_sent": email_sent,
        }

    @application.post("/admin/accounts/import")
    def admin_import_accounts(
        request: Request,
        session: Session = Depends(session_dependency),
        actor: User | None = Depends(admin_dependency),
    ):
        report = sync_accounts_from_json(
            session, request.app.state.settings.study_accounts_file
        )
        request.app.state.account_import_report = report
        record_audit(
            session,
            action="account.json_imported",
            resource_type="account_file",
            resource_id=None,
            actor_user_id=actor.id if actor else None,
            details={
                "created": len(report["created"]),
                "updated": len(report["updated"]),
                "errors": len(report["errors"]),
            },
        )
        return report

    @application.get("/admin/email/status")
    def admin_email_status(
        request: Request,
        _actor: User | None = Depends(admin_dependency),
    ):
        if not request.app.state.settings.enable_email_features:
            raise HTTPException(404, "Not found.")
        return EmailService(
            request.app.state.settings, request.app.state.email_outbox
        ).status()

    @application.post("/admin/email/test")
    def admin_email_test(
        body: EmailTestRequest,
        request: Request,
        actor: User | None = Depends(admin_dependency),
        session: Session = Depends(session_dependency),
    ):
        if not request.app.state.settings.enable_email_features:
            raise HTTPException(404, "Not found.")
        recipient = normalize_email(body.recipient)
        if not recipient or "@" not in recipient:
            raise HTTPException(400, "Enter a valid recipient email address.")
        service = EmailService(
            request.app.state.settings, request.app.state.email_outbox
        )
        if not service.configured:
            raise HTTPException(
                503,
                "Real email delivery is not configured. Add SMTP settings "
                "to the repository root .env and restart the backend.",
            )
        try:
            service.send_test_message(recipient)
        except Exception as error:
            logger.exception("SMTP test email delivery failed.")
            raise HTTPException(
                502,
                "The SMTP server rejected the test email. Check backend logs "
                "and the SMTP settings in the repository root .env.",
            ) from error
        record_audit(
            session,
            action="email.test_sent",
            resource_type="email",
            resource_id=None,
            actor_user_id=actor.id if actor else None,
            details={"recipient": recipient},
        )
        return {"sent": True, "recipient": recipient}

    return application


app = create_app()
