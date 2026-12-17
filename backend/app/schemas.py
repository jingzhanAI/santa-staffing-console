from typing import Literal

from pydantic import BaseModel, Field


class AbsenceIn(BaseModel):
    elf_id: int
    reason: Literal["sick", "leave"] = "sick"
    start_date: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    end_date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    shifts: list[str] | None = None   # None / [] = every shift
    note: str = ""


class ReasonIn(BaseModel):
    reason: str = ""


class ElfPatch(BaseModel):
    max_shifts_per_day: int | None = Field(default=None, ge=1, le=3)
    days_off: list[str] | None = None

    model_config = {"extra": "forbid"}


class BranchIn(BaseModel):
    name: str
