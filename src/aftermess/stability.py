"""Compare the repeat runs within each revision before comparing across revisions."""

import math


def _same(a, b):
    return type(a) is type(b) and (
        a == b or isinstance(a, float) and math.isnan(a) and math.isnan(b)
    )


def _paths(a, b, path=()):
    """Only align list items when positions are reproducible."""
    if isinstance(a, dict) and isinstance(b, dict):
        for key in a.keys() | b.keys():
            if key in a and key in b:
                yield from _paths(a[key], b[key], (*path, key))
            else:
                yield (*path, key)
    elif isinstance(a, (list, tuple)) and type(a) is type(b) and len(a) == len(b):
        for i, (left, right) in enumerate(zip(a, b, strict=True)):
            yield from _paths(left, right, (*path, i))
    elif not _same(a, b):
        yield path


def _prune(obj, paths, path=()):
    if isinstance(obj, dict):
        return {k: _prune(v, paths, (*path, k)) for k, v in obj.items() if (*path, k) not in paths}
    if isinstance(obj, (list, tuple)):
        return type(obj)(
            _prune(v, paths, (*path, i)) for i, v in enumerate(obj) if (*path, i) not in paths
        )
    return obj


def _has_value(data):
    if isinstance(data, (dict, list, tuple)):
        return any(_has_value(v) for v in (data.values() if isinstance(data, dict) else data))
    return True


def shared_mask(left, right):
    """Mask the union of noisy fields on both sides. Don't turn pure noise into data."""
    paths = set(_paths(*left)) | set(_paths(*right))
    if () in paths or not paths:
        return None
    paths = {p for p in paths if not any(p[:i] in paths for i in range(1, len(p)))}
    a, b = (_prune(side[0], paths) for side in (left, right))
    if not _has_value(a) and not _has_value(b):
        return None
    return a, b, tuple(sorted(paths, key=repr))


def location(path):
    return "$" + "".join(f"[{p}]" if isinstance(p, int) else f".{p}" for p in path)
