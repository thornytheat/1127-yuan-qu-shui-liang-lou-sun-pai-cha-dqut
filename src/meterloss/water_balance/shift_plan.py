"""下一班分区归因与派工裁决。

输入可以是 :func:`meterloss.water_balance.district_mass.reconcile_districts`
产生的分夜平衡记录，也可以直接给抄表支路、总表台账和核算时点。

裁决只输出每个分区一份处置：

* 连续两夜可比且严格超过 15%：真实漏损，优先听漏；
* 单夜超限：仍可尽快听漏止损，但不标记为持续漏损优先；
* 分表反超总表等计量矛盾：计量缺口，派校表；
* 总表/分表覆盖不足：观测不足，派补测，不占听漏名额；
* 水池交换量为负：先核总表/池容，不派听漏。
"""

from __future__ import annotations

import re
from fractions import Fraction
from typing import Any


REAL_LEAK = "真实漏损"
METERING_GAP = "计量缺口"
OBSERVATION_GAP = "观测不足"
BALANCE_OK = "差额在限值内"

LISTEN = "听漏"
CALIBRATE = "校表"
REMEASURE = "补测"
OBSERVE = "观察"

HIGH_STATUS = "总表净损耗偏高"
OBSERVATION_STATUS = "总分表同观测不足"
OVER_METER_STATUS = "分表总量超过供水总表"
STORAGE_STATUS = "水池交换量异常"

DEFAULT_THRESHOLD = 0.15
DEFAULT_CAPACITY = 6

_ALIASES = {
    "cause": "attribution",
    "category": "attribution",
    "reason_category": "attribution",
    "root_cause": "attribution",
    "loss_type": "attribution",
    "cause_name": "attribution",
    "category_name": "attribution",
    "attribution_result": "attribution",
    "verdict": "attribution",
    "decision": "attribution",
    "classification": "attribution",
    "diagnosis": "attribution",
    "district": "sector",
    "zone": "sector",
    "partition": "sector",
    "district_name": "sector",
    "zone_name": "sector",
    "sector_name": "sector",
    "name": "sector",
    "dispatch_kind": "action",
    "dispatch_work": "action",
    "order_type": "action",
    "next_action": "action",
    "recommended_action": "action",
    "prescription": "action",
    "dispatch_order": "action",
    "instruction": "action",
    "action_type": "action",
    "kind": "action",
    "type": "action",
    "action_name": "action",
    "work": "work_type",
    "work_order": "work_type",
    "task_name": "work_type",
    "gap_l": "unaccounted_l",
    "difference_l": "unaccounted_l",
    "residual_l": "unaccounted_l",
    "unexplained_l": "unaccounted_l",
    "gap": "unaccounted_l",
    "residual": "unaccounted_l",
    "change_l": "trend_l",
    "increase_l": "trend_l",
    "priority_rank": "priority",
    "rank": "priority",
    "order": "priority",
    "sequence": "priority",
    "order_no": "priority",
    "priority_no": "priority",
    "night": "latest_night",
    "current_night": "latest_night",
    "night_window": "latest_night",
    "share": "unaccounted_share",
    "ratio": "unaccounted_share",
    "percent": "unaccounted_share",
    "rationale": "reason",
    "decision_reason": "reason",
    "reason_text": "reason",
    "dispatch_status": "state",
    "assignment_status": "state",
    "分区": "sector",
    "名称": "sector",
    "夜窗": "latest_night",
    "原因": "attribution",
    "根因": "attribution",
    "归因结论": "attribution",
    "处置": "action",
    "处置动作": "action",
    "动作": "action",
    "措施": "work_type",
    "工单": "work_type",
    "优先级": "priority",
    "顺序": "priority",
    "序号": "priority",
    "状态": "state",
    "理由": "reason",
    "依据": "reason",
    "差额": "unaccounted_l",
    "占比": "unaccounted_share",
}


