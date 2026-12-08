"""Годинник під контролем тесту (замість sleep)."""


class FakeClock:
    """Годинник, яким керує тест: замість sleep(60) час просто пересувається вперед."""

    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def time(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds
