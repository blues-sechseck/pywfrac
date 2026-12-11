"""How many operation-data codes one request may carry, and which a unit refuses.

A module drops answers once a request holds more than ten segments, and it
refuses the whole request when it does not know one of the codes in it - the
same result as when another client holds its write lock. Pinning such a
refusal on one code takes bookkeeping per code, which is a fact about the
device and not about whoever polls it, so it lives here.
"""

from __future__ import annotations

import logging
import math
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

_LOGGER = logging.getLogger(__name__)

# More than ten segments in one request is where the module starts to lose
# answers (13 flutter, 14 never work). The unrequested codes 0x80 and 0x94
# that ride along do not count against it.
SERVICE_DATA_BUDGET: Final = 10

# A code is suspended after this many refusals while it was the only code in
# the request the module had not answered before: result 11 is also what a
# request gets while another client holds the write lock. Refusals only count
# once the unit has answered at least one code: a unit that refuses everything
# from the start says nothing about any single code.
SERVICE_DATA_REFUSALS_TO_SUSPEND: Final = 2

# Requests kept to compare a code's refusal rate with and without it: about a
# day at one request a minute. A code asked only in one mode (the hot start
# while heating) rides in every request for as long as that mode lasts, so the
# requests without it - the baseline - come from the hours before; a window of
# a few dozen requests would have forgotten them after one long heating run.
SERVICE_DATA_STRETCH_WINDOW: Final = 1440

# A code is asked for less often once, among the requests that held it, at least
# this many were seen and this many refused. Below that a handful of refusals
# is indistinguishable from chance (or from another client's write lock).
SERVICE_DATA_STRETCH_MIN_REQUESTS: Final = 20
SERVICE_DATA_STRETCH_MIN_REFUSALS: Final = 4

# ...and the requests without it need the same number as a baseline, or there
# is nothing to compare with (a code that rides in every request has none).
SERVICE_DATA_STRETCH_MIN_WITHOUT: Final = 20

# The refusal rate with the code must be this many times the rate without it,
# which is what separates a code the unit dislikes (measured: 11 % with it,
# 0.6 % without) from refusals that hit every request alike, such as another
# client holding the write lock.
SERVICE_DATA_STRETCH_RATIO: Final = 3.0

# Floor for the rate without the code, so a baseline of exactly zero does not
# make the threshold zero: 3 x 2 % = 6 % with the code is the least that counts.
SERVICE_DATA_STRETCH_FLOOR: Final = 0.02

# At most this factor on a code's interval. Eight is where a code asked once a
# minute drops to once every eight; beyond that the caller's own cap decides.
SERVICE_DATA_STRETCH_MAX: Final = 8

# After a change, this many further requests holding the code must be seen
# before the next one, so one stretch of evidence never doubles twice. Equal to
# the minimum request count: the verdict rests on mostly new requests.
SERVICE_DATA_STRETCH_SPACING: Final = 20

# This many requests in a row holding the code without a refusal halve the
# factor again. At the measured 11 % a run of 30 happens by chance in about
# one window in thirty, so a unit that still dislikes the code seldom relaxes
# for long, while one that stopped refusing it is back to normal within an hour.
SERVICE_DATA_RELAX_AFTER: Final = 30


@dataclass(frozen=True, slots=True)
class CodeStretch:
    """How one code's requests have fared, for logs and diagnostics."""

    factor: int
    rate_with: float | None  # refused share of the recorded requests holding it
    rate_without: float | None  # ... and of those that did not
    requests: int  # recorded requests holding it


class CodeState(StrEnum):
    """What is known about a unit's answer to one code."""

    UNTESTED = "untested"  # never asked, or never answered
    OK = "ok"  # answered at least once
    SUSPECT = "suspect"  # in a refused request without being the only unproven code
    SUSPENDED = "suspended"  # refused alone often enough to stop asking


