"""Unit tests for SupersetClient using a mocked HTTP session."""

import base64
import io
import json
import time
from typing import Any
import zipfile

import pytest

from superset_api import (
    SupersetAPIError,
    SupersetAuthError,
    SupersetClient,
    SupersetNotFoundError,
)


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        json_data: Any = None,
        content: bytes | None = None,
        text: str = "",
        reason: str = "OK",
    ) -> None:
        self.status_code = status_code
        self._json_data = json_data
        if content is not None:
            self.content = content
        elif json_data is not None:
            self.content = json.dumps(json_data).encode("utf-8")
        else:
            self.content = text.encode("utf-8")
        self.text = text or (json.dumps(json_data) if json_data is not None else "")
        self.reason = reason

    def json(self) -> Any:
        if self._json_data is None:
            raise ValueError("No JSON content")
        return self._json_data


class FakeSession:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        call = {"method": method, "url": url, **kwargs}
        self.calls.append(call)
        return self.handler(method, url, **kwargs)

    def close(self) -> None:
        self.closed = True


def test_login_csrf_and_401_refresh_retry():
    state = {"expired_once": False, "refresh_count": 0}

    def handler(method: str, url: str, **kwargs: Any) -> FakeResponse:
        if url.endswith("/api/v1/security/login"):
            return FakeResponse(200, {"access_token": "tok-1", "refresh_token": "ref-1"})
        if url.endswith("/api/v1/security/refresh"):
            state["refresh_count"] += 1
            assert kwargs["headers"]["Authorization"] == "Bearer ref-1"
            return FakeResponse(200, {"access_token": "tok-2"})
        if url.endswith("/api/v1/security/csrf_token/"):
            return FakeResponse(200, {"result": "csrf-xyz"})
        if url.endswith("/api/v1/dashboard/"):
            if not state["expired_once"]:
                state["expired_once"] = True
                return FakeResponse(401, {"msg": "Token has expired"})
            assert kwargs["headers"]["Authorization"] == "Bearer tok-2"
            return FakeResponse(
                200,
                {
                    "count": 2,
                    "result": [
                        {"id": 1, "dashboard_title": "Sales", "published": True},
                        {"id": 2, "dashboard_title": "Draft", "published": False},
                    ],
                },
            )
        return FakeResponse(404, {"message": "Not found"})

    session = FakeSession(handler)
    with SupersetClient(
        "https://superset.example.com",
        username="alice",
        password="pw",
        session=session,
    ) as client:
        published = client.get_published_dashboards()

    assert state["refresh_count"] == 1
    assert len(published) == 1
    assert published[0].id == 1
    assert published[0].dashboard_title == "Sales"
    assert not session.closed  # external session is not closed


def test_pagination_across_multiple_pages():
    def handler(method: str, url: str, **kwargs: Any) -> FakeResponse:
        if url.endswith("/api/v1/chart/"):
            q = json.loads(kwargs["params"]["q"])
            page = q["page"]
            if page == 0:
                rows = [{"id": i, "slice_name": f"Chart {i}"} for i in range(1, 101)]
                return FakeResponse(200, {"count": 105, "result": rows})
            if page == 1:
                rows = [{"id": i, "slice_name": f"Chart {i}"} for i in range(101, 106)]
                return FakeResponse(200, {"count": 105, "result": rows})
        return FakeResponse(404, {"message": "Not found"})

    session = FakeSession(handler)
    client = SupersetClient(
        "https://superset.example.com",
        access_token="tok",
        session=session,
    )
    charts = client.list_charts()
    assert len(charts) == 105
    assert charts[0].slice_name == "Chart 1"
    assert charts[-1].id == 105


def test_dashboard_charts_and_unused_datasets():
    def handler(method: str, url: str, **kwargs: Any) -> FakeResponse:
        if url.endswith("/api/v1/dashboard/exec-kpi/charts"):
            return FakeResponse(
                200,
                {
                    "result": [
                        {
                            "id": 10,
                            "slice_name": "ARR",
                            "params": json.dumps({"datasource": "101__table", "viz_type": "big_number"}),
                        }
                    ]
                },
            )
        if url.endswith("/api/v1/dataset/"):
            return FakeResponse(
                200,
                {
                    "count": 3,
                    "result": [
                        {"id": 101, "table_name": "arr_daily", "schema": "finance"},
                        {"id": 102, "table_name": "orphaned_stg", "schema": "staging"},
                        {"id": 103, "table_name": "legacy_orders", "schema": "public", "sql": "SELECT 1"},
                    ],
                },
            )
        if url.endswith("/api/v1/chart/"):
            return FakeResponse(
                200,
                {
                    "count": 2,
                    "result": [
                        {"id": 10, "slice_name": "ARR", "datasource_id": 101},
                        {"id": 11, "slice_name": "Orders", "params": '{"datasource": "103__table"}'},
                    ],
                },
            )
        return FakeResponse(404, {"message": "Not found"})

    client = SupersetClient(
        "https://superset.example.com",
        access_token="tok",
        session=FakeSession(handler),
    )
    dash_charts = client.get_dashboard_charts("exec-kpi")
    assert len(dash_charts) == 1
    assert dash_charts[0].datasource_id == 101
    assert dash_charts[0].viz_type == "big_number"

    unused = client.get_unused_datasets()
    assert [d.id for d in unused] == [102]
    assert unused[0].qualified_name == "staging.orphaned_stg"


