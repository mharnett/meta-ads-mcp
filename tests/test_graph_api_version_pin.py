"""One Graph/Marketing API version pin for every URL the server builds.

``core/auth.py`` hard-coded its version in three URLs next to the
``META_GRAPH_API_VERSION`` constant, so a bump of the constant alone left the
OAuth calls on an expired version.
"""

from __future__ import annotations

import ast
import asyncio
import re
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import urlparse

import pytest

import meta_ads_mcp
from meta_ads_mcp.core import api, auth
from tests._fake_graph import FAKE_TOKEN, fake_graph  # noqa: F401  (fixture)

EXPECTED_VERSION = "v27.0"
PACKAGE_DIR = Path(meta_ads_mcp.__file__).parent
VERSION_LITERAL = re.compile(r"\bv\d+\.\d+\b")


def _docstring_nodes(tree: ast.AST) -> set[int]:
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                ids.add(id(first.value))
    return ids


def _version_literals(source: str) -> list[tuple[int, str]]:
    """Every string literal (f-string parts included) naming an API version."""
    tree = ast.parse(source)
    docstrings = _docstring_nodes(tree)
    return [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
        and VERSION_LITERAL.search(node.value)
    ]


def _version_in(url: str) -> str:
    return urlparse(url).path.split("/")[1]


def test_version_is_pinned():
    assert api.META_GRAPH_API_VERSION == EXPECTED_VERSION


def test_scanner_sees_plain_and_fstring_urls_but_not_docstrings():
    source = '"""Doc v1.0."""\na = "https://x.com/v2.0/y"\nb = f"https://x.com/v3.0/{a}"\n'
    assert [line for line, _ in _version_literals(source)] == [2, 3]


def test_the_constant_is_the_only_version_literal_in_the_package():
    found = [
        (str(path.relative_to(PACKAGE_DIR)), value)
        for path in sorted(PACKAGE_DIR.rglob("*.py"))
        for _, value in _version_literals(path.read_text(encoding="utf-8"))
    ]
    assert found == [("core/graph_version.py", EXPECTED_VERSION)]


def test_make_api_request_uses_the_pinned_version(fake_graph):  # noqa: F811
    asyncio.run(api.make_api_request("me", FAKE_TOKEN))
    assert [r.url for r in fake_graph.requests] == [
        f"https://graph.facebook.com/{EXPECTED_VERSION}/me"
    ]


def test_login_dialog_uses_the_pinned_version():
    url = auth.AuthManager(app_id="app-123").get_auth_url()
    assert url.startswith("https://www.facebook.com/")
    assert _version_in(url) == EXPECTED_VERSION


@pytest.mark.parametrize(
    ("http_method", "exchange", "host"),
    [
        ("get", lambda: auth.exchange_token_for_long_lived("short"), "graph.facebook.com"),
        (
            "post",
            lambda: auth.exchange_authorization_code_for_token("code", "http://localhost/cb"),
            "graph.instagram.com",
        ),
    ],
    ids=["long_lived_token", "authorization_code"],
)
def test_token_exchanges_use_the_pinned_version(monkeypatch, http_method, exchange, host):
    monkeypatch.setenv("META_APP_SECRET", "fake-secret")
    monkeypatch.setattr(auth.meta_config, "get_app_id", lambda: "app-123")
    response = MagicMock(status_code=200)
    response.json.return_value = {"access_token": "fake", "expires_in": 86400}
    send = MagicMock(return_value=response)
    monkeypatch.setattr(auth.requests, http_method, send)

    assert exchange() is not None
    assert send.call_args.args[0] == f"https://{host}/{EXPECTED_VERSION}/oauth/access_token"
