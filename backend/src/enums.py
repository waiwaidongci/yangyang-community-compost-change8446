from enum import StrEnum


class Role(StrEnum):
    ANALYST = "analyst"
    REVIEWER = "reviewer"
    READER = "reader"


class RunState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class Verdict(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


class FanOrderStatus(StrEnum):
    DISPATCHED = "dispatched"   # 已派单，尚未回执（同棚占单）
    EXECUTED = "executed"       # 回执：已开风机，记实际开停槽位
    NOT_EXECUTED = "not_executed"  # 回执：未执行


class ReceiptOutcome(StrEnum):
    EXECUTED = "executed"
    NOT_EXECUTED = "not_executed"


class ShiftHandoverStatus(StrEnum):
    SEALED = "sealed"      # 已封班并产出处置进度交班报告
    FINALIZED = "finalized"  # 晚到处置记录齐了，已重算定案
