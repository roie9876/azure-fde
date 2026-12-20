from dataclasses import dataclass
from decimal import Decimal


@dataclass(frozen=True)
class CapacityBound:
    peak: Decimal
    steady: Decimal
    limit: Decimal

    @property
    def headroom(self) -> Decimal:
        return self.limit - self.peak


def capacity_bound(existing: Decimal, added: Decimal, limit: Decimal, *, per_item: Decimal = Decimal(1),
                   temporary: Decimal = Decimal(0), retired: Decimal = Decimal(0)) -> CapacityBound:
    """One unit and scope. Old allocations remain until cutover; temporary ones exist only at peak."""
    if any(not value.is_finite() or value < 0 for value in (existing, added, limit, per_item, temporary, retired)):
        raise ValueError("Capacity inputs must be finite and nonnegative")
    if limit == 0 or per_item == 0 or retired > existing:
        raise ValueError("Invalid capacity limit, multiplier or retirement")
    combined = existing + added * per_item
    return CapacityBound(combined + temporary, combined - retired, limit)


@dataclass(frozen=True)
class AvailabilityBound:
    budget: Decimal
    invalid: Decimal

    @property
    def impossible(self) -> bool:
        return self.invalid > self.budget

    def explain(self) -> str:
        result = (
            f"Exceeds the budget by {self.invalid - self.budget:f} minutes."
            if self.impossible
            else "This bound alone does not rule out a projection. Recovery and other outages still count."
        )
        return (
            f"At most {self.budget:f} invalid minutes allowed. Even with a confirmation just "
            f"before maintenance, at least {self.invalid:f} minutes are invalid. {result}"
        )


def availability_bound(days: int, percent: Decimal, outage: int, allowed_age: int) -> AvailabilityBound:
    """Best case for a single source outage included in an elapsed-time SLO."""
    minutes = days * 24 * 60
    if days < 1 or not 0 < percent <= 100 or not 0 <= outage <= minutes or allowed_age < 0:
        raise ValueError("Invalid service window, availability target, outage or age limit")
    return AvailabilityBound(minutes * (100 - percent) / 100, Decimal(max(0, outage - allowed_age)))