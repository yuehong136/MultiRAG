from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi.routing import APIRoute, iter_route_contexts

from api.db.db_models import get_async_db, get_db
from api.db.services.stats_service import StatsService
from api.utils.api_utils import async_current_user


def _iter_routes(app):
    for context in iter_route_contexts(app.routes):
        route = context.original_route
        if isinstance(route, APIRoute):
            yield SimpleNamespace(path=context.path, methods=context.methods)


def test_plugin_tools_uses_canonical_route(client, monkeypatch):
    from agent.plugin import GlobalPluginManager

    tool = SimpleNamespace(get_metadata=lambda: {"name": "unit-tool"})
    monkeypatch.setattr(GlobalPluginManager, "get_llm_tools", lambda: [tool])

    response = client.get("/api/v1/plugin/tools")

    assert response.status_code == 200
    assert response.json()["data"] == [{"name": "unit-tool"}]


def test_stats_uses_canonical_route(client, monkeypatch):
    get_stats = AsyncMock(return_value={"pv": [("2026-08-02", 3)]})
    monkeypatch.setattr(StatsService, "get_stats", get_stats)
    response = client.get("/api/v1/system/stats")
    get_stats.assert_awaited_once()
    assert get_stats.await_args.args[-1] is None
    assert get_stats.await_args.args[2] < get_stats.await_args.args[3]

    assert response.status_code == 200
    assert response.json()["data"]["pv"] == [["2026-08-02", 3]]


def test_stats_and_plugin_legacy_routes_are_removed(client):
    routes = {(method, route.path) for route in _iter_routes(client.app) for method in route.methods}

    assert ("GET", "/api/v1/plugin/tools") in routes
    assert ("GET", "/api/v1/system/stats") in routes
    assert ("GET", "/v1/plugin/llm_tools") not in routes
    assert ("GET", "/v1/api/stats") not in routes


def test_stats_and_plugin_routes_use_async_dependencies(client, route_dependency_calls):
    import api.apps as api_apps

    for method, path in (
        ("GET", "/api/v1/plugin/tools"),
        ("GET", "/api/v1/system/stats"),
        ("POST", "/api/v1/plugin/run-plugin-script"),
        ("POST", "/api/v1/plugin/install-dep"),
        ("POST", "/api/v1/plugin/uninstall-dep"),
    ):
        calls = route_dependency_calls(client.app, method, path)
        assert get_db not in calls
        assert api_apps.manager not in calls
        assert async_current_user in calls
        assert get_async_db in calls
