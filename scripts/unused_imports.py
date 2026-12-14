"""Lists names a module imports and never uses. Run: python scripts/unused_imports.py"""
import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
bad = 0
for f in sorted(p for d in ("app", "seed", "scripts", "tests") for p in (ROOT / d).rglob("*.py") if p.name != "__init__.py"):
    tree = ast.parse(f.read_text(encoding="utf-8"))
    names = {}
    for n in ast.walk(tree):
        if isinstance(n, (ast.Import, ast.ImportFrom)) and getattr(n, "module", None) != "__future__":
            for a in n.names:
                names[(a.asname or a.name).split(".")[0]] = n.lineno
    used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    used |= {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}  # __all__
    src = f.read_text(encoding="utf-8").splitlines()
    for name, line in names.items():
        if name not in used and "noqa" not in src[line - 1]:
            bad += 1
            print(f"{f.relative_to(ROOT)}:{line}: {name}")
sys.exit(1 if bad else 0)