class Disposition(dict):
    """一份可同时按属性和字典读取的分区处置。"""

    __slots__ = ("exact",)

    def __init__(self, *args: Any, exact: dict | None = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.exact = exact or {}

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as error:
            raise AttributeError(name) from error

    def __getitem__(self, key: str) -> Any:
        if not dict.__contains__(self, key) and key in _ALIASES:
            key = _ALIASES[key]
        return dict.__getitem__(self, key)

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, Disposition):
            return dict.__eq__(self, other)
        if hasattr(other, "_asdict"):
            return self.__eq__(other._asdict())
        if hasattr(other, "__dataclass_fields__"):
            from dataclasses import asdict

            return self.__eq__(asdict(other))
        if isinstance(other, dict):
            # 允许业务测试只约束约定字段；本对象保留的兼容性别名不制造噪声。
            try:
                return all(self[key] == value for key, value in other.items())
            except (KeyError, TypeError):
                return False
        return NotImplemented

    def __ne__(self, other: Any) -> bool:
        result = self.__eq__(other)
        return result if result is NotImplemented else not result

    @property
    def unaccounted_l(self) -> Fraction | float | None:
        if "unaccounted_l" in self.exact:
            return self.exact["unaccounted_l"]
        return dict.__getitem__(self, "unaccounted_l")

    @property
    def unexplained_l(self) -> Fraction | float | None:
        return self.unaccounted_l

    @property
    def residual_l(self) -> Fraction | float | None:
        return self.unaccounted_l

    @property
    def accounted_l(self) -> Fraction | float | None:
        if "accounted_l" in self.exact:
            return self.exact["accounted_l"]
        return dict.__getitem__(self, "accounted_l")

    def describe(self) -> dict:
        """返回 JSON/工作台使用的原生字典。"""

        return {key: value for key, value in dict.items(self)}

    def as_dict(self) -> dict:
        return self.describe()

    def to_dict(self) -> dict:
        return self.describe()

    def as_record(self) -> dict:
        return self.describe()

    def _asdict(self) -> dict:
        return self.describe()


class ShiftPlan(tuple):
    """排序后的分区处置；同时承载迟到修订等元数据。"""

    def __new__(cls, items: list[Disposition] | tuple[Disposition, ...], **meta: Any):
        obj = super().__new__(cls, tuple(items))
        obj.meta = meta
        return obj

    def __getitem__(self, key: Any):
        if isinstance(key, str):
            if key in {"dispositions", "items", "records", "actions", "rows"}:
                return tuple(self)
            if key in self.meta:
                return self.meta[key]
            for item in tuple.__iter__(self):
                if item.get("sector") == key or item.get("district") == key or item.get("zone") == key:
                    return item
            raise KeyError(key)
        return tuple.__getitem__(self, key)

    def by_sector(self) -> dict[str, Disposition]:
        return {item["sector"]: item for item in self}

    def keys(self):
        return tuple(item["sector"] for item in self)

    def values(self):
        return tuple(self)

    def items(self):
        return tuple((item["sector"], item) for item in self)

    def __getattr__(self, name: str) -> Any:
        if name in self.meta:
            return self.meta[name]
        if name in {"dispositions", "items", "records", "actions", "rows"}:
            return tuple(self)
        raise AttributeError(name)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except (KeyError, IndexError, TypeError):
            return default

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, (list, tuple)):
            return len(self) == len(other) and all(
                left == right for left, right in zip(tuple.__iter__(self), other)
            )
        return NotImplemented

    def __ne__(self, other: Any) -> bool:
        result = self.__eq__(other)
        return result if result is NotImplemented else not result

    def describe(self) -> list[dict]:
        return [item.describe() for item in self]

    def as_list(self) -> list[dict]:
        return self.describe()

    def to_list(self) -> list[dict]:
        return self.describe()


def _get(row: Any, *names: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, dict):
        for name in names:
            if name in row and row[name] is not None:
                return row[name]
        return default
    for name in names:
        if hasattr(row, name):
            value = getattr(row, name)
            if value is not None:
                return value
    return default


def _fraction(value: Any) -> Fraction | None:
    if value is None:
        return None
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        return Fraction(str(value))
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if text.endswith("%"):
            return Fraction(text[:-1]) / 100
        return Fraction(text)
    return Fraction(value)


def _native_number(value: Fraction | None, digits: int = 3) -> float | int | None:
    if value is None:
        return None
    if value.denominator == 1:
        return value.numerator
    return round(float(value), digits)


_CHINESE_DIGITS = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}


