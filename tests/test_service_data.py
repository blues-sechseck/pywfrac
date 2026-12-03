"""Per-code refusal bookkeeping and the selection it constrains."""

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
