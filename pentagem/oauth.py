"""Desktop PKCE OAuth manager backed by DPAPI secret storage."""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

from pentagem.dpapi import DpapiSecretStore, SecretTamperError
from pentagem.ports import ClockPort, OAuthHttpPort

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
OAUTH_DPAPI_PURPOSE = "pentagem.oauth.token.v1"

REQUIRED_GOOGLE_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/drive.appdata",
    "https://www.googleapis.com/auth/notebook",
    "https://www.googleapis.com/auth/colaboratory",
)


class AuthRequiredError(Exception):
    """Raised when OAuth credentials or required scopes/quota project are missing."""


@dataclass(frozen=True)
class PkceChallenge:
    """PKCE authorization URL and verifier pair."""

    authorize_url: str
    code_verifier: str
    code_challenge: str
    code_challenge_method: str = "S256"


@dataclass(frozen=True)
class OAuthTokenRecord:
    """Persisted OAuth token bundle."""

    access_token: str
    refresh_token: str
    expires_at_utc: datetime
    scopes: tuple[str, ...]
    quota_project: str
    client_secret: str | None = None


@dataclass(frozen=True)
class AuthorizedHeaders:
    """HTTP authorization headers including explicit quota project."""

    authorization: str
    x_goog_user_project: str

    def as_dict(self) -> dict[str, str]:
        """Return headers as a standard dict."""
        return {
            "Authorization": self.authorization,
            "X-Goog-User-Project": self.x_goog_user_project,
        }


class _SystemClock:
    def now_utc(self) -> datetime:
        return datetime.now(UTC)


