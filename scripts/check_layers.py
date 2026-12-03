#!/usr/bin/env python3
"""Step 4 read/write-layer gate — baseline mode.

Static (AST + comment-stripped text) checks for the architecture red lines:

  * read plane never uses ``immutable=1`` or ``pysqlcipher3``
  * read plane opens SQLite read-only (``mode=ro`` + ``query_only=ON``) and never writes
  * OCR hot path stays on Vision ``.accurate`` with ``["zh-Hans", "en-US"]`` (never ``.fast``)
  * ``POST /webhook/wechat`` authenticates before it enqueues
  * no long-lived daemon is started by this gate (imports are side-effect free)
  * no new circular imports among ``wechat_control/*.py`` (excluding ``if TYPE_CHECKING:``)
  * no new reverse dependencies on ``wechat_control.mcp_server`` from lower-layer modules

Legacy violations recorded in the baseline are WARN-only; new ones fail the gate.

Usage:
    python3 scripts/check_layers.py
    python3 scripts/check_layers.py --root /path/to/repo
    python3 scripts/check_layers.py --refresh-baseline
"""
from __future__ import annotations

import argparse
import ast
import importlib
import io
import json
import re
import sys
import tokenize
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
SCHEMA = "wechatbot-layers-baseline/v1"
REVERSE_DEP_EXCLUDED = {"mcp_server", "web_console", "__init__", "cli"}
PARAMETERIZED_CHECKS = {"circular_imports", "mcp_server_reverse_dep"}

# (id, human description) — populated by run_checks().
Violation = Tuple[str, str]


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def strip_python_comments(text: str) -> str:
    """Replace COMMENT tokens with spaces, preserving offsets and line numbers."""
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, SyntaxError):
        return text
    lines = text.splitlines(keepends=True)
    # Rebuild by replacing comment spans from the end so offsets stay valid.
    for tok in reversed(tokens):
        if tok.type != tokenize.COMMENT:
            continue
        start, end = tok.start, tok.end
        if start[0] == end[0]:
            line = lines[start[0] - 1]
            lines[start[0] - 1] = line[:start[1]] + " " * (end[1] - start[1]) + line[end[1]:]
    return "".join(lines)


def strip_swift_comments(text: str) -> str:
    """Remove // and /* */ comments while preserving string literals and newlines."""
    result: List[str] = []
    i, n = 0, len(text)
    in_string = False
    in_line_comment = False
    in_block_comment = False
    escaped = False
    while i < n:
        c = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if in_line_comment:
            if c == "\n":
                result.append(c)
                in_line_comment = False
            else:
                result.append(" ")
            i += 1
            continue
        if in_block_comment:
            if c == "*" and nxt == "/":
                result.append("  ")
                i += 2
                in_block_comment = False
            else:
                result.append("\n" if c == "\n" else " ")
                i += 1
            continue
        if in_string:
            result.append(c)
            if escaped:
                escaped = False
            elif c == "\\":
                escaped = True
            elif c == '"':
                in_string = False
            i += 1
            continue
        if c == '"':
            in_string = True
            result.append(c)
            i += 1
            continue
        if c == "/" and nxt == "/":
            in_line_comment = True
            result.append("  ")
            i += 2
            continue
        if c == "/" and nxt == "*":
            in_block_comment = True
            result.append("  ")
            i += 2
            continue
        result.append(c)
        i += 1
    return "".join(result)


def docstring_constant_ids(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = getattr(node, "body", None)
        if not body or not isinstance(body[0], ast.Expr):
            continue
        value = body[0].value
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            ids.add(id(value))
    return ids


def check_read_plane_immutable(tree: ast.AST) -> List[Violation]:
    bad: List[Violation] = []
    docs = docstring_constant_ids(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg and kw.arg.lower() == "immutable":
                    val = kw.value
                    truthy = (isinstance(val, ast.Constant) and val.value not in (False, 0, None, ""))
                    if truthy:
                        bad.append(("read_plane_immutable", "immutable keyword used in sqlite call"))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            s = node.value
            if ("file:" in s or "mode=" in s) and re.search(r"immutable\s*=\s*(?:1|true)\b", s, re.I):
                bad.append(("read_plane_immutable", "immutable=1 in sqlite URI literal"))
    return bad


def check_read_plane_pysqlcipher3(tree: ast.AST) -> List[Violation]:
    bad: List[Violation] = []
    docs = docstring_constant_ids(tree)
    module_use = re.compile(r"(?i)(?:^|[^A-Za-z0-9_])(?:import|from)\s+pysqlcipher3|\bpysqlcipher3\s*\.", re.M)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if "pysqlcipher3" in alias.name.lower():
                    bad.append(("read_plane_pysqlcipher3", f"import {alias.name}"))
        elif isinstance(node, ast.ImportFrom):
            if node.module and "pysqlcipher3" in node.module.lower():
                bad.append(("read_plane_pysqlcipher3", f"from {node.module} import"))
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else "")
            if name in {"__import__", "import_module", "reload"}:
                for arg in list(node.args) + [kw.value for kw in node.keywords]:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str) \
                            and "pysqlcipher3" in arg.value.lower():
                        bad.append(("read_plane_pysqlcipher3", f"dynamic import of {arg.value}"))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            if module_use.search(node.value):
                bad.append(("read_plane_pysqlcipher3", "pysqlcipher3 module reference in executable string"))
    return bad


