import datetime as dt

import pytest

from fimi.analysis import (benjamini_hochberg, day_of_share, kaplan_meier, onset_threshold, outlet_bootstrap,
                           rogan_gladen, wilson)

D0 = dt.date(2026, 10, 1)


def test_outlet_bootstrap_weights_outlets_equally():
    rows = [{"source_name": "big", "x": True}] * 90 + [{"source_name": "small", "x": False}] * 10
    out = outlet_bootstrap(rows, lambda r: r["x"], reps=200)
    assert out["pooled"] == 0.9 and out["equal_outlet"] == 0.5
    assert out["pooled_ci"][0] <= 0.9 <= out["pooled_ci"][1]
    assert out["effective_outlets"] == pytest.approx(1 / (0.81 + 0.01), abs=0.1)


def test_rogan_gladen():
    assert rogan_gladen(0.3, 1.0, 1.0) == pytest.approx(0.3)
    assert rogan_gladen(0.3, 0.8, 0.95) == pytest.approx(0.25 / 0.75)


def test_onsets():
    counts = [1, 0, 1, 1, 0, 1, 0, 1, 1, 0, 1, 0, 1, 1, 5, 9, 12, 3]
    assert onset_threshold(counts, D0) == D0 + dt.timedelta(14)  # first day of the first high window
    assert day_of_share([0, 0, 5, 5, 90], D0, 0.1) == D0 + dt.timedelta(3)


def test_kaplan_meier_and_bh_and_wilson():
    assert kaplan_meier([1, 2, 2, 5], [True, True, False, False]) == [(1, 0.75), (2, 0.5)]
    assert benjamini_hochberg([0.001, 0.04, 0.03, 0.5]) == [True, False, False, False]
    lo, hi = wilson(24, 30)
    assert lo < 0.8 < hi
