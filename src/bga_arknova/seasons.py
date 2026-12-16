from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime


@dataclass(frozen=True)
class ArenaSeason:
    code: str
    bga_season: int
    start: date
    end: date | None

    @property
    def period_label(self) -> str:
        end = self.end.isoformat() if self.end else "至今"
        return f"{self.start.isoformat()} ～ {end}"


# Ark Nova became available on BGA during global Arena Season 13. Its first
# full Arena season started with global Season 14, which this dashboard calls S1.
# Boundaries are the official BGA Arena launch dates; end dates are exclusive.
ARENA_SEASONS: tuple[ArenaSeason, ...] = (
    ArenaSeason("S1", 14, date(2023, 7, 11), date(2023, 10, 10)),
    ArenaSeason("S2", 15, date(2023, 10, 10), date(2024, 1, 9)),
    ArenaSeason("S3", 16, date(2024, 1, 9), date(2024, 4, 9)),
    ArenaSeason("S4", 17, date(2024, 4, 9), date(2024, 7, 9)),
    ArenaSeason("S5", 18, date(2024, 7, 9), date(2024, 10, 8)),
    ArenaSeason("S6", 19, date(2024, 10, 8), date(2025, 1, 7)),
    ArenaSeason("S7", 20, date(2025, 1, 7), date(2025, 4, 8)),
    ArenaSeason("S8", 21, date(2025, 4, 8), date(2025, 7, 8)),
    ArenaSeason("S9", 22, date(2025, 7, 8), date(2025, 10, 7)),
    ArenaSeason("S10", 23, date(2025, 10, 7), date(2026, 1, 13)),
    ArenaSeason("S11", 24, date(2026, 1, 13), date(2026, 4, 14)),
    ArenaSeason("S12", 25, date(2026, 4, 14), date(2026, 7, 15)),
    ArenaSeason("S13", 26, date(2026, 7, 15), date(2026, 10, 13)),
    ArenaSeason("S14", 27, date(2026, 10, 13), date(2027, 1, 12)),
)


def season_code_for_date(value: date | datetime | str | None) -> str | None:
    """Return the project-relative Ark Nova Arena season for a date-like value."""
    if value is None:
        return None
    try:
        if isinstance(value, datetime):
            day = value.date()
        elif isinstance(value, date):
            day = value
        else:
            day = date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None

    for season in ARENA_SEASONS:
        if day >= season.start and (season.end is None or day < season.end):
            return season.code
    return None
