"""Where an alarm time window ends, stated explicitly in every result.

A source that stopped updating has no alarms "in the last hour". The window can end at
the newest record instead, but then the numbers describe a past period, so the result
always says which end was used and how old it is.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

NOW, LATEST_ALARM = "now", "latest_alarm"
OLD_WINDOW = timedelta(hours=1)
WINDOW_END_DESCRIPTION = (
    "Điểm cuối của cửa sổ thời gian. 'now' (mặc định): tính lùi từ hiện tại. 'latest_alarm': "
    "tính lùi từ alarm mới nhất của nguồn; dùng khi nguồn đã ngừng cập nhật hoặc cửa sổ 'now' rỗng. "
    "Khi dùng 'latest_alarm' phải nêu mốc thời gian đó trong câu trả lời."
)
WINDOW_END_SCHEMA = {
    "type": "string",
    "enum": [NOW, LATEST_ALARM],
    "description": WINDOW_END_DESCRIPTION,
    "default": NOW,
}


class NoAlarmRecords(ValueError):
    """The source has no newest record to anchor a window to."""


def as_utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


@dataclass(frozen=True)
class AlarmWindow:
    minutes: int
    start: datetime
    end: datetime
    basis: str
    age: timedelta

    @property
    def query_end(self):
        """Upper bound for queries, or None when the window ends now.

        Rounded up: query parameters carry whole seconds, and truncating would drop
        the newest record itself.
        """
        if self.basis == NOW:
            return None
        return self.end.replace(microsecond=0) + timedelta(seconds=1 if self.end.microsecond else 0)

    def describe(self):
        facts = {"start": self.start.isoformat(), "end": self.end.isoformat(), "end_basis": self.basis}
        if self.basis == LATEST_ALARM and self.age > OLD_WINDOW:
            hours = int(self.age.total_seconds() // 3600)
            age = f"{hours // 24} ngày" if hours >= 24 else f"{hours} giờ"
            facts["note"] = (
                f"Số liệu tính lùi từ alarm mới nhất của nguồn ({self.end.isoformat()}), đã cũ {age}. "
                "Đây không phải tình trạng hiện tại; phải nêu mốc này cho người dùng."
            )
        return facts


async def resolve_window(alarm_repo, minutes, basis=NOW):
    now = datetime.now(timezone.utc)
    end = now
    if basis == LATEST_ALARM:
        newest_of = getattr(alarm_repo, "newest_alarm_time", None)
        newest = await asyncio.to_thread(newest_of) if newest_of else None
        if newest is None:
            raise NoAlarmRecords("Nguồn alarm không có bản ghi nào để làm mốc 'latest_alarm'.")
        # A record from the future is clock skew, not a usable end.
        end = min(as_utc(newest), now)
    return AlarmWindow(minutes, end - timedelta(minutes=minutes), end, basis, now - end)
