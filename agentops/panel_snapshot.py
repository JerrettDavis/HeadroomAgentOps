"""Prepare the read-only dashboard projection away from HTTP request threads."""

import threading
import time


class ReportSnapshot:
    def __init__(self, build, interval=2, revision=None, max_age=30, clock=time.monotonic, active=None):
        self.build = build
        self.interval = interval
        self.revision, self.max_age, self.clock = revision, max_age, clock
        self.active = active
        self.ready = threading.Event()
        self.failed = threading.Event()
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.body = None
        self.error = None
        self.thread = threading.Thread(target=self._run, daemon=True, name='review-report')
        self.thread.start()

    def _run(self):
        previous, built_at = object(), None
        while not self.stop.is_set():
            if self.active is not None and not self.active():
                self.stop.wait(self.interval)
                continue
            try:
                current = self.revision() if self.revision else object()
                if (self.error is None and built_at is not None and current == previous
                        and self.clock() - built_at < self.max_age):
                    self.stop.wait(self.interval)
                    continue
                body = self.build()
                with self.lock:
                    self.body, self.error = body, None
                    self.failed.clear()
                    previous, built_at = current, self.clock()
            except Exception as error:
                with self.lock:
                    self.error = error
                    self.failed.set()
            finally:
                self.ready.set()
            self.stop.wait(self.interval)

    def get(self):
        self.ready.wait()
        with self.lock:
            if self.error is not None:
                raise self.error
            return self.body

    def close(self):
        self.stop.set()
        self.thread.join(timeout=10)
