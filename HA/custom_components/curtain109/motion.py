"""All positions are estimates, in percent open. Times are monotonic seconds."""
from dataclasses import dataclass


@dataclass
class Travel:
    opening: float
    closing: float
    pos: float | None
    direction: int = 0
    started: float = 0
    target: float | None = None
    timed: bool = False

    # Measured travel fraction from closed, mapped to observed percent open.
    curve: tuple = ()

    @staticmethod
    def interp(x, points):
        for (a, b), (c, d) in zip(points, points[1:]):
            if x <= c:
                return b + (x - a) * (d - b) / (c - a)
        return points[-1][1]

    def fraction(self, pos):
        return self.interp(pos, [(0, 0), *[(y, x) for x, y in self.curve], (100, 1)])

    def at(self, now):
        if not self.direction or self.pos is None:
            return self.pos
        dt = max(now - self.started, 0)
        speed = 100 / self.opening if self.direction == 1 else -100 / self.closing
        x = min(1, max(0, self.fraction(self.pos) + dt * speed / 100))
        return self.interp(x, [(0, 0), *self.curve, (1, 100)])

    def stop(self, now, *, finished=False):
        self.pos = self.target if finished else self.at(now)
        self.direction = 0
        self.target = None
        self.timed = False

    def plan(self, pct, now):
        p = self.at(now)
        if pct not in (0, 100) and p is None:
            raise ValueError("请先全开或全关一次以校准窗帘位置")
        if pct in (0, 100):
            return 1 if pct == 100 else 2
        if abs(pct - p) < 0.5:
            return 0
        return 1 if pct > p else 2

    def start(self, cmd, now, target=None):
        self.pos = self.at(now)
        self.direction = cmd
        self.started = now
        self.target = (100 if cmd == 1 else 0) if target is None else target
        self.timed = self.target not in (0, 100)
        travel = self.opening if cmd == 1 else self.closing
        # A stale estimate must not shorten the endpoint reference run.
        # Motor limits stop travel. No extra telegram is sent at the deadline.
        if not self.timed or self.pos is None:
            return travel
        return travel * abs(self.fraction(self.target) - self.fraction(self.pos))
