"""Meter only actual requests. Reserve estimated input and maximum output before each try."""

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .. import budget, model


class Limit(budget.Exhausted):
    """An additional response would exceed the case allowance."""


def _rates():
    """Development estimates in dollars per million input, cached input and output units."""
    hour = (datetime.now(UTC) + timedelta(hours=8)).hour
    return (1.6, 0.032, 6.4) if 9 <= hour < 12 or 14 <= hour < 18 else (0.8, 0.016, 3.2)


class Requests:
    def __init__(self, deadline: float, provider: model.Provider | None, cache_dir: Path):
        self.deadline = deadline
        self.provider = provider
        self.cache_dir = cache_dir
        self.log = []
        self.hits = 0
        self.spent = 0.0

    def _attempt(self, endpoint, key, body, *, deadline):
        if not budget.remaining(deadline):
            raise budget.Exhausted
        rates = _rates()
        # Upper estimate for byte-based tokenization, including chat framing.
        size = len(json.dumps(body["messages"], ensure_ascii=False).encode()) + 512
        reserve = (size * rates[0] + body["max_tokens"] * rates[2]) / 1_000_000
        if self.spent + reserve > 0.50:
            raise Limit
        self.spent += reserve
        entry = {"stage": self.stage, "rates": rates, "reserved_usd": reserve}
        self.log.append(entry)
        if self.provider is None:
            raw = model._post(endpoint, key, body, deadline=deadline)
        else:
            try:
                raw = self.provider(endpoint, key, body)
            except model.CacheMiss:
                self.log.pop()
                self.spent -= reserve
                raise
        usage = raw.get("usage") or {}
        inputs = usage.get("prompt_tokens")
        outputs = usage.get("completion_tokens")
        details = usage.get("prompt_tokens_details") or {}
        cached = usage.get("prompt_cache_hit_tokens", details.get("cached_tokens", 0))
        if all(type(n) is int and n >= 0 for n in (inputs, outputs, cached)) and cached <= inputs:
            actual = (
                (inputs - cached) * rates[0] + cached * rates[1] + outputs * rates[2]
            ) / 1_000_000
            self.spent += actual - reserve
            entry.update(
                input_tokens=inputs, cached_tokens=cached, output_tokens=outputs, usd=actual
            )
            del entry["reserved_usd"]
        return raw

    def ask(self, stage, payload, limit=4096):
        if not budget.remaining(self.deadline):
            raise budget.Exhausted
        self.stage = stage
        count = len(self.log)

        def send(endpoint, key, body):
            if self.provider is not None:
                return self._attempt(endpoint, key, body, deadline=self.deadline)
            return model._send(endpoint, key, body, deadline=self.deadline, transport=self._attempt)

        answer = model.request_json(
            model.prompt("tests_" + stage),
            payload,
            provider=send,
            cache_dir=self.cache_dir,
            max_tokens=limit,
        )
        self.hits += len(self.log) == count
        return answer

    def summary(self):
        received = sum(r.get("input_tokens", 0) for r in self.log)
        emitted = sum(r.get("output_tokens", 0) for r in self.log)
        return {
            "calls": len(self.log),
            "cache_hits": self.hits,
            "tokens": received + emitted,
            "input_tokens": received,
            "output_tokens": emitted,
            "estimated_usd": round(math.fsum(r.get("usd", 0) for r in self.log), 10),
            "unconfirmed_usd": round(math.fsum(r.get("reserved_usd", 0) for r in self.log), 10),
            "requests": self.log,
        }
