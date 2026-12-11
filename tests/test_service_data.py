"""Per-code refusal bookkeeping, the selection it constrains, and the learned request size."""

import json

import pytest

from pywfrac import (
    SERVICE_DATA_BUDGET,
    SERVICE_DATA_RELAX_AFTER,
    SERVICE_DATA_STRETCH_MAX,
    SERVICE_DATA_STRETCH_SPACING,
    CodeState,
    ServiceDataRefusals,
)

A, B, C = 0x11, 0x82, 0xB1


def _proven(*codes: int) -> ServiceDataRefusals:
    refusals = ServiceDataRefusals()
    for code in codes:
        refusals.note_answered(code)
    return refusals


def test_a_new_code_is_untested():
    refusals = ServiceDataRefusals()
    assert refusals.state(A) is CodeState.UNTESTED
    assert refusals.has_unproven([A])
    assert not refusals.has_unproven([])


def test_a_refusal_with_only_proven_codes_blames_nobody():
    refusals = _proven(A, B)
    assert refusals.note_refused((A, B)) == ()
    assert refusals.state(A) is refusals.state(B) is CodeState.OK
    assert not refusals.has_unproven((A, B))


def test_one_unproven_code_among_proven_ones_is_the_suspect():
    refusals = _proven(A)
    assert refusals.note_refused((A, B)) == ()
    assert refusals.state(B) is CodeState.SUSPECT
    assert refusals.note_refused((A, B)) == (B,)
    assert refusals.state(B) is CodeState.SUSPENDED
    assert refusals.is_suspended(B)
    assert refusals.state(A) is CodeState.OK
    assert refusals.admit([A, B]) == (A,)


def test_several_unproven_codes_become_suspects_without_counting():
    refusals = ServiceDataRefusals()
    for _ in range(3):
        assert refusals.note_refused((A, B)) == ()
    assert refusals.state(A) is refusals.state(B) is CodeState.SUSPECT


def test_a_refusal_before_any_answer_never_suspends():
    refusals = ServiceDataRefusals()
    for _ in range(4):
        assert refusals.note_refused((A,)) == ()
    assert refusals.state(A) is CodeState.SUSPECT
    assert not refusals.is_suspended(A)


def test_a_lone_code_refused_twice_is_suspended_once_anything_was_answered():
    refusals = _proven(C)
    assert refusals.note_refused((A,)) == ()
    assert refusals.note_refused((A,)) == (A,)
    assert refusals.state(A) is CodeState.SUSPENDED


def test_refusals_before_the_first_answer_do_not_carry_over():
    refusals = ServiceDataRefusals()
    refusals.note_refused((A,))
    refusals.note_refused((A,))
    refusals.note_answered(C)
    assert refusals.note_refused((A,)) == ()
    assert refusals.state(A) is CodeState.SUSPECT


def test_a_suspended_code_stays_suspended_when_refused_again():
    refusals = _proven(C)
    refusals.note_refused((A,))
    assert refusals.note_refused((A,)) == (A,)
    assert refusals.note_refused((A,)) == ()
    assert refusals.note_refused((A, B)) == ()
    assert refusals.state(A) is CodeState.SUSPENDED


def test_an_answer_lifts_a_suspension_and_resets_the_count():
    refusals = _proven(C)
    refusals.note_refused((A,))
    refusals.note_refused((A,))
    assert refusals.is_suspended(A)

    refusals.note_answered(A)
    assert refusals.state(A) is CodeState.OK

    # Refusals start counting from zero again.
    assert refusals.note_refused((A, B)) == ()
    refusals.note_answered(B)
    refusals._states[A] = CodeState.UNTESTED
    assert refusals.note_refused((A,)) == ()


def test_admit_stays_within_the_budget_and_keeps_the_order():
    refusals = _proven(*range(0x20, 0x30))
    codes = list(range(0x2F, 0x1F, -1))
    chosen = refusals.admit(codes)
    assert len(chosen) == SERVICE_DATA_BUDGET
    assert chosen == tuple(codes[:SERVICE_DATA_BUDGET])
    assert refusals.admit(codes, budget=2) == (codes[0], codes[1])


