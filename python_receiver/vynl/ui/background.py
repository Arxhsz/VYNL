"""Bounded background work for the Tk app with main-thread result delivery.

Rules this module enforces:

* blocking work (network, disk, decoding) runs on a small fixed pool of
  daemon threads, never on the Tk thread;
* the job queue is bounded; ``submit`` returns False instead of blocking the
  caller when it is full;
* results are queued and only delivered when the Tk thread calls ``drain``
  (from a ``root.after`` callback), so Tk is never touched from a worker;
* every job may carry a ``token`` and an ``is_current(token)`` predicate. A
  stale job is skipped before it starts and its result is discarded if the
  token stopped being current while it ran (e.g. the track changed);
* "latest-wins" lanes run one job at a time and coalesce queued work, for
  periodic publishing and settings saves.
"""
import queue
import threading


class _Job:
    __slots__ = ("fn", "args", "on_result", "on_error", "token", "is_current")

    def __init__(self, fn, args, on_result, on_error, token, is_current):
        self.fn = fn
        self.args = args
        self.on_result = on_result
        self.on_error = on_error
        self.token = token
        self.is_current = is_current

    def still_current(self):
        if self.is_current is None:
            return True
        try:
            return bool(self.is_current(self.token))
        except Exception:
            return False


class _LatestLane:
    """One daemon thread; a newer job replaces a queued, not-yet-started one."""

    def __init__(self, name, run):
        self._run = run
        self._condition = threading.Condition()
        self._job = None
        self._closed = False
        self._thread = threading.Thread(target=self._loop, name=name, daemon=True)
        self._thread.start()

    def put(self, job):
        with self._condition:
            self._job = job
            self._condition.notify()

    def close(self):
        with self._condition:
            self._closed = True
            self._job = None
            self._condition.notify()

    def _loop(self):
        while True:
            with self._condition:
                while self._job is None and not self._closed:
                    self._condition.wait()
                if self._closed:
                    return
                job, self._job = self._job, None
            self._run(job)


class BackgroundTasks:
    def __init__(self, workers=4, max_pending=32, name="vynl-bg"):
        self._jobs = queue.Queue(maxsize=max_pending)
        self._results = queue.Queue()
        self._lanes = {}
        self._lanes_lock = threading.Lock()
        self._closed = threading.Event()
        self._name = name
        self.stale_dropped = 0
        self.rejected = 0
        self._threads = [threading.Thread(target=self._worker, name=f"{name}-{index}",
                                          daemon=True) for index in range(workers)]
        for thread in self._threads:
            thread.start()

    def submit(self, fn, *args, on_result=None, on_error=None, token=None,
               is_current=None):
        """Queue ``fn(*args)``; never blocks. Returns False if full or closed."""
        if self._closed.is_set():
            return False
        try:
            self._jobs.put_nowait(_Job(fn, args, on_result, on_error, token, is_current))
            return True
        except queue.Full:
            self.rejected += 1
            return False

    def submit_latest(self, lane, fn, *args, on_result=None, on_error=None, token=None,
                      is_current=None):
        """Run on a named single-thread lane, replacing any queued job there."""
        if self._closed.is_set():
            return False
        with self._lanes_lock:
            worker = self._lanes.get(lane)
            if worker is None:
                worker = _LatestLane(f"{self._name}-{lane}", self._execute)
                self._lanes[lane] = worker
        worker.put(_Job(fn, args, on_result, on_error, token, is_current))
        return True

    def drain(self, limit=64):
        """Deliver finished results. Call only on the Tk thread."""
        delivered = 0
        while delivered < limit:
            try:
                job, ok, value = self._results.get_nowait()
            except queue.Empty:
                break
            if not job.still_current():
                self.stale_dropped += 1
                continue
            callback = job.on_result if ok else job.on_error
            if callback is not None:
                callback(value)
                delivered += 1
        return delivered

    def close(self):
        self._closed.set()
        with self._lanes_lock:
            for lane in self._lanes.values():
                lane.close()
        for _ in self._threads:
            try:
                self._jobs.put_nowait(None)
            except queue.Full:
                break

    def _worker(self):
        while not self._closed.is_set():
            job = self._jobs.get()
            if job is None:
                return
            self._execute(job)

    def _execute(self, job):
        if not job.still_current():
            self.stale_dropped += 1
            return
        try:
            value, ok = job.fn(*job.args), True
        except Exception as exc:  # delivered to on_error on the Tk thread
            value, ok = exc, False
        if not self._closed.is_set():
            self._results.put((job, ok, value))
