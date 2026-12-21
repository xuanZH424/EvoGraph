import math
from collections.abc import Sequence
from numbers import Real


def unit_vector(values: Sequence[float], label: str) -> tuple[float, ...]:
    if not values or isinstance(values, (str, bytes)):
        raise ValueError(f"{label} must be a nonempty numeric vector")
    converted: list[float] = []
    for value in values:
        if isinstance(value, bool) or not isinstance(value, Real):
            raise TypeError(f"{label} contains a nonnumeric component")
        number = float(value)
        if not math.isfinite(number):
            raise ValueError(f"{label} contains a nonfinite component")
        converted.append(number)
    scale = max(abs(value) for value in converted)
    if scale == 0:
        raise ValueError(f"{label} must not be a zero vector")
    scaled = tuple(value / scale for value in converted)
    norm = math.sqrt(math.fsum(value * value for value in scaled))
    return tuple(value / norm for value in scaled)