def test_the_budget_is_ten_segments():
    assert SERVICE_DATA_BUDGET == 10


def test_a_suspended_code_never_rides():
    refusals = _proven(C)
    refusals.note_refused((A,))
    refusals.note_refused((A,))
    assert refusals.admit([A]) == ()


def test_an_untested_code_does_not_ride_with_a_suspect():
    refusals = _proven(A)
    refusals._states[B] = CodeState.SUSPECT
    assert refusals.admit([A, B, C]) == (A, B)


def test_a_suspect_does_not_ride_with_an_untested_code():
    refusals = _proven(A)
    refusals._states[B] = CodeState.SUSPECT
    assert refusals.admit([A, C, B]) == (A, C)


def test_one_suspect_rides_at_a_time():
    refusals = _proven(A)
    refusals._states[B] = CodeState.SUSPECT
    refusals._states[C] = CodeState.SUSPECT
    chosen = refusals.admit([A, B, C])
    assert A in chosen
    assert len({B, C} & set(chosen)) == 1


# --- stretch: a code whose requests are refused clearly more often ----------


def _feed(refusals, pattern, codes, *, refused_every=None):
    """Record requests; every `refused_every`-th one is refused."""
    changed = []
    for i in range(pattern):
        refused = refused_every is not None and i % refused_every == 0
        changed += refusals.note_request(codes, refused=refused)
    return changed


def _mixed(refusals, rounds, *, with_refused, without_refused):
    """Alternate requests with code A and without it, refusing as given.

    Returns every code whose factor changed along the way.
    """
    changed = []
    for i in range(rounds):
        changed += refusals.note_request(
            (A, B), refused=i % with_refused == 0 if with_refused else False
        )
        changed += refusals.note_request(
            (B,), refused=i % without_refused == 0 if without_refused else False
        )
    return changed


def test_nothing_is_recorded_before_the_unit_answered():
    refusals = ServiceDataRefusals()
    for _ in range(60):
        assert refusals.note_request((A, B), refused=True) == ()
        assert refusals.note_request((B,), refused=False) == ()
    assert refusals.stretch(A) == 1
    assert refusals.stretch_summary() == {}


def test_an_unknown_code_has_factor_one():
    assert ServiceDataRefusals().stretch(0x7F) == 1


def test_no_stretch_below_the_minimum_counts():
    refusals = _proven(A, B)
    # 3 refusals in 15 requests with A: neither enough requests nor refusals.
    _mixed(refusals, 15, with_refused=5, without_refused=0)
    assert refusals.stretch(A) == 1


def test_a_clear_ratio_stretches_the_code():
    refusals = _proven(A, B)
    # ~11 % with A, ~0 % without it.
    changed = _mixed(refusals, 50, with_refused=9, without_refused=0)
    assert A in changed
    assert refusals.stretch(A) >= 2
    assert refusals.stretch(B) == 1
    summary = refusals.stretch_summary()[A]
    assert summary.factor == refusals.stretch(A)
    assert summary.rate_with is not None and summary.rate_without is not None
    assert summary.rate_with > summary.rate_without


def test_equal_refusals_everywhere_stretch_nothing():
    # Another client holding the write lock refuses requests with and without
    # the code alike.
    refusals = _proven(A, B)
    _mixed(refusals, 50, with_refused=4, without_refused=4)
    assert refusals.stretch(A) == 1
    assert refusals.stretch(B) == 1


def test_a_code_in_every_request_has_no_baseline_and_is_not_stretched():
    refusals = _proven(A, B)
    _feed(refusals, 100, (A, B), refused_every=4)
    assert refusals.stretch(A) == 1


def test_spacing_between_two_changes():
    refusals = _proven(A, B)
    first = None
    for i in range(300):
        changed = refusals.note_request((A, B), refused=i % 5 == 0)
        changed += refusals.note_request((B,), refused=False)
        if A in changed:
            first = first or i
            assert i - first >= 0
            if refusals.stretch(A) == 4:
                # Doubled again only after at least SPACING new requests with A.
                assert i - first >= SERVICE_DATA_STRETCH_SPACING
                break
    assert refusals.stretch(A) == 4


