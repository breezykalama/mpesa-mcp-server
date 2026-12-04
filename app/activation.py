"""Governed payment execution availability (MVP activation E1).

``GOVERNED_EXECUTION_ENABLED`` (a strict ``true``/``false`` setting, default ``false``)
records an operator's intent to run governed payment execution. It never enables
anything by itself: nothing in the application reads it to build a payment path.

This release does not wire governed execution. The controlled execution handoff is not
built by the container, any route, MCP tool, script or scheduler; the execution worker
is inspection-only; the legacy approval route and MCP payment initiation are retired.
``GOVERNED_EXECUTION_AVAILABLE`` states that fact, and startup refuses
``GOVERNED_EXECUTION_ENABLED=true`` while it is false, rather than accept a false claim
that execution is ready.

The change that wires execution (activation E3) must set ``GOVERNED_EXECUTION_AVAILABLE``
to true together with its own runtime checks. A regression test fails if any
application code or script builds an execution component while it is false.
"""

from __future__ import annotations

from typing import Final

GOVERNED_EXECUTION_AVAILABLE: Final[bool] = False
"""Whether this release wires governed payment execution. Not configurable."""

ACTIVATION_FLAG_VALUES: Final[dict[str, bool]] = {"true": True, "false": False}


def parse_activation_flag(value: object) -> bool:
    """Parse ``GOVERNED_EXECUTION_ENABLED`` strictly; anything ambiguous is refused.

    Accepts a real ``bool`` (programmatic settings) or exactly ``true`` / ``false``
    (case-insensitive, no surrounding whitespace). Empty values, ``1``/``0``,
    ``yes``/``no``, ``on``/``off`` and everything else raise ``ValueError``, so startup
    fails closed instead of guessing.
    """

    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        parsed = ACTIVATION_FLAG_VALUES.get(value.lower()) if value == value.strip() else None
        if parsed is not None:
            return parsed
    raise ValueError("GOVERNED_EXECUTION_ENABLED must be exactly true or false")


__all__ = ["ACTIVATION_FLAG_VALUES", "GOVERNED_EXECUTION_AVAILABLE", "parse_activation_flag"]
