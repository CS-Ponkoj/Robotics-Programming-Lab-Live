"""The research record of each hint a student asked for (study RQ2, RQ4c).

One ``HintInteraction`` row per hint or tutor answer keeps what the student
saw, where it came from, the level asked for and given, the earlier hints of
the same run, and, for an AI answer, the exact model input and raw reply.
A separate append-only ``HintDisplay`` row records each time the app
confirms that the card was actually on screen.

Student code reaches these rows only inside the stored model input. That
input stays in the database: no Study data or Research export includes it.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from data_contracts import HINT_INTERACTION_SCHEMA_VERSION
from models import Assignment, HintDisplay, HintInteraction, Submission, utc_now
from schemas import TutorFeedback
from tutor import HINT_POLICY_VERSION, TutorService

# A card shown more often than this is still one hint; later displays add
# no information and are not stored.
MAX_DISPLAYS_PER_HINT = 50
HINT_ORDER_MESSAGE = "Ask for the hints in order: the next one is level {level}."


def earlier_hints(session: Session, submission_id: str) -> list[HintInteraction]:
    """Every hint and tutor answer already given for this run, oldest first."""
    return list(session.scalars(
        select(HintInteraction)
        .where(HintInteraction.submission_id == submission_id)
        .order_by(HintInteraction.created_at, HintInteraction.id)
    ))


def model_history(rows: list[HintInteraction]) -> list[dict[str, Any]]:
    """What the student was already shown, as the tutor receives it."""
    history = []
    for row in rows:
        feedback = row.feedback or {}
        history.append({
            "level": row.hint_level,
            "type": str(feedback.get("interaction_type") or ""),
            "student_question": str(feedback.get("student_question") or ""),
            "diagnosis": str(feedback.get("diagnosis") or ""),
            "hint": str(feedback.get("hint") or ""),
            "answer": str(feedback.get("answer") or ""),
            "next_action": str(feedback.get("next_action") or ""),
        })
    return history


def next_level_error(
    rows: list[HintInteraction], requested: int, assignment: Assignment
) -> str:
    """Why a hint request is out of order, or "" when it may be answered.

    Levels go up one at a time from 1; asking again at a level already
    reached is allowed (a repeat display of the same help).
    """
    highest = max(
        (row.hint_level for row in rows
         if (row.feedback or {}).get("interaction_type") == "progressive_hint"),
        default=0,
    )
    maximum = int((assignment.tutoring_rules or {}).get("max_hint_level", 4) or 4)
    allowed = min(highest + 1, maximum)
    if requested > allowed:
        return HINT_ORDER_MESSAGE.format(level=allowed)
    return ""


def record_hint(
    session: Session,
    *,
    submission: Submission,
    assignment: Assignment,
    tutor: TutorService,
    feedback: TutorFeedback,
    requested_level: int,
    interaction_type: str,
    previous: list[HintInteraction],
    requested_at: datetime,
    student_question: str = "",
) -> HintInteraction:
    """Store one hint with its research context; returns the saved row."""
    stored = feedback.model_dump(exclude={"hint_id"})
    stored["interaction_type"] = interaction_type
    if interaction_type == "student_question":
        # Owner decision (2026-11-24): keep the student's own question so
        # instructors can review it beside the answer it received.
        stored["student_question"] = student_question
    stored.update(tutor.provenance(assignment, feedback))
    stored.update({
        "requested_level": requested_level,
        "displayed_level": feedback.hint_level,
        "hint_policy_version": HINT_POLICY_VERSION,
        "previous_hint_ids": [row.id for row in previous],
        "requested_at": requested_at.isoformat(),
        "responded_at": utc_now().isoformat(),
        # Set whenever the AI was called, including answers a check refused.
        "model_input": tutor.last_model_input,
        "model_output_raw": tutor.last_model_output,
    })
    row = HintInteraction(
        id=str(uuid4()),
        submission_id=submission.id,
        hint_level=requested_level,
        feedback=stored,
        data_schema_version=HINT_INTERACTION_SCHEMA_VERSION,
    )
    session.add(row)
    session.commit()
    return row


def confirm_display(session: Session, hint: HintInteraction, user_id: str) -> bool:
    """Append one display confirmation; False once the cap is reached."""
    shown = session.scalar(
        select(func.count()).select_from(HintDisplay)
        .where(HintDisplay.hint_interaction_id == hint.id)
    ) or 0
    if shown >= MAX_DISPLAYS_PER_HINT:
        return False
    session.add(HintDisplay(hint_interaction_id=hint.id, user_id=user_id))
    session.commit()
    return True