class ServiceDataRefusals:
    """Per-code answer history of one unit, and the selection it constrains.

    A code starts untested, becomes ok when a segment for it arrives, and
    suspect when a request holding it was refused. Only a code that was the
    single unproven one in a refused request is blamed for it, and a code
    refused alone twice is suspended. A refusal counts against a code only
    once the unit has answered at least one code; until then it just marks
    the unproven codes suspect. Memory only; a new instance starts over.
    """

    def __init__(self) -> None:
        """Start with every code untested."""
        self._states: dict[int, CodeState] = {}
        self._refusals: dict[int, int] = {}
        self._any_answered = False
        self._records: deque[tuple[int, frozenset[int], bool]] = deque(
            maxlen=SERVICE_DATA_STRETCH_WINDOW
        )
        self._seq = 0
        # Per code: the record number at its last change; only later requests
        # count as evidence for the next one, so the same refusals never
        # justify two changes.
        self._epoch: dict[int, int] = {}
        # Record number at which all codes were last restarted at once, see
        # restart_stretch_evidence().
        self._epoch_all = 0
        self._factors: dict[int, int] = {}
        self._since_change: dict[int, int] = {}
        self._clean_run: dict[int, int] = {}

    def state(self, code: int) -> CodeState:
        """What is known about this code."""
        return self._states.get(code, CodeState.UNTESTED)

    def is_suspended(self, code: int) -> bool:
        """Whether this code is no longer asked for."""
        return self.state(code) is CodeState.SUSPENDED

    def has_unproven(self, codes: Iterable[int]) -> bool:
        """Whether these codes hold one the module has never answered."""
        return any(self.state(code) is not CodeState.OK for code in codes)

    def note_answered(self, code: int) -> None:
        """A segment for this code arrived: it is proven, a suspension is lifted."""
        self._states[code] = CodeState.OK
        self._any_answered = True
        self._refusals.pop(code, None)

    def note_refused(self, requested: Iterable[int]) -> tuple[int, ...]:
        """Pin a refused request on its unproven codes, if it had any.

        Several unproven codes all become suspects and are then asked one at a
        time; with none, nobody is blamed. Returns the codes this call
        suspended. While the unit has answered nothing yet, codes are only
        marked suspect and never counted or suspended.
        """
        unproven = [c for c in requested if self.state(c) is not CodeState.OK]
        if not self._any_answered:
            for code in unproven:
                if not self.is_suspended(code):
                    self._states[code] = CodeState.SUSPECT
            return ()
        if len(unproven) > 1:
            for code in unproven:
                if not self.is_suspended(code):
                    self._states[code] = CodeState.SUSPECT
            return ()
        if not unproven or self.is_suspended(unproven[0]):
            return ()
        code = unproven[0]
        self._states[code] = CodeState.SUSPECT
        self._refusals[code] = self._refusals.get(code, 0) + 1
        if self._refusals[code] < SERVICE_DATA_REFUSALS_TO_SUSPEND:
            return ()
        self._states[code] = CodeState.SUSPENDED
        _LOGGER.debug("Operation-data code 0x%02X refused on its own twice", code)
        return (code,)

    def is_settled(self, codes: Iterable[int]) -> bool:
        """Whether a request with these codes says anything about its size.

        Only when every code is proven and none is stretched: a refusal in a
        request holding an unproven or stretched code is already pinned on that
        code, and counting it against the request size too would let both
        react to the same refusal.
        """
        return all(self.state(c) is CodeState.OK and self.stretch(c) == 1 for c in codes)

    def restart_stretch_evidence(self) -> None:
        """Judge every code afresh: earlier requests no longer count as evidence.

        For when the request size changed, which changes what a refusal with or
        without a code means. Factors stay (they relax by themselves after a run
        of clean requests); only the evidence for the next change starts over.
        """
        self._epoch_all = self._seq
        for code in self._since_change:
            self._since_change[code] = 0
        for code in self._clean_run:
            self._clean_run[code] = 0

    def stretch(self, code: int) -> int:
        """How many times its usual interval this code should wait; 1 if unknown."""
        return self._factors.get(code, 1)

    def stretch_summary(self) -> dict[int, CodeStretch]:
        """Per code seen in a recorded request: factor and refusal rates."""
        codes = {c for _, codes, _ in self._records for c in codes}
        return {code: self._summary(code) for code in sorted(codes)}

    def _rates(self, code: int, after: int = 0) -> tuple[int, int, int, int]:
        """Requests and refusals with the code, then without it (after a record)."""
        with_n = with_ref = without_n = without_ref = 0
        for seq, codes, refused in self._records:
            if seq <= after:
                continue
            if code in codes:
                with_n += 1
                with_ref += refused
            else:
                without_n += 1
                without_ref += refused
        return with_n, with_ref, without_n, without_ref

    def _summary(self, code: int) -> CodeStretch:
        with_n, with_ref, without_n, without_ref = self._rates(code)
        return CodeStretch(
            factor=self.stretch(code),
            rate_with=with_ref / with_n if with_n else None,
            rate_without=without_ref / without_n if without_n else None,
            requests=with_n,
        )

    def note_request(self, requested: Iterable[int], *, refused: bool) -> tuple[int, ...]:
        """Record how one request fared and adjust the stretch of its codes.

        A code whose requests are refused clearly more often than requests
        without it is asked for less often (factor doubled, up to
        SERVICE_DATA_STRETCH_MAX); one that then goes SERVICE_DATA_RELAX_AFTER
        requests in a row without a refusal is halved again. Nothing is
        recorded before the unit has answered a code. Returns the codes whose
        factor changed.
        """
        codes = frozenset(requested)
        if not self._any_answered or not codes:
            return ()
        self._seq += 1
        self._records.append((self._seq, codes, refused))
        changed: list[int] = []
        for code in sorted(codes):
            self._since_change[code] = self._since_change.get(code, 0) + 1
            self._clean_run[code] = 0 if refused else self._clean_run.get(code, 0) + 1
            factor = self.stretch(code)
            if factor > 1 and self._clean_run[code] >= SERVICE_DATA_RELAX_AFTER:
                new = factor // 2
            elif self._should_stretch(code) and factor < SERVICE_DATA_STRETCH_MAX:
                new = factor * 2
            else:
                continue
            self._factors[code] = new
            self._epoch[code] = self._seq
            self._since_change[code] = 0
            self._clean_run[code] = 0
            changed.append(code)
        return tuple(changed)

    def _should_stretch(self, code: int) -> bool:
        if self._since_change.get(code, 0) < SERVICE_DATA_STRETCH_SPACING:
            return False
        with_n, with_ref, without_n, without_ref = self._rates(
            code, max(self._epoch.get(code, 0), self._epoch_all)
        )
        if (
            with_n < SERVICE_DATA_STRETCH_MIN_REQUESTS
            or with_ref < SERVICE_DATA_STRETCH_MIN_REFUSALS
            or without_n < SERVICE_DATA_STRETCH_MIN_WITHOUT
        ):
            return False
        baseline = max(without_ref / without_n, SERVICE_DATA_STRETCH_FLOOR)
        return with_ref / with_n >= SERVICE_DATA_STRETCH_RATIO * baseline

    def admit(
        self, candidates: Iterable[int], budget: int = SERVICE_DATA_BUDGET
    ) -> tuple[int, ...]:
        """Take codes from `candidates` in their order, within the constraints.

        At most `budget` codes. A suspended code never rides. A code the
        module has never answered rides only if the request holds no suspect,
        and a suspect only if it holds nothing else unproven, so a refusal
        always has one suspect. The result keeps the order of `candidates`.
        """
        chosen: list[int] = []
        untested = suspects = 0
        for code in candidates:
            if len(chosen) >= budget:
                break
            state = self.state(code)
            if state is CodeState.UNTESTED and not suspects:
                untested += 1
            elif state is CodeState.SUSPECT and not untested and not suspects:
                suspects += 1
            elif state is not CodeState.OK:
                continue
            chosen.append(code)
        return tuple(chosen)


