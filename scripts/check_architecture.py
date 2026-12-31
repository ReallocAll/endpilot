"""Offline checks for a Python package. Run from the repository root."""
import ast
from graphlib import CycleError, TopologicalSorter
from importlib.util import resolve_name
import json
from pathlib import Path
import sys


def imports(node, package):
    if isinstance(node, ast.Import):
        yield from (item.name for item in node.names)
    elif isinstance(node, ast.ImportFrom):
        base = resolve_name("." * node.level + (node.module or ""), package)
        for item in node.names:
            if node.module:
                yield base
            yield base + "." + item.name
    elif isinstance(node, ast.If) and ast.unparse(node.test) in ("TYPE_CHECKING", "typing.TYPE_CHECKING"):
        for child in node.orelse:
            yield from imports(child, package)
    else:
        for child in ast.iter_child_nodes(node):
            yield from imports(child, package)


def lengths(tree, prefix=""):
    for node in ast.iter_child_nodes(tree):
        name = prefix
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            name += "." + node.name
            if not isinstance(node, ast.ClassDef):
                yield name, node.end_lineno - node.lineno + 1
        yield from lengths(node, name)


def ownership(node):
    if isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
        node = node.value
        if isinstance(node, ast.Attribute):
            return node.attr
    if isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
        return node.attr
    if isinstance(node, ast.Call):
        if (isinstance(node.func, ast.Attribute) and node.func.attr in {"clear", "pop", "update", "setdefault", "popitem"}
                and isinstance(node.func.value, ast.Attribute)):
            return node.func.value.attr
        if any(arg.arg == "_input_owner" for arg in node.keywords):
            return "_input_owner="
        if isinstance(node.func, ast.Attribute):
            return node.func.attr + "()"


def check(root, policy):
    modules = {}
    for path in root.rglob("*.py"):
        if path.is_relative_to(root / "data") and root.name == "endpilot":
            continue
        module = path.relative_to(root.parent).with_suffix("").parts
        name = ".".join(module).removesuffix(".__init__")
        modules[name] = path
    if root.name not in modules:
        raise ValueError(f"Missing package {root}")
    graph, sizes, errors = {}, {}, []
    allowed = None
    if "external_modules" in policy:
        allowed = sys.stdlib_module_names.union({root.name}, policy["external_modules"])
    controls = 0
    for name, path in sorted(modules.items()):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        size = len(source.splitlines())
        if size > 1000:
            sizes[path.as_posix()] = size
        for suffix, length in lengths(tree):
            if length > 200:
                sizes[name + suffix] = length

        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        deps = set(imports(tree, package))
        graph[name] = deps.intersection(modules) - {name}
        if allowed is not None:
            external = {dep.partition(".")[0] for dep in deps}
            errors.extend(f"{path}: unexpected external module {module}" for module in external - allowed)
        for dep in deps:
            for prefix in policy.get("forbidden", ()):
                if (dep + ".").startswith(prefix):
                    errors.append(f"{path}: forbidden dependency {dep}")
        for node in ast.walk(tree):
            controls += isinstance(node, (ast.If, ast.For, ast.While, ast.IfExp, ast.BoolOp, ast.ExceptHandler))
            key = ownership(node)
            if key in policy["owners"] and name not in policy["owners"][key]:
                errors.append(f"{path}:{node.lineno}: {key} belongs to {policy['owners'][key]}")

    try:
        TopologicalSorter(graph).prepare()
    except CycleError as error:
        errors.append("import cycle: " + " -> ".join(error.args[1]))
    for key, size in sizes.items():
        if size > policy["exceptions"].get(key, 0):
            errors.append(f"{key}: {size} lines exceeds the limit or grows an existing exception")
    totals = {"import edges": sum(map(len, graph.values())), "branch nodes": controls}
    for metric, value in totals.items():
        delta = value - policy["reference"].get(metric, value)
        print(f"{metric}: {value} ({delta:+d})")
        if delta > 0:
            print(f"::warning::{metric} increased by {delta} from the reference. Review the changed paths.")
    return sizes, errors


if __name__ == "__main__":
    rules = json.loads(Path("tests/architecture.json").read_text())
    _, violations = check(Path(sys.argv[1]), rules)
    if violations:
        sys.exit("\n".join(sorted(set(violations))))
