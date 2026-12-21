import ast
from pathlib import Path


def test_startup_error_logs_use_only_exception_class():
    tree = ast.parse((Path(__file__).parents[1] / "app/main.py").read_text())
    lifespan = next(n for n in tree.body if getattr(n, "name", "") == "lifespan")
    calls = [n for n in ast.walk(lifespan) if isinstance(n, ast.Call)
             and ast.unparse(n.func) == "logger.error"
             and any(s in ast.unparse(n) for s in ("Database connection failed", "Failed to start scheduler"))]
    assert len(calls) == 2
    for call in calls:
        assert isinstance(call.args[0], ast.Constant)
        assert [ast.unparse(a) for a in call.args[1:]] == ["type(e).__name__"]
        assert not call.keywords
