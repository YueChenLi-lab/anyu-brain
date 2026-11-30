"""Bounded decisions for failed and unverified steps."""

from enum import Enum

from .contracts import ErrorCode, Outcome, Recoverability, SkillResult, SkillSpec, StateConsistency


class RecoveryAction(str, Enum):
    STOP = "stop"
    MANUAL_REVIEW = "manual_review"
    RETRY_READ = "retry_read"
    REPLAN = "replan"
    BUDGET_EXHAUSTED = "budget_exhausted"


def decide(spec: SkillSpec, status: Outcome, code: ErrorCode, result: SkillResult | None, *,
           verification_failed: bool, remaining: int, can_replan: bool) -> RecoveryAction:
    if status in {Outcome.TIMED_OUT, Outcome.UNKNOWN} or (verification_failed and not spec.read_only):
        return RecoveryAction.MANUAL_REVIEW
    if (not spec.read_only and result is not None and status in {Outcome.FAILED, Outcome.CANCELLED}
            and result["state_consistency"] != StateConsistency.CONSISTENT):
        return RecoveryAction.MANUAL_REVIEW
    if result is None or status != Outcome.FAILED or result["state_consistency"] != StateConsistency.CONSISTENT:
        return RecoveryAction.STOP
    if spec.read_only and result["recoverability"] == Recoverability.READ_ONLY_RETRY and code in {
        ErrorCode.NOT_FOUND, ErrorCode.LOW_CONFIDENCE, ErrorCode.BACKEND_FAILURE,
    }:
        return RecoveryAction.RETRY_READ if remaining > 0 else RecoveryAction.BUDGET_EXHAUSTED
    if can_replan and spec.name == "navigate_to" and code == ErrorCode.PATH_BLOCKED:
        return RecoveryAction.REPLAN if remaining > 0 else RecoveryAction.BUDGET_EXHAUSTED
    return RecoveryAction.STOP
