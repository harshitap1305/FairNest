"""User, floor, room, credit, group, application, allotment, audit, notification models."""

from __future__ import annotations

from datetime import datetime

from pydantic import Field

from app.core.constants import (
    AllotmentStatus,
    ApplicationStatus,
    ChoiceKind,
    CycleStatus,
    Fallback,
    GroupStatus,
    InventoryStatus,
    MembershipStatus,
    Role,
    RoleGrantStatus,
    RoomStatus,
    UserStatus,
)
from app.models.base import BaseDocument

# ── User ──────────────────────────────────────────────────────────────────────


class UserDoc(BaseDocument):
    roll_no: str | None = None
    email: str
    name: str
    password_hash: str
    role: Role = Role.STUDENT
    hostel_ids: list[str] = Field(default_factory=list)
    managed_hostel_ids: list[str] = Field(default_factory=list)
    status: UserStatus = UserStatus.INVITED
    gender: str = ""
    year: int | None = None
    program: str | None = None
    accessibility_verified: bool = False
    failed_logins: int = 0
    locked_until: datetime | None = None
    token_version: int = 0
    activation_token_hash: str | None = None
    activation_expires_at: datetime | None = None
    last_login_at: datetime | None = None


# ── Hostel / Floor / Room ──────────────────────────────────────────────────────


class HostelDoc(BaseDocument):
    name: str
    code: str
    allowed_gender: str = "ANY"  # "M" | "F" | "ANY"
    allowed_years: list[int] = Field(default_factory=list)
    active: bool = True


class FloorDoc(BaseDocument):
    hostel_id: str
    floor_no: int
    label: str = ""
    active: bool = True


class RoomDoc(BaseDocument):
    hostel_id: str
    floor_id: str
    floor_no: int
    room_no: str
    capacity: int
    features: list[str] = Field(default_factory=list)
    status: RoomStatus = RoomStatus.ACTIVE


# ── Cycle ─────────────────────────────────────────────────────────────────────

DEFAULT_POLICY: dict = {
    "c_init": 3,
    "c_min": 0,
    "c_max": 10,
    "weight_formula": "1 + credits",
    "group_weight_policy": "MEAN",
    "fill_rule": "EXACT",
    "rank_deltas": {"1": -3, "2": -2, "3": -1, "4": 0, "5": 0, "default": 1},
    "unallotted_delta": 2,
    "forfeit_delta": -2,
    "late_cancel_delta": -1,
    "carry_over_factor": 0.5,
}


class CycleDoc(BaseDocument):
    name: str
    academic_year: str
    hostel_id: str
    status: CycleStatus = CycleStatus.DRAFT
    apply_open_at: datetime | None = None
    apply_close_at: datetime | None = None
    schedule_history: list[dict] = Field(default_factory=list)
    final_deadline_at: datetime | None = None
    freeze_hours: int = 48
    policy: dict = Field(default_factory=lambda: dict(DEFAULT_POLICY))
    seed_commitment: str | None = None
    seed_secret: str | None = None
    seed_revealed_at: datetime | None = None
    created_by: str = ""


# ── Room Inventory ─────────────────────────────────────────────────────────────


class RoomInventoryDoc(BaseDocument):
    cycle_id: str
    room_id: str
    hostel_id: str
    floor_no: int
    capacity: int
    status: InventoryStatus = InventoryStatus.AVAILABLE
    allotment_id: str | None = None
    is_live: bool = True
    version: int = 0


# ── Group / Membership ────────────────────────────────────────────────────────


class GroupDoc(BaseDocument):
    cycle_id: str
    leader_id: str
    name: str
    status: GroupStatus = GroupStatus.FORMING
    size: int = 1
    gender: str = ""


class MembershipDoc(BaseDocument):
    cycle_id: str
    group_id: str
    user_id: str
    role: str = "MEMBER"  # "LEADER" | "MEMBER"
    status: MembershipStatus = MembershipStatus.INVITED
    invited_at: datetime | None = None
    responded_at: datetime | None = None


