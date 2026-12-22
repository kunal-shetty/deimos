"""
What model calls cost, and spending limits.

Every client records each call on the shared METER: the main model, the fast
model used for side jobs, and sub-agents. While a task is running, clients
call METER.check() before each request, so no new request starts once a limit
is reached. A request already under way is never cut off, so the final cost
can pass the limit by the calls that were in flight.

Limits are US dollars, set in settings ("budget": {"task": 0.5, "session": 5}),
with --budget, or with /budget. A project's settings can lower your limits but
not raise them, and prices are only read from your own settings, so opening
someone else's repository can't make Deimos spend more than you allowed.

Costs are estimates from list prices, except on OpenRouter, which reports the
cost of each request.
"""

from __future__ import annotations

import math
import re
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field

SCOPES = ("task", "session")
WARN_AT = 0.8


class BudgetExceeded(Exception):
    """A spending limit was reached, or can't be enforced. Raised before a request is sent."""


@dataclass(frozen=True)
class Price:
    """US dollars per million tokens."""
    input: float
    output: float
    cached: float | None = None       # cache reads; None -> same as input
    cache_write: float | None = None  # None -> same as input
    long_over: int | None = None      # prompts above this many tokens use `long`
    long: "Price | None" = None

    def cost(self, input: int, output: int, cached: int = 0, cache_write: int = 0) -> float:
        if self.long and self.long_over and input + cached + cache_write > self.long_over:
            return self.long.cost(input, output, cached, cache_write)
        cached_rate = self.input if self.cached is None else self.cached
        write_rate = self.input if self.cache_write is None else self.cache_write
        return (input * self.input + output * self.output
                + cached * cached_rate + cache_write * write_rate) / 1_000_000


def _claude(input, output, cached):
    return Price(input, output, cached, input * 1.25)  # 5-minute cache writes


# List prices checked 2026-12-22. Override or add models with "budget": {"prices": ...}.
PRICES: dict[str, dict[str, Price]] = {
    # https://platform.claude.com/docs/en/about-claude/pricing
    "anthropic": {
        "claude-fable-5-2": _claude(8, 40, 0.20),
        "claude-fable-5-1": _claude(10, 50, 0.25),
        "claude-fable-5": _claude(10, 50, 1),
        "claude-opus-5-6": _claude(4, 20, 0.20),
        "claude-opus-5-5": _claude(4, 20, 0.20),
        "claude-opus-5": _claude(5, 25, 0.50),
        "claude-opus-4-8": _claude(5, 25, 0.50),
        "claude-opus-4-7": _claude(5, 25, 0.50),
        "claude-opus-4-6": _claude(5, 25, 0.50),
        "claude-opus-4-5": _claude(5, 25, 0.50),
        "claude-sonnet-5-6": _claude(2, 10, 0.10),
        "claude-sonnet-5-5": _claude(2, 10, 0.10),
        "claude-sonnet-5": _claude(2, 10, 0.20),
        "claude-sonnet-4-6": _claude(3, 15, 0.30),
        "claude-haiku-5-5": Price(0.10, 0.50, 0.01, 0.125, 100_000, _claude(0.50, 2.50, 0.05)),
        "claude-haiku-4-5": _claude(1, 5, 0.10),
    },
    # https://developers.openai.com/api/docs/pricing (standard tier)
    "openai": {
        "gpt-5.6-sol": Price(5, 30, 0.50, None, 272_000, Price(10, 45, 1)),
        "gpt-5.6-terra": Price(2, 12, 0.20, None, 272_000, Price(4, 18, 0.40)),
        "gpt-5.6-luna": Price(0.20, 1.20, 0.02, None, 272_000, Price(0.40, 1.80, 0.04)),
        "gpt-5.5": Price(5, 30, 0.50, None, 272_000, Price(10, 45, 1)),
        "gpt-5.4": Price(2.50, 15, 0.25, None, 272_000, Price(5, 22.50, 0.50)),
        "gpt-5.4-mini": Price(0.75, 4.50, 0.075),
        "gpt-5.4-nano": Price(0.20, 1.25, 0.02),
        "gpt-5.2": Price(1.75, 14, 0.175),
        "gpt-5.1": Price(1.25, 10, 0.125),
    },
    # https://console.groq.com/docs/models; cached input is half price on the gpt-oss models
    "groq": {
        "openai/gpt-oss-120b": Price(0.33, 0.71, 0.165),
        "openai/gpt-oss-20b": Price(0.17, 0.36, 0.085),
        "qwen/qwen3.8-27b": Price(0.80, 4),
    },
}
REPORTS_COST = ("openrouter",)  # the response says what the request cost
_DATE = re.compile(r"-(\d{8}|\d{4}-\d{2}-\d{2})$")  # claude-haiku-4-5-20251001 -> claude-haiku-4-5


