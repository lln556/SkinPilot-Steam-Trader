"""Independent, read-only operator pins. No account, database or HTTP dependencies."""
from dataclasses import dataclass
from functools import lru_cache
import json
import os
from pathlib import Path
import stat

_PATH = Path("/run/secrets/continuation-terms.json")


@dataclass(frozen=True, repr=False)
class Terms:
    original_minor: int
    spent_minor: int
    count: int
    legacy_count: int
    legacy_max_id: int
    legacy_cost_minor: int
    offers: int
    strategy_id: str
    since: float
    entry: float
    final: float

    @property
    def budget_minor(self):
        return self.original_minor - self.spent_minor

    def boundary(self):
        return dict(budget_minor=self.budget_minor, legacy_count=self.legacy_count,
                    legacy_max_id=self.legacy_max_id, legacy_cost_minor=self.legacy_cost_minor)


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError
    return dict(pairs)


def parse(raw):
    try:
        t = Terms(**json.loads(raw, object_pairs_hook=_unique))
        if (all(type(n) is int and 0 < n < 2**53 for n in
                (t.original_minor, t.spent_minor, t.count, t.legacy_count, t.legacy_max_id, t.legacy_cost_minor))
                and t.count <= t.spent_minor < t.original_minor
                and t.count <= t.legacy_count <= t.legacy_max_id
                and t.legacy_cost_minor >= t.spent_minor + t.legacy_count - t.count
                and type(t.offers) is int and 0 <= t.offers <= t.legacy_count
                and type(t.strategy_id) is str and t.strategy_id.isprintable()
                and t.strategy_id.strip() == t.strategy_id and t.strategy_id
                and type(t.since) in (int, float) and 0 < t.since < 253402300800
                and all(type(v) in (float, int) and 0 < v <= 1 for v in (t.entry, t.final))):
            return t
    except (ValueError, TypeError, RecursionError):
        pass
    raise ValueError("invalid continuation terms")


@lru_cache(maxsize=1)
def load():
    """Pin once per process. Missing, writable or malformed inputs never authorize a run."""
    try:
        with os.fdopen(os.open(_PATH, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            fd = stream.fileno()
            info = os.fstat(fd)
            if (stat.S_ISREG(info.st_mode) and 0 < info.st_size <= 4096
                    and os.fstatvfs(fd).f_flag & os.ST_RDONLY):
                return parse(stream.read(4097))
    except OSError:
        pass
    raise ValueError("independent read-only continuation terms required")
