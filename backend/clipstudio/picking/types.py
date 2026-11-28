"""Data shared by every funnel stage."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Literal

Family = Literal["audio", "text", "visual", "audience"]
FAMILIES: tuple[str, ...] = ("audio", "text", "visual", "audience")
ProposerKind = Literal["signals", "story", "rules", "query", "taste", "claude"]
PROPOSERS: tuple[str, ...] = ("signals", "story", "rules", "query", "taste", "claude")


@dataclass
class Proposal:
    """One proposer's nomination."""

    t0: float  # seconds in the source
    t1: float
    proposer: str  # ProposerKind
    family: str  # Family: the evidence behind it
    strength: float  # 0..1, comparable only within one proposer
    reason: str  # short, e.g. "gun x9 + HUD flash"
    peak_t: float | None = None
    meta: dict = field(default_factory=dict)


@dataclass
class Option:
    """A start or an end choice (stage 6). s0 / e0 are the defaults."""

    id: str
    t: float
    sentence: int | None
    label: str
    score: float
    cold_open: bool = False

    def as_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Option":
        return cls(d["id"], float(d["t"]), d.get("sentence"), d.get("label", ""), float(d.get("score", 0.0)), bool(d.get("cold_open", False)))


@dataclass
class Moment:
    """A merged candidate. ``id`` ("C12") is fixed for the project once created."""

    id: str
    t0: float  # default boundaries
    t1: float
    s0: int  # sentence range [s0, s1) in the normalised list; -1 if none
    s1: int
    kind: str  # speech | action | mixed
    found_by: list[str]
    families: list[str]
    features: dict[str, float]
    score: float = 0.0
    rank: int = 0
    shown_round: int | None = None  # None never shown; 0 first bundle; 1-2 feedback rounds
    start_opts: list[Option] = field(default_factory=list)
    end_opts: list[Option] = field(default_factory=list)
    exploration: bool = False
    proposals: list[Proposal] = field(default_factory=list)  # not persisted as such; kept in features/meta
    meta: dict = field(default_factory=dict)  # peak_t, payoff sentence, rules score… (persisted in features["_meta"])

    @property
    def duration(self) -> float:
        return self.t1 - self.t0
