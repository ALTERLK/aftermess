"""Build a data-only catalog of real constructors and imported service boundaries."""

import ast
from collections import defaultdict
from pathlib import PurePosixPath

from . import environment
from .schema import Resource, Service

# Only recognizable imported service protocols may be replaced.
_NETWORK = {
    "urllib.request.urlopen",
    "requests.request",
    "requests.get",
    "requests.post",
    "httpx.request",
    "httpx.get",
    "httpx.post",
}
_CLOCK = {"time.time", "time.sleep", "time.monotonic", "time.perf_counter"}


def _imports(tree):
    names = {}
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and not n.level and n.module:
            for alias in n.names:
                names[alias.asname or alias.name] = n.module + "." + alias.name
        if isinstance(n, ast.Import):
            for alias in n.names:
                names[alias.asname or alias.name.split(".")[0]] = (
                    alias.name if alias.asname else alias.name.split(".")[0]
                )
    return names


def _service_names(tree, local):
    imports = _imports(tree)
    calls = [ast.unparse(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)]
    methods = {f.rsplit(".", 1)[-1] for f in calls}
    methods.update(
        n.args[1].value
        for n in ast.walk(tree)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Name)
        and n.func.id == "getattr"
        and len(n.args) > 1
        and isinstance(n.args[1], ast.Constant)
        and isinstance(n.args[1].value, str)
    )
    for f in calls:
        first, _, tail = f.partition(".")
        if first not in imports:
            continue
        path = imports[first] + ("." + tail if tail else "")
        module, _, leaf = path.rpartition(".")
        if not module or module.split(".")[0] in local or not leaf.isidentifier():
            continue
        if path in _NETWORK:
            yield Service(path, "network")
        elif path in _CLOCK:
            yield Service(path, "clock")
        elif (
            leaf[0].isupper()
            and any(x.endswith(".chat.completions.create") for x in calls)
            and ("client" in leaf.lower() or leaf.lower().endswith("ai"))
        ):
            yield Service(path, "chat")
        elif (
            leaf[0].isupper()
            and "encode" in methods
            and (
                {"get_embedding_dimension", "get_sentence_embedding_dimension"} & methods
                or "embed" in leaf.lower()
            )
            and any(token in leaf.lower() for token in ("model", "encoder", "transformer", "embed"))
        ):
            yield Service(path, "vectors")


def _classes(files):
    for file, tree in files.items():
        path = PurePosixPath(file)
        if not all(p.isidentifier() for p in path.with_suffix("").parts):
            continue
        for node in tree.body:
            if not isinstance(node, ast.ClassDef) or node.name.startswith("_"):
                continue
            members = {
                fn.name: ast.unparse(fn.args)
                for fn in node.body
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                and (not fn.name.startswith("_") or fn.name == "__init__")
            }
            fields = {
                f.target.id: ast.unparse(f.annotation)
                for f in node.body
                if isinstance(f, ast.AnnAssign)
                and isinstance(f.target, ast.Name)
                and not f.target.id.startswith("_")
            }
            constructor = members.pop("__init__", ", ".join(f"{k}: {v}" for k, v in fields.items()))
            # Only explicitly external, constructor-injected callback maps qualify.
            external = tuple(
                a.arg
                for fn in node.body
                if isinstance(fn, ast.FunctionDef) and fn.name == "__init__"
                for a in (*fn.args.args, *fn.args.kwonlyargs)
                if a.arg.startswith(("external_", "remote_"))
                and a.annotation
                and any(
                    isinstance(n, ast.Subscript)
                    and ast.unparse(n.value).split(".")[-1]
                    in {"dict", "Dict", "Mapping", "MutableMapping"}
                    for n in ast.walk(a.annotation)
                )
            )
            yield (file, node.name), (constructor, members, external)


def actions(files):
    """Expose names and fields from literal function schemas, without code or example data."""
    result = {}
    for tree in files.values():
        for node in ast.walk(tree):
            if not isinstance(node, ast.Dict):
                continue
            fields = {
                k.value: v
                for k, v in zip(node.keys, node.values, strict=True)
                if isinstance(k, ast.Constant) and isinstance(k.value, str)
            }
            name = fields.get("name")
            signature = fields.get("parameters")
            if (
                not isinstance(name, ast.Constant)
                or not isinstance(name.value, str)
                or not isinstance(signature, ast.Dict)
            ):
                continue
            props = next(
                (
                    v
                    for k, v in zip(signature.keys, signature.values, strict=True)
                    if isinstance(k, ast.Constant) and k.value == "properties"
                ),
                None,
            )
            if isinstance(props, ast.Dict):
                result[name.value] = tuple(
                    k.value
                    for k in props.keys
                    if isinstance(k, ast.Constant) and isinstance(k.value, str)
                )
    return result


def catalog(previous, current):
    old, new = dict(_classes(previous)), dict(_classes(current))
    counts = defaultdict(int)
    for _, name in new:
        counts[name] += 1
    resources = []
    for file, name in sorted(new.keys() & old.keys()):
        init, methods, external = new[file, name]
        ident = name if counts[name] == 1 else f"{file}:{name}"
        resources.append(
            Resource(
                ident,
                file,
                name,
                init,
                {k: v for k, v in methods.items() if k in old[file, name][1]},
                tuple(p for p in external if p in old[file, name][2]),
            )
        )
    files = previous.keys() | current.keys()
    # Both the repository root and its source directory are on the import path.
    local = {
        path.split("/")[0].removesuffix(".py")
        for f in files
        for path in (f, f.removeprefix("src/"))
    }
    services = set()
    variables = set()
    for tree in dict.fromkeys([*previous.values(), *current.values()]):
        services.update(_service_names(tree, local))
        variables.update(environment.reads(tree))
    return tuple(resources), tuple(sorted(services, key=lambda x: x.id)), tuple(sorted(variables))


def describe(ctx, functions):
    """Prefer types named in the current batch and follow their constructor dependencies."""
    files = {(f.new or f.old).file for f in functions}
    sample = "\n".join(
        (f.new or f.old).source + str([s.expression for s in (*f.tests, *f.call_sites)][:8])
        for f in functions
    )
    types = []
    for _ in range(3):
        related = [item for item in ctx.resources if item.name in sample and item not in types]
        if not related:
            break
        types += related
        sample += " ".join(t.constructor for t in related)
    types.extend(i for i in ctx.resources if i.file in files and i not in types)
    return {
        "classes": {
            item.id: {
                "constructor": item.constructor[:400],
                "methods": {n: s[:175] for n, s in list(item.methods.items())[:20]},
            }
            for item in types[:22]
        },
        "services": {s.id: s.kind for s in ctx.services},
        "env_names": list(ctx.variables[:80]),
        "actions": dict(list(ctx.actions.items())[:24]),
        "external_mappings": {
            item.id: item.external_mappings for item in types[:22] if item.external_mappings
        },
    }
