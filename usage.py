"""Token-usage and cost tracking for OpenAI calls.

Per-call usage is recorded against a category (``scoring`` / ``resume`` /
``cover_letter``) and aggregated for end-of-run reporting. Prices are loaded
from ``config.yaml`` so they can be tweaked without code changes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


# Defaults match the prices supplied for gpt-4o pricing scenario. Override
# anywhere via config.yaml -> pricing.
DEFAULT_INPUT_PRICE = 1.75  # USD per 1M uncached input tokens
DEFAULT_CACHED_INPUT_PRICE = 0.18  # USD per 1M cached input tokens
DEFAULT_OUTPUT_PRICE = 14.00  # USD per 1M output tokens


@dataclass
class Pricing:
    """Per-1M-token USD pricing."""

    input: float = DEFAULT_INPUT_PRICE
    cached_input: float = DEFAULT_CACHED_INPUT_PRICE
    output: float = DEFAULT_OUTPUT_PRICE

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "Pricing":
        data = data or {}
        return cls(
            input=float(data.get("input", DEFAULT_INPUT_PRICE)),
            cached_input=float(data.get("cached_input", DEFAULT_CACHED_INPUT_PRICE)),
            output=float(data.get("output", DEFAULT_OUTPUT_PRICE)),
        )


@dataclass
class CallUsage:
    """Token usage accumulator for one or many OpenAI calls in the same bucket."""

    calls: int = 0
    prompt_tokens: int = 0
    cached_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0  # only set when the model is a reasoning model

    @property
    def uncached_input_tokens(self) -> int:
        return max(self.prompt_tokens - self.cached_tokens, 0)

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def cost(self, pricing: Pricing) -> float:
        return (
            self.uncached_input_tokens * pricing.input / 1_000_000
            + self.cached_tokens * pricing.cached_input / 1_000_000
            + self.completion_tokens * pricing.output / 1_000_000
        )

    def add_response(self, response: Any) -> None:
        """Pull token counts off an OpenAI chat-completions response.

        Tolerant of older/newer SDK shapes - missing fields are treated as 0.
        """
        usage = getattr(response, "usage", None)
        if usage is None:
            return
        self.calls += 1
        self.prompt_tokens += int(getattr(usage, "prompt_tokens", 0) or 0)
        self.completion_tokens += int(getattr(usage, "completion_tokens", 0) or 0)

        prompt_details = getattr(usage, "prompt_tokens_details", None)
        if prompt_details is not None:
            self.cached_tokens += int(getattr(prompt_details, "cached_tokens", 0) or 0)

        completion_details = getattr(usage, "completion_tokens_details", None)
        if completion_details is not None:
            self.reasoning_tokens += int(getattr(completion_details, "reasoning_tokens", 0) or 0)


@dataclass
class UsageTracker:
    """Per-category usage tracker for a single run."""

    pricing: Pricing = field(default_factory=Pricing)
    by_category: dict[str, CallUsage] = field(default_factory=dict)

    def record(self, category: str, response: Any) -> None:
        bucket = self.by_category.setdefault(category, CallUsage())
        bucket.add_response(response)

    def total(self) -> CallUsage:
        total = CallUsage()
        for bucket in self.by_category.values():
            total.calls += bucket.calls
            total.prompt_tokens += bucket.prompt_tokens
            total.cached_tokens += bucket.cached_tokens
            total.completion_tokens += bucket.completion_tokens
            total.reasoning_tokens += bucket.reasoning_tokens
        return total

    def total_cost(self) -> float:
        return self.total().cost(self.pricing)

    def format_table(self) -> str:
        """Pretty-printed table for terminal output and the daily report."""
        rows: list[tuple[str, str, str, str, str, str, str]] = []
        header = ("Category", "Calls", "Input", "Cached", "Output", "Reasoning", "Cost (USD)")
        rows.append(header)

        # Stable category order; unknown buckets sort alphabetically at the end.
        priority = {"scoring": 0, "resume": 1, "cover_letter": 2}
        ordered = sorted(
            self.by_category.items(),
            key=lambda kv: (priority.get(kv[0], 99), kv[0]),
        )

        for name, bucket in ordered:
            rows.append((
                name,
                str(bucket.calls),
                f"{bucket.uncached_input_tokens:,}",
                f"{bucket.cached_tokens:,}",
                f"{bucket.completion_tokens:,}",
                f"{bucket.reasoning_tokens:,}",
                f"${bucket.cost(self.pricing):.4f}",
            ))

        total = self.total()
        rows.append((
            "TOTAL",
            str(total.calls),
            f"{total.uncached_input_tokens:,}",
            f"{total.cached_tokens:,}",
            f"{total.completion_tokens:,}",
            f"{total.reasoning_tokens:,}",
            f"${total.cost(self.pricing):.4f}",
        ))

        widths = [max(len(row[i]) for row in rows) for i in range(len(header))]
        sep = "  "

        def fmt(row: tuple[str, ...]) -> str:
            return sep.join(cell.rjust(widths[i]) if i > 0 else cell.ljust(widths[i])
                            for i, cell in enumerate(row))

        lines = [fmt(rows[0]), sep.join("-" * w for w in widths)]
        for r in rows[1:-1]:
            lines.append(fmt(r))
        lines.append(sep.join("-" * w for w in widths))
        lines.append(fmt(rows[-1]))

        price_note = (
            f"Prices per 1M tokens: input ${self.pricing.input:.2f} | "
            f"cached ${self.pricing.cached_input:.2f} | output ${self.pricing.output:.2f}"
        )
        return "\n".join(lines) + "\n\n" + price_note

    def to_markdown(self) -> str:
        """Markdown rendering for inclusion in daily_report.md."""
        lines: list[str] = []
        lines.append("| Category | Calls | Input | Cached | Output | Reasoning | Cost (USD) |")
        lines.append("| -------- | ----: | ----: | -----: | -----: | --------: | ---------: |")

        priority = {"scoring": 0, "resume": 1, "cover_letter": 2}
        ordered = sorted(
            self.by_category.items(),
            key=lambda kv: (priority.get(kv[0], 99), kv[0]),
        )
        for name, bucket in ordered:
            lines.append(
                f"| {name} | {bucket.calls} | {bucket.uncached_input_tokens:,} | "
                f"{bucket.cached_tokens:,} | {bucket.completion_tokens:,} | "
                f"{bucket.reasoning_tokens:,} | ${bucket.cost(self.pricing):.4f} |"
            )
        total = self.total()
        lines.append(
            f"| **TOTAL** | **{total.calls}** | **{total.uncached_input_tokens:,}** | "
            f"**{total.cached_tokens:,}** | **{total.completion_tokens:,}** | "
            f"**{total.reasoning_tokens:,}** | **${total.cost(self.pricing):.4f}** |"
        )
        lines.append("")
        lines.append(
            f"_Prices per 1M tokens: input ${self.pricing.input:.2f} \u00b7 "
            f"cached ${self.pricing.cached_input:.2f} \u00b7 "
            f"output ${self.pricing.output:.2f}_"
        )
        return "\n".join(lines)
