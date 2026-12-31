# SPDX-FileCopyrightText: 2026 Keith Raghubar
#
# SPDX-License-Identifier: MIT
import pytest

from sysforge.primitives import build_estimate as be


class _FakeState:
    def __init__(self, data):
        self._d = data

    def get(self, name):
        return self._d.get(name)


def _estimate(names, state):
    """(seconds, known, unknown), the numbers format_estimate puts in words."""
    return be._total(be._per_base_seconds(names, state))


def test_estimate_median_and_counts():
    state = _FakeState({
        "a": {"pkgbase": "a", "build_seconds": "100,200,300"},   # median 200
        "b": {"pkgbase": "b", "build_seconds": "60"},            # median 60
        "c": {"pkgbase": "c"},                                   # no ring
    })
    est, known, unknown = _estimate(["a", "b", "c", "d"], state)
    assert (est, known, unknown) == (260, 2, 2)  # d is absent → unknown


def test_estimate_dedups_by_pkgbase():
    # split package: two pkgnames share one pkgbase and one ring
    state = _FakeState({
        "libfoo": {"pkgbase": "foo", "build_seconds": "300"},
        "foo":    {"pkgbase": "foo", "build_seconds": "300"},
    })
    est, known, unknown = _estimate(["libfoo", "foo"], state)
    assert (est, known, unknown) == (300, 1, 0)  # counted once, not 600


def test_estimate_skips_corrupt_ring_tokens():
    state = _FakeState({"a": {"pkgbase": "a", "build_seconds": "100,x,300"}})
    est, known, unknown = _estimate(["a"], state)
    assert (est, known, unknown) == (200, 1, 0)


def test_estimate_all_corrupt_ring_is_unknown():
    state = _FakeState({"b": {"pkgbase": "b", "build_seconds": "x,y"}})
    est, known, unknown = _estimate(["b"], state)
    assert (est, known, unknown) == (0, 0, 1)


def test_median_is_outlier_robust():
    state = _FakeState({"a": {"pkgbase": "a", "build_seconds": "100,100,9000"}})
    est, _, _ = _estimate(["a"], state)
    assert est == 100  # the 9000 outlier does not dominate


def test_format_estimate_none_when_no_history():
    state = _FakeState({"a": {"pkgbase": "a"}})
    assert be.format_estimate(["a"], state) is None


def test_format_estimate_line():
    state = _FakeState({"a": {"pkgbase": "a", "build_seconds": "8100"}})  # 2h15m
    line = be.format_estimate(["a", "b"], state)
    assert "~2h 15m" in line
    assert line.endswith(", plus 1 package with no history")


def test_any_member_s_history_counts_for_a_split_package():
    """4.2.0-B17: the first member's empty history hid the second's."""
    state = _FakeState({
        "foo": {"pkgbase": "foo"},
        "foo-libs": {"pkgbase": "foo", "build_seconds": "300"},
    })
    assert _estimate(["foo", "foo-libs"], state) == (300, 1, 0)


def test_format_total():
    assert be.format_total([None, None]) is None
    assert be.format_total([60, 120]) == "Estimated build time: ~3m"
    assert be.format_total([60, None, None], unknown_mark="?") == (
        "Estimated build time: ~1m, plus 2 packages with no history (?)")


def test_format_estimate_vs_actual_signed_percent():
    line = be.format_estimate_vs_actual(8100, 9000)  # +11%
    assert "estimated ~2h 15m" in line
    assert "actual ~2h 30m" in line
    assert "+11%" in line


def test_per_target_seconds_in_order_with_unknowns():
    """3.3.0-F1: one median per target, a split package counted once."""
    from sysforge.primitives.build_estimate import per_target_seconds
    bs = {
        "mesa": {"pkgbase": "mesa", "build_seconds": "1100,1200,1300"},
        "lib32-mesa": {"pkgbase": "lib32-mesa", "build_seconds": ""},
        "llvm-libs": {"pkgbase": "llvm", "build_seconds": "900"},
    }
    targets = [["mesa"], ["newpkg"], ["llvm", "llvm-libs"], ["lib32-mesa"]]
    assert per_target_seconds(targets, bs) == [1200, None, 900, None]


@pytest.mark.parametrize("secs,want", [
    (0, "~0s"), (59, "~59s"), (60, "~1m"), (119, "~1m"), (3599, "~59m"),
    (3600, "~1h 00m"), (3725, "~1h 02m"), (36000, "~10h 00m"),
])
def test_fmt_hms_unit_boundaries(secs, want):
    """3.5.0-DEV1: each unit starts exactly at its boundary."""
    assert be._fmt_hms(secs) == want


@pytest.mark.parametrize("est,actual,pct", [
    (100, 100, "+0%"), (100, 150, "+50%"), (100, 50, "-50%"), (0, 10, "+0%"),
    (1, 2, "+100%"), (3, 1, "-67%"),
])
def test_format_estimate_vs_actual_percent(est, actual, pct):
    line = be.format_estimate_vs_actual(est, actual)
    assert line.endswith(f"({pct})"), line
