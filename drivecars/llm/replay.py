"""The replay backend: cache only, and a miss is an error.

Tests run recorded real outputs through it. It never reaches a model, costs nothing and does not count against
the call cap or the circuit breaker. It looks for the answer under each family a real run could have recorded
it under, so a recording made on the api backend and one made on claude-code both replay.
"""

from __future__ import annotations

from dataclasses import replace

from drivecars.llm.base import Backend, LLMResult, Request, failed
from drivecars.llm.cache import ResponseCache, cache_key

RECORDED_FAMILIES = ("api", "claude-code")


class ReplayBackend(Backend):
    name = "replay"
    family = "replay"
    cacheable = False  # it is the cache
    metered = False

    def __init__(self, cache: ResponseCache, families: tuple[str, ...] = RECORDED_FAMILIES) -> None:
        self._cache = cache
        self._families = families

    def send(self, req: Request) -> LLMResult:
        key, problems = "", []
        for family in self._families:
            key = cache_key(family, req.model, req.effort, req.system, req.user, req.schema, req.rules_hash)
            hit, problem = self._cache.lookup(key, req.schema)
            if hit is not None:  # "replay of <model>": what answered when it was recorded, and that this is a replay
                shown = f"replay of {hit.model_used}" if hit.model_used else "replay"
                return replace(hit.to_result(self.name), model_used=shown)
            if problem:
                problems.append(problem)
        why = f": {problems[0]}" if problems else ""
        return failed(
            self.name,
            "replay_miss",
            f"replay miss: no usable recorded answer for bot {req.bot!r} on {req.model} (key {key[:12]}){why}; "
            "record one with a real run, or re-record after a prompt change",
        )
