"""Reference Python implementation for the demo-units target (length units).

The harness ports THIS to Go (internal/domain/quantity). Kept tiny on purpose:
it exists so the demo exercises the full plan->write->verify path against a real
Python source of truth, the same shape as the sddc-cli target at miniature scale.
"""
from __future__ import annotations

# Metres per unit.
_FACTORS = {"m": 1.0, "km": 1000.0, "cm": 0.01, "mm": 0.001}


def convert(value: float, src: str, dst: str) -> float:
    """Convert ``value`` from unit ``src`` to unit ``dst``."""
    if src not in _FACTORS:
        raise ValueError(f"unknown unit: {src}")
    if dst not in _FACTORS:
        raise ValueError(f"unknown unit: {dst}")
    return value * _FACTORS[src] / _FACTORS[dst]
