import ast
from pathlib import Path


def test_build_does_not_interpolate_raw_exceptions():
    source = (Path(__file__).resolve().parents[1] / 'build.sh').read_text()
    tree = ast.parse(source.split("<<'PY'\n", 1)[1].rsplit('\nPY', 1)[0])
    handlers = [n for n in ast.walk(tree) if isinstance(n, ast.ExceptHandler) and n.name]
    assert handlers
    for handler in handlers:
        for node in ast.walk(handler):
            if isinstance(node, ast.FormattedValue) and isinstance(node.value, ast.Name):
                assert node.value.id != handler.name, node.lineno
