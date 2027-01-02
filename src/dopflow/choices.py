"""The literal values and defaults `dop` options take.

It imports nothing but the standard library: the command line builds its options from these, and a
shell completion builds the whole command line on every tab press.
"""

from __future__ import annotations

from typing import Literal

HarnessSwitchMode = Literal["park", "takeover", "restart"]
PoolOrder = Literal["critical-path", "board"]
PoolIntake = Literal["fixed", "live"]
Prefer = Literal["order", "least-busy", "least-headroom", "most-headroom"]
"""How a route chooses among its free accounts: the first in list order, the fewest running sessions,
or the least or most quota headroom; ties go by list order."""
OnBusy = Literal["wait", "fallback"]
"""What a route does while a preferred account with quota left has no free slot: wait for a slot, or
go on to the later accounts and the route's `fallback`."""
Outcome = Literal["ok", "defect", "rework", "reverted"]
TriageStatus = Literal["new", "skipped", "task", "rejected"]
STATUS_FILTERS: tuple[str, ...] = ("open", "all", "new", "skipped", "task", "rejected")
FINDINGS_ENV = "DOP_FINDINGS"
DEFAULT_LAST = 5
"""How many waves and runs of their own `dop session list` goes back without a run id."""
