"""Validated release settings shared by every lifecycle entry point."""

from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic import ValidationError as ModelError

from app.core.errors import ValidationError


class PolicyInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    c_init: int = Field(3, ge=0, le=100)
    c_min: int = Field(0, ge=0, le=100)
    c_max: int = Field(10, ge=0, le=100)
    fill_rule: Literal["EXACT", "AT_MOST"] = "EXACT"
    group_weight_policy: Literal["MEAN", "MIN", "MAX"] = "MEAN"
    weight_formula: Literal["1 + credits"] = "1 + credits"
    rank_deltas: dict[str, int] = Field(default_factory=dict)
    unallotted_delta: int = Field(2, ge=-100, le=100)
    forfeit_delta: int = Field(-2, ge=-100, le=100)
    late_cancel_delta: int = Field(-1, ge=-100, le=100)
    carry_over_factor: float = Field(0.5, ge=0, le=1, allow_inf_nan=False)

    @model_validator(mode="after")
    def bounds(self):
        if not self.c_min <= self.c_init <= self.c_max:
            raise ValueError("Credit bounds must satisfy c_min <= c_init <= c_max")
        if any(abs(v) > 100 for v in self.rank_deltas.values()):
            raise ValueError("Credit deltas must be between -100 and 100")
        return self


class CycleInput(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    freeze_hours: int = Field(48, ge=1, le=168)
    policy: PolicyInput = Field(default_factory=PolicyInput)
    room_ids: list[str] = Field(default_factory=list, max_length=1000)
    apply_open_at: datetime | None = None
    apply_close_at: datetime | None = None
    final_deadline_at: datetime | None = None

    @model_validator(mode="after")
    def times(self):
        for field in ("apply_open_at", "apply_close_at", "final_deadline_at"):
            value = getattr(self, field)
            if value and value.tzinfo is None:
                setattr(self, field, value.replace(tzinfo=UTC))
        from app.core.config import get_settings

        if self.apply_open_at and self.apply_close_at:
            minutes = (self.apply_close_at - self.apply_open_at).total_seconds() / 60
            if minutes < get_settings().MIN_WINDOW_MINUTES:
                raise ValueError("Application window is shorter than the configured minimum")
        if (
            self.final_deadline_at
            and self.apply_close_at
            and self.final_deadline_at <= self.apply_close_at
        ):
            raise ValueError("Final deadline must follow application close")
        return self


def validate_cycle(data):
    try:
        return CycleInput.model_validate(data).model_dump()
    except ModelError as exc:
        raise ValidationError(str(exc)) from exc