def check_read_plane_readonly(tree: ast.AST, source: str) -> List[Violation]:
    bad: List[Violation] = []
    if "?mode=ro" not in source and "mode=ro" not in source:
        bad.append(("read_plane_sqlite_readonly", "mode=ro missing"))
    if "PRAGMA query_only=ON" not in source:
        bad.append(("read_plane_sqlite_readonly", "query_only=ON missing"))
    if "PRAGMA busy_timeout=500" not in source:
        bad.append(("read_plane_sqlite_readonly", "busy_timeout=500 missing"))
    docs = docstring_constant_ids(tree)
    write_sql = re.compile(
        r"^\s*(INSERT|UPDATE|DELETE|CREATE|DROP|ALTER|REPLACE|VACUUM|ATTACH|DETACH|TRUNCATE)\b", re.I)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            if write_sql.match(node.value):
                bad.append(("read_plane_no_writes", "write SQL literal in read plane"))
    return bad


def check_ocr_hot_path(swift_source: Optional[str], py_sources: Dict[str, str]) -> List[Violation]:
    bad: List[Violation] = []
    if swift_source is not None:
        swift_code = strip_swift_comments(swift_source)
        fast_pattern = re.compile(
            r"recognitionLevel\s*=\s*(?:VNRequestTextRecognitionLevel\s*\.\s*)?\.fast\b"
            r"|VNRequestTextRecognitionLevel\s*\.\s*fast\b", re.I)
        if fast_pattern.search(swift_code):
            bad.append(("ocr_no_fast", ".fast used for Vision recognition level"))
        if ".accurate" not in swift_code:
            bad.append(("ocr_accurate_languages", "Vision .accurate missing"))
        if "zh-Hans" not in swift_code or "en-US" not in swift_code:
            bad.append(("ocr_accurate_languages", "expected zh-Hans/en-US languages missing"))
    py_fast = re.compile(r"recognitionLevel.{0,40}\.fast\b|\.fast.{0,40}recognitionLevel", re.I)
    for path, text in py_sources.items():
        code = strip_python_comments(text)
        if py_fast.search(code):
            bad.append(("ocr_no_fast", f".fast near recognitionLevel in {path}"))
    return bad


def check_webhook_gate_order(mcp_source: str, http_source: str) -> List[Violation]:
    bad: List[Violation] = []
    tree = ast.parse(mcp_source)
    do_post = None
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "do_POST":
            do_post = node
            break
    if do_post is None:
        bad.append(("webhook_gate_order", "do_POST not found"))
    else:
        segment = ast.get_source_segment(mcp_source, do_post) or ""
        code = strip_python_comments(segment)
        gate = re.search(r"self\._security_gate\s*\(\s*\)", code)
        enqueue = code.find("enqueue(")
        if gate is None:
            bad.append(("webhook_gate_order", "_security_gate() call missing in do_POST"))
        elif enqueue < 0:
            bad.append(("webhook_gate_order", "enqueue() missing in do_POST"))
        elif enqueue < gate.end():
            bad.append(("webhook_gate_order", "enqueue() called before _security_gate()"))
        if not re.search(r"if\s+not\s+self\._security_gate\s*\(\s*\)\s*:", code):
            bad.append(("webhook_gate_order", "do_POST does not return early on gate denial"))
    http_code = strip_python_comments(http_source)
    for needle, label in [
        ("WEBHOOK_PATH", "webhook path constant"),
        ("webhook_token_not_configured", "503 unconfigured branch"),
        ("token_required", "401 missing-token branch"),
        ("invalid_token", "403 invalid-token branch"),
        ("compare_digest", "constant-time token comparison"),
    ]:
        if needle not in http_code:
            bad.append(("webhook_token_gate", f"{label} missing in http_security"))
    return bad


