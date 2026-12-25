"""Tests for the core auth module: JWT building, installation resolution, token minting."""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from pytest_httpx import HTTPXMock

from robotsix_github_auth import (
    InstallationToken,
    RateLimitError,
    RepoNotInstalledError,
    TokenMintError,
    mint_installation_token,
    resolve_installation_id_for_repo,
)
from robotsix_github_auth._auth import (
    _build_app_jwt,
    _mint_locks,
    _parse_retry_after,
    _resolve_installation_id,
    _resolve_installation_id_for_repo,
)
from robotsix_github_auth._cache import _token_cache


def _load_public_key(private_key_pem: str) -> str:
    """Derive the public key from a private key PEM."""
    private_key = serialization.load_pem_private_key(private_key_pem.encode(), password=None)
    public_key = private_key.public_key()
    return public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()


class TestBuildAppJwt:
    def test_jwt_structure(self, app_id: str, private_key: str) -> None:
        token = _build_app_jwt(app_id, private_key)
        public_key = _load_public_key(private_key)
        decoded = jwt.decode(token, public_key, algorithms=["RS256"])
        assert decoded["iss"] == app_id
        assert "iat" in decoded
        assert "exp" in decoded
        assert decoded["exp"] > decoded["iat"]

    def test_jwt_algorithm_is_rs256(self, app_id: str, private_key: str) -> None:
        token = _build_app_jwt(app_id, private_key)
        header = jwt.get_unverified_header(token)
        assert header["alg"] == "RS256"

    def test_jwt_signing_failure(self) -> None:
        with pytest.raises(TokenMintError, match="Failed to sign App JWT"):
            _build_app_jwt("123", "not-a-valid-key")


class TestParseRetryAfter:
    def test_missing_header_defaults_to_60(self) -> None:
        assert _parse_retry_after(None) == 60

    def test_integer_seconds(self) -> None:
        assert _parse_retry_after("45") == 45

    def test_http_date(self) -> None:
        # Two minutes in the future as an HTTP-date.
        future = (datetime.now(UTC) + timedelta(minutes=2)).strftime("%a, %d %b %Y %H:%M:%S GMT")
        parsed = _parse_retry_after(future)
        assert 110 <= parsed <= 130

    def test_unparseable_defaults_to_60(self) -> None:
        assert _parse_retry_after("not-a-date") == 60


