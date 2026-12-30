"""The one line of calls to Mercado Libre of this process: one call every `interval` seconds, never faster.

Who goes next is decided when a turn comes up, not when the request arrives:
- requests somebody is waiting for (Pricing's) go first, taking turns by kind of resource, so hundreds of shipment
  reads cannot hold back an order, a promotion or a price to win;
- background work (stored notices, sweeps) takes the free turns and at least one of every `background_every`;
- a read whose client already hung up loses its turn without spending a call.
"""

import threading
import time
from collections import OrderedDict, deque


class ClientGone(Exception):
    """The client hung up while its read waited: ML was not called."""


class _Ticket:
    def __init__(self, alive):
        self.go = threading.Event()
        self.alive = alive
        self.gone = False
        self.since = time.monotonic()


class MlLine:
    def __init__(self, interval=0.15, background_every=5):
        self.interval = interval
        self.background_every = background_every
        self._cond = threading.Condition()
        self._kinds = OrderedDict()  # kind -> deque of tickets; the first kind is the next one served
        self._background = deque()
        self._since_background = 0
        self._dropped = 0
        self._thread = None

    def wait_turn(self, kind, background=False, alive=None):
        ticket = _Ticket(alive)
        with self._cond:
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, daemon=True, name="ml-line")
                self._thread.start()
            if background:
                self._background.append(ticket)
            else:
                self._kinds.setdefault(kind, deque()).append(ticket)
            self._cond.notify()
        ticket.go.wait()
        if ticket.gone:
            raise ClientGone(kind)

    def status(self):
        with self._cond:
            waiting = [t for queue in self._kinds.values() for t in queue]
            now = time.monotonic()
            return {
                "waiting": len(waiting),
                "background_waiting": len(self._background),
                "oldest_wait_seconds": round(max((now - t.since for t in waiting), default=0.0), 1),
                "dropped_client_gone": self._dropped,
            }

    def _next(self):
        """The next ticket (the lock is held and somebody waits)."""
        if self._background and (not self._kinds or self._since_background >= self.background_every - 1):
            self._since_background = 0
            return self._background.popleft()
        kind, queue = next(iter(self._kinds.items()))
        ticket = queue.popleft()
        if queue:
            self._kinds.move_to_end(kind)
        else:
            del self._kinds[kind]
        self._since_background += 1
        return ticket

    def _run(self):
        last = 0.0
        while True:
            pause = self.interval - (time.monotonic() - last)
            if pause > 0:
                time.sleep(pause)
            with self._cond:
                while not self._kinds and not self._background:
                    self._cond.wait()
                ticket = self._next()
            if ticket.alive is not None and not ticket.alive():
                ticket.gone = True
                with self._cond:
                    self._dropped += 1
                ticket.go.set()
                continue
            last = time.monotonic()
            ticket.go.set()
