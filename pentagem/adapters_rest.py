"""Lazy httpx REST adapters for Notebook v1 and Colab v1beta (Phase B1)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import time
import uuid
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


def _bare_notebook_id(notebook_id: str) -> str:
    clean = str(notebook_id or "").strip().strip("/")
    while clean.startswith("notebooks/"):
        clean = clean.removeprefix("notebooks/")
    return clean


def _build_notebook_source_payload(src: dict[str, object]) -> dict[str, object]:
    if src.get("type") == "inline" or "body" in src or "textContent" in src:
        title = str(src.get("title") or src.get("displayName") or "source.md")[:500]
        mime = str(src.get("mimeType") or "text/markdown")
        raw_tc = src.get("textContent")
        content = (
            str(raw_tc.get("content", ""))
            if isinstance(raw_tc, dict)
            else str(src.get("body", ""))
        )
        return {
            "displayName": title,
            "mimeType": mime,
            "textContent": {"content": content},
        }
    if src.get("type") == "file" and isinstance(src.get("path"), str):
        p = Path(str(src["path"]))
        text = p.read_text(encoding="utf-8", errors="replace") if p.is_file() else str(src["path"])
        return {
            "displayName": p.name[:500],
            "mimeType": "text/markdown",
            "textContent": {"content": text},
        }
    return dict(src)


def _tier_to_runtime_spec(tier: str) -> dict[str, str]:
    clean = tier.strip().upper().replace("-", "_")
    shape = "SHAPE_STANDARD"
    if clean.endswith("_HIGHMEM"):
        shape = "SHAPE_HIGHMEM"
        clean = clean.removesuffix("_HIGHMEM")
    elif clean.endswith("_STD"):
        clean = clean.removesuffix("_STD")
    elif clean.endswith("_STANDARD"):
        clean = clean.removesuffix("_STANDARD")
    if clean in {"CPU", "NONE", "DEFAULT"}:
        return {"variant": "VARIANT_CPU", "accelerator": "NONE", "shape": shape}
    if clean in {"V5E1", "V6E1"}:
        return {"variant": "VARIANT_TPU", "accelerator": clean, "shape": shape}
    return {
        "variant": "VARIANT_GPU",
        "accelerator": clean or "T4",
        "shape": shape,
    }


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
            json={"displayName": title[:500]},
        )
        resp.raise_for_status()
        data = dict(resp.json())
        if "notebook_id" not in data and isinstance(data.get("name"), str):
            data["notebook_id"] = str(data["name"]).rsplit("/", 1)[-1]
        data.setdefault("title", str(data.get("displayName") or title))
        return data

    def get_notebook(self, notebook_id: str) -> dict[str, object] | None:
        bare_id = _bare_notebook_id(notebook_id)
        resp = self._client.get(
            f"{self._base_url}/notebooks/{bare_id}",
            headers=self._headers(),
        )
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        data = dict(resp.json())
        data.setdefault("notebook_id", bare_id)
        if "displayName" in data and "title" not in data:
            data["title"] = data["displayName"]
        if "sources" not in data:
            src_resp = self._client.get(
                f"{self._base_url}/notebooks/{bare_id}/sources",
                headers=self._headers(),
            )
            if src_resp.status_code == 200:
                payload = src_resp.json()
                raw_sources = payload.get("sources", []) if isinstance(payload, dict) else []
                normalized: list[dict[str, object]] = []
                for item in raw_sources:
                    if not isinstance(item, dict):
                        continue
                    src = dict(item)
                    if "source_id" not in src and isinstance(src.get("name"), str):
                        src["source_id"] = str(src["name"]).rsplit("/", 1)[-1]
                    normalized.append(src)
                data["sources"] = normalized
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
        out: list[dict[str, object]] = []
        for item in notebooks:
            if not isinstance(item, dict):
                continue
            row = dict(item)
            if "notebook_id" not in row and isinstance(row.get("name"), str):
                row["notebook_id"] = str(row["name"]).rsplit("/", 1)[-1]
            if "title" not in row and isinstance(row.get("displayName"), str):
                row["title"] = row["displayName"]
            out.append(row)
        return out

    def update_notebook(self, notebook_id: str, title: str) -> dict[str, object]:
        bare_id = _bare_notebook_id(notebook_id)
        resp = self._client.patch(
            f"{self._base_url}/notebooks/{bare_id}",
            headers=self._headers(),
            params={"updateMask": "displayName"},
            json={"displayName": title[:500]},
        )
        resp.raise_for_status()
        data = dict(resp.json())
        data.setdefault("notebook_id", bare_id)
        data.setdefault("title", str(data.get("displayName") or title))
        return data

    def delete_notebook(self, notebook_id: str) -> bool:
        bare_id = _bare_notebook_id(notebook_id)
        resp = self._client.delete(
            f"{self._base_url}/notebooks/{bare_id}",
            headers=self._headers(),
        )
        if resp.status_code in (404, 501):
            return False
        resp.raise_for_status()
        return 200 <= resp.status_code < 300

    def add_sources(
        self, notebook_id: str, sources: list[dict[str, object]]
    ) -> list[dict[str, object]]:
        bare_id = _bare_notebook_id(notebook_id)
        created: list[dict[str, object]] = []
        for src in sources:
            body = _build_notebook_source_payload(src)
            resp = self._client.post(
                f"{self._base_url}/notebooks/{bare_id}/sources",
                headers=self._headers(),
                json=body,
            )
            resp.raise_for_status()
            item = dict(resp.json())
            if "source_id" not in item and isinstance(item.get("name"), str):
                item["source_id"] = str(item["name"]).rsplit("/", 1)[-1]
            created.append(item)
        return created

    def get_source_status(self, notebook_id: str, source_id: str) -> str:
        bare_id = _bare_notebook_id(notebook_id)
        bare_src = str(source_id).strip().rsplit("/", 1)[-1]
        resp = self._client.get(
            f"{self._base_url}/notebooks/{bare_id}/sources/{bare_src}",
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
        *,
        poll_interval_s: float = 1.5,
        op_timeout_s: float = 90.0,
    ) -> None:
        self._client = client or httpx.Client(timeout=30.0)
        self._base_url = base_url.rstrip("/")
        self._poll_interval_s = max(0.01, float(poll_interval_s))
        self._op_timeout_s = max(1.0, float(op_timeout_s))
        self._runtime_urls: dict[str, str] = {}

    @staticmethod
    def _oauth_headers(user_project: str, access_token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {access_token}",
            "X-Goog-User-Project": user_project,
        }

    def get_subscription(
        self,
        *,
        user_project: str,
        access_token: str,
    ) -> dict[str, Any]:
        """Read-only GET /v1beta/subscription returning account subscription tier."""
        resp = self._client.get(
            f"{self._base_url}/subscription",
            headers=self._oauth_headers(user_project, access_token),
        )
        resp.raise_for_status()
        return dict(resp.json())

    def list_runtime_specs(
        self,
        *,
        user_project: str,
        access_token: str,
    ) -> list[dict[str, Any]]:
        """Read-only GET /v1beta/runtimespecs returning eligible CPU/GPU/TPU specs."""
        resp = self._client.get(
            f"{self._base_url}/runtimespecs",
            headers=self._oauth_headers(user_project, access_token),
        )
        resp.raise_for_status()
        payload = resp.json()
        specs = payload.get("runtimeSpecs", []) if isinstance(payload, dict) else []
        return [dict(item) for item in specs if isinstance(item, dict)]

    def list_runtimes(
        self,
        *,
        user_project: str,
        access_token: str,
    ) -> list[dict[str, Any]]:
        """Read-only GET /v1beta/runtimes returning active runtimes with proxy tokens redacted."""
        resp = self._client.get(
            f"{self._base_url}/runtimes",
            headers=self._oauth_headers(user_project, access_token),
        )
        resp.raise_for_status()
        payload = resp.json()
        raw_runtimes = payload.get("runtimes", []) if isinstance(payload, dict) else []
        sanitized: list[dict[str, Any]] = []
        for item in raw_runtimes:
            if not isinstance(item, dict):
                continue
            row = dict(item)
            raw_name = str(row.get("name", ""))
            row["runtime_id"] = raw_name.removeprefix("runtimes/")
            conn = row.get("connectionInfo")
            if isinstance(conn, dict):
                row["connectionInfo"] = {
                    k: ("[REDACTED]" if k == "token" else v) for k, v in conn.items()
                }
            sanitized.append(row)
        return sanitized

    def create_runtime(
        self,
        *,
        tier: str,
        user_project: str,
        access_token: str,
    ) -> dict[str, Any]:
        hdrs = self._oauth_headers(user_project, access_token)
        req_id = str(uuid.uuid4())
        resp = self._client.post(
            f"{self._base_url}/runtimes",
            headers=hdrs,
            params={"requestId": req_id},
            json={"runtimeSpec": _tier_to_runtime_spec(tier)},
        )
        if resp.status_code == 429:
            body_txt = resp.text[:400]
            if "Create Runtime requests per minute" in body_txt:
                raise RuntimeError(
                    f"COLAB_CREATE_RATE_LIMITED (429): {tier} hit per-minute Create Runtime limit "
                    "(reuse a warm runtime via execute_batch instead of per-job create/delete)"
                )
            if "TOO_MANY_ACTIVE_RUNTIMES" in body_txt:
                raise RuntimeError(
                    f"COLAB_TOO_MANY_ACTIVE_RUNTIMES (429): account GPU slot occupied ({tier})"
                )
        resp.raise_for_status()
        data = dict(resp.json())
        op_name = str(data.get("name", ""))
        if "operations/" in op_name and not data.get("done"):
            deadline = time.monotonic() + self._op_timeout_s
            while True:
                op_resp = self._client.get(f"{self._base_url}/{op_name}", headers=hdrs)
                op_resp.raise_for_status()
                op_data = op_resp.json()
                if isinstance(op_data, dict) and op_data.get("done"):
                    if op_data.get("error"):
                        err_obj = op_data["error"]
                        err_txt = json.dumps(err_obj) if isinstance(err_obj, dict) else str(err_obj)
                        if "NO_RUNTIMES" in err_txt or "assign quota exhausted" in err_txt:
                            raise RuntimeError(
                                f"COLAB_GPU_ASSIGN_COOLDOWN ({tier}): {err_obj} "
                                "(short-window GPU assignment cap; reuse one warm runtime via "
                                "execute_batch, retry after cooldown, or use CPU_HIGHMEM)"
                            )
                        raise RuntimeError(f"Colab operation failed: {err_obj}")
                    data = dict(op_data.get("response") or {})
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Colab runtime creation timed out: {op_name}")
                time.sleep(self._poll_interval_s)

        if "connectionInfo" in data and isinstance(data["connectionInfo"], dict):
            raw_name = str(data.get("name", ""))
            rt_id = raw_name.removeprefix("runtimes/")
            conn = data["connectionInfo"]
            proxy_url = str(conn.get("url", "")).rstrip("/")
            proxy_token = str(conn.get("token", ""))
            self._runtime_urls[rt_id] = proxy_url
            return {
                "runtime_id": rt_id,
                "proxy_url": proxy_url,
                "proxy_token": proxy_token,
                "name": raw_name,
                "connectionInfo": conn,
            }
        return data

    def delete_runtime(
        self,
        *,
        runtime_id: str,
        user_project: str,
        access_token: str,
    ) -> None:
        bare_id = str(runtime_id).removeprefix("runtimes/")
        self._runtime_urls.pop(bare_id, None)
        resp = self._client.delete(
            f"{self._base_url}/runtimes/{bare_id}",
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
        bare_id = str(runtime_id).removeprefix("runtimes/")
        hdrs = self._oauth_headers(user_project, access_token)
        if bare_id in self._runtime_urls:
            resp = self._client.get(f"{self._base_url}/runtimes/{bare_id}", headers=hdrs)
            resp.raise_for_status()
            data = resp.json()
            conn = data.get("connectionInfo") if isinstance(data, dict) else None
            if isinstance(conn, dict) and conn.get("token"):
                return str(conn["token"])
        resp = self._client.post(
            f"{self._base_url}/runtimes/{bare_id}:refreshProxyToken",
            headers=hdrs,
        )
        resp.raise_for_status()
        data = resp.json()
        return str(data["proxy_token"])

    def _execute_via_jupyter(
        self,
        *,
        proxy_url: str,
        proxy_token: str,
        code: str,
        timeout_sec: float = 60.0,
    ) -> dict[str, Any]:
        from datetime import UTC, datetime

        from websockets.sync.client import connect as ws_connect

        base = proxy_url.rstrip("/")
        proxy_headers = {"X-Colab-Runtime-Proxy-Token": proxy_token, "Origin": base}
        validate_zero_oauth(proxy_headers, code)
        k_resp: httpx.Response | None = None
        for attempt in range(3):
            try:
                k_resp = self._client.post(
                    f"{base}/api/kernels",
                    headers=proxy_headers,
                    json={"name": "python3"},
                    timeout=30.0,
                )
                if k_resp.status_code in (502, 503, 504) and attempt < 2:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                k_resp.raise_for_status()
                break
            except (httpx.TransportError, httpx.TimeoutException):
                if attempt >= 2:
                    raise
                time.sleep(2.0 * (attempt + 1))
        assert k_resp is not None
        kernel_id = str(k_resp.json()["id"])

        sess_id = uuid.uuid4().hex
        ws_base = base.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
        ws_url = f"{ws_base}/api/kernels/{kernel_id}/channels?session_id={sess_id}"
        msg_id = uuid.uuid4().hex
        req_frame = json.dumps(
            {
                "header": {
                    "msg_id": msg_id,
                    "session": sess_id,
                    "username": "pentagem",
                    "msg_type": "execute_request",
                    "version": "5.3",
                    "date": datetime.now(UTC).isoformat(),
                },
                "parent_header": {},
                "metadata": {},
                "channel": "shell",
                "buffers": [],
                "content": {
                    "code": code,
                    "silent": False,
                    "store_history": False,
                    "user_expressions": {},
                    "allow_stdin": False,
                    "stop_on_error": True,
                },
            }
        )
        outputs: list[str] = []
        errors: list[str] = []
        ws_attempts = 3
        try:
            ws_conn = None
            last_ws_exc: Exception | None = None
            for attempt in range(ws_attempts):
                try:
                    ws_conn = ws_connect(
                        ws_url,
                        additional_headers=proxy_headers,
                        ping_interval=20,
                        ping_timeout=20,
                        open_timeout=30,
                        close_timeout=5,
                    )
                    break
                except (TimeoutError, OSError) as exc:
                    last_ws_exc = exc
                    if attempt + 1 < ws_attempts:
                        time.sleep(2.0 * (attempt + 1))
            if ws_conn is None:
                assert last_ws_exc is not None
                raise last_ws_exc
            with ws_conn as ws:
                ws.send(req_frame)
                deadline = time.monotonic() + max(0.1, float(timeout_sec))
                while time.monotonic() < deadline:
                    raw = ws.recv(timeout=max(0.1, deadline - time.monotonic()))
                    frame = json.loads(raw)
                    if (frame.get("parent_header") or {}).get("msg_id") != msg_id:
                        continue
                    mtype = frame.get("msg_type")
                    content = frame.get("content") or {}
                    if mtype == "stream":
                        outputs.append(str(content.get("text", "")))
                    elif mtype == "execute_result":
                        txt = (content.get("data") or {}).get("text/plain")
                        if txt is not None:
                            outputs.append(str(txt))
                    elif mtype == "error":
                        ename = content.get("ename", "Error")
                        evalue = content.get("evalue", "")
                        errors.append(f"{ename}: {evalue}")
                    elif mtype == "status" and content.get("execution_state") == "idle":
                        break
        finally:
            try:
                self._client.delete(f"{base}/api/kernels/{kernel_id}", headers=proxy_headers)
            except Exception:
                pass

        out_text = "".join(outputs)
        sha = hashlib.sha256(out_text.encode("utf-8")).hexdigest()
        res: dict[str, Any] = {"output": out_text, "checkpoint_sha256": sha}
        if errors:
            res["error"] = "; ".join(errors)
        return res

    def stage_cas_input(
        self,
        *,
        runtime_id: str,
        proxy_url: str,
        proxy_token: str,
        cas_hash: str,
        data: bytes,
    ) -> None:
        """Upload a CAS blob into /content/cas_in/<sha256> via Jupyter Contents API."""
        del runtime_id
        base = proxy_url.rstrip("/")
        proxy_headers = {"X-Colab-Runtime-Proxy-Token": proxy_token, "Origin": base}
        validate_zero_oauth(proxy_headers)
        # Ensure /content/cas_in directory exists
        dir_payload = {"type": "directory"}
        validate_zero_oauth(proxy_headers, json.dumps(dir_payload))
        dir_resp = self._client.put(
            f"{base}/api/contents/cas_in",
            headers=proxy_headers,
            json=dir_payload,
        )
        if dir_resp.status_code not in (200, 201, 409):
            dir_resp.raise_for_status()

        b64_content = base64.b64encode(data).decode("ascii")
        file_payload = {
            "type": "file",
            "format": "base64",
            "content": b64_content,
        }
        # Header check only: binary CAS blobs are already screened by DlpScanner,
        # whereas random base64 bytes can contain substrings like 'bearer'.
        validate_zero_oauth(proxy_headers)
        file_resp = self._client.put(
            f"{base}/api/contents/cas_in/{cas_hash}",
            headers=proxy_headers,
            json=file_payload,
            timeout=120.0,
        )
        file_resp.raise_for_status()

    def download_cas_output(
        self,
        *,
        runtime_id: str,
        proxy_url: str,
        proxy_token: str,
        rel_path: str,
    ) -> bytes:
        """Download a declared output file from /content/<rel_path> via Jupyter Contents API."""
        del runtime_id
        clean_rel = rel_path.strip().lstrip("/")
        if not clean_rel or ".." in Path(clean_rel).parts:
            raise ValueError(f"Invalid PENTAGEM_CAS_OUT path: {rel_path!r}")
        base = proxy_url.rstrip("/")
        proxy_headers = {"X-Colab-Runtime-Proxy-Token": proxy_token, "Origin": base}
        validate_zero_oauth(proxy_headers, clean_rel)
        candidates = [clean_rel]
        if clean_rel.startswith("content/"):
            alt = clean_rel.removeprefix("content/")
            if alt:
                candidates.append(alt)
        else:
            candidates.append(f"content/{clean_rel}")

        resp: httpx.Response | None = None
        for cand_idx, cand_rel in enumerate(candidates):
            for attempt in range(3):
                try:
                    resp = self._client.get(
                        f"{base}/api/contents/{cand_rel}",
                        headers=proxy_headers,
                        params={"content": "1", "format": "base64"},
                        timeout=120.0,
                    )
                    if resp.status_code == 404 and cand_idx + 1 < len(candidates):
                        break
                    if resp.status_code in (502, 503, 504) and attempt < 2:
                        time.sleep(1.5 * (attempt + 1))
                        continue
                    resp.raise_for_status()
                    break
                except (httpx.TransportError, httpx.TimeoutException):
                    if attempt >= 2:
                        raise
                    time.sleep(1.5 * (attempt + 1))
            if resp is not None and resp.status_code < 400:
                break
        assert resp is not None
        resp.raise_for_status()
        payload = resp.json()
        fmt = payload.get("format")
        content = payload.get("content", "")
        if fmt == "base64":
            return base64.b64decode(str(content))
        return str(content).encode("utf-8")

    def execute_command(
        self,
        *,
        runtime_id: str,
        script_or_notebook: str,
        proxy_token: str,
        checkpoint_cas_hash: str | None = None,
        timeout_sec: float = 60.0,
    ) -> dict[str, Any]:
        headers = {"X-Colab-Runtime-Proxy-Token": proxy_token}
        validate_zero_oauth(headers, script_or_notebook)
        bare_id = str(runtime_id).removeprefix("runtimes/")
        if bare_id in self._runtime_urls:
            return self._execute_via_jupyter(
                proxy_url=self._runtime_urls[bare_id],
                proxy_token=proxy_token,
                code=script_or_notebook,
                timeout_sec=float(timeout_sec),
            )
        body: dict[str, Any] = {"script_or_notebook": script_or_notebook}
        if checkpoint_cas_hash is not None:
            body["checkpoint_cas_hash"] = checkpoint_cas_hash
        resp = self._client.post(
            f"{self._base_url}/runtimes/{bare_id}:execute",
            headers=headers,
            json=body,
            timeout=float(timeout_sec),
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