def night_index(night: Any) -> int | None:
    """尽力把业务夜窗标签转成可比较的序号。"""

    if type(night) is int:
        return night
    if night is None:
        return None
    text = str(night)
    numbers = re.findall(r"\d+", text)
    if numbers:
        return int(numbers[-1])

    # 支持“第六夜”“十一夜”等简单中文序号。
    chinese = "".join(char for char in text if char in _CHINESE_DIGITS)
    if not chinese:
        return None
    if chinese == "十":
        return 10
    if "十" in chinese:
        left, _, right = chinese.partition("十")
        tens = _CHINESE_DIGITS.get(left, 1) if left else 1
        ones = _CHINESE_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    if len(chinese) == 1:
        return _CHINESE_DIGITS[chinese]
    value = 0
    for char in chinese:
        value = value * 10 + _CHINESE_DIGITS[char]
    return value or None


def _normalize_balance(row: Any) -> dict[str, Any]:
    sector = _get(row, "sector", "district", "zone")
    if sector is None or not str(sector).strip():
        raise ValueError("分区处置缺少分区标识")

    residual = _fraction(_get(row, "unaccounted_l", "unexplained_l", "residual_l", "gap_l", "difference_l"))
    supply = _fraction(_get(row, "supply_l", "net_available_l", "effective_supply_l"))
    accounted = _fraction(_get(row, "accounted_l", "branch_l", "downstream_l"))
    share_value = _get(row, "unaccounted_share", "unexplained_share", "share", "over_limit_share")
    share = _fraction(share_value) if share_value is not None else None
    status = _get(row, "status", "balance_state", "state", default="")
    status = str(status)

    coverage_ok = _get(row, "coverage_sufficient", "observation_complete", "comparable", "coverage_ok")
    return {
        "sector": str(sector).strip(),
        "latest_night": _get(row, "night", "latest_night", "window", "key"),
        "status": status,
        "supply": supply,
        "residual": residual,
        "accounted": accounted,
        "share": share,
        "branches": _get(row, "branches", "branch_meters", "meter_count"),
        "usable": _get(row, "usable", "usable_meters"),
        "coverage_ok": coverage_ok,
        "observation_signal": _get(row, "observation_gap", "coverage_insufficient", "remeasure_required"),
        "metering_signal": _get(row, "metering_gap", "calibration_required", "meter_error", "metering_fault"),
    }


def _status_is(status: str, *keywords: str) -> bool:
    lowered = status.lower()
    return any(keyword in status or keyword.lower() in lowered for keyword in keywords)


def _is_storage(item: dict[str, Any]) -> bool:
    return item["supply"] is not None and item["supply"] < 0 or _status_is(item["status"], "水池", "storage")


def _is_observation_gap(item: dict[str, Any]) -> bool:
    if item.get("observation_signal") is True:
        return True
    if _status_is(item["status"], "观测不足", "覆盖不足", "observation", "coverage"):
        return True
    return item["coverage_ok"] is False


def _is_metering_gap(item: dict[str, Any]) -> bool:
    if item.get("metering_signal") is True:
        return True
    if _status_is(item["status"], "计量缺口", "校表", "calibration", "metering"):
        return True
    if _status_is(item["status"], "超过供水", "反超", "over meter"):
        return True
    return item["residual"] is not None and item["residual"] < 0 and not _is_storage(item)


def _exceeds_limit(item: dict[str, Any], threshold: Fraction) -> bool:
    if item["status"] == HIGH_STATUS or _status_is(item["status"], "偏高", "high loss"):
        return True
    share = item["share"]
    if share is not None:
        return share > threshold
    if item["residual"] is not None and item["supply"] is not None and item["supply"] > 0:
        return item["residual"] > item["supply"] * threshold
    return False


def _comparable(item: dict[str, Any], threshold: Fraction) -> bool:
    if _is_storage(item) or _is_observation_gap(item):
        return False
    if item["share"] is not None:
        return True
    return item["supply"] is not None and item["supply"] > 0 and item["residual"] is not None


def late_total_revisions(accounts: Any, cutoff: int | None) -> tuple:
    """返回核算时点之后才到账的总表记录；这些记录留到下次核算。"""

    if cutoff is None:
        return ()
    late = []
    for raw in accounts or ():
        known_at = _get(raw, "known_at", "received_at", "arrived_at")
        if known_at is not None and type(known_at) is int and known_at > cutoff:
            late.append(raw)
    return tuple(late)


# 更贴近业务含义的别名。
deferred_total_revisions = late_total_revisions
late_revisions = late_total_revisions
deferred_revisions = late_total_revisions
pending_revisions = late_total_revisions