class GooglePkceAuthManager:
    """Manages Desktop PKCE OAuth and DPAPI-sealed refresh tokens."""

    def __init__(
        self,
        client_id: str,
        http: OAuthHttpPort,
        secret_store: DpapiSecretStore,
        token_path: Path,
        clock: ClockPort | None = None,
        client_secret: str | None = None,
    ) -> None:
        self._client_id = client_id
        self._http = http
        self._secret_store = secret_store
        self._token_path = token_path
        self._clock: ClockPort = clock or _SystemClock()
        self._client_secret: str | None = (client_secret or "").strip() or None

    def build_authorize_url(self, scopes: Sequence[str], redirect_uri: str) -> PkceChallenge:
        """Build a Google OAuth2 PKCE S256 authorization URL."""
        verifier = secrets.token_urlsafe(64)
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
        query = urlencode(
            {
                "client_id": self._client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": " ".join(scopes),
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "access_type": "offline",
                "prompt": "consent",
            }
        )
        return PkceChallenge(
            authorize_url=f"{GOOGLE_AUTH_URL}?{query}",
            code_verifier=verifier,
            code_challenge=challenge,
        )

    def exchange_code(
        self,
        code: str,
        code_verifier: str,
        redirect_uri: str,
        quota_project: str,
    ) -> OAuthTokenRecord:
        """Exchange an authorization code for tokens and seal them with DPAPI."""
        if not quota_project.strip():
            raise AuthRequiredError(
                "AUTH_REQUIRED: X-Goog-User-Project quota_project is required; "
                "run `pentagem-cli auth google --quota-project <project-id> --interactive`."
            )

        form: dict[str, str] = {
            "client_id": self._client_id,
            "code": code,
            "code_verifier": code_verifier,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }
        if self._client_secret:
            form["client_secret"] = self._client_secret

        status, body = self._http.post_form(GOOGLE_TOKEN_URL, form)
        if status != 200 or "access_token" not in body or "refresh_token" not in body:
            err_code = body.get("error")
            err_desc = body.get("error_description")
            detail = f" ({err_code}: {err_desc})" if err_code or err_desc else ""
            raise AuthRequiredError(
                f"AUTH_REQUIRED: OAuth code exchange failed{detail}; "
                "run `pentagem-cli auth google --interactive --reuse-existing`."
            )

        expires_in = int(body.get("expires_in", 3600))  # type: ignore[arg-type]
        raw_scope = str(body.get("scope", ""))
        scopes = tuple(s for s in raw_scope.split() if s)
        record = OAuthTokenRecord(
            access_token=str(body["access_token"]),
            refresh_token=str(body["refresh_token"]),
            expires_at_utc=self._clock.now_utc() + timedelta(seconds=expires_in),
            scopes=scopes,
            quota_project=quota_project.strip(),
            client_secret=self._client_secret,
        )
        self._save_record(record)
        return record

    def get_access_token(self, required_scopes: Sequence[str]) -> AuthorizedHeaders:
        """Return valid Authorization and X-Goog-User-Project headers, refreshing if needed."""
        record = self._load_record()
        if not record.quota_project:
            raise AuthRequiredError(
                "AUTH_REQUIRED: Missing X-Goog-User-Project; "
                "run `pentagem-cli auth google --quota-project <project-id> --interactive`."
            )

        missing = [scope for scope in required_scopes if scope not in record.scopes]
        if missing:
            raise AuthRequiredError(
                f"AUTH_REQUIRED: Missing required OAuth scopes {missing}; "
                "run `pentagem-cli auth google --interactive --reuse-existing`."
            )

        if self._clock.now_utc() >= record.expires_at_utc - timedelta(seconds=60):
            record = self._refresh_record(record)

        return AuthorizedHeaders(
            authorization=f"Bearer {record.access_token}",
            x_goog_user_project=record.quota_project,
        )

    def _refresh_record(self, record: OAuthTokenRecord) -> OAuthTokenRecord:
        secret = self._client_secret or record.client_secret
        form: dict[str, str] = {
            "client_id": self._client_id,
            "refresh_token": record.refresh_token,
            "grant_type": "refresh_token",
        }
        if secret:
            form["client_secret"] = secret

        status, body = self._http.post_form(GOOGLE_TOKEN_URL, form)
        if status != 200 or "access_token" not in body:
            err_code = body.get("error")
            err_desc = body.get("error_description")
            detail = f" ({err_code}: {err_desc})" if err_code or err_desc else ""
            raise AuthRequiredError(
                f"AUTH_REQUIRED: OAuth refresh failed{detail}; "
                "run `pentagem-cli auth google --interactive --reuse-existing`."
            )

        expires_in = int(body.get("expires_in", 3600))  # type: ignore[arg-type]
        raw_scope = str(body.get("scope", ""))
        scopes = tuple(s for s in raw_scope.split() if s) if raw_scope else record.scopes
        updated = OAuthTokenRecord(
            access_token=str(body["access_token"]),
            refresh_token=str(body.get("refresh_token", record.refresh_token)),
            expires_at_utc=self._clock.now_utc() + timedelta(seconds=expires_in),
            scopes=scopes,
            quota_project=record.quota_project,
            client_secret=secret,
        )
        self._save_record(updated)
        return updated

    def _save_record(self, record: OAuthTokenRecord) -> None:
        payload_obj: dict[str, object] = {
            "access_token": record.access_token,
            "refresh_token": record.refresh_token,
            "expires_at_utc": record.expires_at_utc.isoformat(),
            "scopes": list(record.scopes),
            "quota_project": record.quota_project,
        }
        if record.client_secret:
            payload_obj["client_secret"] = record.client_secret
        payload = json.dumps(payload_obj).encode()
        self._secret_store.seal_to_file(self._token_path, payload, purpose=OAUTH_DPAPI_PURPOSE)

    def _load_record(self) -> OAuthTokenRecord:
        if not self._token_path.exists():
            raise AuthRequiredError(
                "AUTH_REQUIRED: No DPAPI-sealed OAuth token found; "
                "run `pentagem-cli auth google --interactive --reuse-existing`."
            )
        try:
            raw = self._secret_store.unseal_from_file(
                self._token_path, purpose=OAUTH_DPAPI_PURPOSE
            )
            data = json.loads(raw.decode())
            raw_secret = data.get("client_secret")
            return OAuthTokenRecord(
                access_token=str(data["access_token"]),
                refresh_token=str(data["refresh_token"]),
                expires_at_utc=datetime.fromisoformat(str(data["expires_at_utc"])),
                scopes=tuple(str(s) for s in data["scopes"]),
                quota_project=str(data["quota_project"]),
                client_secret=str(raw_secret) if raw_secret else None,
            )
        except (SecretTamperError, KeyError, ValueError, json.JSONDecodeError) as exc:
            raise AuthRequiredError(
                "AUTH_REQUIRED: Stored OAuth token is unreadable or tampered; "
                "run `pentagem-cli auth google --interactive --reuse-existing`."
            ) from exc