def parse_usd(value) -> float:
    """A limit in dollars from user input or settings. Raises ValueError unless it's above zero."""
    if isinstance(value, bool):
        raise ValueError("a budget must be an amount in dollars, e.g. 0.50")
    try:
        amount = float(str(value).strip().lstrip("$"))
    except ValueError:
        raise ValueError(f"{value!r} isn't an amount in dollars, e.g. 0.50") from None
    if not math.isfinite(amount) or amount <= 0:
        raise ValueError("a budget must be more than $0")
    return amount


def format_usd(amount: float) -> str:
    if amount <= 0:
        return "$0.00"
    if amount < 0.0001:
        return "<$0.0001"
    return f"${amount:.4f}" if amount < 0.01 else f"${amount:,.2f}"


def _budget_layers() -> tuple[dict, dict]:
    from settings import load_layers
    user, project, _ = load_layers()
    blocks = [layer.get("budget") for layer in (user, project)]
    return tuple(b if isinstance(b, dict) else {} for b in blocks)


def configured_limits() -> dict[str, float | None]:
    """Limits from settings: the lower of the user's and the project's."""
    limits = {}
    for scope in SCOPES:
        amounts = []
        for layer in _budget_layers():
            if layer.get(scope) is not None:
                try:
                    amounts.append(parse_usd(layer[scope]))
                except ValueError as e:
                    raise BudgetExceeded(f"budget.{scope} in settings.json is invalid: {e}") from None
        limits[scope] = min(amounts, default=None)
    return limits


def price_for(provider: str, model: str) -> Price | None:
    names = (model, _DATE.sub("", model or ""))
    custom = _budget_layers()[0].get("prices")
    for name in names:
        entry = custom.get(name) if isinstance(custom, dict) else None
        if isinstance(entry, dict):
            try:
                return Price(*(float(entry[k]) for k in ("input", "output")),
                             *(None if entry.get(k) is None else float(entry[k]) for k in ("cached", "cache_write")))
            except (KeyError, TypeError, ValueError):
                raise BudgetExceeded(f'budget.prices for {name} needs numbers for "input" and "output" '
                                     "(US dollars per million tokens)") from None
    table = PRICES.get(provider, {})
    return next((table[n] for n in names if n in table), None)


@dataclass
class Usage:
    calls: int = 0
    unpriced: int = 0  # calls whose cost isn't known
    input_tokens: int = 0
    output_tokens: int = 0
    cost: float = 0.0


@dataclass
class Totals:
    models: dict[str, Usage] = field(default_factory=dict)
    warned: bool = False

    @property
    def cost(self) -> float:
        return sum(u.cost for u in self.models.values())

    @property
    def unpriced(self) -> int:
        return sum(u.unpriced for u in self.models.values())

    @property
    def calls(self) -> int:
        return sum(u.calls for u in self.models.values())

    def describe(self) -> str:
        """The cost so far; a trailing + means some calls had no known price."""
        if self.calls and self.unpriced == self.calls:
            return "cost unknown"
        return format_usd(self.cost) + ("+" if self.unpriced else "")


