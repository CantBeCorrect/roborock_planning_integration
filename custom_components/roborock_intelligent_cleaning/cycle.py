"""Resolve the V9 daily program from a repeating cleaning cycle."""

from calendar import monthrange
from datetime import date, timedelta

CONF_CYCLE = "cleaning_cycle"
DEFAULT_PROGRAMS = ("combined", "vacuum") * 7
MAX_CYCLE_DAYS = 366
DEFAULT_ANCHOR = {"day": 1, "weekday": 0, "ordinal": 1}
PROGRAMS = ("combined", "vacuum", "rest")
ANCHOR_TYPES = ("helper", "date", "month_day", "month_weekday")


class CleaningCycle:
    """A repeating sequence with a fixed or recurring calendar anchor."""

    def __init__(self, options):
        self.programs = options.get("programs", DEFAULT_PROGRAMS)
        self.anchor_type = options.get("anchor_type", "helper")
        self.anchor = DEFAULT_ANCHOR | options.get("anchor", {})

    def resize(self, length):
        """Keep existing programs and give newly added days a rest program."""
        return list(self.programs[:length]) + ["rest"] * max(0, length - len(self.programs))

    def program(self, today, offset, helper_date):
        """Return the program on a local date relative to today."""
        day = today + timedelta(days=offset)
        if self.anchor_type == "helper":
            anchor = helper_date or today
        elif self.anchor_type == "date":
            anchor = date.fromisoformat(self.anchor["date"])
        else:
            anchor = self._monthly_anchor(day)
        return self.programs[(day - anchor).days % len(self.programs)]

    def _monthly_anchor(self, day):
        month = day.replace(day=1)
        while True:
            last = monthrange(month.year, month.month)[1]
            if self.anchor_type == "month_day":
                number = self.anchor["day"]
            else:
                weekday = self.anchor["weekday"]
                ordinal = self.anchor["ordinal"]
                if ordinal == 0:
                    number = last - (month.replace(day=last).weekday() - weekday) % 7
                else:
                    number = 1 + (weekday - month.weekday()) % 7 + 7 * (ordinal - 1)
            if number <= last and (candidate := month.replace(day=number)) <= day:
                return candidate
            month = (month - timedelta(days=1)).replace(day=1)