def test_the_factor_is_capped():
    refusals = _proven(A, B)
    for i in range(1000):
        refusals.note_request((A, B), refused=i % 3 == 0)
        refusals.note_request((B,), refused=False)
    assert refusals.stretch(A) == SERVICE_DATA_STRETCH_MAX


def test_the_factor_relaxes_after_a_clean_run():
    refusals = _proven(A, B)
    _mixed(refusals, 50, with_refused=9, without_refused=0)
    before = refusals.stretch(A)
    assert before >= 2
    changed = []
    for _ in range(SERVICE_DATA_RELAX_AFTER):
        changed += refusals.note_request((A, B), refused=False)
    assert A in changed
    assert refusals.stretch(A) == before // 2


def test_a_refusal_restarts_the_clean_run():
    refusals = _proven(A, B)
    _mixed(refusals, 50, with_refused=9, without_refused=0)
    before = refusals.stretch(A)
    refusals.note_request((A, B), refused=True)
    for _ in range(SERVICE_DATA_RELAX_AFTER - 1):
        refusals.note_request((A, B), refused=False)
    assert refusals.stretch(A) == before
    refusals.note_request((A, B), refused=False)
    assert refusals.stretch(A) == before // 2


def test_the_baseline_survives_a_long_run_with_the_code():
    # A code asked only in one mode rides in every request while that mode
    # lasts; the requests without it are from before.
    refusals = _proven(A, B)
    for _ in range(200):
        refusals.note_request((B,), refused=False)
    for i in range(300):
        refusals.note_request((A, B), refused=i % 9 == 0)
    assert refusals.stretch(A) >= 2
    assert refusals.stretch(B) == 1


# --- request size limit ----------------------------------------------------

from pywfrac import (  # noqa: E402
    SIZE_DECAY_PERIOD,
    SIZE_PROBE_AFTER,
    SIZE_PROBE_MAX,
    RequestSizeLimit,
)


def _feed_size(
    size_limit: RequestSizeLimit,
    now: float,
    *,
    big: tuple[int, int],
    small: tuple[int, int],
    big_size: int | None = None,
    small_size: int = 3,
) -> float:
    """Feed (requests, refused) at the limit and below it; returns the last time."""
    big_size = big_size or size_limit.limit
    for size, (n, ref) in ((small_size, small), (big_size, big)):
        for i in range(n):
            now += 1
            # Refusals spread evenly, so the verdict does not hinge on their order.
            spread = (i + 1) * ref // n != i * ref // n
            size_limit.note_request(size, refused=spread, settled=True, now=now)
    return now


def test_a_new_limit_is_the_budget():
    assert RequestSizeLimit().limit == SERVICE_DATA_BUDGET


def test_unsettled_requests_count_for_nothing():
    size = RequestSizeLimit()
    for i in range(100):
        size.note_request(10, refused=True, settled=False, now=float(i))
    assert size.limit == SERVICE_DATA_BUDGET
    assert size.summary()["sizes"] == {}


def test_the_limit_drops_when_big_requests_are_refused_far_more_often():
    size = RequestSizeLimit()
    _feed_size(size, 0.0, big=(30, 10), small=(30, 0))
    assert size.limit == SERVICE_DATA_BUDGET - 1
    change = size.last_change
    assert change is not None
    assert (change.old, change.new, change.reason) == (10, 9, "refusals")
    assert change.rate_big is not None and change.rate_big >= 0.3


def test_refusals_at_every_size_do_not_lower_it():
    size = RequestSizeLimit()
    _feed_size(size, 0.0, big=(30, 6), small=(30, 6))
    assert size.limit == SERVICE_DATA_BUDGET


def test_too_few_requests_or_refusals_do_not_lower_it():
    size = RequestSizeLimit()
    _feed_size(size, 0.0, big=(19, 19), small=(30, 0))
    assert size.limit == SERVICE_DATA_BUDGET
    size = RequestSizeLimit()
    _feed_size(size, 0.0, big=(40, 3), small=(30, 0))
    assert size.limit == SERVICE_DATA_BUDGET
    size = RequestSizeLimit()
    _feed_size(size, 0.0, big=(30, 10), small=(19, 0))
    assert size.limit == SERVICE_DATA_BUDGET


