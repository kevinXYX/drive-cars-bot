"""The exit codes, a contract. Every command and module names them from here; none writes the numbers.

0 clean; 10 completed with warnings or fallbacks (for approve, reject and approvals: some id or row was refused, the
others applied; for bots test: the checks refused the bot's answer); 1 crash, nothing kept; 2 input fail-safe (a missing
or unreadable source or required input, nothing changed); 3 config invalid (or a run over the cost cap); 4 backend
unavailable (a key missing, the claude program missing); 5 the eval quality gate failed (the eval command only); 75
another run is in progress (EX_TEMPFAIL: nothing was changed, try again later); 64 a mistake on the command line
(EX_USAGE; never 2, which only means the input fail-safe).
"""

from __future__ import annotations

EXIT_OK = 0
EXIT_WARNINGS = 10
EXIT_CRASH = 1
EXIT_INPUT_FAILSAFE = 2
EXIT_CONFIG_INVALID = 3
EXIT_BACKEND_UNAVAILABLE = 4
EXIT_EVAL_GATE = 5
EXIT_BUSY = 75
EXIT_USAGE = 64
