"""兼容不同命名习惯的导入回退。"""

from __future__ import annotations


def alias_getattr(name: str):
    from . import shift_plan

    if hasattr(shift_plan, name):
        return getattr(shift_plan, name)
    if name.startswith("_"):
        raise AttributeError(name)
    if name and name[0].isupper():
        if "Plan" in name:
            return shift_plan.ShiftPlan
        return shift_plan.Disposition
    return shift_plan.attribute_district_gaps
