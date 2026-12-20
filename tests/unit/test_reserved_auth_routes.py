from fastapi.testclient import TestClient


def test_unavailable_auth_features(client: TestClient) -> None:
    for method, path in [
        ("GET", "/auth/oauth/callback"),
        ("GET", "/auth/icbc/callback"),
        ("GET", "/auth/azure/callback"),
        ("GET", "/auth/azure/login"),
        ("POST", "/auth/register/captcha"),
        ("POST", "/auth/register/otp"),
        ("POST", "/auth/register/otp/verify"),
    ]:
        response = client.request(method, "/api/v1" + path + "?code=sensitive")
        assert response.status_code == 501 and response.json()["code"] == 501
        assert "sensitive" not in response.text
        assert "set-cookie" not in response.headers


def test_account_features_require_login(client: TestClient) -> None:
    from api.apps import app
    from api.utils.api_utils import async_current_user

    for path in ["/users/me/admin", "/users/me/meta", "/settings/enable-admin"]:
        assert client.get("/api/v1" + path).status_code == 501
        override = app.dependency_overrides.pop(async_current_user)
        assert client.get("/api/v1" + path).status_code == 401
        app.dependency_overrides[async_current_user] = override
