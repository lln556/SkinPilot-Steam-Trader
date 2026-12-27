"""Small, expiring one-way projection. Never import a worker in the console."""
import hashlib
import json
from pathlib import Path
import time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, model_validator
from utils.json_store import atomic_write_json

REPORT = Path("/run/aether-observation/managed/status.json")
MAX_AGE = 90


class _Safe(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Watch(_Safe):
    state: Literal["filtered", "waiting", "empty", "error"]
    started_at: NonNegativeInt
    candidates: NonNegativeInt
    checked: NonNegativeInt
    passed: NonNegativeInt
    retry_interval: int = Field(ge=1, le=86400)
    max_discount: float = Field(gt=0, le=1)
    max_final_cost_ratio: float = Field(gt=0, le=1)


class Report(_Safe):
    phase: Literal["checking", "running", "blocked", "stopped"]
    owner: str
    heartbeat: int
    market_at: NonNegativeInt
    market_ok: bool
    owned: NonNegativeInt
    eligible: NonNegativeInt
    submitted: NonNegativeInt
    sale_blocked: bool
    # Optional so the preceding publisher can remain live during a console rollout.
    confirmed: NonNegativeInt = 0
    confirmation_blocked: bool = False
    watch: Watch | None

    @model_validator(mode="after")
    def consistent(self):
        w = self.watch
        if (self.market_at > self.heartbeat or not self.submitted <= self.eligible <= self.owned
                or w and (w.started_at > self.heartbeat or not w.passed <= w.checked <= w.candidates)):
            raise ValueError("Invalid worker counters")
        return self


def _key(owner):
    return hashlib.sha256(("managed:" + owner).encode()).hexdigest()


def publish(owner, state, *, path=REPORT, now=None):
    data = Report(**state, owner=_key(owner), heartbeat=int(time.time() if now is None else now))
    atomic_write_json(path, data.model_dump(exclude_unset=True))


def project(owner, *, path=REPORT, now=None):
    """Missing on an ordinary console. Never label a silent worker as stopped."""
    stale = {"phase": "stale"}
    try:
        if path.is_symlink():
            return stale
        if not path.exists():
            return None
        if not owner or not path.is_file() or path.stat().st_size > 4096:
            return stale
        data = Report.model_validate(json.loads(path.read_bytes()))
        elapsed = (time.time() if now is None else now) - data.heartbeat
        if not 0 <= elapsed <= MAX_AGE or data.owner != _key(owner):
            return stale
        return data.model_dump(exclude={"owner", "heartbeat"}, exclude_unset=True)
    except (OSError, ValueError, TypeError, RecursionError):
        return stale
