import pytest

from evograph.graph.vectors import unit_vector


@pytest.mark.parametrize("values", [(3.0, 4.0), (3e300, 4e300), (3e-300, 4e-300)])
def test_normalization_is_scale_independent(values):
    assert unit_vector(values, "vector") == pytest.approx((0.6, 0.8))


@pytest.mark.parametrize(
    "values",
    [(), (0.0, 0.0), (float("nan"), 1.0), (float("inf"), 1.0), (True, 1.0), ("1", 2.0)],
)
def test_invalid_vectors_are_rejected(values):
    with pytest.raises((ValueError, TypeError)):
        unit_vector(values, "vector")
