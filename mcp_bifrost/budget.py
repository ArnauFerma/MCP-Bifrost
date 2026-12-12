"""
Spending limits.

An orchestration bug — a retry loop, a batch built from a bad symbol list —
must not be able to run up a bill unattended. The limit is a hard stop, not
a warning: once it trips, calls stop.

Counted per Engine instance, which is per session. Deliberately not
persisted: the point is to bound one runaway session, and a limit that
survives restarts would need managing rather than just working.
"""

from __future__ import annotations

from dataclasses import dataclass, field


class BudgetExceeded(RuntimeError):
    pass


@dataclass
class Budget:
    max_calls: int = 200
    max_tokens: int = 400_000

    calls: int = field(default=0, init=False)
    tokens_in: int = field(default=0, init=False)
    tokens_out: int = field(default=0, init=False)

    def check(self) -> None:
        """Called before spending. Raises rather than returning a flag so a
        forgotten check cannot silently continue.

        **A limit of 0 means no limit.** Either ceiling can be lifted
        independently: `Budget(max_calls=0)` stops counting calls while still
        capping tokens, and vice versa.

        Zero rather than None because this is configured from the
        environment (`BIFROST_MAX_CALLS`, `BIFROST_MAX_TOKENS` in
        `server.py`), where every value arrives as a string and "0" is the
        obvious way to write "off" — the same shape `_flag` already uses for
        the gate switches. It also keeps the field an `int`, so nothing
        downstream has to handle a None.

        Counters keep incrementing when a limit is lifted, because `summary()`
        and the `status` tool still report them: turning the ceiling off
        should stop the refusal, not stop the measurement.
        """
        if self.max_calls and self.calls >= self.max_calls:
            raise BudgetExceeded(
                f"call limit reached ({self.calls}/{self.max_calls}). "
                f"Raise max_calls if this batch is genuinely that large, "
                f"or set BIFROST_MAX_CALLS=0 to remove the ceiling."
            )
        total = self.tokens_in + self.tokens_out
        if self.max_tokens and total >= self.max_tokens:
            raise BudgetExceeded(
                f"token limit reached ({total:,}/{self.max_tokens:,}). "
                f"Set BIFROST_MAX_TOKENS=0 to remove the ceiling."
            )

    def can_afford(self, n: int) -> bool:
        """Whether n more calls fit under the call ceiling (0 = unlimited)."""
        return not self.max_calls or self.calls + n <= self.max_calls

    def spend(self, tokens_in: int | None, tokens_out: int | None) -> None:
        self.calls += 1
        self.tokens_in += tokens_in or 0
        self.tokens_out += tokens_out or 0

    def summary(self) -> str:
        """
        Reads "165/200 calls", or "165 calls (no limit)" when that ceiling is
        off — never "165/0", which would read as a budget already blown
        rather than one deliberately removed.
        """
        calls = (f"{self.calls}/{self.max_calls} calls" if self.max_calls
                 else f"{self.calls} calls (no limit)")
        total = self.tokens_in + self.tokens_out
        tokens = (f"{total:,}/{self.max_tokens:,} tokens" if self.max_tokens
                  else f"{total:,} tokens (no limit)")
        return f"{calls}, {tokens}"