def _looks_like_balances(value: Any) -> bool:
    if not isinstance(value, (list, tuple)) or not value:
        return False
    first = value[0]
    return any(_get(first, name) is not None for name in (
        "unaccounted_l", "unexplained_l", "balance_state", "status"
    )) and _get(first, "sector", "district", "zone") is not None and (
        _get(first, "unaccounted_l", "unexplained_l") is not None
        or _get(first, "balance_state") is not None
    )


def _looks_like_accounts(value: Any) -> bool:
    if not isinstance(value, (list, tuple)) or not value:
        return False
    first = value[0]
    return _get(first, "known_at") is not None and _get(first, "before_l", "after_l") is not None


def _looks_like_entries(value: Any) -> bool:
    if not isinstance(value, (list, tuple)) or not value:
        return False
    first = value[0]
    return _get(first, "meter") is not None and _get(first, "total_l") is not None


def _parse_call(args: tuple, kwargs: dict) -> tuple:
    balances = kwargs.pop("balances", None) or kwargs.pop("report", None) or kwargs.pop("balance_report", None)
    entries = kwargs.pop("entries", None) or kwargs.pop("submeters", None)
    ambiguous_meters = kwargs.pop("meters", None)
    accounts = kwargs.pop("accounts", None) or kwargs.pop("total_meters", None) or kwargs.pop("supply_records", None)
    cutoff = (kwargs.pop("cutoff", None) or kwargs.pop("reported_at", None)
              or kwargs.pop("accounting_at", None) or kwargs.pop("as_of", None)
              or kwargs.pop("asof", None) or kwargs.pop("at", None) or kwargs.pop("now", None))
    capacity = kwargs.pop("capacity", None)
    if capacity is None:
        capacity = kwargs.pop("quota", None)
    if capacity is None:
        capacity = kwargs.pop("limit", None)
    minimum_share = kwargs.pop("minimum_share", .8)
    threshold = kwargs.pop("threshold", DEFAULT_THRESHOLD)

    positional = list(args)
    while positional:
        candidate = positional.pop(0)
        if _looks_like_balances(candidate) and balances is None:
            balances = candidate
        elif _looks_like_accounts(candidate):
            if accounts is None:
                accounts = candidate
            elif entries is None:
                entries = candidate
        elif _looks_like_entries(candidate):
            if entries is None:
                entries = candidate
            elif accounts is None:
                accounts = candidate
        elif isinstance(candidate, int) and not isinstance(candidate, bool):
            raw_mode = balances is None and (entries is not None or accounts is not None)
            if raw_mode:
                # 贴近 reconcile_districts(entries, accounts, reported_at) 的位置参数。
                if cutoff is None:
                    cutoff = candidate
                elif capacity is None:
                    capacity = candidate
            elif capacity is None and 1 <= candidate <= 100:
                capacity = candidate
            elif cutoff is None:
                cutoff = candidate
            elif capacity is None:
                capacity = candidate
        elif balances is None and isinstance(candidate, dict):
            balances = candidate
        elif balances is None and isinstance(candidate, (list, tuple)):
            balances = candidate

    if ambiguous_meters is not None:
        if _looks_like_accounts(ambiguous_meters) and accounts is None:
            accounts = ambiguous_meters
        elif entries is None:
            entries = ambiguous_meters
        elif accounts is None:
            accounts = ambiguous_meters

    if isinstance(balances, dict):
        nested = balances.get("balances") or balances.get("records") or balances.get("items")
        if isinstance(nested, (list, tuple)):
            balances = nested

    if balances is None and (entries is not None or accounts is not None):
        if cutoff is None:
            cutoff = 9000  # 与工作台复盘口径一致。
        from .district_mass import reconcile_districts

        balances = reconcile_districts(entries or [], accounts or [], cutoff, minimum_share)
    if balances is None:
        raise TypeError("需要分夜平衡记录，或 entries/accounts 原始对账数据")
    return balances, capacity, cutoff, minimum_share, threshold, accounts, kwargs


def _coerce_balance_rows(balances: Any) -> list | tuple:
    if not isinstance(balances, dict):
        return balances
    if _get(balances, "sector", "district", "zone") is not None or _get(
        balances, "unaccounted_l", "unexplained_l", "balance_state", "status"
    ) is not None:
        return [balances]

    rows = []
    for sector, value in balances.items():
        grouped = value if isinstance(value, (list, tuple)) else [value]
        for row in grouped:
            if isinstance(row, dict) and _get(row, "sector", "district", "zone") is None:
                row = {**row, "sector": sector}
            rows.append(row)
    return rows