# ── Application ───────────────────────────────────────────────────────────────


class RankedChoice(BaseDocument):
    kind: ChoiceKind
    room_id: str | None = None
    hostel_id: str | None = None
    floor_no: int | None = None
    rank: int

    class Config:
        populate_by_name = True


class CreditSnapshot(BaseDocument):
    members: list[dict] = Field(default_factory=list)
    group_policy: str = "MEAN"
    weight: float = 1.0

    class Config:
        populate_by_name = True


class ApplicationDoc(BaseDocument):
    cycle_id: str
    group_id: str
    member_ids: list[str] = Field(default_factory=list)
    group_size: int = 1
    ranked_choices: list[dict] = Field(default_factory=list)
    fallback: Fallback = Fallback.NONE
    tier: int = 1
    status: ApplicationStatus = ApplicationStatus.SUBMITTED
    credit_snapshot: dict | None = None
    weight: float | None = None
    order_key: float | None = None
    order_index: int | None = None
    submitted_at: datetime | None = None
    version: int = 0


# ── Allotment ────────────────────────────────────────────────────────────────
# NO payment fields — just accept_status per member.


class AllotmentMember(BaseDocument):
    user_id: str
    accept_status: str = "PENDING"  # "PENDING" | "ACCEPTED" | "DECLINED"
    accepted_at: datetime | None = None

    class Config:
        populate_by_name = True


class AllotmentDoc(BaseDocument):
    cycle_id: str
    application_id: str
    group_id: str
    room_id: str
    group_size: int
    rank_obtained: int
    round_no: int = 1
    status: AllotmentStatus = AllotmentStatus.HELD
    is_active: bool = True
    held_at: datetime | None = None
    expires_at: datetime | None = None
    grace_used: bool = False
    confirmed_at: datetime | None = None
    release_reason: str | None = None
    members: list[dict] = Field(default_factory=list)
    run_id: str | None = None


# ── Credit ────────────────────────────────────────────────────────────────────


class CreditAccountDoc(BaseDocument):
    user_id: str
    credits: int = 3
    version: int = 0


class CreditLedgerDoc(BaseDocument):
    user_id: str
    cycle_id: str
    event_type: str
    delta: int
    credits_before: int
    credits_after: int
    ref_id: str | None = None
    reason: str = ""


# ── Audit / Notification ──────────────────────────────────────────────────────


class AuditLogDoc(BaseDocument):
    actor_id: str
    role: str
    action: str
    target_type: str
    target_id: str
    before: dict | None = None
    after: dict | None = None
    request_id: str = ""
    ip: str = ""
    ts: datetime | None = None


class NotificationDoc(BaseDocument):
    user_id: str
    type: str
    title: str
    body: str
    read: bool = False


class OutboxDoc(BaseDocument):
    channel: str
    to: str
    payload: dict = Field(default_factory=dict)
    status: str = "PENDING"
    attempts: int = 0
    next_attempt_at: datetime | None = None


# ── Role Grant ────────────────────────────────────────────────────────────────


class RoleGrantDoc(BaseDocument):
    email: str
    role: str
    hostel_ids: list[str] = Field(default_factory=list)
    status: RoleGrantStatus = RoleGrantStatus.PENDING
    granted_by: str
    granted_at: datetime | None = None
    applied_user_id: str | None = None
    applied_at: datetime | None = None
    revoked_by: str | None = None
    revoked_at: datetime | None = None


# ── Allocation Run ────────────────────────────────────────────────────────────


class AllocationRunDoc(BaseDocument):
    cycle_id: str
    round_no: int = 1
    type: str = "MAIN"
    algorithm_version: str = "rsd-weighted-1.0"
    params: dict = Field(default_factory=dict)
    seed_commitment: str | None = None
    seed_revealed: str | None = None
    input_hash: str = ""
    output_hash: str = ""
    stats: dict = Field(default_factory=dict)
    status: str = "COMPLETED"
    started_at: datetime | None = None
    finished_at: datetime | None = None
    triggered_by: str = ""
