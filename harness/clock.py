"""Mock phone clock shared by prompts, app tools, and the UI."""
from datetime import datetime, timedelta
from threading import RLock


class PhoneClock:
    def __init__(self):
        self._offset = timedelta(0)
        self._lock = RLock()

    def now(self):
        with self._lock:
            return datetime.now().astimezone() + self._offset

    def iso(self):
        return self.now().isoformat(timespec="seconds")

    def label(self, value=None):
        """The one date form shown to models: weekday included, so relative days need no arithmetic."""
        now = datetime.fromisoformat(value) if value else self.now()
        offset = now.strftime("%z")
        zone = f" (UTC{offset[:3]}:{offset[3:]})" if offset else ""
        return f"{now:%A}, {now.day} {now:%B %Y}, {now:%H:%M}{zone}"

    def get(self):
        return {"phone_time": self.iso(), "offset_seconds": int(self._offset.total_seconds()), "is_mocked": self._offset.total_seconds() != 0}

    def advance(self, **kwargs):
        with self._lock:
            self._offset += timedelta(**kwargs)
        return self.get()

    def set(self, value):
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.astimezone()
        with self._lock:
            self._offset = dt - datetime.now().astimezone()
        return self.get()

    def reset(self):
        with self._lock:
            self._offset = timedelta(0)
        return self.get()


phone_clock = PhoneClock()
