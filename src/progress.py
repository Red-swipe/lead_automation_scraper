"""Console progress spinner, thread-safe stdout wrapper, and countdown timer.

ASCII-only, Windows-console safe:
- Interactive TTY: updates a single line with '\\r', fixed-width clearing,
  cycling dots, elapsed time, and optional counter/detail.
- Non-interactive (piped/redirected): prints a heartbeat line every 15s
  without carriage returns.
"""
import sys
import threading
import time


def format_duration(seconds):
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


class _SpinnerStdout:
    """Thread-safe stdout wrapper that clears and redraws the active spinner."""

    def __init__(self, orig_stream, spinner):
        self._orig = orig_stream
        self._spinner = spinner
        self._buf = ""

    def write(self, data):
        if not data:
            return 0
        with self._spinner._lock:
            self._buf += data
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                self._spinner._clear_line_locked()
                self._orig.write(line + "\n")
                self._orig.flush()
                self._spinner._draw_frame_locked()
        return len(data)

    def flush(self):
        with self._spinner._lock:
            if self._buf:
                self._spinner._clear_line_locked()
                self._orig.write(self._buf)
                self._buf = ""
                self._orig.flush()
                self._spinner._draw_frame_locked()
            else:
                self._orig.flush()

    def isatty(self):
        return bool(getattr(self._orig, "isatty", lambda: False)())

    def __getattr__(self, name):
        return getattr(self._orig, name)


class _ProgressHandle:
    def __init__(self, label, total=None, detail="", stream=None, interval=0.5, heartbeat_seconds=15.0):
        self.label = str(label)
        self.total = total
        self.current = 0 if total is not None else None
        self.detail = str(detail or "")
        self._stream = stream or sys.stdout
        self._isatty = bool(getattr(self._stream, "isatty", lambda: False)())
        self._interval = interval
        self._heartbeat_seconds = heartbeat_seconds
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread = None
        self._orig_stdout = None
        self._wrapper = None
        self._start = 0.0
        self._last_heartbeat = 0.0
        self._last_len = 0
        self._dot_idx = 0

    def update(self, current=None, total=None, detail=None):
        with self._lock:
            if current is not None:
                self.current = current
            if total is not None:
                self.total = total
            if detail is not None:
                self.detail = str(detail)

    def _format_frame(self):
        dots = ("." * ((self._dot_idx % 3) + 1)).ljust(3)
        elapsed = format_duration(time.monotonic() - self._start)
        parts = []
        if self.total is not None and self.current is not None:
            parts.append(f"{self.current}/{self.total}")
        parts.append(elapsed)
        if self.detail:
            parts.append(self.detail)
        return f"{self.label}{dots} " + " | ".join(parts)

    def _clear_line_locked(self):
        if self._isatty and self._last_len > 0:
            self._stream.write("\r" + (" " * self._last_len) + "\r")
            self._stream.flush()
            self._last_len = 0

    def _draw_frame_locked(self):
        if not self._isatty or self._stop_event.is_set():
            return
        frame = self._format_frame()
        pad = max(0, self._last_len - len(frame))
        self._stream.write("\r" + frame + (" " * pad))
        self._stream.flush()
        self._last_len = len(frame)

    def _run(self):
        while not self._stop_event.wait(self._interval):
            with self._lock:
                self._dot_idx += 1
                if self._isatty:
                    self._draw_frame_locked()
                else:
                    now = time.monotonic()
                    if now - self._last_heartbeat >= self._heartbeat_seconds:
                        self._last_heartbeat = now
                        elapsed = format_duration(now - self._start)
                        extra = f" ({self.current}/{self.total}, {elapsed})" if self.total is not None and self.current is not None else f" ({elapsed})"
                        self._stream.write(f"{self.label}... still running{extra}\n")
                        self._stream.flush()

    def __enter__(self):
        self._start = time.monotonic()
        self._last_heartbeat = self._start
        if self._stream is sys.stdout:
            self._orig_stdout = sys.stdout
            self._wrapper = _SpinnerStdout(self._orig_stdout, self)
            sys.stdout = self._wrapper
        with self._lock:
            if self._isatty:
                self._draw_frame_locked()
            else:
                self._stream.write(f"{self.label}...\n")
                self._stream.flush()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        with self._lock:
            if self._wrapper is not None and self._wrapper._buf:
                self._clear_line_locked()
                self._stream.write(self._wrapper._buf)
                if not self._wrapper._buf.endswith("\n"):
                    self._stream.write("\n")
                self._wrapper._buf = ""
                self._stream.flush()
            self._clear_line_locked()
            if self._orig_stdout is not None:
                sys.stdout = self._orig_stdout
                self._orig_stdout = None
        return False


def working(label, total=None, detail="", stream=None, interval=0.5, heartbeat_seconds=15.0):
    """Context manager showing live progress on a single console line."""
    return _ProgressHandle(
        label=label,
        total=total,
        detail=detail,
        stream=stream,
        interval=interval,
        heartbeat_seconds=heartbeat_seconds,
    )


def wait_with_countdown(seconds, label="Waiting", stream=None, sleep_fn=time.sleep):
    """Count down every second on one console line; exits cleanly on Ctrl+C."""
    out = stream or sys.stdout
    total = max(0, int(seconds))
    if total <= 0:
        return
    isatty = bool(getattr(out, "isatty", lambda: False)())
    last_len = 0
    if not isatty:
        out.write(f"{label} ({format_duration(total)})...\n")
        out.flush()
    try:
        for remaining in range(total, 0, -1):
            if isatty:
                text = f"{label} in {format_duration(remaining)}"
                pad = max(0, last_len - len(text))
                out.write("\r" + text + (" " * pad))
                out.flush()
                last_len = len(text)
            elif remaining != total and remaining % 15 == 0:
                out.write(f"{label} in {format_duration(remaining)}...\n")
                out.flush()
            sleep_fn(1)
    except KeyboardInterrupt:
        if isatty and last_len > 0:
            out.write("\r" + (" " * last_len) + "\r")
            out.flush()
        raise
    if isatty and last_len > 0:
        out.write("\r" + (" " * last_len) + "\r")
        out.flush()