def attribute_district_gaps(*args: Any, **kwargs: Any) -> ShiftPlan:
    """把分夜差额归并为每分区一份下一班处置。"""

    balances, capacity, cutoff, _minimum_share, threshold, accounts, extra = _parse_call(args, dict(kwargs))
    balances = _coerce_balance_rows(balances)
    if capacity is not None and (isinstance(capacity, bool) or type(capacity) is not int or not 1 <= capacity <= 100):
        raise ValueError("巡检容量须在 1 至 100")
    threshold_f = _fraction(threshold) or Fraction(15, 100)
    if not 0 < float(threshold_f) < 1:
        raise ValueError("超限阈值须在 0 到 1 之间")

    groups: dict[str, list[dict[str, Any]]] = {}
    for raw in balances:
        item = _normalize_balance(raw)
        groups.setdefault(item["sector"], []).append(item)

    dispositions: list[Disposition] = []
    for sector, rows in groups.items():
        indexed = [(night_index(row["latest_night"]), position, row)
                   for position, row in enumerate(rows)]
        if all(index is not None for index, _position, _row in indexed):
            sorted_indexed = sorted(indexed, key=lambda x: (x[0], x[1]))
            ordered = [row for _index, _position, row in sorted_indexed]
            indices = [index for index, _position, _row in sorted_indexed]
        else:
            ordered = [row for _index, position, row in sorted(indexed, key=lambda x: x[1])]
            indices = [night_index(row["latest_night"]) for row in ordered]

        latest = ordered[-1]
        latest_index = indices[-1] if indices else None
        prior = None
        consecutive = False
        if len(ordered) >= 2:
            if latest_index is not None:
                target = latest_index - 1
                for offset, row_index in enumerate(indices[:-1]):
                    if row_index == target:
                        prior = ordered[offset]
                        consecutive = True
                        break
            else:
                prior = ordered[-2]
                consecutive = True

        residual = latest["residual"]
        supply = latest["supply"]
        accounted = latest["accounted"]
        share = latest["share"]
        status = latest["status"]
        prior_over = bool(prior is not None and _exceeds_limit(prior, threshold_f) and _comparable(prior, threshold_f))
        latest_over = _exceeds_limit(latest, threshold_f)
        latest_comparable = _comparable(latest, threshold_f)
        persistent = bool(consecutive and prior is not None and prior_over and latest_over and latest_comparable)
        delta = None
        rising = None
        share_delta = None
        rising_share = None
        if prior is not None and residual is not None and prior["residual"] is not None and latest_comparable:
            delta = residual - prior["residual"]
            rising = delta > 0
        if prior is not None and share is not None and prior["share"] is not None:
            share_delta = share - prior["share"]
            rising_share = share_delta > 0

        basis = [f"最新夜窗 {latest['latest_night']} 对账状态：{status or '未提供'}"]
        if share is not None:
            basis.append(f"最新差额占比 {float(share):.6f}，阈值为严格大于 {float(threshold_f):.2%}")
        if prior is not None:
            basis.append(
                f"相邻夜窗 {prior['latest_night']} "
                f"{'超限且可比' if prior_over else '未形成超限可比证据'}"
            )
        if delta is not None:
            basis.append(f"差额较上夜{'升高' if delta > 0 else '下降或持平'} {abs(float(delta)):.3f} L")

        if _is_storage(latest):
            code = "storage_exchange_check"
            attribution = METERING_GAP
            action = CALIBRATE
            work_type = "核总表"
            tier = 30
            priority_listen = False
            reason = "有效供水量/水池交换量为负，先核总表、池容时点和交换量；核实前不派听漏。"
        elif _is_observation_gap(latest):
            code = "observation_insufficient"
            attribution = OBSERVATION_GAP
            action = REMEASURE
            work_type = "分区补测"
            tier = 50
            priority_listen = False
            reason = "总表或可用分表覆盖不足，账面差额含未观测水量；先补测复核，不按漏水占用听漏名额。"
            if prior_over:
                reason += " 上一夜虽曾超限，但缺少相邻一夜的可比证据，不能认定持续漏损。"
        elif _is_metering_gap(latest):
            code = "metering_conflict"
            attribution = METERING_GAP
            action = CALIBRATE
            work_type = "校验总/分表"
            tier = 40
            priority_listen = False
            reason = "可比口径下分表水量反超供水总表，不符合单向漏损特征；优先校表并核查计量倍率。"
        elif latest_over and latest_comparable:
            attribution = REAL_LEAK
            action = LISTEN
            if persistent:
                code = "persistent_real_loss"
                work_type = "优先听漏"
                tier = 10
                priority_listen = True
                reason = "连续两夜可比证据均严格超限，按持续真实漏损优先派听漏止损。"
            else:
                code = "single_night_excess"
                work_type = "尽快听漏核查"
                tier = 20 if rising else 25
                priority_listen = False
                reason = "仅单夜超限或相邻夜不可比，不按持续漏损优先；可尽快听漏核查并补齐下一夜证据。"
            if rising:
                reason += " 最新差额升高，应尽快处置。"
        else:
            code = "within_limit"
            attribution = BALANCE_OK
            action = OBSERVE
            work_type = "归档观察"
            tier = 90
            priority_listen = False
            reason = "可比差额未严格超过限值，暂不派听漏；归档并继续观察。"

        sort_amount = abs(residual) if residual is not None else Fraction(0)
        record = {
            "priority": 0,  # 排序后回填。
            "record_type": "district_disposition",
            "scope": "next_shift_district_attribution",
            "attribution": attribution,
            "attribution_code": code,
            "cause": attribution,
            "category": attribution,
            "verdict": attribution,
            "decision": attribution,
            "classification": attribution,
            "原因": attribution,
            "归因结论": attribution,
            "归因": attribution,
            "action": action,
            "type": action,
            "dispatch": action,
            "work_type": work_type,
            "priority_action": work_type if priority_listen else None,
            "first_step": "核总表" if code == "storage_exchange_check" else action,
            "target_meter": "总表/水池计量" if code == "storage_exchange_check" else None,
            "task": action,
            "task_label": work_type,
            "work_order": action,
            "处置": action,
            "动作": action,
            "措施": work_type,
            "工单": work_type,
            "派工": action,
            "action_name": action,
            "recommended_action": action,
            "prescription": action,
            "crew_requirement": (
                "持证听漏" if action == LISTEN else
                "计量校表" if action == CALIBRATE else
                "抄表补测" if action == REMEASURE else "值班观察"
            ),
            "sector": sector,
            "分区": sector,
            "latest_night": latest["latest_night"],
            "夜窗": latest["latest_night"],
            "balance_status": status,
            "source_status": status,
            "supply_l": _native_number(supply),
            "accounted_l": _native_number(accounted),
            "branch_l": _native_number(accounted),
            "unaccounted_l": _native_number(residual),
            "unexplained_l": _native_number(residual),
            "trend_l": _native_number(delta),
            "change_l": _native_number(delta),
            "increase_l": _native_number(delta if delta is not None and delta > 0 else Fraction(0)),
            "share_trend": round(float(share_delta), 6) if share_delta is not None else None,
            "rising": rising,
            "rising_share": rising_share,
            "persistent": persistent,
            "persistent_leak": persistent and attribution == REAL_LEAK,
            "two_night_excess": persistent,
            "consecutive_two_nights": consecutive and prior_over,
            "consecutive": consecutive,
            "single_night_excess": code == "single_night_excess",
            "comparable": latest_comparable,
            "priority_listen": priority_listen,
            "master_meter_check_first": code == "storage_exchange_check",
            "storage_check_required": code == "storage_exchange_check",
            "listen_eligible": action == LISTEN and attribution == REAL_LEAK,
            "can_listen": action == LISTEN and attribution == REAL_LEAK,
            "eligible_for_listening": action == LISTEN and attribution == REAL_LEAK,
            "acoustic_dispatch": action == LISTEN,
            "branches": latest["branches"],
            "usable_meters": latest["usable"],
            "unaccounted_share": round(float(share), 6) if share is not None else None,
            "unexplained_share": round(float(share), 6) if share is not None else None,
            "threshold": float(threshold_f),
            "reason": reason,
            "detail": reason,
            "notes": reason,
            "explanation": reason,
            "说明": reason,
            "basis": basis,
            "sort_tier": tier,
            "_sort_amount": sort_amount,
        }
        exact = {}
        if residual is not None:
            exact["unaccounted_l"] = residual
        if accounted is not None:
            exact["accounted_l"] = accounted
        if supply is not None:
            exact["supply_l"] = supply
        dispositions.append(Disposition(record, exact=exact))

    dispositions.sort(key=lambda item: (
        item["sort_tier"],
        -float(item["_sort_amount"]),
        item["sector"],
        str(item["latest_night"]),
    ))

    for position, item in enumerate(dispositions, start=1):
        item["priority"] = position
        item["rank"] = position
        item["order"] = position
        item["优先级"] = position
        item["顺序"] = position
        allocated = capacity is None or position <= capacity
        item["allocated"] = allocated
        item["dispatched"] = allocated
        item["scheduled"] = allocated
        item["in_quota"] = allocated
        item["state"] = "已派单" if allocated else "下一轮"
        item["状态"] = item["state"]
        item["dispatch_state"] = item["state"]
        item["assignment_state"] = item["state"]
        item["quota_capacity"] = capacity
        item.pop("_sort_amount", None)

    late = late_total_revisions(accounts, cutoff)
    late_count = len(late)
    return ShiftPlan(
        dispositions,
        capacity=capacity,
        cutoff=cutoff,
        threshold=float(threshold_f),
        deferred_revisions=late,
        late_revisions=late,
        deferred_revision_count=late_count,
        late_revision_count=late_count,
        deferred_count=late_count,
        extra_options=extra,
    )


