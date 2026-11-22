"""User document model."""

from __future__ import annotations

from datetime import datetime

from app.core.constants import Role, UserStatus
from app.models.base import BaseDocument, PyObjectId


class UserDoc(BaseDocument):
    id: PyObjectId = ""  # type: ignore[assignment]
    roll_no: str | None = None
    email: str  # always lowercase
    name: str
    password_hash: str | None = None
    role: Role = Role.STUDENT
    hostel_ids: list[str] = []
    managed_hostel_ids: list[str] = []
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