class TestResolveInstallationId:
    def test_resolves_from_repo(self, app_id: str, private_key: str, httpx_mock: HTTPXMock) -> None:
        jwt_token = _build_app_jwt(app_id, private_key)
        httpx_mock.add_response(
            url="https://api.github.com/repos/octocat/hello-world/installation",
            json={"id": 42, "account": {"login": "octocat"}},
            status_code=200,
        )
        iid = _resolve_installation_id(jwt_token, "octocat", "hello-world")
        assert iid == "42"

    def test_raises_on_404(self, app_id: str, private_key: str, httpx_mock: HTTPXMock) -> None:
        jwt_token = _build_app_jwt(app_id, private_key)
        httpx_mock.add_response(
            url="https://api.github.com/repos/octocat/hello-world/installation",
            status_code=404,
        )
        with pytest.raises(RepoNotInstalledError, match="not installed") as excinfo:
            _resolve_installation_id(jwt_token, "octocat", "hello-world")
        # A "repo not installed" error must stay catchable as TokenMintError.
        assert isinstance(excinfo.value, TokenMintError)
        assert excinfo.value.owner == "octocat"
        assert excinfo.value.repo == "hello-world"

    def test_raises_rate_limit_on_429(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        jwt_token = _build_app_jwt(app_id, private_key)
        httpx_mock.add_response(
            url="https://api.github.com/repos/octocat/hello-world/installation",
            status_code=429,
            headers={"Retry-After": "45"},
        )
        with pytest.raises(RateLimitError) as excinfo:
            _resolve_installation_id(jwt_token, "octocat", "hello-world")
        # RateLimitError must remain catchable as a TokenMintError.
        assert isinstance(excinfo.value, TokenMintError)
        assert excinfo.value.retry_after_seconds == 45

    def test_rate_limit_without_retry_after_defaults(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        """A 429 lacking a Retry-After header must not crash and defaults to 60s."""
        jwt_token = _build_app_jwt(app_id, private_key)
        httpx_mock.add_response(
            url="https://api.github.com/repos/octocat/hello-world/installation",
            status_code=429,
        )
        with pytest.raises(RateLimitError) as excinfo:
            _resolve_installation_id(jwt_token, "octocat", "hello-world")
        assert isinstance(excinfo.value, TokenMintError)
        assert excinfo.value.retry_after_seconds == 60

    @pytest.mark.parametrize("status_code", [401, 403])
    def test_other_error_statuses_stay_token_mint_error(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock, status_code: int
    ) -> None:
        """Non-429 error statuses must still raise a plain TokenMintError (no regression)."""
        jwt_token = _build_app_jwt(app_id, private_key)
        httpx_mock.add_response(
            url="https://api.github.com/repos/octocat/hello-world/installation",
            status_code=status_code,
        )
        with pytest.raises(TokenMintError, match=f"HTTP {status_code}") as excinfo:
            _resolve_installation_id(jwt_token, "octocat", "hello-world")
        # A generic failure must NOT be misclassified as a rate-limit error.
        assert not isinstance(excinfo.value, RateLimitError)

    def test_raises_on_network_error(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        jwt_token = _build_app_jwt(app_id, private_key)
        httpx_mock.add_exception(
            httpx.RequestError("Connection refused"),
            url="https://api.github.com/repos/octocat/hello-world/installation",
        )
        with pytest.raises(TokenMintError, match="Connection refused"):
            _resolve_installation_id(jwt_token, "octocat", "hello-world")

    def test_raises_when_installation_id_missing_in_response(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        jwt_token = _build_app_jwt(app_id, private_key)
        httpx_mock.add_response(
            url="https://api.github.com/repos/octocat/hello-world/installation",
            json={"account": {"login": "octocat"}},
            status_code=200,
        )
        with pytest.raises(RepoNotInstalledError, match="not installed"):
            _resolve_installation_id(jwt_token, "octocat", "hello-world")

    def test_resolve_installation_non_json_response(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        jwt_token = _build_app_jwt(app_id, private_key)
        httpx_mock.add_response(
            url="https://api.github.com/repos/octocat/hello-world/installation",
            html="<html>Proxy Error</html>",
            status_code=200,
        )
        with pytest.raises(TokenMintError):
            _resolve_installation_id(jwt_token, "octocat", "hello-world")


class TestResolveInstallationIdForRepo:
    """The ``owner/repo``-string resolver used by the auto-resolution path."""

    def test_resolves_from_owner_repo_string(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        """The resolver returns the id from the installations API, not a config value."""
        jwt_token = _build_app_jwt(app_id, private_key)
        httpx_mock.add_response(
            url="https://api.github.com/repos/damien-robotsix/robotsix-chat-mobile/installation",
            json={"id": 7777},
            status_code=200,
        )
        iid = _resolve_installation_id_for_repo(jwt_token, "damien-robotsix/robotsix-chat-mobile")
        assert iid == "7777"

    def test_result_is_cached_within_ttl(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        """Two resolutions within the TTL trigger only one installations-API lookup."""
        jwt_token = _build_app_jwt(app_id, private_key)
        httpx_mock.add_response(
            url="https://api.github.com/repos/damien-robotsix/robotsix-mill/installation",
            json={"id": 5150},
            status_code=200,
        )
        first = _resolve_installation_id_for_repo(jwt_token, "damien-robotsix/robotsix-mill")
        second = _resolve_installation_id_for_repo(jwt_token, "damien-robotsix/robotsix-mill")
        assert first == second == "5150"
        resolution_requests = [
            r for r in httpx_mock.get_requests() if str(r.url).endswith("/installation")
        ]
        assert len(resolution_requests) == 1

    def test_invalid_repo_string_raises(self, app_id: str, private_key: str) -> None:
        jwt_token = _build_app_jwt(app_id, private_key)
        with pytest.raises(TokenMintError, match="expected 'owner/repo'"):
            _resolve_installation_id_for_repo(jwt_token, "no-slash")


class TestPublicResolveInstallationIdForRepo:
    """The public, exported per-repo installation resolver with built-in caching."""

    def test_resolves_installation_id(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(
            url="https://api.github.com/repos/octocat/hello-world/installation",
            json={"id": 42},
            status_code=200,
        )
        iid = resolve_installation_id_for_repo(
            owner="octocat",
            repo="hello-world",
            app_id=app_id,
            private_key=private_key,
        )
        assert iid == "42"

    def test_result_is_cached_within_ttl(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        """Two resolutions within the TTL trigger only one installations-API lookup."""
        httpx_mock.add_response(
            url="https://api.github.com/repos/octocat/hello-world/installation",
            json={"id": 42},
            status_code=200,
        )
        first = resolve_installation_id_for_repo(
            owner="octocat",
            repo="hello-world",
            app_id=app_id,
            private_key=private_key,
        )
        second = resolve_installation_id_for_repo(
            owner="octocat",
            repo="hello-world",
            app_id=app_id,
            private_key=private_key,
        )
        assert first == second == "42"
        resolution_requests = [
            r for r in httpx_mock.get_requests() if str(r.url).endswith("/installation")
        ]
        assert len(resolution_requests) == 1

    def test_raises_when_repo_not_installed(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(
            url="https://api.github.com/repos/octocat/hello-world/installation",
            status_code=404,
        )
        with pytest.raises(RepoNotInstalledError, match="not installed"):
            resolve_installation_id_for_repo(
                owner="octocat",
                repo="hello-world",
                app_id=app_id,
                private_key=private_key,
            )


class TestMintInstallationToken:
    def setup_method(self) -> None:
        _token_cache.clear()

    @staticmethod
    def _mock_installation_api(
        httpx_mock: HTTPXMock,
        *,
        installation_id: int = 42,
        token: str = "ghs_mocktoken123",
        expires_at: str | None = None,
        permissions: dict | None = None,
    ) -> None:
        """Set up the mock HTTP responses for a full mint flow."""
        if expires_at is None:
            expires_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        if permissions is None:
            permissions = {"contents": "read"}

        # Installation resolution endpoint
        httpx_mock.add_response(
            url="https://api.github.com/repos/octocat/hello-world/installation",
            json={"id": installation_id},
            status_code=200,
        )
        # Token minting endpoint
        httpx_mock.add_response(
            url=f"https://api.github.com/app/installations/{installation_id}/access_tokens",
            json={
                "token": token,
                "expires_at": expires_at,
                "permissions": permissions,
            },
            status_code=201,
        )

    def test_mints_with_installation_id(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        expires_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/42/access_tokens",
            json={
                "token": "ghs_abc",
                "expires_at": expires_at,
                "permissions": {"contents": "read"},
            },
            status_code=201,
        )
        token = mint_installation_token(app_id, private_key, installation_id="42")
        assert token.token == "ghs_abc"
        assert token.permissions == {"contents": "read"}

    def test_mints_with_owner_repo_resolution(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        self._mock_installation_api(httpx_mock)
        token = mint_installation_token(
            app_id,
            private_key,
            owner="octocat",
            repo="hello-world",
        )
        assert token.token == "ghs_mocktoken123"

    def test_raises_rate_limit_on_mint_429(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/42/access_tokens",
            status_code=429,
            headers={"Retry-After": "30"},
        )
        with pytest.raises(RateLimitError) as excinfo:
            mint_installation_token(app_id, private_key, installation_id="42")
        # RateLimitError must remain catchable as a TokenMintError.
        assert isinstance(excinfo.value, TokenMintError)
        assert excinfo.value.retry_after_seconds == 30

    def test_mint_rate_limit_without_retry_after_defaults(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        """A mint 429 without Retry-After must not crash and defaults to 60s."""
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/42/access_tokens",
            status_code=429,
        )
        with pytest.raises(RateLimitError) as excinfo:
            mint_installation_token(app_id, private_key, installation_id="42")
        assert isinstance(excinfo.value, TokenMintError)
        assert excinfo.value.retry_after_seconds == 60

    def test_mint_rate_limit_caught_as_token_mint_error(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        """Existing call sites catching TokenMintError still handle a rate limit."""
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/42/access_tokens",
            status_code=429,
            headers={"Retry-After": "17"},
        )
        with pytest.raises(TokenMintError) as excinfo:
            mint_installation_token(app_id, private_key, installation_id="42")
        assert isinstance(excinfo.value, RateLimitError)
        assert excinfo.value.retry_after_seconds == 17

    @pytest.mark.parametrize("status_code", [401, 403])
    def test_mint_other_error_statuses_stay_token_mint_error(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock, status_code: int
    ) -> None:
        """Non-429 mint error statuses must still raise a plain TokenMintError."""
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/42/access_tokens",
            status_code=status_code,
        )
        with pytest.raises(TokenMintError, match=f"HTTP {status_code}") as excinfo:
            mint_installation_token(app_id, private_key, installation_id="42")
        assert not isinstance(excinfo.value, RateLimitError)

    def test_raises_when_missing_params(self, app_id: str, private_key: str) -> None:
        with pytest.raises(TokenMintError, match="installation_id or both owner and repo"):
            mint_installation_token(app_id, private_key)

    def test_raises_when_only_owner_given(self, app_id: str, private_key: str) -> None:
        with pytest.raises(TokenMintError, match="installation_id or both owner and repo"):
            mint_installation_token(app_id, private_key, owner="octocat")

    def test_raises_when_only_repo_given(self, app_id: str, private_key: str) -> None:
        with pytest.raises(TokenMintError, match="installation_id or both owner and repo"):
            mint_installation_token(app_id, private_key, repo="hello-world")

    def test_caches_and_reuses_token(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/42/access_tokens",
            json={
                "token": "ghs_first",
                "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                "permissions": {"contents": "read"},
            },
            status_code=201,
        )
        # First call: mint
        token1 = mint_installation_token(app_id, private_key, installation_id="42")
        assert token1.token == "ghs_first"

        # Second call: should come from cache (no additional HTTP mock needed)
        # We need to NOT add another response — if the cache works, no request is made.
        # However, httpx_mock will raise if an unexpected request occurs.
        token2 = mint_installation_token(app_id, private_key, installation_id="42")
        assert token2.token == "ghs_first"
        assert token2 is token1  # Same object from cache

    def test_caches_and_reuses_token_with_owner_repo(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        # Only ONE resolution response is registered: the installation-id
        # cache means the second mint neither re-resolves nor re-mints.
        self._mock_installation_api(httpx_mock)
        # First call: resolve + mint
        token1 = mint_installation_token(app_id, private_key, owner="octocat", repo="hello-world")
        assert token1.token == "ghs_mocktoken123"

        # Second call: installation-id cache hit -> returns cached token
        # (no resolution and no mint HTTP call).
        token2 = mint_installation_token(app_id, private_key, owner="octocat", repo="hello-world")
        assert token2.token == "ghs_mocktoken123"
        assert token2 is token1  # Same object from cache

        # Exactly one installation-resolution request was made.
        resolution_requests = [
            r for r in httpx_mock.get_requests() if str(r.url).endswith("/installation")
        ]
        assert len(resolution_requests) == 1

    def test_different_scopes_different_cache_entries(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        # First scope set
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/42/access_tokens",
            json={
                "token": "ghs_read",
                "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                "permissions": {"contents": "read"},
            },
            status_code=201,
        )
        tok_read = mint_installation_token(
            app_id,
            private_key,
            installation_id="42",
            scopes={"contents": "read"},
        )
        assert tok_read.token == "ghs_read"

        # Second scope set (different)
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/42/access_tokens",
            json={
                "token": "ghs_write",
                "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                "permissions": {"contents": "write"},
            },
            status_code=201,
        )
        tok_write = mint_installation_token(
            app_id,
            private_key,
            installation_id="42",
            scopes={"contents": "write"},
        )
        assert tok_write.token == "ghs_write"

    def test_http_error_propagates(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/42/access_tokens",
            status_code=500,
        )
        with pytest.raises(TokenMintError, match="HTTP 500"):
            mint_installation_token(app_id, private_key, installation_id="42")

    def test_raises_on_network_error_during_mint(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_exception(
            httpx.RequestError("Connection reset"),
            url="https://api.github.com/app/installations/42/access_tokens",
        )
        with pytest.raises(TokenMintError, match="Connection reset"):
            mint_installation_token(app_id, private_key, installation_id="42")

    def test_raises_on_malformed_mint_response(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/42/access_tokens",
            json={"token": "ghs_notime"},
            status_code=201,
        )
        with pytest.raises(TokenMintError, match="missing or invalid field"):
            mint_installation_token(app_id, private_key, installation_id="42")

    def test_mint_token_non_json_response(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/42/access_tokens",
            html="<html>Proxy Error</html>",
            status_code=201,
        )
        with pytest.raises(TokenMintError):
            mint_installation_token(app_id, private_key, installation_id="42")

    def test_raises_on_missing_token_field(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/42/access_tokens",
            json={"expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()},
            status_code=201,
        )
        with pytest.raises(TokenMintError, match="missing or invalid field"):
            mint_installation_token(app_id, private_key, installation_id="42")

    def test_raises_on_invalid_iso_timestamp(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/42/access_tokens",
            json={"token": "ghs_badtime", "expires_at": "not-a-timestamp"},
            status_code=201,
        )
        with pytest.raises(TokenMintError, match="missing or invalid field"):
            mint_installation_token(app_id, private_key, installation_id="42")

    def test_expires_at_parsed_as_utc(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        """The expires_at field from GitHub's Z-suffixed ISO string is parsed as UTC."""
        expires_at_gh = "2024-11-25T01:00:02Z"
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/42/access_tokens",
            json={
                "token": "ghs_timetest",
                "expires_at": expires_at_gh,
                "permissions": {"contents": "read"},
            },
            status_code=201,
        )
        token = mint_installation_token(app_id, private_key, installation_id="42")
        assert token.expires_at == datetime(2024, 11, 25, 1, 0, 2, tzinfo=UTC)

    def test_passes_scopes_in_request(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/42/access_tokens",
            json={
                "token": "ghs_scoped",
                "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                "permissions": {"contents": "read", "issues": "write"},
            },
            status_code=201,
        )
        token = mint_installation_token(
            app_id,
            private_key,
            installation_id="42",
            scopes={"contents": "read", "issues": "write"},
        )
        assert token.token == "ghs_scoped"

        # Verify the request body was sent correctly
        request = httpx_mock.get_request()
        assert request is not None
        body = json.loads(request.content)
        assert "permissions" in body
        assert body["permissions"] == {"contents": "read", "issues": "write"}

    def test_single_flight_coalesces_concurrent_mints(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        """N concurrent callers for the same installation hit the API exactly once."""
        num_threads = 8
        expires_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()

        httpx_mock.add_response(
            url="https://api.github.com/app/installations/42/access_tokens",
            json={
                "token": "ghs_singleflight",
                "expires_at": expires_at,
                "permissions": {"contents": "read"},
            },
            status_code=201,
        )

        results: list[object] = [None] * num_threads
        barrier = threading.Barrier(num_threads)

        def worker(index: int) -> None:
            barrier.wait()  # synchronise so all threads race simultaneously
            results[index] = mint_installation_token(app_id, private_key, installation_id="42")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(num_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        # Every caller got a valid token.
        for result in results:
            assert isinstance(result, InstallationToken)
            assert result.token == "ghs_singleflight"

        # The access_tokens endpoint was hit exactly once.
        mint_requests = [r for r in httpx_mock.get_requests() if "access_tokens" in str(r.url)]
        assert len(mint_requests) == 1

    def test_mint_lock_evicted_after_mint(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        """The per-key mint lock registry must not grow unboundedly.

        After a mint completes, its per-key lock is released and the
        entry evicted from ``_mint_locks``, so the registry stays bounded
        by the number of concurrently active mints rather than the set of
        distinct keys ever seen.
        """
        expires_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/42/access_tokens",
            json={
                "token": "ghs_evicted",
                "expires_at": expires_at,
                "permissions": {"contents": "read"},
            },
            status_code=201,
        )

        _mint_locks.clear()
        key = ("42", ())
        token = mint_installation_token(app_id, private_key, installation_id="42")
        assert token.token == "ghs_evicted"
        # The registry must hold no entry for this key after the mint.
        assert key not in _mint_locks

    def test_stale_configured_id_is_overridden_by_resolution(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        """A deliberately-wrong configured id does not break minting.

        When owner/repo are known the installation id is resolved per
        repo and the configured value is ignored, so a stale id (e.g.
        left over after an account-wide App reinstall) cannot 404 the
        mint.
        """
        expires_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        httpx_mock.add_response(
            url="https://api.github.com/repos/damien-robotsix/robotsix-chat-mobile/installation",
            json={"id": 42},  # freshly resolved id
            status_code=200,
        )
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/42/access_tokens",
            json={
                "token": "ghs_fresh",
                "expires_at": expires_at,
                "permissions": {"contents": "read"},
            },
            status_code=201,
        )
        token = mint_installation_token(
            app_id,
            private_key,
            installation_id="99",  # deliberately stale/wrong
            owner="damien-robotsix",
            repo="robotsix-chat-mobile",
        )
        assert token.token == "ghs_fresh"
        # The stale id must never be used to mint.
        stale_mint = [r for r in httpx_mock.get_requests() if "installations/99/" in str(r.url)]
        assert not stale_mint

    def test_resolution_rate_limit_falls_back_to_configured_id(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        """A 429 during installation-id resolution falls back to the configured id.

        The resolution endpoint is rate-limited, but a static
        ``installation_id`` was provided, so minting proceeds against it
        instead of re-raising the RateLimitError.
        """
        expires_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        # Resolution is rate-limited.
        httpx_mock.add_response(
            url="https://api.github.com/repos/octocat/hello-world/installation",
            status_code=429,
            headers={"Retry-After": "30"},
        )
        # Mint against the configured fallback id succeeds.
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/99/access_tokens",
            json={
                "token": "ghs_fallback",
                "expires_at": expires_at,
                "permissions": {"contents": "read"},
            },
            status_code=201,
        )
        token = mint_installation_token(
            app_id,
            private_key,
            installation_id="99",
            owner="octocat",
            repo="hello-world",
        )
        assert token.token == "ghs_fallback"

    def test_resolution_rate_limit_without_configured_id_reraises(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        """A 429 during resolution with no configured id re-raises RateLimitError."""
        httpx_mock.add_response(
            url="https://api.github.com/repos/octocat/hello-world/installation",
            status_code=429,
            headers={"Retry-After": "30"},
        )
        with pytest.raises(RateLimitError) as excinfo:
            mint_installation_token(
                app_id,
                private_key,
                owner="octocat",
                repo="hello-world",
            )
        assert excinfo.value.retry_after_seconds == 30

    def test_mint_404_invalidates_cache_and_reresolves_once(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        """A 404 during mint drops the cached id and re-resolves exactly once."""
        expires_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        # First resolution -> now-stale id 42.
        httpx_mock.add_response(
            url="https://api.github.com/repos/damien-robotsix/robotsix-chat-mobile/installation",
            json={"id": 42},
            status_code=200,
        )
        # Mint against the stale id 404s.
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/42/access_tokens",
            status_code=404,
            json={"message": "Not Found"},
        )
        # Re-resolution -> fresh id 43.
        httpx_mock.add_response(
            url="https://api.github.com/repos/damien-robotsix/robotsix-chat-mobile/installation",
            json={"id": 43},
            status_code=200,
        )
        # Mint against the fresh id succeeds.
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/43/access_tokens",
            json={
                "token": "ghs_after_reresolve",
                "expires_at": expires_at,
                "permissions": {"contents": "read"},
            },
            status_code=201,
        )
        token = mint_installation_token(
            app_id,
            private_key,
            owner="damien-robotsix",
            repo="robotsix-chat-mobile",
        )
        assert token.token == "ghs_after_reresolve"
        # Exactly two resolutions: the initial one plus a single re-resolve.
        resolution_requests = [
            r for r in httpx_mock.get_requests() if str(r.url).endswith("/installation")
        ]
        assert len(resolution_requests) == 2

    def test_mint_404_after_reresolve_raises_repo_not_installed(
        self, app_id: str, private_key: str, httpx_mock: HTTPXMock
    ) -> None:
        """A persistent 404 (even after re-resolving) surfaces RepoNotInstalledError."""
        # Both resolutions return an id whose mint 404s.
        httpx_mock.add_response(
            url="https://api.github.com/repos/octocat/gone/installation",
            json={"id": 42},
            status_code=200,
            is_reusable=True,
        )
        httpx_mock.add_response(
            url="https://api.github.com/app/installations/42/access_tokens",
            status_code=404,
            json={"message": "Not Found"},
            is_reusable=True,
        )
        with pytest.raises(RepoNotInstalledError) as excinfo:
            mint_installation_token(app_id, private_key, owner="octocat", repo="gone")
        assert excinfo.value.owner == "octocat"
        assert excinfo.value.repo == "gone"
