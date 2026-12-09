"""Tests for Issue 001: DPAPI, PKCE OAuth, Clean Chrome Auth, and Airgap Policy."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from pentagem.airgap import AirgapAllowlist, AirgapPolicyLoader
from pentagem.chrome_auth import ChromeCleanAuthBootstrap
from pentagem.dpapi import DpapiSecretStore, SecretTamperError
from pentagem.oauth import (
    REQUIRED_GOOGLE_SCOPES,
    AuthRequiredError,
    GooglePkceAuthManager,
)


class FakeDpapiBackend:
    """Deterministic in-memory DPAPI backend for AFK tests."""

    def __init__(self, key: bytes = b"test-dpapi-master-key") -> None:
        self._key = key

    def _xor(self, data: bytes, entropy: bytes) -> bytes:
        stream = hashlib.sha256(self._key + entropy).digest()
        return bytes(b ^ stream[i % len(stream)] for i, b in enumerate(data))

    def protect(self, plaintext: bytes, entropy: bytes) -> bytes:
        masked = self._xor(plaintext, entropy)
        mac = hmac.new(self._key, entropy + b":" + masked, hashlib.sha256).digest()
        return mac + masked

    def unprotect(self, ciphertext: bytes, entropy: bytes) -> bytes:
        if len(ciphertext) < 32:
            raise ValueError("Ciphertext too short")
        mac, masked = ciphertext[:32], ciphertext[32:]
        expected = hmac.new(self._key, entropy + b":" + masked, hashlib.sha256).digest()
        if not hmac.compare_digest(mac, expected):
            raise ValueError("DPAPI MAC mismatch")
        return self._xor(masked, entropy)


def test_dpapi_seal_unseal_roundtrip_and_tamper_rejection(tmp_path: Path) -> None:
    store = DpapiSecretStore(backend=FakeDpapiBackend())
    secret = b"refresh-token-12345"

    sealed = store.seal(secret, purpose="oauth_refresh_token")
    assert sealed != secret
    assert store.unseal(sealed, purpose="oauth_refresh_token") == secret

    # Wrong purpose must raise SecretTamperError
    with pytest.raises(SecretTamperError):
        store.unseal(sealed, purpose="wrong_purpose")

    # Tampered ciphertext must raise SecretTamperError
    tampered = sealed[:-1] + bytes([sealed[-1] ^ 0xFF])
    with pytest.raises(SecretTamperError):
        store.unseal(tampered, purpose="oauth_refresh_token")

    # Atomic file persistence via os.replace leaves zero plaintext on disk
    secret_path = tmp_path / "token.dpapi"
    store.seal_to_file(secret_path, secret, purpose="oauth_refresh_token")
    raw_disk = secret_path.read_bytes()
    assert secret not in raw_disk
    assert store.unseal_from_file(secret_path, purpose="oauth_refresh_token") == secret



class FakeClock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def now_utc(self) -> datetime:
        return self.now


class FakeOAuthHttp:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, str], dict[str, str] | None]] = []
        self.next_response: tuple[int, dict[str, object]] = (200, {})

    def post_form(
        self,
        url: str,
        data: Mapping[str, str],
        headers: Mapping[str, str] | None = None,
    ) -> tuple[int, Mapping[str, object]]:
        self.calls.append((url, dict(data), dict(headers) if headers else None))
        return self.next_response


def test_pkce_oauth_flow_refresh_and_fail_closed_guards(tmp_path: Path) -> None:
    store = DpapiSecretStore(backend=FakeDpapiBackend())
    http = FakeOAuthHttp()
    clock = FakeClock(datetime(2026, 12, 9, 12, 0, tzinfo=UTC))
    token_path = tmp_path / "oauth_token.dpapi"

    mgr = GooglePkceAuthManager(
        client_id="client-123",
        http=http,
        secret_store=store,
        token_path=token_path,
        clock=clock,
    )

    # 1. Missing token on disk -> AUTH_REQUIRED
    with pytest.raises(AuthRequiredError, match="AUTH_REQUIRED"):
        mgr.get_access_token(REQUIRED_GOOGLE_SCOPES)

    # 2. Build PKCE authorize URL
    challenge = mgr.build_authorize_url(
        scopes=REQUIRED_GOOGLE_SCOPES,
        redirect_uri="http://127.0.0.1:8765/callback",
    )
    assert "code_challenge=" in challenge.authorize_url
    assert challenge.code_challenge_method == "S256"

    # 3. Exchange code -> persists DPAPI-sealed token (no plaintext on disk)
    http.next_response = (
        200,
        {
            "access_token": "ya29.initial-access",
            "refresh_token": "1//refresh-secret",
            "expires_in": 3600,
            "scope": " ".join(REQUIRED_GOOGLE_SCOPES),
        },
    )
    record = mgr.exchange_code(
        code="auth-code-1",
        code_verifier=challenge.code_verifier,
        redirect_uri="http://127.0.0.1:8765/callback",
        quota_project="pentagem-quota-proj",
    )
    assert record.quota_project == "pentagem-quota-proj"
    assert b"1//refresh-secret" not in token_path.read_bytes()

    # 4. get_access_token returns Authorization + X-Goog-User-Project
    headers = mgr.get_access_token(REQUIRED_GOOGLE_SCOPES)
    assert headers.authorization == "Bearer ya29.initial-access"
    assert headers.x_goog_user_project == "pentagem-quota-proj"

    # 5. Missing scope or empty quota_project raises AUTH_REQUIRED
    with pytest.raises(AuthRequiredError, match="AUTH_REQUIRED"):
        mgr.exchange_code(
            code="auth-code-2",
            code_verifier=challenge.code_verifier,
            redirect_uri="http://127.0.0.1:8765/callback",
            quota_project="",
        )
    with pytest.raises(AuthRequiredError, match="AUTH_REQUIRED"):
        mgr.get_access_token([*REQUIRED_GOOGLE_SCOPES, "https://www.googleapis.com/auth/extra"])

    # 6. Expired access token triggers refresh via OAuthHttpPort
    clock.now = clock.now + timedelta(hours=2)
    http.next_response = (
        200,
        {
            "access_token": "ya29.refreshed-access",
            "expires_in": 3600,
            "scope": " ".join(REQUIRED_GOOGLE_SCOPES),
        },
    )
    refreshed = mgr.get_access_token(REQUIRED_GOOGLE_SCOPES)
    assert refreshed.authorization == "Bearer ya29.refreshed-access"
    assert refreshed.x_goog_user_project == "pentagem-quota-proj"



class FakeBrowserLauncher:
    def __init__(self) -> None:
        self.launches: list[tuple[str | Path, list[str]]] = []

    def launch(self, executable: str | Path, args: Sequence[str]) -> int:
        self.launches.append((executable, list(args)))
        return 4242


def test_chrome_clean_auth_bootstrap_has_zero_cdp_flags(tmp_path: Path) -> None:
    launcher = FakeBrowserLauncher()
    bootstrap = ChromeCleanAuthBootstrap(launcher=launcher, chrome_executable="chrome.exe")
    profile_dir = tmp_path / "clean_profile"

    pid = bootstrap.launch_clean_profile(profile_dir)
    assert pid == 4242
    assert profile_dir.is_dir()
    assert len(launcher.launches) == 1

    _exe, args = launcher.launches[0]
    assert not any(arg.startswith("--remote-debugging-") for arg in args)
    assert f"--user-data-dir={profile_dir}" in args



def test_airgap_policy_fail_closed_and_signed_allowlist_binding(tmp_path: Path) -> None:
    store = DpapiSecretStore(backend=FakeDpapiBackend())
    clock = FakeClock(datetime(2026, 12, 9, 12, 0, tzinfo=UTC))
    loader = AirgapPolicyLoader(secret_store=store, clock=clock)

    ws_a = tmp_path / "client_a"
    ws_b = tmp_path / "client_b"
    ws_a.mkdir()
    ws_b.mkdir()

    # 1. Missing or corrupt .pentagem.toml fails closed to CLIENT_CONFIDENTIAL
    (ws_a / ".pentagem.toml").write_text("not = [valid toml", encoding="utf-8")
    corrupt_policy = loader.load(ws_a)
    assert corrupt_policy.sensitivity == "CLIENT_CONFIDENTIAL"
    for surface in ("drive", "colab", "notebook", "gemini_app"):
        decision = loader.is_surface_allowed(corrupt_policy, surface)  # type: ignore[arg-type]
        assert not decision.allowed
        assert decision.code == "AIRGAP_BLOCKED"

    # 2. Signed allowlist bound to ws_a works before expiry
    allowlist = AirgapAllowlist(
        allow_zero_oauth_colab=True,
        dedicated_notebook_ids=("nb-123",),
        expires_at_utc=datetime(2026, 12, 10, 12, 0, tzinfo=UTC),
    )
    sig_b64 = loader.sign_allowlist(ws_a, allowlist)
    toml_text = (
        'project_slug = "client-a"\n'
        'sensitivity = "CLIENT_CONFIDENTIAL"\n'
        'default_ttl_class = "ephemeral"\n\n'
        "[airgap_allowlist]\n"
        "allow_zero_oauth_colab = true\n"
        'dedicated_notebook_ids = ["nb-123"]\n'
        'expires_at_utc = "2026-12-10T12:00:00+00:00"\n'
        f'dpapi_signature_b64 = "{sig_b64}"\n'
    )
    (ws_a / ".pentagem.toml").write_text(toml_text, encoding="utf-8")

    policy_a = loader.load(ws_a)
    assert loader.is_surface_allowed(policy_a, "colab").allowed is True
    assert loader.is_surface_allowed(policy_a, "notebook", target_id="nb-123").allowed is True
    assert loader.is_surface_allowed(policy_a, "notebook", target_id="nb-other").allowed is False
    assert loader.is_surface_allowed(policy_a, "drive").allowed is False

    # 3. Cross-workspace replay (ws_b using ws_a's signature) -> AIRGAP_BLOCKED
    (ws_b / ".pentagem.toml").write_text(toml_text, encoding="utf-8")
    policy_b = loader.load(ws_b)
    assert loader.is_surface_allowed(policy_b, "colab").code == "AIRGAP_BLOCKED"

    # 4. Expired allowlist via ClockPort -> AIRGAP_BLOCKED
    clock.now = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
    expired_policy = loader.load(ws_a)
    assert loader.is_surface_allowed(expired_policy, "colab").code == "AIRGAP_BLOCKED"
