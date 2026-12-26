"""Shared test-only helper to authenticate against protected Admin endpoints."""

from __future__ import annotations

import json
import os
import urllib.request
from contextlib import contextmanager
from typing import Iterator
from unittest.mock import patch

from tams.admin_auth import (
    ENV_ADMIN_PASSWORD_HASH,
    ENV_ADMIN_USERNAME,
    hash_admin_password,
)

TEST_ADMIN_USER = "test-admin"
TEST_ADMIN_PASS = "test-only-pass-value"
TEST_ADMIN_HASH = hash_admin_password(TEST_ADMIN_PASS, iterations=10_000)


@contextmanager
def configured_admin_env() -> Iterator[None]:
    """Temporarily set test-only Admin env vars (never touches real credentials)."""
    with patch.dict(
        os.environ,
        {
            ENV_ADMIN_USERNAME: TEST_ADMIN_USER,
            ENV_ADMIN_PASSWORD_HASH: TEST_ADMIN_HASH,
        },
        clear=False,
    ):
        yield


def login_admin_cookie(base_url: str) -> str:
    """Authenticate via ``POST /api/admin/auth/login`` and return the Cookie header value."""
    req = urllib.request.Request(
        f"{base_url}/api/admin/auth/login",
        data=json.dumps({"username": TEST_ADMIN_USER, "password": TEST_ADMIN_PASS}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req) as resp:
        set_cookie = resp.headers.get("Set-Cookie", "")
    return set_cookie.split(";", 1)[0].strip()


def admin_get(url: str, cookie: str) -> bytes:
    req = urllib.request.Request(url, headers={"Cookie": cookie})
    with urllib.request.urlopen(req) as resp:
        return resp.read()


def admin_post_json(url: str, payload: dict, cookie: str) -> dict:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Cookie": cookie},
        method="POST",
    )
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode("utf-8"))
