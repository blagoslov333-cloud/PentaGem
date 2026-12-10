"""Lazy httpx REST adapters for Notebook v1 and Colab v1beta (Phase B1)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx

from pentagem.dpapi import DpapiSecretStore
from pentagem.oauth import REQUIRED_GOOGLE_SCOPES, AuthRequiredError, GooglePkceAuthManager
from pentagem.ports import ClockPort
from pentagem.proxy_stream import validate_zero_oauth

NOTEBOOK_V1_BASE_URL = "https://notebook.googleapis.com/v1"
COLAB_V1BETA_BASE_URL = "https://colaboratory.googleapis.com/v1beta"


class _HttpxOAuthPort:
    """OAuthHttpPort implementation backed by httpx."""

    def __init__(self, client: httpx.Client | None = None) -> None:
        self._client = client or httpx.Client(timeout=30.0)

    def post_form(
        self,
        url: str,
        data: Mapping[str, str],
        headers: Mapping[str, str] | None = None,
    ) -> tuple[int, Mapping[str, object]]:
        resp = self._client.post(url, data=dict(data), headers=dict(headers or {}))
        body: Mapping[str, object] = resp.json() if resp.content else {}
        return resp.status_code, body


class HttpxNotebookRestAdapter:
    """NotebookRestPort adapter calling notebook.googleapis.com/v1 with DPAPI OAuth headers."""

    def __init__(
        self,
        auth_manager: GooglePkceAuthManager,
        client: httpx.Client | None = None,
        base_url: str = NOTEBOOK_V1_BASE_URL,
    ) -> None:
        self._auth = auth_manager
        self._client = client or httpx.Client(timeout=30.0)
        self._base_url = base_url.rstrip("/")

    def _headers(self) -> dict[str, str]:
        return self._auth.get_access_token(REQUIRED_GOOGLE_SCOPES).as_dict()

    def create_notebook(self, title: str) -> dict[str, object]:
        resp = self._client.post(
            f"{self._base_url}/notebooks",
            headers=self._headers(),
            json={"title": title},
        )
        resp.raise_for_status()
        data = dict(resp.json())
        if "notebook_id" not in data and isinstance(data.get("name"), str):
            data["notebook_id"] = str(data["name"]).rsplit("/", 1)[-1]
        data.setdefault("title", title)
        return data

    def get_notebook(self, notebook_id: str) -> dict[str, object] | None:
        resp = self._client.get(
            f"{self._base_url}/notebooks/{notebook_id}",
            headers=self._headers(),
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = dict(resp.json())
        data.setdefault("notebook_id", notebook_id)
        return data

    def list_notebooks(self, page_size: int | None = None) -> list[dict[str, object]]:
        params = {"pageSize": page_size} if page_size is not None else None
        resp = self._client.get(
            f"{self._base_url}/notebooks",
            headers=self._headers(),
            params=params,
        )
        resp.raise_for_status()
        payload = resp.json()
        notebooks = payload.get("notebooks", []) if isinstance(payload, dict) else []
        return [dict(item) for item in notebooks if isinstance(item, dict)]

    def update_notebook(self, notebook_id: str, title: str) -> dict[str, object]:
        resp = self._client.patch(
            f"{self._base_url}/notebooks/{notebook_id}",
            headers=self._headers(),
            json={"title": title},
        )
        resp.raise_for_status()
        data = dict(resp.json())
        data.setdefault("notebook_id", notebook_id)
        data.setdefault("title", title)
        return data

    def delete_notebook(self, notebook_id: str) -> bool:
        resp = self._client.delete(
            f"{self._base_url}/notebooks/{notebook_id}",
            headers=self._headers(),
        )
        if resp.status_code == 404:
            return False
        resp.raise_for_status()
        return 200 <= resp.status_code < 300

    def add_sources(
        self, notebook_id: str, sources: list[dict[str, object]]
    ) -> list[dict[str, object]]:
        resp = self._client.post(
            f"{self._base_url}/notebooks/{notebook_id}/sources:batchCreate",
            headers=self._headers(),
            json={"sources": sources},
        )
        resp.raise_for_status()
        payload = resp.json()
        created = payload.get("sources", []) if isinstance(payload, dict) else []
        return [dict(item) for item in created if isinstance(item, dict)]

    def get_source_status(self, notebook_id: str, source_id: str) -> str:
        resp = self._client.get(
            f"{self._base_url}/notebooks/{notebook_id}/sources/{source_id}",
            headers=self._headers(),
        )
        resp.raise_for_status()
        payload = resp.json()
        return str(payload.get("state", "UNKNOWN")) if isinstance(payload, dict) else "UNKNOWN"


class HttpxColabApiAdapter:
    """ColabApiPort adapter for colaboratory.googleapis.com/v1beta/runtimes."""

    def __init__(
        self,
        client: httpx.Client | None = None,
        base_url: str = COLAB_V1BETA_BASE_URL,
    ) -> None:
        self._client = client or httpx.Client(timeout=30.0)
        self._base_url = base_url.rstrip("/")

    @staticmethod
    def _oauth_headers(user_project: str, access_token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {access_token}",
            "X-Goog-User-Project": user_project,
        }

    def create_runtime(
        self,
        *,
        tier: str,
        user_project: str,
        access_token: str,
    ) -> dict[str, Any]:
        resp = self._client.post(
            f"{self._base_url}/runtimes",
            headers=self._oauth_headers(user_project, access_token),
            json={"acceleratorTier": tier},
        )
        resp.raise_for_status()
        return dict(resp.json())

    def delete_runtime(
        self,
        *,
        runtime_id: str,
        user_project: str,
        access_token: str,
    ) -> None:
        resp = self._client.delete(
            f"{self._base_url}/runtimes/{runtime_id}",
            headers=self._oauth_headers(user_project, access_token),
        )
        if resp.status_code != 404:
            resp.raise_for_status()

    def refresh_proxy_token(
        self,
        *,
        runtime_id: str,
        user_project: str,
        access_token: str,
    ) -> str:
        resp = self._client.post(
            f"{self._base_url}/runtimes/{runtime_id}:refreshProxyToken",
            headers=self._oauth_headers(user_project, access_token),
        )
        resp.raise_for_status()
        data = resp.json()
        return str(data["proxy_token"])

    def execute_command(
        self,
        *,
        runtime_id: str,
        script_or_notebook: str,
        proxy_token: str,
        checkpoint_cas_hash: str | None = None,
    ) -> dict[str, Any]:
        headers = {"X-Colab-Runtime-Proxy-Token": proxy_token}
        validate_zero_oauth(headers, script_or_notebook)
        body: dict[str, Any] = {"script_or_notebook": script_or_notebook}
        if checkpoint_cas_hash is not None:
            body["checkpoint_cas_hash"] = checkpoint_cas_hash
        resp = self._client.post(
            f"{self._base_url}/runtimes/{runtime_id}:execute",
            headers=headers,
            json=body,
        )
        resp.raise_for_status()
        return dict(resp.json())


class HttpxColabProxyStreamAdapter:
    """ColabProxyStreamPort adapter enforcing strict zero-OAuth proxy headers."""

    def __init__(self, client: httpx.Client | None = None) -> None:
        self._client = client or httpx.Client(timeout=60.0)

    def upload_chunk(
        self,
        *,
        proxy_url: str,
        headers: dict[str, str],
        blob_key: str,
        chunk_index: int,
        data: bytes,
    ) -> None:
        validate_zero_oauth(headers)
        url = f"{proxy_url.rstrip('/')}/blobs/{blob_key}/chunks/{chunk_index}"
        resp = self._client.put(url, headers=dict(headers), content=data)
        resp.raise_for_status()

    def download_chunk(
        self,
        *,
        proxy_url: str,
        headers: dict[str, str],
        blob_key: str,
        offset: int,
        length: int,
    ) -> bytes:
        validate_zero_oauth(headers)
        req_headers = dict(headers)
        req_headers["Range"] = f"bytes={offset}-{offset + length - 1}"
        url = f"{proxy_url.rstrip('/')}/blobs/{blob_key}"
        resp = self._client.get(url, headers=req_headers)
        resp.raise_for_status()
        return bytes(resp.content)

    def get_blob_size(
        self,
        *,
        proxy_url: str,
        headers: dict[str, str],
        blob_key: str,
    ) -> int:
        validate_zero_oauth(headers)
        url = f"{proxy_url.rstrip('/')}/blobs/{blob_key}"
        resp = self._client.head(url, headers=dict(headers))
        resp.raise_for_status()
        return int(resp.headers["Content-Length"])


def build_lazy_oauth_manager(
    state_dir: Path,
    *,
    secret_store: DpapiSecretStore,
    clock: ClockPort,
    client_id: str | None = None,
    http_client: httpx.Client | None = None,
) -> tuple[GooglePkceAuthManager, str] | None:
    """Return (GooglePkceAuthManager, quota_project) if configured, else None."""
    cid = (
        client_id if client_id is not None else os.environ.get("PENTAGEM_OAUTH_CLIENT_ID", "")
    ).strip()
    token_path = state_dir / "oauth_token.dpapi"
    if not cid or not token_path.is_file():
        return None

    mgr = GooglePkceAuthManager(
        client_id=cid,
        http=_HttpxOAuthPort(http_client),
        secret_store=secret_store,
        token_path=token_path,
        clock=clock,
    )
    try:
        record = mgr._load_record()  # noqa: SLF001
    except AuthRequiredError:
        return None
    if not record.quota_project.strip():
        return None
    return mgr, record.quota_project.strip()
