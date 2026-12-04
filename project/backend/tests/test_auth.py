"""登录注册与 API 鉴权测试（fastapi-users + JWT）。"""

import uuid

import pytest
from fastapi.testclient import TestClient

import main as main_module

PASSWORD = "Passw0rd!123"


def _email(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8]}@example.com"


@pytest.fixture()
def client():
    with TestClient(main_module.app) as c:
        yield c


def _register(client: TestClient, email: str, password: str = PASSWORD):
    return client.post("/auth/register", json={"email": email, "password": password})


def _login(client: TestClient, email: str, password: str = PASSWORD):
    return client.post("/auth/jwt/login", data={"username": email, "password": password})


def test_register_returns_user(client):
    email = _email("reg")
    resp = _register(client, email)
    assert resp.status_code == 201
    body = resp.json()
    assert body["email"] == email
    assert body["is_active"] is True
    assert "id" in body


def test_register_rejects_duplicate_email(client):
    email = _email("dup")
    assert _register(client, email).status_code == 201
    assert _register(client, email).status_code == 400


def test_register_rejects_weak_password(client):
    assert _register(client, _email("weak"), "123").status_code in (400, 422)


def test_login_and_me_with_token(client):
    email = _email("login")
    _register(client, email)
    resp = _login(client, email)
    assert resp.status_code == 200
    token = resp.json()["access_token"]
    assert resp.json()["token_type"] == "bearer"

    me = client.get("/users/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["email"] == email


def test_login_rejects_wrong_password(client):
    email = _email("wrong")
    _register(client, email)
    assert _login(client, email, "WrongPassw0rd!").status_code == 400


def test_me_without_token_returns_401(client):
    assert client.get("/users/me").status_code == 401


def test_business_api_requires_login_when_auth_enabled(client, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "1")
    assert client.get("/api/config").status_code == 401
    assert client.get("/api/decide/stream").status_code == 405


def test_health_stays_public_when_auth_enabled(client, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "1")
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.json()["ok"] is True


def test_business_api_accessible_with_token(client, monkeypatch):
    email = _email("biz")
    _register(client, email)
    token = _login(client, email).json()["access_token"]
    monkeypatch.setenv("AUTH_ENABLED", "1")

    resp = client.get("/api/config", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200
    assert "site" in resp.json()


def test_auth_disabled_keeps_legacy_access(client, monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "0")
    assert client.get("/api/config").status_code == 200