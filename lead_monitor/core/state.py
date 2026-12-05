"""Runtime state shared by the extension server and the Telegram bot (in memory only)."""

import time
from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class MonitorState:
    paused: bool = False  # /pause in Telegram: the extension skips visits
    extension_running: bool = False  # the extension reported "started" and not "stopped"
    last_seen: float | None = None  # time.time() of the last request from the extension
    last_posts_at: float | None = None  # time.time() when posts were last received
    silence_reported: bool = False  # "extension is silent" alert already sent
    started_at: float = field(default_factory=time.time)
    # Night pause, local hours (TZ of the server): no Facebook visits from start to end.
    # None = no night pause. Start may be later than end: 23 -> 7 crosses midnight.
    night_start_hour: int | None = None
    night_end_hour: int | None = None

    def is_night(self, now: datetime | None = None) -> bool:
        start, end = self.night_start_hour, self.night_end_hour
        if start is None or end is None or start == end:
            return False
        hour = (now or datetime.now()).hour
        return start <= hour < end if start < end else hour >= start or hour < end

    def is_paused(self, now: datetime | None = None) -> bool:
        """/pause in Telegram or the night pause: the extension does not open Facebook."""
        return self.paused or self.is_night(now)

    def touch(self) -> None:
        """Called on every authorized request from the extension."""
        self.last_seen = time.time()

    def seconds_since_seen(self) -> float | None:
        return None if self.last_seen is None else time.time() - self.last_seen
