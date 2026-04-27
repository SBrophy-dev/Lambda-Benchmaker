"""Static analysis of Lambda source files to determine compatible Python runtimes."""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass, field
from pathlib import Path

SUPPORTED_RUNTIMES = ["python3.9", "python3.10", "python3.11", "python3.12"]

# stdlib module names — everything else is treated as third-party
_STDLIB_NAMES: set[str] = set(sys.stdlib_module_names)  # type: ignore[attr-defined]


@dataclass
class AnalysisResult:
    compatible_runtimes: list[str]
    excluded_runtimes: dict[str, str]  # runtime -> reason
    third_party_imports: list[str]
    handler_found: bool
    warnings: list[str] = field(default_factory=list)


def analyse(source_path: Path) -> AnalysisResult:
    source = source_path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(source, filename=str(source_path))
    except SyntaxError as exc:
        # Even a SyntaxError tells us about minimum version requirements
        raise ValueError(f"Cannot parse {source_path.name}: {exc}") from exc

    third_party = _find_third_party_imports(tree)
    handler_found = _has_handler(tree)
    min_version = _detect_min_python_version(tree)
    excluded: dict[str, str] = {}

    for runtime in SUPPORTED_RUNTIMES:
        version_tuple = _runtime_to_tuple(runtime)
        if version_tuple < min_version:
            excluded[runtime] = (
                f"source requires Python {'.'.join(map(str, min_version))}+"
            )

    compatible = [r for r in SUPPORTED_RUNTIMES if r not in excluded]

    warnings: list[str] = []
    if not handler_found:
        warnings.append(
            "No Lambda handler function detected (expected `def handler(event, context)` "
            "or similar). Deployment may still succeed if the handler is defined dynamically."
        )
    if third_party:
        warnings.append(
            f"Third-party imports detected: {', '.join(sorted(third_party))}. "
            "These will NOT be packaged automatically — ensure they are available in the "
            "Lambda execution environment (e.g. via a layer) or the invocations will fail."
        )

    return AnalysisResult(
        compatible_runtimes=compatible,
        excluded_runtimes={k: v for k, v in excluded.items() if v},
        third_party_imports=sorted(third_party),
        handler_found=handler_found,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _runtime_to_tuple(runtime: str) -> tuple[int, ...]:
    """'python3.11' -> (3, 11)"""
    version_part = runtime.replace("python", "")
    return tuple(int(x) for x in version_part.split("."))


def _find_third_party_imports(tree: ast.AST) -> set[str]:
    third_party: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root not in _STDLIB_NAMES:
                    third_party.add(root)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                root = node.module.split(".")[0]
                if root and root not in _STDLIB_NAMES:
                    third_party.add(root)
    return third_party


def _has_handler(tree: ast.AST) -> bool:
    """Return True if any function with two parameters named event/context exists."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        args = node.args
        all_args = [a.arg for a in args.args]
        if len(all_args) >= 2:
            return True
    return False


def _detect_min_python_version(tree: ast.AST) -> tuple[int, ...]:
    """Walk the AST and return the minimum Python version the source requires."""
    min_ver = (3, 9)

    for node in ast.walk(tree):
        # match/case — Python 3.10+
        if isinstance(node, ast.Match):
            min_ver = max(min_ver, (3, 10))

        # Walrus operator (:=) — Python 3.8+
        if isinstance(node, ast.NamedExpr):
            min_ver = max(min_ver, (3, 8))

        # Exception groups (ExceptionGroup / except*) — Python 3.11+
        if isinstance(node, ast.TryStar):  # type: ignore[attr-defined]
            min_ver = max(min_ver, (3, 11))

        # f-string = (self-documenting expressions) are 3.8+ — already baseline

        # ParamSpec / TypeVarTuple in type annotations — 3.10+
        if isinstance(node, ast.Subscript):
            if isinstance(node.value, ast.Name) and node.value.id in (
                "ParamSpec",
                "TypeVarTuple",
            ):
                min_ver = max(min_ver, (3, 10))

    return min_ver
