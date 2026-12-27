"""Runs the fixture-free test modules in the API image, which has no pytest.

test_db, test_ingest and test_mtproto need pytest and don't run here.
"""
import asyncio
import importlib
import inspect
import sys
import traceback

sys.path[:0] = ["vendor", ".", "tests"]
MODULES = sys.argv[1:] or [
    "test_api", "test_brain", "test_channels", "test_device_info", "test_edge_api", "test_fanout",
    "test_history", "test_pipeline", "test_push_dispatch", "test_push_pool", "test_review",
    "test_state", "test_tme",
]
failed = passed = 0
for name in MODULES:
    try:
        module = importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name == name:
            print(f"skip {name}: not present")
            continue
        raise
    for attr, fn in sorted(vars(module).items()):
        if not attr.startswith("test_") or not callable(fn) or getattr(fn, "__module__", None) != name:
            continue
        if inspect.signature(fn).parameters:
            print(f"skip {name}.{attr}: needs fixtures")
            continue
        try:
            result = fn()
            if inspect.iscoroutine(result):
                asyncio.run(result)
            passed += 1
        except Exception:  # noqa: BLE001
            failed += 1
            print(f"FAIL {name}.{attr}")
            traceback.print_exc(limit=4)
print(f"{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
