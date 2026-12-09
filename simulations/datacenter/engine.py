"""Minimal discrete-event engine.

A single heap of (time, seq, callback, args). Every callback runs to
completion before the next one starts, so one callback == one atomic step.
That property is what lets a sim event map onto exactly one TLA+ action.
"""
import heapq
import itertools
import random


class Sim:
    def __init__(self, seed):
        self.now = 0.0
        self.seed = seed
        self.rng = random.Random(seed)
        self._q = []
        self._seq = itertools.count()

    def fork(self, salt):
        """Independent random stream sharing this clock (same seed -> same stream)."""
        child = Sim.__new__(Sim)
        child.rng = random.Random(f"{self.seed}/{salt}")
        return child

    def at(self, delay, fn, *args):
        heapq.heappush(self._q, (self.now + max(0.0, delay), next(self._seq), fn, args))

    def run(self, until):
        while self._q and self._q[0][0] <= until:
            t, _, fn, args = heapq.heappop(self._q)
            self.now = t
            fn(*args)
        self.now = until

    # distributions -------------------------------------------------------
    def exp(self, mean):
        return self.rng.expovariate(1.0 / mean)

    def lognorm(self, median, sigma):
        return self.rng.lognormvariate(0.0, sigma) * median

    def uniform(self, a, b):
        return self.rng.uniform(a, b)

    def chance(self, p):
        return self.rng.random() < p