def check_lightweight_imports(root: Path) -> List[Violation]:
    root_str = str(root)
    if str(DEFAULT_ROOT) != root_str:
        for mod_name in [m for m in sys.modules if m == "wechat_control" or m.startswith("wechat_control.")]:
            sys.modules.pop(mod_name, None)
    if root_str in sys.path:
        sys.path.remove(root_str)
    sys.path.insert(0, root_str)

    bad: List[Violation] = []
    pkg_dir = root / "wechat_control"
    candidates = [("read_plane", "wechat_control.read_plane"), ("http_security", "wechat_control.http_security")]
    for stem, module in candidates:
        if not (pkg_dir / f"{stem}.py").is_file():
            continue
        try:
            importlib.import_module(module)
        except Exception as exc:  # noqa: BLE001 - report, never crash the gate
            bad.append(("lightweight_import", f"{module}: {type(exc).__name__}"))
    return bad


def _is_type_checking_guard(test: ast.AST) -> bool:
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


def _extract_package_imports(tree: ast.AST, current_mod: str, known_mods: Set[str]) -> Set[str]:
    """Extract runtime imports of sibling ``wechat_control.*`` modules, skipping ``if TYPE_CHECKING:``."""
    deps: Set[str] = set()

    def visit(node: ast.AST) -> None:
        if isinstance(node, ast.If) and _is_type_checking_guard(node.test):
            for stmt in node.orelse:
                visit(stmt)
            return
        if isinstance(node, ast.Import):
            for alias in node.names:
                parts = alias.name.split(".")
                if parts[0] == "wechat_control" and len(parts) >= 2 and parts[1] in known_mods:
                    deps.add(parts[1])
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level > 0:
                if node.level == 1:
                    if mod:
                        top = mod.split(".")[0]
                        if top in known_mods:
                            deps.add(top)
                    else:
                        for alias in node.names:
                            if alias.name in known_mods:
                                deps.add(alias.name)
            elif mod == "wechat_control":
                for alias in node.names:
                    if alias.name in known_mods:
                        deps.add(alias.name)
            elif mod.startswith("wechat_control."):
                sub = mod.split(".")[1]
                if sub in known_mods:
                    deps.add(sub)
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    deps.discard(current_mod)
    return deps


def build_package_import_graph(pkg_dir: Path) -> Dict[str, List[str]]:
    """Build adjacency list of runtime imports among ``<root>/wechat_control/*.py``."""
    if not pkg_dir.is_dir():
        return {}
    py_files = sorted(pkg_dir.glob("*.py"))
    known_mods = {p.stem for p in py_files}
    graph: Dict[str, List[str]] = {}
    for path in py_files:
        try:
            tree = ast.parse(read(path), filename=str(path))
        except SyntaxError:
            graph[path.stem] = []
            continue
        deps = _extract_package_imports(tree, path.stem, known_mods)
        graph[path.stem] = sorted(deps)
    return graph


def check_circular_imports(graph: Dict[str, List[str]]) -> List[Violation]:
    """Detect 2-cycles and SCC import cycles among ``wechat_control.*`` modules."""
    cycle_keys: Set[str] = set()

    # Direct 2-cycles (a <-> b)
    for mod_a, deps in graph.items():
        for mod_b in deps:
            if mod_a < mod_b and mod_a in graph.get(mod_b, ()):
                cycle_keys.add(f"{mod_a}<->{mod_b}")

    # Tarjan SCCs for multi-node cycles (size >= 3; size 2 already captured above)
    index = 0
    indices: Dict[str, int] = {}
    lowlink: Dict[str, int] = {}
    stack: List[str] = []
    on_stack: Set[str] = set()

    def strongconnect(node: str) -> None:
        nonlocal index
        indices[node] = index
        lowlink[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)

        for dep in graph.get(node, ()):
            if dep not in indices:
                strongconnect(dep)
                lowlink[node] = min(lowlink[node], lowlink[dep])
            elif dep in on_stack:
                lowlink[node] = min(lowlink[node], indices[dep])

        if lowlink[node] == indices[node]:
            component: List[str] = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                component.append(member)
                if member == node:
                    break
            if len(component) >= 2:
                cycle_keys.add("<->".join(sorted(component)))

    for mod in sorted(graph):
        if mod not in indices:
            strongconnect(mod)

    return [("circular_imports", key) for key in sorted(cycle_keys)]


def check_mcp_server_reverse_dep(graph: Dict[str, List[str]]) -> List[Violation]:
    """Detect modules in ``wechat_control/`` (excluding entrypoints) importing ``mcp_server``."""
    bad: List[Violation] = []
    for mod in sorted(graph):
        if mod in REVERSE_DEP_EXCLUDED:
            continue
        if "mcp_server" in graph[mod]:
            bad.append(("mcp_server_reverse_dep", f"{mod}->mcp_server"))
    return bad