def test_export_and_import_attach_rison_array_and_csrf():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("metadata.yaml", "version: '1.0.0'\ntype: assets\n")
    zip_bytes = buf.getvalue()

    captured: dict[str, Any] = {}

    def handler(method: str, url: str, **kwargs: Any) -> FakeResponse:
        if url.endswith("/api/v1/dashboard/export/"):
            captured["export_params"] = kwargs["params"]
            return FakeResponse(200, content=zip_bytes)
        if url.endswith("/api/v1/security/csrf_token/"):
            return FakeResponse(200, {"result": "csrf-123"})
        if url.endswith("/api/v1/dashboard/import/"):
            captured["import_headers"] = kwargs["headers"]
            captured["import_data"] = kwargs["data"]
            captured["import_files"] = kwargs["files"]
            return FakeResponse(200, {"message": "OK"})
        return FakeResponse(404, {"message": "Not found"})

    client = SupersetClient(
        "https://superset.example.com",
        access_token="tok",
        session=FakeSession(handler),
    )
    exported = client.export_dashboards([5, 9])
    assert exported == zip_bytes
    assert captured["export_params"] == {"q": "[5, 9]"}

    resp = client.import_dashboards(
        exported,
        overwrite=True,
        passwords={"databases/pg.yaml": "secret"},
    )
    assert resp == {"message": "OK"}
    assert captured["import_headers"]["X-CSRFToken"] == "csrf-123"
    assert captured["import_headers"]["Referer"] == "https://superset.example.com"
    assert captured["import_data"]["overwrite"] == "true"
    assert json.loads(captured["import_data"]["passwords"]) == {"databases/pg.yaml": "secret"}
    assert "formData" in captured["import_files"]


def test_error_mapping_and_from_env(monkeypatch: pytest.MonkeyPatch):
    def handler(method: str, url: str, **kwargs: Any) -> FakeResponse:
        if url.endswith("/api/v1/chart/999"):
            return FakeResponse(404, {"message": "Chart not found"})
        if url.endswith("/api/v1/chart/500"):
            return FakeResponse(500, {"message": "Internal error"})
        return FakeResponse(404, {"message": "Not found"})

    client = SupersetClient(
        "https://superset.example.com",
        access_token="tok",
        session=FakeSession(handler),
    )
    with pytest.raises(SupersetNotFoundError):
        client.get_chart(999)
    with pytest.raises(SupersetAPIError) as exc_info:
        client.get_chart(500)
    assert exc_info.value.status_code == 500

    monkeypatch.delenv("TEST_SUPERSET_URL", raising=False)
    with pytest.raises(SupersetAuthError):
        SupersetClient.from_env(prefix="TEST_SUPERSET_")

    monkeypatch.setenv("TEST_SUPERSET_URL", "https://superset-dev.internal/")
    monkeypatch.setenv("TEST_SUPERSET_ACCESS_TOKEN", "abc")
    monkeypatch.setenv("TEST_SUPERSET_VERIFY_SSL", "false")
    env_client = SupersetClient.from_env(prefix="TEST_SUPERSET_")
    assert env_client.base_url == "https://superset-dev.internal"
    assert env_client.access_token == "abc"
    assert env_client.verify_ssl is False


def _make_fake_jwt(exp: float) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("=")
    payload = (
        base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    )
    return f"{header}.{payload}.signature"


def test_proactive_jwt_refresh_before_expiry():
    soon_expiring_jwt = _make_fake_jwt(time.time() + 10)  # inside default 30s leeway
    fresh_jwt = _make_fake_jwt(time.time() + 300)
    calls: list[str] = []

    def handler(method: str, url: str, **kwargs: Any) -> FakeResponse:
        calls.append(url)
        if url.endswith("/api/v1/security/refresh"):
            assert kwargs["headers"]["Authorization"] == "Bearer ref-tok"
            return FakeResponse(200, {"access_token": fresh_jwt})
        if url.endswith("/api/v1/dashboard/"):
            # Must already have the refreshed JWT on the first attempt (no 401 needed)
            assert kwargs["headers"]["Authorization"] == f"Bearer {fresh_jwt}"
            return FakeResponse(200, {"count": 0, "result": []})
        return FakeResponse(404, {"message": "Not found"})

    client = SupersetClient(
        "https://superset.example.com",
        access_token=soon_expiring_jwt,
        refresh_token="ref-tok",
        token_refresh_leeway=30.0,
        session=FakeSession(handler),
    )
    assert client.list_dashboards() == []
    assert calls == [
        "https://superset.example.com/api/v1/security/refresh",
        "https://superset.example.com/api/v1/dashboard/",
    ]


def test_proactive_jwt_refresh_skips_when_token_is_fresh():
    fresh_jwt = _make_fake_jwt(time.time() + 300)
    calls: list[str] = []

    def handler(method: str, url: str, **kwargs: Any) -> FakeResponse:
        calls.append(url)
        if url.endswith("/api/v1/dashboard/"):
            assert kwargs["headers"]["Authorization"] == f"Bearer {fresh_jwt}"
            return FakeResponse(200, {"count": 0, "result": []})
        return FakeResponse(404, {"message": "Not found"})

    client = SupersetClient(
        "https://superset.example.com",
        access_token=fresh_jwt,
        refresh_token="ref-tok",
        token_refresh_leeway=30.0,
        session=FakeSession(handler),
    )
    assert client.list_dashboards() == []
    assert calls == ["https://superset.example.com/api/v1/dashboard/"]
