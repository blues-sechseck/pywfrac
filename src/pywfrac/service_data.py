"""How many operation-data codes one request may carry, and which a unit refuses.

A module drops answers once a request holds more than ten segments, and it
refuses the whole request when it does not know one of the codes in it - the
same result as when another client holds its write lock. Pinning such a
refusal on one code takes bookkeeping per code, which is a fact about the
device and not about whoever polls it, so it lives here.
"""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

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
        with_n, with_ref, without_n, without_ref = self._rates(code, self._epoch.get(code, 0))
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
