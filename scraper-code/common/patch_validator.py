"""
AST-based security allowlist validator for AI Healer patches.

Uses exact AST node fingerprinting (ast.dump) so that the LLM cannot even
modify arguments of an existing open() / os.* / requests.* call in the file,
nor introduce any new forbidden imports, builtins, or module calls.
"""

import ast
from collections import Counter
from typing import Tuple

# 1. Only these harmless modules can be newly imported by an AI patch
ALLOWED_IMPORTS = {
    "re",
    "json",
    "math",
    "time",
    "datetime",
    "asyncio",
    "random",
    "urllib",
    "urllib.parse",
    "typing",
    "collections",
    "playwright",
    "playwright.async_api",
    "playwright.sync_api",
    "common",
    "common.rules",
}

# 2. Built-in functions that an AI patch can NEVER add or modify
FORBIDDEN_CALLS = {
    "eval",
    "exec",
    "compile",
    "__import__",
    "getattr",
    "setattr",
    "delattr",
    "globals",
    "locals",
    "vars",
    "open",
    "input",
    "breakpoint",
}

# 3. Modules that an AI patch can NEVER add or modify calls/attributes on
FORBIDDEN_MODULES = {
    "os",
    "sys",
    "subprocess",
    "socket",
    "requests",
    "shutil",
    "importlib",
    "ctypes",
    "builtins",
    "http",
}


def _extract_sensitive_nodes(tree: ast.AST) -> Tuple[set, Counter]:
    """
    Returns:
      - imports: set of imported module names
      - sensitive_dumps: Counter of exact ast.dump() fingerprints for every
        forbidden builtin call or forbidden module access in the file.
    """
    imports = set()
    sensitive_dumps: Counter = Counter()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name.split(".")[0])
                imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod:
                imports.add(mod.split(".")[0])
                imports.add(mod)
        elif isinstance(node, ast.Call):
            # Direct call like open(...), eval(...), __import__(...)
            if isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_CALLS:
                sensitive_dumps[(f"call:{node.func.id}", ast.dump(node))] += 1
            # Module method call like os.system(...), requests.post(...)
            elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                mod_name = node.func.value.id
                if mod_name in FORBIDDEN_MODULES:
                    sensitive_dumps[(f"mod:{mod_name}.{node.func.attr}", ast.dump(node))] += 1
        # Bare module attribute access like os.environ
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id in FORBIDDEN_MODULES:
                sensitive_dumps[(f"attr:{node.value.id}.{node.attr}", ast.dump(node))] += 1

    return imports, sensitive_dumps


def validate_candidate_ast(base_code: str, candidate_code: str) -> Tuple[bool, str]:
    """
    Ensures candidate_code introduces ZERO new or modified calls/attributes
    on forbidden builtins or modules compared to base_code.
    """
    try:
        base_tree = ast.parse(base_code)
        cand_tree = ast.parse(candidate_code)
    except SyntaxError as e:
        return False, f"SyntaxError during AST validation: {e}"

    base_imports, base_sensitive = _extract_sensitive_nodes(base_tree)
    cand_imports, cand_sensitive = _extract_sensitive_nodes(cand_tree)

    # 1. Check for any newly added import not in ALLOWED_IMPORTS
    for imp in sorted(cand_imports - base_imports):
        if imp not in ALLOWED_IMPORTS:
            return False, f"Forbidden new import '{imp}' in AI patch"

    # 2. Check every sensitive node's EXACT ast.dump() fingerprint!
    # If the AI added a new open()/os.* call OR changed even 1 argument inside an existing open()/os.* call,
    # its ast.dump() will not match base_sensitive and it is rejected!
    for (label, dump_str), count in cand_sensitive.items():
        if count > base_sensitive[(label, dump_str)]:
            return False, f"Forbidden or modified sensitive operation '{label}' in AI patch"

    return True, "AST security validation passed"
