"""Expiring observations only. No worker, account, database or client imports."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from utils.json_store import atomic_write_json


REPORT = Path("/run/aether-observation/buy/status.json")
MAX_AGE = 90
_MAX_BYTES = 4096
_Counter = Annotated[int, Field(ge=0, lt=2**53)]
_Ratio = Annotated[float, Field(gt=0, le=1)]


class _Observation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, hide_input_in_errors=True)

    phase: Literal["checking", "scanning", "waiting", "ordering", "reconciling",
                   "blocked", "stopped", "completed"]
    reason: Literal["none", "auth", "risk", "cooldown", "pending", "unknown", "preview",
                    "ledger", "unavailable", "no_match", "budget"]
    budget_minor: int = Field(gt=0, lt=2**53)
    spent_minor: _Counter
    count: _Counter
    candidates: _Counter
    checked: _Counter
    passed: _Counter
    next_scan_at: int = Field(ge=0, le=8_640_000_000_000)
    max_discount: _Ratio
    max_final_cost_ratio: _Ratio
    retry_interval: int = Field(ge=1, le=86400)

    @model_validator(mode="after")
    def consistent(self):
        if (not self.passed <= self.checked <= self.candidates
                or not self.count <= self.spent_minor <= self.budget_minor
                or bool(self.count) != bool(self.spent_minor)):
            raise ValueError("Inconsistent buy counters")
        return self


class _State(_Observation):
    run_id: str


class _Report(_Observation):
    binding: str = Field(pattern=r"^[0-9a-f]{64}$")
    heartbeat: _Counter


def _binding(owner, run_id):
    if (not isinstance(owner, str) or not owner.isprintable() or not owner or owner.strip() != owner
            or not isinstance(run_id, str) or not re.fullmatch("[0-9a-f]{32}", run_id)):
        raise ValueError("Invalid buy report binding")
    return hashlib.sha256(f"continuation:{owner}:{run_id}".encode()).hexdigest()


def publish(owner, state, *, path=REPORT, now=None):
    data = _State.model_validate(state)
    report = _Report(**data.model_dump(exclude={"run_id"}), binding=_binding(owner, data.run_id),
                     heartbeat=int(time.time() if now is None else now))
    atomic_write_json(path, report.model_dump())


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate report field")
    return fields


def project(owner, run, *, path=REPORT, now=None):
    """Return None only for an absent report; never combine observations from two rounds."""
    stale = {"phase": "stale"}
    try:
        # Open once: a replacement between stat and read must not redirect or block the console.
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES:
                return stale
            raw = stream.read(_MAX_BYTES + 1)
        if len(raw) > _MAX_BYTES:
            return stale
        data = _Report.model_validate(json.loads(raw, object_pairs_hook=_unique_fields))
        elapsed = (time.time() if now is None else now) - data.heartbeat
        if (not 0 <= elapsed <= MAX_AGE or not isinstance(run, dict) or run.get("requires_authorization")
                or run.get("account_id") != owner or data.binding != _binding(owner, run.get("run_id"))):
            return stale
        remaining = data.budget_minor - data.spent_minor
        for key in ("budget_minor", "spent_minor", "count"):
            if type(run.get(key)) is not int or run[key] != getattr(data, key):
                return stale
        if (type(run.get("remaining_minor")) is not int or run["remaining_minor"] != remaining
                or type(run.get("completed")) is not bool):
            return stale
        if run["completed"] and data.phase not in ("stopped", "blocked", "completed"):
            return stale
        if not remaining and data.phase in ("scanning", "waiting", "ordering"):
            return stale
        if remaining and not run["completed"] and data.phase == "completed":
            return stale
        return {**data.model_dump(exclude={"binding", "heartbeat"}), "remaining_minor": remaining,
                "ttl_ms": int((MAX_AGE - elapsed) * 1000)}
    except FileNotFoundError:
        return None
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return stale
