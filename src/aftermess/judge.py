"""Interface for scoring review cards against annotated cases."""

from .schema import Card, Label, Score


def score(cards: list[Card], gold: list[Label]) -> Score:
    """Return the per-case score for the selected cards and reference labels.

    Pass verified verdicts as gold, excluding blind predictions.
    Example call with an empty selection: score([], gold).
    """
    raise NotImplementedError("这一步由 Everett 来写")
