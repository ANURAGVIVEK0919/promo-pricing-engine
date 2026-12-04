"""Property tests for the exact-sum spread: no cent is ever lost, created or misplaced."""
from hypothesis import given, strategies as st

from promo.money import apply_bps, spread

weights = st.lists(st.integers(1, 10**7), min_size=1, max_size=60)


@given(weights, st.data())
def test_spread_sums_exactly_and_stays_within_each_line(ws, data):
    total = data.draw(st.integers(0, sum(ws)))
    out = spread(total, ws)
    assert sum(out) == total
    assert len(out) == len(ws)
    assert all(0 <= x <= w for x, w in zip(out, ws))


@given(weights, st.data())
def test_spread_is_within_one_cent_of_the_exact_share(ws, data):
    total = data.draw(st.integers(0, sum(ws)))
    out = spread(total, ws)
    for x, w in zip(out, ws):
        exact = total * w / sum(ws)
        assert abs(x - exact) < 1


@given(weights, st.data())
def test_spread_is_deterministic_and_order_independent_in_total(ws, data):
    total = data.draw(st.integers(0, sum(ws)))
    assert spread(total, ws) == spread(total, ws)
    assert sum(spread(total, list(reversed(ws)))) == total


@given(st.integers(1, 10**9), st.integers(1, 10_000))
def test_apply_bps_rounds_half_up_and_never_exceeds_amount(amount, bps):
    d = apply_bps(amount, bps)
    assert d <= amount
    assert abs(d - amount * bps / 10_000) <= 0.5


@given(st.integers(0, 10**9))
def test_the_statement_case_1000_over_three_equal_lines(n):
    assert spread(1000, [n + 1] * 3) == [333, 333, 334]