def run_checks(root: Path) -> List[Violation]:
    all_bad: List[Violation] = []
    pkg_dir = root / "wechat_control"
    read_plane = pkg_dir / "read_plane.py"
    mcp_server = pkg_dir / "mcp_server.py"
    http_security = pkg_dir / "http_security.py"
    swift_path = root / "native" / "wechat_vision_ax.swift"

    if read_plane.is_file():
        rp_source = read(read_plane)
        rp_tree = ast.parse(rp_source)
        all_bad += check_read_plane_immutable(rp_tree)
        all_bad += check_read_plane_pysqlcipher3(rp_tree)
        all_bad += check_read_plane_readonly(rp_tree, rp_source)

    py_sources = (
        {p.relative_to(root).as_posix(): read(p) for p in sorted(pkg_dir.glob("*.py"))}
        if pkg_dir.is_dir() else {}
    )
    swift_source = read(swift_path) if swift_path.is_file() else None
    all_bad += check_ocr_hot_path(swift_source, py_sources)

    if mcp_server.is_file() and http_security.is_file():
        all_bad += check_webhook_gate_order(read(mcp_server), read(http_security))

    all_bad += check_lightweight_imports(root)

    import_graph = build_package_import_graph(pkg_dir)
    all_bad += check_circular_imports(import_graph)
    all_bad += check_mcp_server_reverse_dep(import_graph)
    return all_bad


def violation_key(vid: str, detail: str) -> str:
    if vid in PARAMETERIZED_CHECKS:
        return f"{vid}:{detail}"
    return vid


def load_baseline(baseline_path: Path) -> set[str]:
    if not baseline_path.is_file():
        return set()
    try:
        data = json.loads(baseline_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if data.get("schema") != SCHEMA:
        return set()
    return {str(v) for v in data.get("violations", [])}


def save_baseline(baseline_path: Path, violations: List[Violation]) -> None:
    keys = sorted({violation_key(vid, detail) for vid, detail in violations})
    payload = {
        "schema": SCHEMA,
        "note": "pre-existing layer violations only; new violations fail the gate",
        "violations": keys,
    }
    baseline_path.parent.mkdir(parents=True, exist_ok=True)
    baseline_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                             encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT,
                        help="repository root directory (defaults to script parent's parent)")
    parser.add_argument("--refresh-baseline", action="store_true",
                        help="record current violation keys as legacy (WARN-only)")
    args = parser.parse_args()

    root = args.root.resolve()
    baseline_path = root / "scripts" / "layers_baseline.json"
    violations = run_checks(root)
    if args.refresh_baseline:
        save_baseline(baseline_path, violations)
        print("=== check_layers.py :: baseline refresh ===")
        print(f"ROOT={root}")
        print(f"BASELINE={baseline_path.relative_to(root)}")
        print(f"RECORDED_VIOLATIONS={len({violation_key(v, d) for v, d in violations})}")
        print("EXIT=0")
        return 0

    baseline = load_baseline(baseline_path)
    baseline_file_present = baseline_path.is_file()
    checks = [
        "read_plane_immutable", "read_plane_pysqlcipher3", "read_plane_sqlite_readonly",
        "read_plane_no_writes", "ocr_no_fast", "ocr_accurate_languages",
        "webhook_gate_order", "webhook_token_gate", "lightweight_import",
        "circular_imports", "mcp_server_reverse_dep",
    ]
    print("=== check_layers.py :: baseline mode ===")
    print(f"ROOT={root}")
    print(f"BASELINE={baseline_path.relative_to(root)} present={baseline_file_present} legacy_ids={len(baseline)}")
    print("NO_DAEMON_STARTED=true")
    for name in checks:
        hits = [(vid, detail) for vid, detail in violations if vid == name]
        fresh = [(vid, detail) for vid, detail in hits if violation_key(vid, detail) not in baseline]
        status = "FAIL" if fresh else ("WARN" if hits else "PASS")
        print(f"CHECK {name}: {status} count={len(hits)} new={len(fresh)}")
        for vid, detail in hits:
            is_new = violation_key(vid, detail) not in baseline
            tag = "NEW " if is_new else "WARN"
            print(f"  {tag} {vid}: {detail}")
    new_total = sum(1 for vid, detail in violations if violation_key(vid, detail) not in baseline)
    print(f"SUMMARY total={len(violations)} legacy={len(violations) - new_total} new={new_total}")
    exit_code = 1 if new_total else 0
    print(f"EXIT={exit_code}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