def test_a_noisy_baseline_raises_the_bar():
    size = RequestSizeLimit()
    # 10 % against 5 %: below three times the baseline.
    _feed_size(size, 0.0, big=(40, 4), small=(40, 2))
    assert size.limit == SERVICE_DATA_BUDGET


def test_after_a_change_fresh_evidence_is_needed_for_the_next():
    size = RequestSizeLimit()
    now = _feed_size(size, 0.0, big=(30, 10), small=(30, 0))
    assert size.limit == 9
    # The old counters no longer count; a few more requests change nothing.
    now = _feed_size(size, now, big=(5, 5), small=(5, 0))
    assert size.limit == 9
    _feed_size(size, now, big=(30, 10), small=(30, 0))
    assert size.limit == 8


def test_the_limit_never_goes_below_one():
    size = RequestSizeLimit()
    now = 0.0
    for _ in range(20):
        now = _feed_size(size, now, big=(30, 10), small=(30, 0), small_size=1)
    assert size.limit == 1
    assert size.last_change is not None and size.last_change.new >= 1


def test_it_probes_one_size_up_after_a_quiet_day():
    size = RequestSizeLimit()
    now = _feed_size(size, 0.0, big=(30, 10), small=(30, 0))
    assert size.limit == 9
    summary = size.summary()
    assert summary["next_probe_at"] is not None
    changed_at = size.last_change.at
    assert summary["next_probe_at"] >= changed_at + SIZE_PROBE_AFTER
    size.note_request(5, refused=False, settled=True, now=now + SIZE_PROBE_AFTER - 10)
    assert size.limit == 9
    change = size.note_request(5, refused=False, settled=True, now=now + SIZE_PROBE_AFTER + 1)
    assert change is not None and change.reason == "probe"
    assert size.limit == 10 and size.probing


def test_a_refusal_at_the_limit_postpones_the_probe():
    size = RequestSizeLimit()
    now = _feed_size(size, 0.0, big=(30, 10), small=(30, 0))
    later = now + SIZE_PROBE_AFTER - 10
    size.note_request(9, refused=True, settled=True, now=later)
    assert size.note_request(5, refused=False, settled=True, now=now + SIZE_PROBE_AFTER + 5) is None
    assert size.limit == 9


def test_a_failed_probe_goes_back_and_doubles_the_wait():
    size = RequestSizeLimit()
    now = _feed_size(size, 0.0, big=(30, 10), small=(30, 0))
    now += SIZE_PROBE_AFTER + 1
    size.note_request(5, refused=False, settled=True, now=now)
    assert size.limit == 10
    now = _feed_size(size, now, big=(30, 10), small=(30, 0))
    assert size.limit == 9 and not size.probing
    assert size.last_change is not None and size.last_change.reason == "probe_failed"
    assert size.summary()["probe_interval_seconds"] == 2 * SIZE_PROBE_AFTER
    # Not before two days now.
    size.note_request(5, refused=False, settled=True, now=now + SIZE_PROBE_AFTER + 1)
    assert size.limit == 9
    size.note_request(5, refused=False, settled=True, now=now + 2 * SIZE_PROBE_AFTER + 1)
    assert size.limit == 10


def test_the_probe_wait_stops_at_a_week():
    size = RequestSizeLimit()
    now = _feed_size(size, 0.0, big=(30, 10), small=(30, 0))
    for _ in range(6):
        now += SIZE_PROBE_MAX + 1
        size.note_request(5, refused=False, settled=True, now=now)
        assert size.limit == 10
        now = _feed_size(size, now, big=(30, 10), small=(30, 0))
        assert size.limit == 9
    assert size.summary()["probe_interval_seconds"] == SIZE_PROBE_MAX


