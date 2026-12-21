"""Shared helpers for loading api/api.py (and the db.py it imports) without their
third-party dependencies installed (CI runners don't have fastapi/pydantic/
requests). Install minimal stand-ins into sys.modules BEFORE
importlib-loading the service module, so module-level imports and
decorators resolve. The stubs are deliberately dumb - these tests exercise the pure statistics/logic
functions, not FastAPI routing or pydantic validation."""

import importlib.util
import sys
import types
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


class _StubBaseModel:
    """Attribute-bag stand-in for pydantic.BaseModel - enough for code that
    constructs response models with keyword args and reads them back as
    attributes."""

    def __init__(self, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)


class _StubHTTPException(Exception):
    def __init__(self, status_code, detail=""):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _stub_query(default=..., **_kwargs):
    return default


class _StubApp:
    """FastAPI() stand-in whose decorators are pass-throughs, so module-level
    @app.get(...)/@app.post(...)/@app.on_event(...) leave the underlying
    functions directly callable."""

    def __init__(self, *args, **kwargs):
        pass

    def _decorator(self, *args, **kwargs):
        def wrap(func):
            return func

        return wrap

    get = _decorator
    post = _decorator
    delete = _decorator
    put = _decorator
    patch = _decorator
    on_event = _decorator
    exception_handler = _decorator
    middleware = _decorator


def _install_stubs():
    fastapi_stub = types.ModuleType("fastapi")
    fastapi_stub.FastAPI = _StubApp  # type: ignore[attr-defined]
    fastapi_stub.HTTPException = _StubHTTPException  # type: ignore[attr-defined]
    fastapi_stub.Query = _stub_query  # type: ignore[attr-defined]
    fastapi_stub.Path = _stub_query  # type: ignore[attr-defined]
    # Response / fastapi.responses are imported for the PDF and plain-text
    # exports; without stubs the whole test module would fail to import.
    fastapi_stub.Response = _StubBaseModel  # type: ignore[attr-defined]
    fastapi_stub.Request = _StubBaseModel  # type: ignore[attr-defined]
    sys.modules.setdefault("fastapi", fastapi_stub)
    responses_stub = types.ModuleType("fastapi.responses")
    responses_stub.PlainTextResponse = _StubBaseModel  # type: ignore[attr-defined]
    responses_stub.JSONResponse = _StubBaseModel  # type: ignore[attr-defined]
    sys.modules.setdefault("fastapi.responses", responses_stub)

    pydantic_stub = types.ModuleType("pydantic")
    pydantic_stub.BaseModel = _StubBaseModel  # type: ignore[attr-defined]
    sys.modules.setdefault("pydantic", pydantic_stub)

    requests_stub = types.ModuleType("requests")

    class _RequestException(Exception):
        pass

    def _no_network(*_args, **_kwargs):
        raise _RequestException("network calls are not available in unit tests")

    requests_stub.RequestException = _RequestException  # type: ignore[attr-defined]
    requests_stub.get = _no_network  # type: ignore[attr-defined]
    requests_stub.post = _no_network  # type: ignore[attr-defined]
    sys.modules.setdefault("requests", requests_stub)


def load_api_module():
    """importlib-load api/api.py with third-party stubs installed first."""
    _install_stubs()
    # api.py imports its sibling db.py by name.
    api_dir = str(REPO_ROOT / "api")
    if api_dir not in sys.path:
        sys.path.insert(0, api_dir)
    module_name = "garmin_grafana_health_api"
    if module_name in sys.modules:
        return sys.modules[module_name]
    path = REPO_ROOT / "api" / "api.py"
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module