# How long without a refusal at the current limit before the next size is tried
# once, and how far a failed try doubles that wait.
SIZE_PROBE_AFTER: Final = 24 * 3600.0
SIZE_PROBE_MAX: Final = 7 * 24 * 3600.0

# Counters are halved this often, so a cluster from long ago fades.
SIZE_DECAY_PERIOD: Final = 7 * 24 * 3600.0

SIZE_STORE_VERSION: Final = 1


@dataclass(frozen=True, slots=True)
class SizeChange:
    """One change of the request size limit."""

    at: float
    old: int
    new: int
    reason: str  # "refusals", "probe" or "probe_failed"
    rate_big: float | None  # refused share of the requests at or above the old limit
    rate_small: float | None  # ... and of those below it


class RequestSizeLimit:
    """The largest number of codes per request one unit tolerates, learned.

    The limit is a property of the unit, so it is measured once and kept, not
    chased like a congestion window. It starts at SERVICE_DATA_BUDGET. It goes
    down by one when the requests at the limit are refused clearly more often
    than the smaller ones (same thresholds as the per-code stretch), and a
    day without a refusal at the limit lets one request size more be tried; a
    try that fails goes back and waits twice as long, up to a week.

    Only requests that say something about size are counted: the caller marks
    them `settled` (every code proven, none stretched, see
    ServiceDataRefusals.is_settled), because a refusal in any other request is
    already blamed on a code. Times are float seconds since the epoch, passed
    in by the caller. No I/O; to_dict()/from_dict() are for the caller's store.
    """

    def __init__(self, budget: int = SERVICE_DATA_BUDGET) -> None:
        """Start at the budget with nothing counted."""
        self._budget = budget
        self._limit = budget
        # Per size: [requests, refused]. `_counts` is the long view for the
        # diagnostics, `_fresh` the evidence since the last change.
        self._counts: dict[int, list[int]] = {}
        self._fresh: dict[int, list[int]] = {}
        self._quiet_since: float | None = None
        self._decayed_at: float | None = None
        self._probing = False
        self._probe_interval = SIZE_PROBE_AFTER
        self._last_change: SizeChange | None = None

    @property
    def limit(self) -> int:
        """How many codes one request may carry now."""
        return self._limit

    @property
    def probing(self) -> bool:
        """Whether the current limit is a tentative step up."""
        return self._probing

    @property
    def last_change(self) -> SizeChange | None:
        """The most recent change of the limit."""
        return self._last_change

    def note_request(
        self, size: int, *, refused: bool, settled: bool, now: float
    ) -> SizeChange | None:
        """Count one request of `size` codes; return the change it caused, if any."""
        if self._decayed_at is None:
            self._decayed_at = now
        if self._quiet_since is None:
            self._quiet_since = now
        self._decay(now)
        if not settled or not 1 <= size <= self._budget:
            return None
        for table in (self._counts, self._fresh):
            row = table.setdefault(size, [0, 0])
            row[0] += 1
            row[1] += refused
        if refused and size >= self._limit:
            self._quiet_since = now
        verdict = self._verdict()
        if verdict is not None:
            rate_big, rate_small = verdict
            if self._probing:
                self._probe_interval = min(self._probe_interval * 2, SIZE_PROBE_MAX)
                reason = "probe_failed"
            else:
                reason = "refusals"
            return self._change(max(self._limit - 1, 1), reason, now, rate_big, rate_small)
        if self._probing and self._split()[0] >= SERVICE_DATA_STRETCH_MIN_REQUESTS:
            # Enough requests at the higher size without tripping: it stays.
            self._probing = False
            self._probe_interval = SIZE_PROBE_AFTER
        elif (
            not self._probing
            and self._limit < self._budget
            and now - self._quiet_since >= self._probe_interval
        ):
            return self._change(self._limit + 1, "probe", now, None, None)
        return None

    def _split(self) -> tuple[int, int, int, int]:
        """Fresh requests and refusals at or above the limit, then below it."""
        big_n = big_ref = small_n = small_ref = 0
        for size, (n, ref) in self._fresh.items():
            if size >= self._limit:
                big_n += n
                big_ref += ref
            else:
                small_n += n
                small_ref += ref
        return big_n, big_ref, small_n, small_ref

    def _verdict(self) -> tuple[float, float] | None:
        """The two rates if the requests at the limit are refused clearly more."""
        if self._limit <= 1:
            return None
        big_n, big_ref, small_n, small_ref = self._split()
        if (
            big_n < SERVICE_DATA_STRETCH_MIN_REQUESTS
            or big_ref < SERVICE_DATA_STRETCH_MIN_REFUSALS
            or small_n < SERVICE_DATA_STRETCH_MIN_WITHOUT
        ):
            return None
        rate_small = small_ref / small_n
        rate_big = big_ref / big_n
        baseline = max(rate_small, SERVICE_DATA_STRETCH_FLOOR)
        if rate_big < SERVICE_DATA_STRETCH_RATIO * baseline:
            return None
        return rate_big, rate_small

    def _change(
        self, new: int, reason: str, now: float, rate_big: float | None, rate_small: float | None
    ) -> SizeChange:
        change = SizeChange(now, self._limit, new, reason, rate_big, rate_small)
        self._limit = new
        self._last_change = change
        self._probing = reason == "probe"
        self._fresh = {}
        self._quiet_since = now
        return change

    def _decay(self, now: float) -> None:
        assert self._decayed_at is not None
        periods = int((now - self._decayed_at) // SIZE_DECAY_PERIOD)
        if periods <= 0:
            return
        self._decayed_at += periods * SIZE_DECAY_PERIOD
        for table in (self._counts, self._fresh):
            for row in table.values():
                row[0] >>= periods
                row[1] >>= periods

    def summary(self) -> dict[str, Any]:
        """Limit, counters per size, next try and last change, for diagnostics."""
        change = self._last_change
        next_probe = None
        if self._limit < self._budget and not self._probing and self._quiet_since is not None:
            next_probe = self._quiet_since + self._probe_interval
        return {
            "limit": self._limit,
            "budget": self._budget,
            "probing": self._probing,
            "probe_interval_seconds": self._probe_interval,
            "next_probe_at": next_probe,
            "sizes": {
                size: {"requests": n, "refused": ref}
                for size, (n, ref) in sorted(self._counts.items())
            },
            "last_change": None
            if change is None
            else {"at": change.at, "from": change.old, "to": change.new, "reason": change.reason},
        }

    def to_dict(self) -> dict[str, Any]:
        """Everything needed to carry on after a restart, JSON-safe."""
        change = self._last_change
        return {
            "version": SIZE_STORE_VERSION,
            "budget": self._budget,
            "limit": self._limit,
            "counts": {str(s): list(r) for s, r in self._counts.items()},
            "fresh": {str(s): list(r) for s, r in self._fresh.items()},
            "quiet_since": self._quiet_since,
            "decayed_at": self._decayed_at,
            "probing": self._probing,
            "probe_interval": self._probe_interval,
            "last_change": None
            if change is None
            else [change.at, change.old, change.new, change.reason],
        }

    @classmethod
    def from_dict(cls, data: Any, budget: int = SERVICE_DATA_BUDGET) -> RequestSizeLimit:
        """Take over stored state; anything that does not look right starts fresh."""
        fresh = cls(budget)
        try:
            return cls._restored(data, budget)
        except (KeyError, TypeError, ValueError, AttributeError):
            return fresh

    @classmethod
    def _restored(cls, data: Any, budget: int) -> RequestSizeLimit:
        if not isinstance(data, dict) or data.get("version") != SIZE_STORE_VERSION:
            raise ValueError("unknown format")
        if data.get("budget") != budget:
            raise ValueError("budget changed")
        limit = _int_in(data["limit"], 1, budget)
        out = cls(budget)
        out._limit = limit
        out._counts = _counts_of(data["counts"], budget)
        out._fresh = _counts_of(data["fresh"], budget)
        out._quiet_since = _time_of(data["quiet_since"])
        out._decayed_at = _time_of(data["decayed_at"])
        out._probing = _bool_of(data["probing"]) and limit > 1
        interval = data["probe_interval"]
        if isinstance(interval, bool) or not isinstance(interval, (int, float)):
            raise TypeError("interval")
        out._probe_interval = min(max(float(interval), SIZE_PROBE_AFTER), SIZE_PROBE_MAX)
        change = data["last_change"]
        if change is not None:
            at, old, new, reason = change
            if not isinstance(reason, str):
                raise TypeError("reason")
            at_time = _time_of(at)
            if at_time is None:
                raise ValueError("at")
            out._last_change = SizeChange(
                at_time, _int_in(old, 1, budget), _int_in(new, 1, budget), reason, None, None
            )
        return out


def _int_in(value: Any, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError("out of range")
    return value


def _bool_of(value: Any) -> bool:
    if not isinstance(value, bool):
        raise TypeError("bool")
    return value


def _time_of(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("time")
    return float(value)


def _counts_of(value: Any, budget: int) -> dict[int, list[int]]:
    out: dict[int, list[int]] = {}
    for key, row in value.items():
        size = _int_in(int(key), 1, budget)
        requests, refused = row
        requests = _int_in(requests, 0, 10**9)
        refused = _int_in(refused, 0, requests)
        out[size] = [requests, refused]
    return out