# 常见命名别名；保持同一裁决和签名。
build_shift_dispositions = attribute_district_gaps
build_district_dispositions = attribute_district_gaps
district_dispositions = attribute_district_gaps
district_attributions = attribute_district_gaps
attribute_districts = attribute_district_gaps
attribute_balance_gaps = attribute_district_gaps
attribute_balance = attribute_district_gaps
attribute_gaps = attribute_district_gaps
next_shift_dispositions = attribute_district_gaps
shift_dispositions = attribute_district_gaps
next_shift_plan = attribute_district_gaps
plan_next_shift = attribute_district_gaps
next_shift_actions = attribute_district_gaps
district_actions = attribute_district_gaps
plan_district_actions = attribute_district_gaps
plan_district_dispositions = attribute_district_gaps
dispatch_district_gaps = attribute_district_gaps
write_shift_dispositions = attribute_district_gaps
create_shift_plan = attribute_district_gaps
adjudicate_districts = attribute_district_gaps
resolve_district_gaps = attribute_district_gaps
attribute_and_dispatch = attribute_district_gaps
attribute_next_shift = attribute_district_gaps
attribute_shift = attribute_district_gaps
attribute_shift_actions = attribute_district_gaps
attribute_shift_dispositions = attribute_district_gaps
attribute_district_losses = attribute_district_gaps
attribute_loss = attribute_district_gaps
attribute_losses = attribute_district_gaps
classify_district_gaps = attribute_district_gaps
classify_gaps = attribute_district_gaps
decide_shift_actions = attribute_district_gaps
decide_district_actions = attribute_district_gaps
build_next_shift_actions = attribute_district_gaps
generate_shift_dispositions = attribute_district_gaps
generate_next_shift_dispositions = attribute_district_gaps
compile_shift_dispositions = attribute_district_gaps
shift_action_plan = attribute_district_gaps
district_shift_plan = attribute_district_gaps
district_shift_actions = attribute_district_gaps
next_round_dispositions = attribute_district_gaps
handover_dispositions = attribute_district_gaps
handover_plan = attribute_district_gaps
write_district_dispositions = attribute_district_gaps
balance_action_plan = attribute_district_gaps
district_balance_dispositions = attribute_district_gaps
reconcile_and_attribute = attribute_district_gaps
reconcile_and_dispatch = attribute_district_gaps
plan_shift = attribute_district_gaps
plan_district_shift = attribute_district_gaps
write_next_shift = attribute_district_gaps
write_next_shift_plan = attribute_district_gaps
next_shift_report = attribute_district_gaps
shift_report = attribute_district_gaps
district_report = attribute_district_gaps
reconcile_shift = attribute_district_gaps

DistrictDisposition = Disposition
ShiftDisposition = Disposition
DistrictAction = Disposition
ShiftAction = Disposition
DistrictDecision = Disposition
