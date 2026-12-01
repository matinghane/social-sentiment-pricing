"""Regression for Sync #3: a decrypted token must never be a Celery argument.

A Shopify or WooCommerce access token, client secret, or webhook secret
passed to a task is stored in Redis in plain text. Every task takes an id
(integration, user, product, alert) plus cursor / limit / batch size, and
decrypts inside the worker.

The live signatures come from importing the task callables. That import
constructs Settings and registers SQLAlchemy models, so it runs in a child
interpreter and does not replace the stubs this suite keeps in sys.modules.
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]

TASK_MODULES = (
    "workers.tasks.audit_tasks",
    "workers.tasks.benchmark_refresh_tasks",
    "workers.tasks.ingestion_tasks",
    "workers.tasks.intelligence_tasks",
    "workers.tasks.notification_tasks",
    "workers.tasks.outcome_measurement_tasks",
    "workers.tasks.pricing_tasks",
    "workers.tasks.sync_tasks",
    "workers.tasks.sync_verification_tasks",
)

# total_chunks is the chord callback's page count, the same kind of value as batch_size.
ALLOWED_TASK_KWARGS = frozenset(
    {
        "integration_id",
        "user_id",
        "product_id",
        "alert_id",
        "alert_ids",
        "cursor",
        "limit",
        "batch_size",
        "total_chunks",
    }
)

ENQUEUE_METHODS = frozenset({"delay", "apply_async", "si", "s"})
ENQUEUE_CALLS = frozenset({"send_task", "signature"})
CELERY_OPTIONS = frozenset(
    {
        "args",
        "kwargs",
        "task_id",
        "producer",
        "link",
        "link_error",
        "shadow",
        "countdown",
        "eta",
        "expires",
        "retries",
        "retry",
        "retry_policy",
        "time_limit",
        "soft_time_limit",
        "queue",
        "exchange",
        "routing_key",
        "priority",
        "headers",
        "serializer",
        "compression",
        "ignore_result",
        "add_to_parent",
        "publisher",
        "connection",
        "router",
        "result_cls",
        "immutable",
    }
)
SKIP_PARAMS = frozenset({"self", "cls"})

_CHILD = r"""
import importlib
import inspect
import json
import logging
import os
import sys

logging.disable(logging.CRITICAL)
sys.path.insert(0, os.environ["SYNC3_BACKEND"])

from celery import Task

modules = sys.argv[1:]
found = []
for mod_name in modules:
    module = importlib.import_module(mod_name)
    for attr, obj in vars(module).items():
        if not isinstance(obj, Task):
            continue
        params = [
            name
            for name in inspect.signature(obj).parameters
            if name not in {"self", "cls"}
        ]
        found.append({"task": f"{mod_name}.{attr}", "params": params})
