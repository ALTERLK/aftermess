import pytest

from aftermess.compare import compare
from aftermess.judge import score
from aftermess.normalize import normalize
from aftermess.schema import Pair, Plan, Probe


def test_review_interfaces_are_explicit_placeholders():
    pair = Pair("sample", [], [], True, "unchanged", False, "", "")
    probe = Probe(Plan(target="t1"), [], {})
    with pytest.raises(NotImplementedError, match="Everett"):
        normalize(pair, None)
    with pytest.raises(NotImplementedError, match="Everett"):
        compare(None, probe, pair)
    with pytest.raises(NotImplementedError, match="Everett"):
        score([], [])
