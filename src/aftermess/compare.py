"""Interface for checking the contents of an observation pair."""

from .schema import Claim, Finding, Pair, Probe


def compare(claim: Claim | None, probe: Probe, pair: Pair) -> Finding | None:
    """Return one finding with its supporting input and outputs, or None.

    Supply a concrete probe, its normalized pair and the relevant claim.
    For ordinary usage without an explicit claim, call compare(None, probe, pair).
    """
    raise NotImplementedError("这一步由 Everett 来写")