class CostMeter:
    def __init__(self):
        self._lock = threading.RLock()
        self.session = Totals()
        self.task_totals = Totals()
        self._overrides: dict[str, float | None] = {}
        self._limits: dict[str, float | None] = dict.fromkeys(SCOPES)
        self._depth = 0

    # ── Limits ───────────────────────────────────────────────────────────────

    def set_limit(self, scope: str, amount: float | None):
        """Set a limit for this session, replacing the one from settings. None means no limit."""
        with self._lock:
            self._overrides[scope] = amount
            self._limits[scope] = amount
            self._totals(scope).warned = False

    def override(self, scope: str) -> float | None:
        return self._overrides.get(scope)

    def limits(self) -> dict[str, float | None]:
        return {**configured_limits(), **self._overrides}

    def _totals(self, scope: str) -> Totals:
        return self.task_totals if scope == "task" else self.session

    @contextmanager
    def task(self):
        """
        One user request: its own total, with limits enforced. Limits are read
        once at the start, so nothing the agent does to the settings files can
        change them while it runs. Nested tasks are part of the outer one.
        """
        with self._lock:
            if self._depth == 0:
                self._limits = self.limits()
                self.task_totals = Totals()
            self._depth += 1
        try:
            yield self
        finally:
            with self._lock:
                self._depth -= 1

    # ── Called by the clients ────────────────────────────────────────────────

    def check(self, provider: str, model: str):
        """Raise BudgetExceeded if a running task may not send another request."""
        with self._lock:
            if not self._depth or not any(self._limits.values()):
                return
            for scope, limit in self._limits.items():
                totals = self._totals(scope)
                if limit and totals.cost >= limit:
                    raise BudgetExceeded(f"the {scope} budget of {format_usd(limit)} is used up "
                                         f"(spent {totals.describe()})")
            unknown = [m for scope, limit in self._limits.items() if limit
                       for m, u in self._totals(scope).models.items() if u.unpriced]
            if not unknown and provider not in REPORTS_COST and price_for(provider, model) is None:
                unknown = [model]
            if unknown:
                raise BudgetExceeded(
                    f"a budget is set, but the price of {unknown[0]} isn't known, so it can't be enforced. "
                    'Add the price under "budget": {"prices": ...} in ~/.deimos/settings.json, or turn the '
                    "budget off with /budget off")

    def record(self, provider: str, model: str, input: int = 0, output: int = 0, cached: int = 0,
               cache_write: int = 0, cost: float | None = None):
        """Add one call. `input` excludes cached and cache-write tokens; `cost` is the provider's own figure."""
        if cost is None:
            try:
                price = price_for(provider, model)
            except BudgetExceeded:
                price = None  # an invalid custom price: count the call as unpriced
            cost = price.cost(input, output, cached, cache_write) if price else None
        with self._lock:
            for totals in (self.session, *([self.task_totals] if self._depth else [])):
                usage = totals.models.setdefault(model, Usage())
                usage.calls += 1
                usage.input_tokens += input + cached + cache_write
                usage.output_tokens += output
                if cost is None:
                    usage.unpriced += 1
                else:
                    usage.cost += cost

    # ── Display ──────────────────────────────────────────────────────────────

    def warning(self) -> str | None:
        """A one-time note when a limit is nearly used up."""
        with self._lock:
            for scope, limit in self._limits.items():
                totals = self._totals(scope)
                if limit and not totals.warned and limit * WARN_AT <= totals.cost < limit:
                    totals.warned = True
                    return f"{totals.cost / limit:.0%} of the {scope} budget used ({self.progress(scope)})."
        return None

    def progress(self, scope: str) -> str:
        """'$0.12 of $0.50', or just '$0.12' without a limit."""
        with self._lock:
            limit = self._limits.get(scope)
            spent = self._totals(scope).describe()
            return f"{spent} of {format_usd(limit)}" if limit else spent

    def used(self, scope: str) -> float:
        """Fraction of the limit used; 0 without a limit."""
        limit = self._limits.get(scope)
        return self._totals(scope).cost / limit if limit else 0.0


METER = CostMeter()
