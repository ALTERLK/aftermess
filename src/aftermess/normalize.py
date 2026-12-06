"""Interface for output normalization."""

from .schema import Claim, Pair


def normalize(
    pair: Pair, claim: Claim | None, *, announced_fields: tuple[str, ...] = ()
) -> Pair | None:
    """Return comparable observations or None when the pair cannot be used.

    Inputs are the original runs, an optional claim and declared new fields.
    Windows output uses CRLF (\\r\\n). Differences in line endings are noise.
    Ordinary usage can have no claim, for example normalize(pair, None).
    """
    raise NotImplementedError("这一步由 Everett 来写")