def test_a_surviving_probe_keeps_the_size_and_resets_the_wait():
    size = RequestSizeLimit()
    now = _feed_size(size, 0.0, big=(30, 10), small=(30, 0))
    now += SIZE_PROBE_AFTER + 1
    size.note_request(5, refused=False, settled=True, now=now)
    now = _feed_size(size, now, big=(30, 0), small=(30, 0))
    assert size.limit == 10
    assert not size.probing
    assert size.summary()["probe_interval_seconds"] == SIZE_PROBE_AFTER
    assert size.summary()["next_probe_at"] is None  # at the budget again


def test_counters_are_halved_weekly():
    size = RequestSizeLimit()
    for i in range(40):
        size.note_request(4, refused=i < 8, settled=True, now=float(i))
    size.note_request(4, refused=False, settled=True, now=SIZE_DECAY_PERIOD + 100)
    assert size.summary()["sizes"][4] == {"requests": 21, "refused": 4}
    size.note_request(4, refused=False, settled=True, now=3 * SIZE_DECAY_PERIOD + 100)
    assert size.summary()["sizes"][4] == {"requests": 6, "refused": 1}


def test_summary_names_limit_sizes_and_last_change():
    size = RequestSizeLimit()
    assert size.summary()["last_change"] is None
    now = _feed_size(size, 0.0, big=(30, 10), small=(30, 0))
    summary = size.summary()
    assert summary["limit"] == 9
    assert summary["sizes"][3] == {"requests": 30, "refused": 0}
    assert summary["last_change"]["from"] == 10
    assert summary["last_change"]["to"] == 9
    assert summary["last_change"]["reason"] == "refusals"
    assert summary["last_change"]["at"] <= now


def test_round_trip_keeps_everything():
    size = RequestSizeLimit()
    now = _feed_size(size, 0.0, big=(30, 10), small=(30, 0))
    now += SIZE_PROBE_AFTER + 1
    size.note_request(5, refused=False, settled=True, now=now)
    again = RequestSizeLimit.from_dict(json.loads(json.dumps(size.to_dict())))
    assert again.to_dict() == size.to_dict()
    assert again.limit == 10 and again.probing
    assert again.summary() == size.summary()


@pytest.mark.parametrize(
    "garbage",
    [
        None,
        "x",
        [],
        {},
        {"version": 99},
        {"version": 1, "budget": 10, "limit": 0},
        {"version": 1, "budget": 10, "limit": "9"},
        {"version": 1, "budget": 3, "limit": 3},  # another budget
    ],
)
def test_garbage_starts_fresh(garbage):
    size = RequestSizeLimit.from_dict(garbage)
    assert size.limit == SERVICE_DATA_BUDGET
    assert size.summary()["sizes"] == {}


def test_a_damaged_counter_table_starts_fresh():
    stored = RequestSizeLimit().to_dict()
    stored["limit"] = 4
    stored["counts"] = {"3": [5, 9]}  # more refused than requested
    assert RequestSizeLimit.from_dict(stored).limit == SERVICE_DATA_BUDGET
    stored["counts"] = {"x": [1, 0]}
    assert RequestSizeLimit.from_dict(stored).limit == SERVICE_DATA_BUDGET


# --- separation from the per-code stretch ------------------------------------


def test_only_proven_unstretched_codes_are_settled():
    refusals = _proven(A, B)
    assert refusals.is_settled((A, B))
    assert not refusals.is_settled((A, C))  # C never answered
    refusals._factors[B] = 2
    assert not refusals.is_settled((A, B))
    assert refusals.is_settled(())


def test_restarting_the_stretch_evidence_judges_codes_afresh():
    refusals = _proven(A, B)
    for i in range(60):
        refusals.note_request((A,), refused=i % 3 == 0)
        refusals.note_request((B,), refused=False)
    assert refusals.stretch(A) > 1
    factor = refusals.stretch(A)
    refusals.restart_stretch_evidence()
    # The same refusals again must not stretch it further until fresh evidence.
    for i in range(SERVICE_DATA_STRETCH_SPACING - 1):
        refusals.note_request((A,), refused=True)
        refusals.note_request((B,), refused=False)
    assert refusals.stretch(A) == factor
