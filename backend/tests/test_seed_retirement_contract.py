import ast
from pathlib import Path


def test_retired_seed_rejects_before_any_write():
    path = Path(__file__).resolve().parents[1] / "app/api/v1/seed.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    fn, = [n for n in tree.body if isinstance(n, ast.AsyncFunctionDef)
           and n.name == "initialize_clinic_data"]
    route, = fn.decorator_list
    assert ast.unparse(route) == "router.post('/initialize')"
    assert ast.unparse(fn.args) == "doctor: Doctor=Depends(get_current_doctor)"
    stmt, = fn.body
    assert isinstance(stmt, ast.Raise) and stmt.cause is None
    call = stmt.exc
    assert isinstance(call, ast.Call) and not call.args
    assert ast.unparse(call.func) == "HTTPException"
    assert all(isinstance(k.value, ast.Constant) for k in call.keywords)
    assert {k.arg: k.value.value for k in call.keywords}["status_code"] == 410
