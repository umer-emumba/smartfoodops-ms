"""p95 of AI response times, nearest-rank (review 2026-11-26 #10)."""

import pytest
from app.ai_queries import _p95


@pytest.mark.parametrize(
    ("values", "p95"),
    [
        ([], None),
        ([700], 700),
        ([100, 5000], 5000),  # int(1.9)-1 used to pick 100
        (list(range(1, 20)), 19),  # 19 samples: the slowest, not the 18th
        (list(range(1, 21)), 19),  # 20 samples: 0.95·20 is a whole rank
        (list(range(100, 0, -1)), 95),  # order of input doesn't matter
    ],
)
def test_p95_is_the_nearest_rank(values: list[int], p95: int | None) -> None:
    assert _p95(values) == p95