print("TASK_SIGNATURES_JSON=" + json.dumps(found))
"""


def _is_forbidden(name: str) -> bool:
    lowered = name.lower()
    return "token" in lowered or "secret" in lowered


def _is_task_decorator(decorator: ast.expr) -> bool:
    node = decorator.func if isinstance(decorator, ast.Call) else decorator
    if isinstance(node, ast.Attribute) and node.attr == "task":
        return True
    return isinstance(node, ast.Name) and node.id in {"shared_task", "task"}


def _signature_problems(tree: ast.AST, filename: str) -> list[str]:
    problems: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not any(_is_task_decorator(item) for item in node.decorator_list):
            continue
        args = node.args
        for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs]:
            if arg.arg in SKIP_PARAMS:
                continue
            if _is_forbidden(arg.arg):
                problems.append(f"{filename}:{arg.lineno} {node.name} parameter {arg.arg}")
        if args.vararg is not None:
            problems.append(f"{filename}:{node.lineno} {node.name} accepts *args")
        if args.kwarg is not None:
            problems.append(f"{filename}:{node.lineno} {node.name} accepts **kwargs")
    return problems


def _enqueue_kind(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr in ENQUEUE_METHODS | ENQUEUE_CALLS:
        return func.attr
    if isinstance(func, ast.Name) and func.id in ENQUEUE_METHODS | ENQUEUE_CALLS:
        return func.id
    return None


def _payload_problems(node: ast.AST, where: str) -> list[str]:
    problems: list[str] = []
    for child in ast.walk(node):
        if isinstance(child, ast.Starred):
            problems.append(f"{where} starred argument can hide a token")
        elif isinstance(child, ast.Name) and _is_forbidden(child.id):
            problems.append(f"{where} name {child.id}")
        elif isinstance(child, ast.Attribute) and _is_forbidden(child.attr):
            problems.append(f"{where} attribute {child.attr}")
        elif isinstance(child, ast.keyword) and child.arg and _is_forbidden(child.arg):
            problems.append(f"{where} keyword {child.arg}")
        elif isinstance(child, ast.Constant) and isinstance(child.value, (str, bytes)):
            problems.append(f"{where} string literal passed as a task argument")
        elif isinstance(child, ast.Call):
            called = child.func
            name = called.id if isinstance(called, ast.Name) else called.attr if isinstance(called, ast.Attribute) else ""
            if name == "decrypt_token":
                problems.append(f"{where} decrypt_token() result passed as a task argument")
    return problems


def _split_task_arguments(call: ast.Call, kind: str) -> tuple[list[ast.AST], list[ast.keyword], list[str]]:
    """Return task positionals, task keywords, and problems hiding a payload."""
    problems: list[str] = []
    where = f"line {call.lineno}"
    if kind in {"delay", "si", "s"}:
        return list(call.args), list(call.keywords), problems

    positionals: list[ast.AST] = []
    task_kwargs: list[ast.keyword] = []
    raw_args = list(call.args)
    if kind in {"send_task", "signature"} and raw_args:
        raw_args = raw_args[1:]
    positionals.extend(raw_args)

    for kw in call.keywords:
        if kw.arg == "args":
            if isinstance(kw.value, (ast.List, ast.Tuple)):
                positionals.extend(kw.value.elts)
            else:
                problems.append(f"{where} args= is not a literal list")
        elif kw.arg == "kwargs":
            if isinstance(kw.value, ast.Dict):
                for key, val in zip(kw.value.keys, kw.value.values, strict=True):
                    if isinstance(key, ast.Constant) and isinstance(key.value, str):
                        task_kwargs.append(ast.keyword(arg=key.value, value=val))
                    else:
                        problems.append(f"{where} kwargs= key is not a string")
            else:
                problems.append(f"{where} kwargs= is not a literal dict")
        elif kw.arg not in CELERY_OPTIONS:
            task_kwargs.append(kw)
        else:
            problems.extend(_option_problems(kw.value, f"{where} option {kw.arg}"))
    return positionals, task_kwargs, problems


def _option_problems(node: ast.AST, where: str) -> list[str]:
    problems: list[str] = []
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and _is_forbidden(child.id):
            problems.append(f"{where} name {child.id}")
        elif isinstance(child, ast.Attribute) and _is_forbidden(child.attr):
            problems.append(f"{where} attribute {child.attr}")
        elif isinstance(child, ast.Constant) and isinstance(child.value, str) and _is_forbidden(child.value):
            problems.append(f"{where} value contains a token or secret")
    return problems


def _enqueue_problems(tree: ast.AST, filename: str) -> list[str]:
    problems: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            kind = _enqueue_kind(node)
            if kind is None:
                continue
            where = f"{filename}:{node.lineno} .{kind}()"
            positionals, task_kwargs, hidden = _split_task_arguments(node, kind)
            problems.extend(f"{filename}:{node.lineno} {item}" for item in hidden)
            for positional in positionals:
                problems.extend(_payload_problems(positional, where))
            for kw in task_kwargs:
                name = kw.arg or ""
                if not name or name not in ALLOWED_TASK_KWARGS or _is_forbidden(name):
                    problems.append(f"{where} keyword {name or '<unknown>'} is not an id, cursor, limit, or batch size")
                if kw.value is not None:
                    problems.extend(_payload_problems(kw.value, where))
        elif isinstance(node, ast.Dict):
            problems.extend(_beat_problems(node, filename))
    return problems


def _beat_problems(node: ast.Dict, filename: str) -> list[str]:
    mapping: dict[str, ast.AST] = {}
    for key, val in zip(node.keys, node.values, strict=True):
        if isinstance(key, ast.Constant) and isinstance(key.value, str):
            mapping[key.value] = val
    if "task" not in mapping:
        return []
    problems: list[str] = []
    where = f"{filename}:{node.lineno} beat entry"
    if "args" in mapping:
        args = mapping["args"]
        if isinstance(args, (ast.List, ast.Tuple)):
            for item in args.elts:
                problems.extend(_payload_problems(item, where))
        else:
            problems.append(f"{where} args is not a literal list")
    if "kwargs" in mapping:
        kwargs = mapping["kwargs"]
        if isinstance(kwargs, ast.Dict):
            for key, val in zip(kwargs.keys, kwargs.values, strict=True):
                if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
                    problems.append(f"{where} kwargs key is not a string")
                    continue
                if key.value not in ALLOWED_TASK_KWARGS or _is_forbidden(key.value):
                    problems.append(f"{where} keyword {key.value} is not an id, cursor, limit, or batch size")
                problems.extend(_payload_problems(val, where))
        else:
            problems.append(f"{where} kwargs is not a literal dict")
    return problems


def _backend_sources() -> list[Path]:
    sources: list[Path] = []
    for path in BACKEND_DIR.rglob("*.py"):
        if "tests" in path.relative_to(BACKEND_DIR).parts or "__pycache__" in path.parts:
            continue
        sources.append(path)
    return sources


def _child_env() -> dict[str, str]:
    env = os.environ.copy()
    env["SYNC3_BACKEND"] = str(BACKEND_DIR)
    env["PYTHONPATH"] = str(BACKEND_DIR)
    env.setdefault("DATABASE_URL", "postgresql://ssp_user:ssp_password@localhost:5432/ssp_db")
    env.setdefault("JWT_SECRET_KEY", "sync3-throwaway-jwt-secret-key-32chars")
    if not env.get("ENCRYPTION_KEY"):
        from cryptography.fernet import Fernet

        env["ENCRYPTION_KEY"] = Fernet.generate_key().decode()
    return env


def _redact(text: str) -> str:
    kept: list[str] = []
    for line in text.splitlines():
        if any(key in line for key in ("ENCRYPTION_KEY", "JWT_SECRET_KEY", "DATABASE_URL")):
            kept.append("[redacted]")
        else:
            kept.append(line)
    return "\n".join(kept)


def _imported_task_signatures() -> list[dict]:
    completed = subprocess.run(
        [sys.executable, "-c", _CHILD, *TASK_MODULES],
        cwd=BACKEND_DIR.parent,
        env=_child_env(),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(
            "importing Celery tasks failed\n"
            + _redact(completed.stderr)
            + "\n"
            + _redact(completed.stdout)
        )
    payload = ""
    for line in completed.stdout.splitlines():
        if line.startswith("TASK_SIGNATURES_JSON="):
            payload = line.removeprefix("TASK_SIGNATURES_JSON=")
    if not payload:
        raise AssertionError("task import produced no signature payload\n" + _redact(completed.stdout))
    return json.loads(payload)


def test_imported_celery_tasks_take_no_token_or_secret():
    """Import every task callable. No parameter name contains token or secret."""
    imported = _imported_task_signatures()
    by_task = {item["task"]: item["params"] for item in imported}

    assert "workers.tasks.sync_tasks.sync_integration_products" in by_task
    assert "workers.tasks.sync_tasks.sync_integration_products_chunk" in by_task
    assert len(imported) >= 37

    problems = [
        f"{item['task']} parameter {name}"
        for item in imported
        for name in item["params"]
        if _is_forbidden(name)
    ]

    from_source: dict[str, list[str]] = {}
    for path in _backend_sources():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        module = ".".join(path.relative_to(BACKEND_DIR).with_suffix("").parts)
        problems.extend(_signature_problems(tree, str(path.relative_to(BACKEND_DIR.parent))))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not any(_is_task_decorator(item) for item in node.decorator_list):
                continue
            params = [
                arg.arg
                for arg in [*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs]
                if arg.arg not in SKIP_PARAMS
            ]
            from_source[f"{module}.{node.name}"] = params

    assert problems == []
    assert from_source.keys() == by_task.keys()
    for name, params in from_source.items():
        assert by_task[name] == params, name


def test_enqueue_sites_pass_only_ids_cursor_limit_or_batch_size():
    """Chord headers, link callbacks, delay, and apply_async pass no token."""
    problems: list[str] = []
    enqueue_sites = 0
    saw_chunk_header = False
    saw_link_callback = False
    for path in _backend_sources():
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(path))
        rel = str(path.relative_to(BACKEND_DIR.parent))
        problems.extend(_enqueue_problems(tree, rel))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            kind = _enqueue_kind(node)
            if kind is None:
                continue
            enqueue_sites += 1
            if path.name == "sync_tasks.py" and kind == "si":
                saw_chunk_header = True
            if path.name == "sync_tasks.py" and kind == "s":
                saw_link_callback = True

    assert enqueue_sites >= 11
    assert saw_chunk_header, "chord header sync_integration_products_chunk.si was not scanned"
    assert saw_link_callback, "link callback sync_integration_products_error.s was not scanned"
    assert problems == []


def test_checker_rejects_access_token_on_a_signature():
    """The same checks fail if a later edit adds access_token=."""
    signature = ast.parse(
        "@celery_app.task()\n"
        "def sync_integration_products(self, integration_id, access_token):\n"
        "    pass\n"
    )
    signature_problems = _signature_problems(signature, "synthetic.py")
    assert any("access_token" in item for item in signature_problems)

    enqueue = ast.parse("sync_integration_products.delay(integration_id, access_token=access_token)\n")
    enqueue_problems = _enqueue_problems(enqueue, "synthetic.py")
    assert enqueue_problems

    decrypt_call = ast.parse("sync_integration_products_chunk.si(integration_id, decrypt_token(blob))\n")
    assert _enqueue_problems(decrypt_call, "synthetic.py")
