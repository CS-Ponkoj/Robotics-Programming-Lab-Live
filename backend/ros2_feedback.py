"""Evidence-based feedback for ROS 2 behavior checks.

The grader harness reports what the student's node published in each scenario
phase. This module turns those observations into a short, factual sentence
for each failed check and a hint key that selects a targeted hint ladder.

Observations state only what the robot or node did; they never say how to
fix it, because every feedback mode with check messages sees them. Advice
belongs in HINT_LADDERS, which only modes with hints receive.

Only the student's own output is described. Nothing here reveals hidden tests,
expected values beyond the published rules, or a solution.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

# The published Assignment 7 rules (instructions and test labels).
FORWARD_MIN = 0.1
FORWARD_MAX = 0.3
STOP_TOLERANCE = 0.001
ANGULAR_TOLERANCE = 0.001
MINIMUM_RATE_HZ = 5.0

WALL_STOP_BEHAVIOR = (
    "drive-open-floor", "drive-wall-far", "stop-wall-0-3", "stop-wall-0-2",
    "stay-stopped", "resume-motion", "straight-motion",
)
OPEN_SIDE_BEHAVIOR = (
    "clear-path-forward", "stop-when-blocked", "turn-toward-open-side",
    "stop-at-threshold", "equal-sides-turn-right", "unknown-distance-safe",
    "resume-forward",
)

# Failed source checks that are themselves explicit evidence of a pattern.
# The tag counts as a misconception label only where an assignment
# configures it (Assignment 7: sensor-ignored, main-modified).
CODE_CHECK_FINDINGS = {
    "reads-ranges": "sensor-ignored",
    "main-unchanged": "main-modified",
}


@dataclass(frozen=True)
class Finding:
    """One observed cause for a failed check.

    ``observation`` is appended to the check message, so it states only what
    the robot did. It is left out when the message already contains
    ``unless_message_has`` (the harness reported the same fact).
    """

    hint_key: str
    observation: str
    unless_message_has: str = ""


@dataclass(frozen=True)
class HintLadder:
    diagnosis: str
    guiding_question: str
    levels: tuple[str, str, str, str]
    next_action: str


def _phase(observations: dict, name: str) -> dict:
    phases = observations.get("phases") if isinstance(observations, dict) else None
    value = phases.get(name) if isinstance(phases, dict) else None
    return value if isinstance(value, dict) else {}


def _number(phase: dict, key: str) -> float | None:
    value = phase.get(key)
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _count(phase: dict) -> int:
    value = phase.get("count")
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _any_commands(observations: dict) -> bool:
    phases = observations.get("phases") if isinstance(observations, dict) else None
    if not isinstance(phases, dict):
        return False
    return any(_count(value) > 0 for value in phases.values() if isinstance(value, dict))


def _rate(observations: dict) -> float | None:
    rate = observations.get("rate_hz") if isinstance(observations, dict) else None
    return float(rate) if isinstance(rate, (int, float)) and not isinstance(rate, bool) else None


def _failed(passed: dict[str, bool], test_id: str) -> bool:
    return passed.get(test_id, True) is False


def _drives(phase: dict) -> bool:
    low, high = _number(phase, "linear_min"), _number(phase, "linear_max")
    return low is not None and high is not None and low > STOP_TOLERANCE


def _stopped(phase: dict) -> bool:
    low, high = _number(phase, "linear_min"), _number(phase, "linear_max")
    return (
        low is not None and high is not None
        and abs(low) <= STOP_TOLERANCE and abs(high) <= STOP_TOLERANCE
    )


def _speed_finding(phase: dict, where: str) -> Finding | None:
    high = _number(phase, "linear_max")
    low = _number(phase, "linear_min")
    if high is None or low is None:
        return None
    if high > FORWARD_MAX + 1e-9:
        return Finding(
            "speed-too-high",
            f"Your robot published linear.x up to {high:.2f} m/s {where}.",
        )
    if STOP_TOLERANCE < low < FORWARD_MIN - 1e-9:
        return Finding(
            "speed-too-low",
            f"Your robot published linear.x as low as {low:.2f} m/s {where}.",
        )
    return None


def _rate_finding(rate: float | None) -> Finding | None:
    """The measured rate, unless the check message already reports it."""
    if rate is None or rate <= 0:
        # No command at all: a crash, a hang, or unfinished wiring, which the
        # gate checks and the execution error describe instead.
        return None
    return Finding(
        "publishes-too-rarely",
        f"Your robot published about {rate:.1f} commands per second.",
        unless_message_has="published about",
    )


def wall_stop_findings(passed: dict[str, bool], observations: dict) -> dict[str, Finding]:
    """Findings for the open-structure wall-stop harness (Assignment 7)."""
    findings: dict[str, Finding] = {}
    rate = _rate(observations)
    rate_failed = _failed(passed, "publish-rate")
    if rate_failed:
        found = _rate_finding(rate)
        if found:
            findings["publish-rate"] = found
    failed_behavior = [test_id for test_id in WALL_STOP_BEHAVIOR if _failed(passed, test_id)]
    if not _any_commands(observations):
        # Nothing was published while the situations were checked, so no
        # behaviour can be described. A node that published, but too rarely
        # to be seen, has that as its cause.
        if rate_failed and rate is not None and rate > 0:
            rare = Finding(
                "publishes-too-rarely",
                "Your robot published no command while this situation was checked "
                f"(about {rate:.1f} commands per second overall).",
                unless_message_has="No command arrived",
            )
            for test_id in failed_behavior:
                if test_id != "straight-motion":
                    findings[test_id] = rare
        return findings

    open_, far = _phase(observations, "open"), _phase(observations, "far")
    near, close = _phase(observations, "near"), _phase(observations, "close")
    hold, resume = _phase(observations, "hold"), _phase(observations, "resume")
    close_phases_driving = _drives(near) or _drives(close)
    turn = max(
        (_number(_phase(observations, name), "angular_max_abs") or 0.0)
        for name in ("open", "far", "near", "close", "hold", "resume")
    )
    if _failed(passed, "straight-motion") and turn > ANGULAR_TOLERANCE:
        findings["straight-motion"] = Finding(
            "turns-while-driving",
            f"Your robot published angular.z up to {turn:.2f} rad/s.",
        )

    pattern = None
    if _stopped(open_) and _stopped(far) and close_phases_driving:
        pattern = Finding(
            "wrong-threshold-direction",
            "Your robot stayed stopped while the way was clear and drove "
            "while the wall was close.",
        )
    elif _stopped(open_) and _stopped(far) and not any(
        _drives(phase) for phase in (open_, far, near, close, hold, resume)
    ):
        pattern = Finding(
            "never-drives",
            "Your robot never drove forward: it published linear.x 0.00 m/s "
            "with nothing in range and with the wall 1.2 m away.",
        )
    if pattern is not None:
        for test_id in failed_behavior:
            findings.setdefault(test_id, pattern)
        return findings

    if _failed(passed, "drive-open-floor"):
        found = _speed_finding(open_, "with nothing in range")
        if found is None and _stopped(open_) and _drives(far):
            found = Finding(
                "infinity-treated-as-obstacle",
                "Your robot stayed stopped while every reading was +inf, but "
                "drove with the wall 1.2 m away.",
            )
        if found:
            findings["drive-open-floor"] = found
    stopped_far = _stopped(far) and _drives(open_)
    if _failed(passed, "drive-wall-far"):
        found = _speed_finding(far, "with the wall 1.2 m away")
        if found is None and stopped_far:
            found = Finding(
                "stops-too-early",
                "Your robot published linear.x 0.00 m/s with the wall 1.2 m away.",
            )
        if found:
            findings["drive-wall-far"] = found
    sensor_ignored = _failed(passed, "reads-ranges")
    for test_id, phase, distance in (
        ("stop-wall-0-3", near, "0.3"),
        ("stop-wall-0-2", close, "0.2"),
        ("stay-stopped", hold, "0.2"),
    ):
        if not _failed(passed, test_id):
            continue
        speed = _number(phase, "linear_max")
        if not (_drives(open_) or _drives(far)):
            findings[test_id] = Finding(
                "must-drive-first",
                "Your robot did not drive forward with nothing in range or with "
                "the wall 1.2 m away.",
            )
        elif speed is not None and speed > STOP_TOLERANCE:
            observation = (
                f"Your robot still published linear.x {speed:.2f} m/s with the "
                f"wall {distance} m away."
            )
            if sensor_ignored:
                key = "sensor-ignored"
            elif test_id == "stop-wall-0-3" and _stopped(close):
                key = "stop-distance-at-boundary"
                observation = (
                    f"Your robot still published linear.x {speed:.2f} m/s with the "
                    "wall 0.3 m away, but stopped with the wall 0.2 m away."
                )
            else:
                key = "stops-too-late"
            findings[test_id] = Finding(key, observation)
    if _failed(passed, "resume-motion"):
        found = _speed_finding(resume, "after the wall moved away")
        if found is None and _stopped(resume):
            if stopped_far:
                # Same cause as the far-wall check: the wall at 1.2 m stops it.
                found = Finding(
                    "stops-too-early",
                    "Your robot also stayed stopped when the wall moved back to 1.2 m.",
                )
            elif _drives(far) and _stopped(hold):
                found = Finding(
                    "does-not-resume",
                    "Your robot stopped for the close wall but stayed stopped after "
                    "the wall moved back to 1.2 m.",
                )
        if found:
            findings["resume-motion"] = found

    if rate_failed and rate is not None and 0 < rate < MINIMUM_RATE_HZ:
        # A node that answers only some scans reacts late; that, not the stop
        # rule, explains late stops and a missed restart.
        note = f"It published only about {rate:.1f} commands per second."
        for test_id in failed_behavior:
            found = findings.get(test_id)
            if found is None:
                findings[test_id] = Finding(
                    "publishes-too-rarely",
                    f"Your robot published only about {rate:.1f} commands per second.",
                )
            elif found.hint_key in {
                "stops-too-late", "stop-distance-at-boundary", "does-not-resume",
            }:
                findings[test_id] = Finding(
                    "publishes-too-rarely", f"{found.observation} {note}"
                )
    return findings


def _turn(phase: dict) -> float | None:
    """The single turn direction published in a phase: +1, -1, 0, or None if mixed."""
    low, high = _number(phase, "angular_min"), _number(phase, "angular_max")
    if low is None or high is None:
        return None
    if low > 0.25 and high > 0.25:
        return 1.0
    if low < -0.25 and high < -0.25:
        return -1.0
    if abs(low) <= STOP_TOLERANCE and abs(high) <= STOP_TOLERANCE:
        return 0.0
    return None


def open_side_findings(passed: dict[str, bool], observations: dict) -> dict[str, Finding]:
    """Findings for the turn-toward-the-open-side harness (Assignment 8)."""
    findings: dict[str, Finding] = {}
    wiring = ("node-start", "flbr-response", "cmd-vel-topic")
    if _failed(passed, "node-start") and observations.get("alive") is True:
        # A running node that never answered: unfinished wiring or a callback
        # that never returns. A crash is reported as a runtime error instead.
        cause = (
            Finding(
                "silent-callback",
                "Your node subscribed to /flbr but never published a Twist.",
            )
            if observations.get("subscribed") is True
            else Finding(
                "not-wired",
                "Your node never subscribed to /flbr or published on /cmd_vel.",
            )
        )
        for test_id in wiring:
            if _failed(passed, test_id):
                findings[test_id] = cause
        return findings
    if not _any_commands(observations):
        return findings
    clear = _phase(observations, "clear")
    differ = _phase(observations, "clear-sides-differ")
    left_open = _phase(observations, "left-open")
    right_open = _phase(observations, "right-open")
    failed_behavior = [test_id for test_id in OPEN_SIDE_BEHAVIOR if _failed(passed, test_id)]
    if not _count(clear) and _count(left_open):
        skipped = Finding(
            "skips-clear-messages",
            "Your node published a Twist only when the front was blocked and "
            "nothing while the front was clear.",
        )
        for test_id in (*wiring, "clear-path-forward"):
            if _failed(passed, test_id):
                findings[test_id] = skipped
        return findings
    threshold = _phase(observations, "threshold")
    sides_equal = _phase(observations, "sides-equal")
    side_unknown = _phase(observations, "side-unknown")
    resume = _phase(observations, "resume")
    blocked_drives = _drives(left_open) or _drives(right_open)

    # Whole-rule patterns first, so their configured tags are not hidden
    # behind a narrower finding about one situation.
    if _stopped(clear) and blocked_drives:
        speed = max(
            _number(left_open, "linear_max") or 0.0,
            _number(right_open, "linear_max") or 0.0,
        )
        reversed_front = Finding(
            "front-check-reversed",
            "Your robot did not drive with the front 2.0 m away and drove at "
            f"linear.x {speed:.2f} m/s with the front 0.5 m away.",
        )
        for test_id in failed_behavior:
            findings[test_id] = reversed_front
        return findings
    blocked = (left_open, right_open, threshold, sides_equal)
    if all(_stopped(phase) and _turn(phase) == 0.0 for phase in (clear, *blocked)):
        never_moves = Finding(
            "never-moves",
            "Your robot published linear.x 0.00 and angular.z 0.00 in every situation.",
        )
        for test_id in failed_behavior:
            findings[test_id] = never_moves
        return findings

    if _failed(passed, "clear-path-forward"):
        clear_turn = next(
            (
                _number(phase, "angular_max")
                for phase in (clear, differ)
                if _turn(phase) not in (None, 0.0)
            ),
            None,
        )
        if clear_turn is not None:
            findings["clear-path-forward"] = Finding(
                "turns-while-clear",
                f"Your robot published angular.z {clear_turn:+.2f} rad/s while the "
                "front was clear.",
            )
        elif _drives(clear) and not (0.18 <= (_number(clear, "linear_max") or 0.0) <= 0.22):
            findings["clear-path-forward"] = Finding(
                "forward-speed-wrong",
                f"Your robot drove at linear.x = {_number(clear, 'linear_max'):.2f} m/s "
                "with the front clear.",
                unless_message_has="With the front clear, linear.x was",
            )
    turn_finding = None
    if blocked_drives:
        speed = max(
            _number(left_open, "linear_max") or 0.0,
            _number(right_open, "linear_max") or 0.0,
        )
        turn_finding = Finding(
            "drives-when-blocked",
            f"Your robot kept driving at linear.x {speed:.2f} m/s with the front "
            "0.5 m away.",
        )
        for test_id in ("stop-when-blocked", "turn-toward-open-side"):
            if _failed(passed, test_id):
                findings[test_id] = turn_finding
    elif _failed(passed, "turn-toward-open-side"):
        left_turn, right_turn = _turn(left_open), _turn(right_open)
        if left_turn == -1.0 and right_turn == 1.0:
            turn_finding = Finding(
                "turn-direction-swapped",
                "Your robot turned right when the left had more space and left "
                "when the right had more space.",
            )
        elif left_turn == 0.0 and right_turn == 0.0:
            turn_finding = Finding(
                "no-turn-when-blocked",
                "Your robot stopped when the front was blocked but kept angular.z "
                "at 0.0.",
            )
        elif left_turn is not None and left_turn == right_turn and left_turn != 0.0:
            way = "left" if left_turn > 0 else "right"
            turn_finding = Finding(
                "same-turn-every-time",
                f"Your robot turned {way} whether the left or the right had more space.",
            )
        if turn_finding:
            findings["turn-toward-open-side"] = turn_finding
    if _drives(threshold) and not blocked_drives:
        boundary = Finding(
            "threshold-boundary",
            "Your robot drove with the front exactly 0.75 m away.",
        )
        for test_id in ("stop-at-threshold", "stop-when-blocked"):
            if _failed(passed, test_id):
                findings[test_id] = boundary
    elif _failed(passed, "stop-at-threshold") and turn_finding:
        # Stopped at 0.75 m but turned the wrong way: same cause as the turn check.
        findings["stop-at-threshold"] = turn_finding
    if _failed(passed, "equal-sides-turn-right") and turn_finding:
        findings["equal-sides-turn-right"] = turn_finding
    elif _failed(passed, "equal-sides-turn-right") and _turn(sides_equal) == 1.0:
        findings["equal-sides-turn-right"] = Finding(
            "tie-goes-left",
            "Your robot turned left when the left and right distances were equal.",
        )
    if _failed(passed, "unknown-distance-safe") and turn_finding:
        # A turn rule that is wrong everywhere also fails the NaN situations;
        # name that cause instead of blaming the NaN handling.
        findings["unknown-distance-safe"] = turn_finding
    elif _failed(passed, "unknown-distance-safe") and _turn(side_unknown) == -1.0:
        findings["unknown-distance-safe"] = Finding(
            "nan-side-chosen",
            "Your robot turned right, toward the side whose distance was NaN (unknown).",
        )
    if _failed(passed, "resume-forward") and _stopped(resume) and _drives(clear):
        findings["resume-forward"] = Finding(
            "open-side-no-resume",
            "Your robot stayed stopped after the front cleared again.",
        )
    return findings


_CLASSIFIERS: dict[str, Callable[[dict[str, bool], dict], dict[str, Finding]]] = {
    "wall_stop_open": wall_stop_findings,
    "open_side": open_side_findings,
}


def classify(harness: str, passed: dict[str, bool], observations: Any) -> dict[str, Finding]:
    """Findings for failed checks, or none for harnesses without a classifier."""
    classifier = _CLASSIFIERS.get(harness)
    findings: dict[str, Finding] = {}
    if classifier is not None and isinstance(observations, dict):
        findings = classifier(passed, observations)
    # A failed source check is explicit evidence on its own; the harnesses
    # for older assignments report none of these checks. Not reading the scan
    # is a pattern only for a node that publishes commands: an unfinished
    # starter that never runs is not "motion decided without the sensor".
    if classifier is not None:
        for test_id, hint_key in CODE_CHECK_FINDINGS.items():
            if not _failed(passed, test_id):
                continue
            if test_id == "reads-ranges" and not _any_commands(observations):
                continue
            findings.setdefault(test_id, Finding(hint_key, ""))
    # The one-command-per-callback contract has its own hint ladder. Commands
    # published from outside the callback (for example a timer) mix into
    # every situation, so behaviour findings would describe the wrong cause.
    if classifier is not None and isinstance(observations, dict):
        contract = "one-command-per-scan" if harness == "wall_stop_open" else "flbr-response"
        callbacks = observations.get("callbacks") or {}
        if _failed(passed, contract) and contract not in findings:
            findings[contract] = Finding(
                "publisher-queue-depth"
                if isinstance(callbacks, dict) and callbacks.get("queue_depth_wrong")
                else "one-command-contract",
                "",
            )
        if observations.get("unused_axes_used"):
            extra = Finding(
                "extra-axes",
                "Your robot published a value other than 0.0 on linear.y, linear.z, "
                "angular.x or angular.y.",
            )
            for test_id in _CONTRACT_MIXED_CHECKS:
                if _failed(passed, test_id):
                    findings.setdefault(test_id, extra)
        if isinstance(callbacks, dict) and callbacks.get("published_outside"):
            outside = Finding(
                "one-command-contract",
                "Some commands came from outside the callback, so the commands seen "
                "in this situation are mixed.",
            )
            for test_id, ok in passed.items():
                if not ok and test_id != contract and test_id not in CODE_CHECK_FINDINGS:
                    if test_id in _CONTRACT_MIXED_CHECKS:
                        findings[test_id] = outside
    return findings


_CONTRACT_MIXED_CHECKS = frozenset({
    "drive-open-floor", "drive-wall-far", "stop-wall-0-3", "stop-wall-0-2", "stay-stopped",
    "resume-motion", "straight-motion", "clear-path-forward", "stop-when-blocked",
    "turn-toward-open-side", "stop-at-threshold", "equal-sides-turn-right",
    "unknown-distance-safe", "resume-forward",
})


# Hints are part of the TDD + AI condition only. Each ladder adds one step per
# level; level 4 names the change in words, never as a ready-made expression.
HINT_LADDERS: dict[str, HintLadder] = {
    "publisher-queue-depth": HintLadder(
        "Your /cmd_vel publisher does not use the queue depth the rules ask for.",
        "Which number did you pass as the last argument when you created the publisher?",
        (
            "Look at where you create the /cmd_vel publisher. Which argument sets its queue depth?",
            "The rules give a fixed queue depth for the /cmd_vel publisher; it is a history size, not a rate.",
            "The queue depth in your create_publisher call differs from the one in the rules.",
            "Compare each argument of your create_publisher call with the rules, then rerun and watch the contract check.",
        ),
        "Check the publisher's arguments against the rules, then rerun the tests.",
    ),
    "extra-axes": HintLadder(
        "Your robot sets parts of the Twist that the lab robot does not use.",
        "Which fields of your Twist do you set, apart from linear.x and angular.z?",
        (
            "Which fields of your Twist does your code write to?",
            "The lab robot uses only linear.x and angular.z. A new Twist starts with every field at 0.0, and every field you set is sent.",
            "Your code writes a value other than 0.0 to a Twist field the robot does not use.",
            "List every line that writes to your Twist and check each field against the rules, then rerun the tests.",
        ),
        "Check every Twist field you set, then rerun the tests.",
    ),
    "one-command-contract": HintLadder(
        "Your node does not publish exactly one Twist, from inside its callback, for every message.",
        "Where in your code does each command get published, and how many times per message?",
        (
            "Where in your code does each command get published?",
            "Each incoming message should lead to exactly one command, published by the callback that received it.",
            "Some messages get no command or more than one, or commands come from outside the callback, such as a timer.",
            "Trace every path through your callback and count the publish calls on each, then rerun and watch the one-command check.",
        ),
        "Trace each path through your callback, then rerun the tests.",
    ),
    "build-node-returns-none": HintLadder(
        "build_node() does not hand a node back to main(), so there is nothing to run.",
        "What value does build_node() return on its last line?",
        (
            "Look at the last line of build_node(). What does it give back?",
            "main() passes whatever build_node() returns to rclpy.spin(), so it needs a node to run.",
            "Your build_node() ends without returning the node it creates, so main() receives None.",
            "Follow the node you create to the end of build_node() and check what main() receives, then rerun the tests.",
        ),
        "Check what build_node() hands to main(), then rerun the tests.",
    ),
    "speed-too-high": HintLadder(
        "Your robot drives faster than the rules allow.",
        "Where in your code is the forward speed set, and what value does it have?",
        (
            "Where in your code is the forward speed set?",
            "The rules allow a forward speed from 0.1 to 0.3 m/s.",
            "The forward speed your drive branch publishes is above 0.3 m/s.",
            "Find every place that sets linear.x, decide on one speed inside the allowed range, and rerun the drive checks.",
        ),
        "Check the forward speed against the rules, then rerun the tests.",
    ),
    "speed-too-low": HintLadder(
        "Your robot drives, but slower than the minimum forward speed.",
        "Which value does your node publish as linear.x when the way is clear?",
        (
            "Which value does your node publish as linear.x when the way is clear?",
            "While driving, the rules require a forward speed from 0.1 to 0.3 m/s.",
            "Your drive branch publishes a speed below 0.1 m/s, or one that shrinks with distance.",
            "Print the linear.x you publish for a clear scan, compare it with the allowed range, and rerun the drive checks.",
        ),
        "Check the forward speed against the rules, then rerun the tests.",
    ),
    "infinity-treated-as-obstacle": HintLadder(
        "Your robot treats +inf readings as an obstacle, so it never moves in open space.",
        "What does a reading of +inf mean in a ROS LaserScan?",
        (
            "With nothing in range every reading is +inf. What does your node do with such a scan?",
            "In ROS (REP 117), +inf means nothing was detected within range: the way is clear.",
            "Your code treats +inf as an obstacle or an invalid reading, so the robot does not drive in open space.",
            "Work out by hand what your condition gives for a reading of +inf, then rerun and watch the open-floor check.",
        ),
        "Check how your code handles +inf, then rerun the tests.",
    ),
    "stops-too-early": HintLadder(
        "Your robot stops while the wall is still far away.",
        "Which distance makes your robot decide to stop?",
        (
            "Which value decides when your robot stops?",
            "The rules ask for a stop distance above 0.3 m and at most 1.0 m. With the wall 1.2 m away the robot must still drive.",
            "Your robot stops while the wall is still 1.2 m away, so your stop rule counts that distance as too close.",
            "Make a table of readings (1.2 m, 0.3 m, 0.2 m) and the command each should get, check your stop rule against every row, and rerun.",
        ),
        "Check your stop rule against each distance, then rerun the tests.",
    ),
    "stops-too-late": HintLadder(
        "Your robot keeps driving when the wall is already close.",
        "Which reading does your node compare with the stop distance, and how large is that stop distance?",
        (
            "Which value decides whether your robot stops?",
            "With the wall 0.3 m ahead the robot must already be stopped. The reading straight ahead is the middle of scan.ranges.",
            "With the wall 0.3 m ahead your stop branch does not run, so the robot keeps driving.",
            "Print the reading you compare and your stop distance for scans at 1.2 m, 0.3 m and 0.2 m, check which branch runs for each, and rerun. In Simulate, the highlighted beams are the ones your node reacts to.",
        ),
        "Check which branch runs at each distance, then rerun the tests.",
    ),
    "stop-distance-at-boundary": HintLadder(
        "Your robot stops for a wall 0.2 m away but still drives at 0.3 m, so its stop rule ends just short of 0.3 m.",
        "What value does a wall 0.3 m away arrive as, and is that at or below your stop distance?",
        (
            "Compare what your robot did with the wall at 0.3 m and at 0.2 m. Where does its behaviour change?",
            "A reading of 0.3 m arrives as a float32 slightly above 0.3, and the rules require the robot to be stopped at 0.3 m.",
            "Your stop rule ends just short of 0.3 m, so a 0.3 m reading still counts as clear.",
            "Test your stop rule with readings just below, at and just above 0.3 m, decide where its boundary must lie, and rerun.",
        ),
        "Test the readings around 0.3 m, then rerun the tests.",
    ),
    "wrong-threshold-direction": HintLadder(
        "The drive and stop branches are swapped: the robot stops when clear and drives when close.",
        "When the reading is larger than your stop distance, should the robot drive or stop?",
        (
            "Which condition decides when your robot stops?",
            "The distance reading gets smaller as the wall gets closer. How does that affect your stopping decision?",
            "Your stop branch runs when the wall is farther away than your stop distance, and your drive branch when it is closer.",
            "Reconsider the direction of your comparison. Test readings below, at and above your stop distance, and check the command for each.",
        ),
        "Test the comparison with readings on both sides of the stop distance, then rerun the tests.",
    ),
    "must-drive-first": HintLadder(
        "Stopping cannot be confirmed yet because the robot never drives when the way is clear.",
        "What makes your robot move forward?",
        (
            "What in your code makes the robot move forward?",
            "The stop checks only count once the robot drives with nothing in range.",
            "Your node never publishes a forward speed for a clear scan, so the robot never moves.",
            "Use Simulate, or print the command for a clear scan, to find which branch runs, then rerun the drive checks.",
        ),
        "Get the robot driving in the open, then rerun the tests.",
    ),
    "never-drives": HintLadder(
        "Your robot never drives forward, so none of the drive or stop checks can pass yet.",
        "Which command does your node publish when nothing is in range?",
        (
            "Which command does your node publish when nothing is in range?",
            "With nothing in range, or a wall 1.2 m away, the rules say the robot drives at 0.1 to 0.3 m/s.",
            "Your node publishes zero forward speed even for a clear scan, so its drive branch never runs or never sets linear.x.",
            "Print the reading ahead and the branch your callback takes for a clear scan (+inf) and for 1.2 m, then rerun.",
        ),
        "Check which branch runs for a clear scan, then rerun the tests.",
    ),
    "does-not-resume": HintLadder(
        "Your robot stops correctly but never drives again after the wall moves away.",
        "Does your node decide from each new scan, or does it remember that it stopped?",
        (
            "After the wall moves back to 1.2 m, what keeps your robot stopped?",
            "Each scan is a fresh picture of the world, and the rules ask for a decision from the current scan.",
            "Your decision depends on an earlier scan, not only on the current one, so the robot stays stopped.",
            "Trace your callback for a scan that arrives after the robot stopped and the wall moved back, decide what the decision should depend on, and rerun the drive-again check.",
        ),
        "Trace a scan after the wall moves, then rerun the tests.",
    ),
    "turns-while-driving": HintLadder(
        "Your robot turns although the task is to drive straight.",
        "Where does your node set angular.z?",
        (
            "Where does your node set angular.z?",
            "The task is to drive straight: every command keeps angular.z at 0.0, and a new Twist starts at 0.0.",
            "At least one command you publish sets angular.z to a value other than 0.0.",
            "Find every line that writes angular.z, check each against the rules, and rerun the straight-motion check.",
        ),
        "Check every write to angular.z, then rerun the tests.",
    ),
    "sensor-ignored": HintLadder(
        "Your node does not read scan.ranges, so its commands cannot depend on the wall.",
        "Where in your callback do you look at the distances in the scan?",
        (
            "Where in your callback do you look at the distances in the scan?",
            "scan.ranges holds the distances in metres; the middle reading points straight ahead.",
            "Your motion is timed or fixed, so it does not react when the wall moves.",
            "Trace what your drive-or-stop decision depends on in the callback, check in Simulate that it changes when the wall moves, then rerun.",
        ),
        "Make sure the decision can react to the scan, then rerun the tests.",
    ),
    "main-modified": HintLadder(
        "main() differs from the starter code, and the grader starts your node through it.",
        "What did you change in main(), and could that code live in your node instead?",
        (
            "Compare your main() with main() in the starter code, line by line.",
            "main() only starts the node, and the rules say to keep it exactly as given.",
            "Your file adds or changes code inside main().",
            "Compare your main() with the starter code and decide where each added line belongs in your own code, then rerun.",
        ),
        "Compare main() with the starter code, then rerun the tests.",
    ),
    "turns-while-clear": HintLadder(
        "Your robot turns even though the front is clear.",
        "When the front distance is greater than 0.75 m, which value should angular.z have?",
        (
            "With the front clear, which part of your code sets angular.z?",
            "Turning belongs only to the blocked case; with the front clear the robot drives straight.",
            "Your clear-front command sets angular.z as well as linear.x.",
            "Trace your callback for a clear front (2.0 m), list every field it sets, check each against the rules, and rerun.",
        ),
        "Trace the clear case, then rerun the tests.",
    ),
    "forward-speed-wrong": HintLadder(
        "Your robot drives with the front clear, but not at the required speed.",
        "Which value does your node publish as linear.x when the front is clear?",
        (
            "Which value does your node publish as linear.x when the front is clear?",
            "The rules give a forward speed of 0.20 m/s for a clear front.",
            "The forward speed you publish with the front clear is not the given 0.20 m/s.",
            "Follow the forward-speed value from __init__ to the publish call and check where it changes, then rerun.",
        ),
        "Trace the forward speed, then rerun the tests.",
    ),
    "front-check-reversed": HintLadder(
        "The front comparison is reversed: the robot stops when clear and drives when blocked.",
        "If the front distance is larger than 0.75 m, is the way ahead clear or blocked?",
        (
            "Which condition decides whether your robot drives or turns?",
            "A large front distance means the obstacle is far away, so the robot should drive.",
            "Your drive branch runs when the front is blocked, and your stop-and-turn branch when it is clear.",
            "Reconsider the direction of your front comparison. Test fronts of 2.0 m, 0.75 m and 0.5 m, and check the command for each.",
        ),
        "Test the front comparison with several distances, then rerun the tests.",
    ),
    "drives-when-blocked": HintLadder(
        "Your robot keeps driving forward when the front is blocked.",
        "What should your node publish when the front distance is 0.75 m or less?",
        (
            "With the front 0.5 m away, which branch does your node take?",
            "When the front is 0.75 m or less, the rules say the robot stops its forward motion and turns.",
            "Your blocked-front command still has a forward speed, so the robot keeps driving into the obstacle.",
            "Print msg.front, the branch taken and the command published for a blocked message, check each field against the rules, and rerun.",
        ),
        "Trace a blocked message, then rerun the tests.",
    ),
    "never-moves": HintLadder(
        "Your node answers every message, but the robot never drives or turns.",
        "Which values does handle_flbr set in the Twist before publishing it?",
        (
            "A new Twist starts at zero. Which of its fields does your callback change?",
            "The rules: drive when the front is clear; stop and turn when it is blocked.",
            "Every command your node publishes is all zeros, so the robot never drives or turns.",
            "Print the command you publish for a clear and for a blocked message, compare each with the rules, and rerun.",
        ),
        "Check the commands for both cases, then rerun the tests.",
    ),
    "turn-direction-swapped": HintLadder(
        "Your robot turns toward the side with less space.",
        "Which sign of angular.z turns a ROS robot to the left?",
        (
            "Where does your code decide which way to turn?",
            "Positive angular velocity turns the robot left, and negative turns it right.",
            "When the left has more space, your command turns the robot right, and the other way round.",
            "Rework the mapping from the side with more space to a turn command. Test both sides and a tie.",
        ),
        "Test the turn with each side open, then rerun the tests.",
    ),
    "no-turn-when-blocked": HintLadder(
        "Your robot stops for a blocked front but does not turn, so it stays stuck.",
        "After stopping, how does the robot find a new way forward?",
        (
            "After stopping, how does your robot find a new way forward?",
            "With the front blocked, the rules say the robot turns on the spot toward the side with more space.",
            "In your blocked branch the turn speed stays at 0.0, so the robot stays stuck.",
            "Trace your blocked branch for a left-open and a right-open message, check which fields it sets, and rerun the turn checks.",
        ),
        "Trace the blocked branch, then rerun the tests.",
    ),
    "not-wired": HintLadder(
        "Your node is not connected yet: it has no /cmd_vel publisher or /flbr subscription.",
        "Which two lines in __init__ still say None?",
        (
            "Start with TODO 1 and TODO 2 in __init__. What do they still hold?",
            "The node needs a Twist publisher on /cmd_vel and a Flbr subscription on /flbr, as the TODOs describe.",
            "At least one publisher or subscription in your node is still None.",
            "Compare each TODO line with what the rules ask it to create, including the topic, message type and callback, then rerun.",
        ),
        "Complete the TODOs in __init__, then rerun the tests.",
    ),
    "silent-callback": HintLadder(
        "Your node receives /flbr messages but never publishes a reply.",
        "Does handle_flbr always reach the publish line, and does it finish quickly?",
        (
            "Does handle_flbr reach a publish call for every message?",
            "Every /flbr message must get exactly one Twist on /cmd_vel, and the callback must finish quickly.",
            "Your callback never publishes: it returns, waits or loops before it reaches a publish call.",
            "Trace one message through handle_flbr from start to end and mark where it stops, then rerun.",
        ),
        "Trace one message through the callback, then rerun the tests.",
    ),
    "skips-clear-messages": HintLadder(
        "Your node answers only when the front is blocked, so it never drives forward.",
        "What does handle_flbr publish when the front is clear?",
        (
            "What does handle_flbr publish when the front is clear?",
            "Every /flbr message needs a reply, including when the way ahead is clear.",
            "Your callback publishes only in the blocked branch, so clear messages get no reply.",
            "Trace your callback for a clear and a blocked message and count the publish calls on each path, then rerun.",
        ),
        "Count the publishes on each path, then rerun the tests.",
    ),
    "same-turn-every-time": HintLadder(
        "Your robot always turns the same way, no matter which side has more space.",
        "What should change in your command when the right, not the left, has more space?",
        (
            "Compare the turns your robot made when the left was open and when the right was open.",
            "The turn direction must come from comparing msg.left with msg.right.",
            "Your node publishes the same turn sign whichever side has more space.",
            "Separate choosing the open side from choosing the turn command. Check the command with the left open, the right open and a tie.",
        ),
        "Test the turn with each side open, then rerun the tests.",
    ),
    "threshold-boundary": HintLadder(
        "Your robot treats a front distance of exactly 0.75 m as clear.",
        "Is 0.75 greater than 0.75?",
        (
            "What does your robot do with the front exactly 0.75 m away?",
            "The rules drive only when the front is greater than 0.75 m, so 0.75 m itself counts as blocked.",
            "Your comparison treats a front of exactly 0.75 m as clear.",
            "Test your front comparison with 0.74 m, 0.75 m and 0.76 m and check which branch each takes, then rerun.",
        ),
        "Test the values around 0.75 m, then rerun the tests.",
    ),
    "tie-goes-left": HintLadder(
        "With equal space on both sides your robot turns left; the rule turns right.",
        "When left equals right, is left greater than right?",
        (
            "What does your robot do when left and right are equal?",
            "The rules turn left only when the left is greater than the right; equal sides turn right.",
            "Your side comparison sends equal sides into the left-turn branch.",
            "Test your side comparison with the left greater, the right greater and both equal, and check the turn for each, then rerun.",
        ),
        "Test the three side cases, then rerun the tests.",
    ),
    "nan-side-chosen": HintLadder(
        "Your robot turned toward a side whose distance is unknown (NaN).",
        "What does any comparison with NaN return in Python?",
        (
            "What did your robot do when one side's distance was unknown?",
            "A NaN distance means that side has no usable reading, and any comparison with NaN is False.",
            "Your comparison picks a side whose distance is NaN.",
            "Decide how your node should treat an unknown side, then test with NaN on the left and on the right, and rerun.",
        ),
        "Test with NaN on each side, then rerun the tests.",
    ),
    "open-side-no-resume": HintLadder(
        "Your robot stays stopped after the front clears again.",
        "Does your node decide from each new message, or does it remember that it stopped?",
        (
            "When the front is clear again, what keeps your robot stopped?",
            "Each /flbr message is a fresh picture, and the rules ask for a decision from the current message.",
            "Your decision depends on an earlier message, not only on the current one, so the robot stays stopped.",
            "Trace your callback for a clear message that arrives after a blocked one, decide what the decision should depend on, and rerun.",
        ),
        "Trace a clear message after a blocked one, then rerun the tests.",
    ),
    "publishes-too-rarely": HintLadder(
        "Your robot does not publish a command often enough.",
        "When does your node publish: on every scan, on a timer, or only when something changes?",
        (
            "When does your node publish: on every scan, on a timer, or only when something changes?",
            "The rules ask for exactly one command in the scan callback for every scan, about 12 per second.",
            "Your node publishes for only some scans, for example only when its decision changes.",
            "Trace two scans in a row that lead to the same decision and count the publish calls, then rerun the rate check.",
        ),
        "Count the commands per scan, then rerun the tests.",
    ),
}
