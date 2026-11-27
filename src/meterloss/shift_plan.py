"""Top-level compatibility entry for next-shift district dispositions."""

from .water_balance.shift_plan import *  # noqa: F403
from .water_balance.shift_plan import (  # noqa: F401
    Disposition,
    ShiftPlan,
    attribute_district_gaps,
    next_shift_dispositions,
)
