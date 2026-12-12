"""Phase 5: the expense-splitting engine.

Pure calculation code: no database access, no HTTP, no floating point. The
engine takes a normalized description of one expense (amount, payers,
participants and their split configuration) and returns, for every person
involved, what they paid, the share of the cost assigned to them and their
**per-expense** net position. Trip-wide balances are Phase 6 and are built by
summing these per-expense results.

Layout
------
``types``       input and output value objects (frozen dataclasses)
``validators``  structural validation of an input (raises ``SplitError``)
``allocators``  the integer largest-remainder allocator and the four methods
``engine``      ``calculate()``: validate, allocate, compute nets, verify

Every result satisfies, and ``calculate`` re-verifies before returning:

* ``sum(share) == amount``: no paisa is created or lost by rounding;
* ``sum(paid) == amount``;
* ``sum(net) == 0`` where ``net = paid - share``;
* no share is negative;
* identical input gives identical output, whatever order people are listed in.
"""

from app.services.splitting.engine import ENGINE_VERSION, calculate, input_fingerprint
from app.services.splitting.exceptions import SplitError, SplitInvariantError
from app.services.splitting.types import (
    PayerInput,
    ParticipantInput,
    PersonAllocation,
    SplitInput,
    SplitResult,
)

__all__ = [
    "ENGINE_VERSION",
    "ParticipantInput",
    "PayerInput",
    "PersonAllocation",
    "SplitError",
    "SplitInput",
    "SplitInvariantError",
    "SplitResult",
    "calculate",
    "input_fingerprint",
]
