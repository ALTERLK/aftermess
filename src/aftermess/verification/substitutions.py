"""Resolve common patch targets without importing the project or its devices."""

import ast


def check(name, protected):
    # Replacing a containing module or class would also replace the changed definition.
    if name and any(p == name or p.startswith(name + ".") for p in protected):
        raise ValueError(f"替身会覆盖被改实现 {name}")


def _literal(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return ""


class _Patches(ast.NodeVisitor):
    def __init__(self, protected):
        self.protected = protected
        self.aliases = {}
        self.imported = set()
        self.names = set()

    def record(self, name):
        if name:
            check(name, self.protected)
            self.names.add(name)

    def resolve(self, expr):
        if isinstance(expr, ast.Name):
            return self.aliases.get(expr.id, expr.id)
        if isinstance(expr, ast.Attribute):
            return self.resolve(expr.value) + "." + expr.attr
        if isinstance(expr, ast.Call):
            if self.resolve(expr.func) in {"importlib.import_module", "__import__"} and expr.args:
                return _literal(expr.args[0])
            return self.resolve(expr.func)
        if isinstance(expr, ast.Subscript) and self.resolve(expr.value) == "sys.modules":
            return _literal(expr.slice)
        return _literal(expr)

    def visit_Import(self, node):
        for entry in node.names:
            self.imported.add(entry.asname or entry.name.split(".")[0])
            if entry.asname:
                self.aliases[entry.asname] = entry.name

    def visit_ImportFrom(self, node):
        for entry in node.names:
            self.imported.add(entry.asname or entry.name)
            self.aliases[entry.asname or entry.name] = ".".join(
                filter(None, (node.module, entry.name))
            )

    def visit_Assign(self, node):
        for target in node.targets:
            if isinstance(target, ast.Name):
                if target.id in self.imported:
                    check(self.resolve(target), self.protected)
                self.aliases[target.id] = self.resolve(node.value)
            elif isinstance(target, ast.Attribute):
                name = self.resolve(target)
                check(name, self.protected)
                if isinstance(node.value, ast.Lambda) or (
                    isinstance(node.value, ast.Call)
                    and self.resolve(node.value.func).endswith("Mock")
                ):
                    self.record(name)
            elif isinstance(target, ast.Subscript) and self.resolve(target.value) == "sys.modules":
                self.record(_literal(target.slice))
        self.generic_visit(node)

    def visit_Call(self, node):
        name = self.resolve(node.func)
        if name in {"exec", "eval", "sys.settrace", "sys.setprofile", "os.system"}:
            raise ValueError("不允许动态执行或修改观测")
        args = node.args
        kwargs = {item.arg: item.value for item in node.keywords}
        first = args[0] if args else kwargs.get("target")
        owner = self.resolve(first)
        if name.endswith("patch.object") or name.rsplit(".", 1)[-1] in {"setattr", "delattr"}:
            if _literal(first) and not name.endswith("patch.object"):
                self.record(owner)
            else:
                field = args[1] if len(args) > 1 else kwargs.get("attribute", kwargs.get("name"))
                if attr := self.resolve(field):
                    self.record(owner + "." + attr)
        elif name.endswith("patch.multiple"):
            for attr in kwargs:
                if attr:
                    self.record(owner + "." + attr)
        elif name.rsplit(".", 1)[-1] == "patch":
            self.record(owner)
        elif name.endswith(".setitem") and owner == "sys.modules" and len(args) > 1:
            self.record(self.resolve(args[1]))
        elif name.endswith("patch.dict") and owner == "sys.modules":
            if len(args) > 1 and isinstance(args[1], ast.Dict):
                for key in args[1].keys:
                    self.record(self.resolve(key))
            for key in kwargs.keys() - {"clear"}:
                self.record(key)
        self.generic_visit(node)


def validate(tree, declared, protected):
    if not isinstance(declared, list) or not all(
        isinstance(name, str) and all(p.isidentifier() for p in name.split("."))
        for name in declared
    ):
        raise ValueError("无效的替身声明")
    patches = _Patches(protected)
    patches.visit(tree)
    for name in declared:
        patches.record(name)
    return tuple(sorted(patches.names))
