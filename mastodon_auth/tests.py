import datetime as dt
import json
import warnings
from unittest.mock import MagicMock, patch

import httpx
import requests
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from mastodon.errors import (
    MastodonAPIError,
    MastodonIllegalArgumentError,
    MastodonRatelimitError,
    MastodonServiceUnavailableError,
)
from requests.adapters import BaseAdapter

from accounts.models import Account
from mastodon_auth.forms import MastodonLoginForm
from mastodon_auth.models import AccountAccess, Instance
from mastodon_auth.oauth import AppRegistrationError, Mastodon, authorize_url, is_pleroma, register_app
from mastodon_auth.views import _is_valid_redirect_query, _parse_dt


class IsValidRedirectQueryTests(SimpleTestCase):
    def test_accepts_http_and_https_urls_with_host(self):
        cases = [
            "https://mastodon.social/@user/123",
            "http://example.com/users/alice/statuses/1",
        ]
        for query in cases:
            with self.subTest(query=query):
                self.assertTrue(_is_valid_redirect_query(query))

    def test_rejects_malformed_or_incomplete_urls(self):
        cases = [
            "https:",
            "http:",
            "mastodon.social/@user/123",
            "5879444224296035340",
            "",
            "/redirect/foo",
        ]
        for query in cases:
            with self.subTest(query=query):
                self.assertFalse(_is_valid_redirect_query(query))


class RedirectToLocalViewTests(TestCase):
    def test_invalid_query_redirects_to_home(self):
        for path in ("/redirect/https:", "/redirect/5879444224296035340"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertRedirects(response, "/", fetch_redirect_response=False)

    def test_valid_query_redirects_unauthenticated_users_to_target(self):
        target = "https://mastodon.social/@user/123"
        response = self.client.get(f"/redirect/{target}")

        self.assertRedirects(response, target, fetch_redirect_response=False)


class ParseDtTests(SimpleTestCase):
    def test_none(self):
        self.assertIsNone(_parse_dt(None))
        self.assertIsNone(_parse_dt(""))

    def test_iso_string_with_offset(self):
        # The miauth/httpx paths pass ISO strings.
        result = _parse_dt("2026-06-23T12:00:00+00:00")
        self.assertEqual(result, dt.datetime(2026, 6, 23, 12, 0, tzinfo=dt.UTC))

    def test_date_only_string_becomes_aware_midnight(self):
        result = _parse_dt("2026-06-23")
        self.assertEqual(result, dt.datetime(2026, 6, 23, 0, 0, tzinfo=dt.UTC))

    def test_naive_datetime_object_is_made_aware(self):
        # mastodon.py hands us datetime objects, not strings (was a TypeError).
        result = _parse_dt(dt.datetime(2026, 6, 23, 0, 0))  # noqa: DTZ001 — naive on purpose
        self.assertEqual(result, dt.datetime(2026, 6, 23, 0, 0, tzinfo=dt.UTC))

    def test_aware_datetime_object_passes_through(self):
        aware = dt.datetime(2026, 6, 23, 0, 0, tzinfo=dt.UTC)
        self.assertEqual(_parse_dt(aware), aware)

    def test_date_object_becomes_aware_midnight(self):
        result = _parse_dt(dt.date(2026, 6, 23))
        self.assertEqual(result, dt.datetime(2026, 6, 23, 0, 0, tzinfo=dt.UTC))


class MastodonLoginFormTests(TestCase):
    def test_cleans_instance_to_ascii_hostname(self):
        cases = {
            "mastodon.social": "mastodon.social",
            "https://Mastodon.Social/@test": "mastodon.social",
            "test@mastodon.social": "mastodon.social",
            "grüne.social": "xn--grne-1ra.social",
            "localhost:8000": "localhost:8000",
        }

        for instance, expected in cases.items():
            with self.subTest(instance=instance):
                form = MastodonLoginForm(data={"instance": instance})

                self.assertTrue(form.is_valid())
                self.assertEqual(form.cleaned_data["instance"], expected)

    def test_rejects_invalid_idna_hostname(self):
        cases = [
            "grne%2ê0social",
            "xn--grne social-uhb",
            "xn--grne%20social-uhb",
        ]

        for instance in cases:
            with self.subTest(instance=instance):
                form = MastodonLoginForm(data={"instance": instance})

                self.assertFalse(form.is_valid())
                self.assertIn("instance", form.errors)


class MastodonLoginViewTests(TestCase):
    @patch("mastodon_auth.views.httpx.get")
    def test_invalid_instance_redirects_before_http_request(self, http_get):
        response = self.client.post("/mastodon_login/", {"instance": "grne%2ê0social"})

        self.assertRedirects(response, "/", fetch_redirect_response=False)
        http_get.assert_not_called()
        messages = [str(message) for message in get_messages(response.wsgi_request)]
        self.assertEqual(
            messages,
            ["Invalid instance URL. Please enter a valid Mastodon instance domain name."],
        )

    @patch("mastodon_auth.views.register_app", side_effect=AppRegistrationError(429, "rate limited"))
    @patch("mastodon_auth.views.httpx.get")
    def test_create_app_rate_limited_reuses_existing_credentials(self, http_get, _register):
        """If re-registration fails (e.g. the instance returns 429) but we already
        have working credentials, reuse them and proceed with login instead of
        failing."""
        http_get.return_value = MagicMock(status_code=200)
        instance = Instance.objects.create(
            url="det.social",
            client_id="existing-cid",
            client_secret="existing-secret",
            scopes="read",  # != "read follow" -> triggers re-registration attempt
            software="mastodon",
        )

        response = self.client.post("/mastodon_login/", {"instance": "det.social"})

        self.assertEqual(response.status_code, 302)
        # Redirect goes to the instance's authorize endpoint using the existing
        # client_id; no new app was registered.
        self.assertIn("https://det.social/oauth/authorize?", response["Location"])
        self.assertIn("client_id=existing-cid", response["Location"])
        instance.refresh_from_db()
        self.assertEqual(instance.client_id, "existing-cid")
        self.assertEqual(instance.scopes, "read")
        self.assertFalse([str(m) for m in get_messages(response.wsgi_request)])

    @patch("mastodon_auth.views.httpx.get")
    def test_pleroma_login_forces_consent_flow(self, http_get):
        """Pleroma's already-authorized shortcut returns no code, so we force its
        consent flow with force_login=true. Mastodon must not get force_login."""
        http_get.return_value = MagicMock(status_code=200)
        Instance.objects.create(
            url="pleroma.example",
            client_id="cid",
            client_secret="sec",
            scopes="read follow",
            software="pleroma",
        )
        Instance.objects.create(
            url="mastodon.example",
            client_id="cid2",
            client_secret="sec2",
            scopes="read follow",
            software="mastodon",
        )

        pleroma = self.client.post("/mastodon_login/", {"instance": "pleroma.example"})
        mastodon = self.client.post("/mastodon_login/", {"instance": "mastodon.example"})

        self.assertIn("force_login=true", pleroma["Location"])
        self.assertNotIn("force_login", mastodon["Location"])

    @patch("mastodon_auth.views.detect_software", return_value="mastodon")
    @patch("mastodon_auth.views.register_app", side_effect=AppRegistrationError(429, "rate limited"))
    @patch("mastodon_auth.views.httpx.get")
    def test_create_app_failure_without_existing_credentials_errors(self, http_get, _register, _detect):
        """First-time registration failure with no fallback credentials shows a
        clear 'temporarily unavailable' message instead of a 500 or a misleading
        'not compatible' error."""
        http_get.return_value = MagicMock(status_code=200)

        response = self.client.post("/mastodon_login/", {"instance": "det.social"})

        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertFalse(Instance.objects.filter(url="det.social").exists())
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(len(messages), 1)
        self.assertIn("temporarily unavailable", messages[0])


class AuthorizeUrlTests(SimpleTestCase):
    _kwargs = {
        "api_base_url": "pleroma.example",
        "client_id": "cid",
        "redirect_uri": "https://fedidevs.com/mastodon_auth/",
        "scopes": ("read", "follow"),
        "state": "st-123",
    }

    def test_builds_code_flow_url_without_junk_params(self):
        url = authorize_url(**self._kwargs)
        self.assertTrue(url.startswith("https://pleroma.example/oauth/authorize?"))
        self.assertIn("response_type=code", url)
        self.assertIn("client_id=cid", url)
        self.assertIn("state=st-123", url)
        self.assertIn("scope=read+follow", url)
        # mastodon.py's junk literals must not appear.
        self.assertNotIn("lang=None", url)
        self.assertNotIn("force_login=False", url)
        self.assertNotIn("None", url)

    def test_force_login_included_only_when_requested(self):
        self.assertNotIn("force_login", authorize_url(**self._kwargs))
        self.assertIn("force_login=true", authorize_url(**self._kwargs, force_login=True))

    def test_is_pleroma(self):
        self.assertTrue(is_pleroma("pleroma"))
        self.assertTrue(is_pleroma("Pleroma"))
        self.assertFalse(is_pleroma("mastodon"))
        self.assertFalse(is_pleroma(""))
        self.assertFalse(is_pleroma(None))


class RegisterAppTests(SimpleTestCase):
    _kwargs = {
        "api_base_url": "det.social",
        "client_name": "fedidevs.com",
        "scopes": ("read", "follow"),
        "redirect_uris": "https://fedidevs.com/mastodon_auth/",
        "website": "https://fedidevs.com",
    }

    @patch("mastodon_auth.oauth.httpx.post")
    def test_returns_credentials_on_200(self, post):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"client_id": "cid", "client_secret": "sec"}
        post.return_value = resp

        self.assertEqual(register_app(**self._kwargs), ("cid", "sec"))

    @patch("mastodon_auth.oauth.httpx.post")
    def test_raises_with_status_code_on_429(self, post):
        post.return_value = MagicMock(status_code=429, text="Too Many Requests")

        with self.assertRaises(AppRegistrationError) as ctx:
            register_app(**self._kwargs)
        self.assertEqual(ctx.exception.status_code, 429)

    @patch("mastodon_auth.oauth.httpx.post")
    def test_raises_with_none_status_on_network_error(self, post):
        post.side_effect = httpx.ConnectError("boom")

        with self.assertRaises(AppRegistrationError) as ctx:
            register_app(**self._kwargs)
        self.assertIsNone(ctx.exception.status_code)

    @patch("mastodon_auth.oauth.httpx.post")
    def test_raises_when_credentials_missing_from_body(self, post):
        resp = MagicMock(status_code=200)
        resp.json.return_value = {"error": "nope"}
        post.return_value = resp

        with self.assertRaises(AppRegistrationError) as ctx:
            register_app(**self._kwargs)
        self.assertEqual(ctx.exception.status_code, 200)


class MastodonVersionCheckTests(SimpleTestCase):
    @staticmethod
    def _response(url, status_code, body):
        response = requests.Response()
        response.url = url
        response.status_code = status_code
        response.headers["Content-Type"] = "application/json"
        response._content = json.dumps(body).encode()
        return response

    def test_log_in_survives_instance_endpoint_rejecting_requests(self):
        """mastodon.py retries its version check after the token exchange; when
        /api/v1/instance still fails it used to recurse until RecursionError,
        hitting the instance ~1000 times. Login should just succeed."""

        def request(_method, url, **_kwargs):
            if url.endswith("/oauth/token"):
                return self._response(url, 200, {"access_token": "the-token", "scope": "read follow"})
            return self._response(url, 401, {"error": "This method requires an authenticated user"})

        session = MagicMock()
        session.request.side_effect = request
        mastodon = Mastodon(
            api_base_url="https://locked.example",
            client_id="cid",
            client_secret="secret",
            version_check_mode="none",
            session=session,
        )

        token = mastodon.log_in(
            code="code", redirect_uri="https://fedidevs.com/mastodon_auth/", scopes=["read", "follow"]
        )

        self.assertEqual(token, "the-token")
        self.assertEqual(mastodon.retrieve_mastodon_version(), "1.0.0")
        self.assertLess(session.request.call_count, 10)


class _PixelfedAdapter(BaseAdapter):
    """Answers like Pixelfed: rate-limit remaining/limit headers, no reset."""

    def send(self, request, **kwargs):
        response = requests.Response()
        response.request = request
        response.url = request.url
        response.status_code = 200
        response.headers["Content-Type"] = "application/json"
        response.headers["X-RateLimit-Limit"] = "300"
        response.headers["X-RateLimit-Remaining"] = "299"
        response._content = json.dumps({"id": "42", "username": "alice", "acct": "alice"}).encode()
        return response

    def close(self):
        pass


class MastodonRatelimitHeaderTests(SimpleTestCase):
    def _mastodon(self):
        session = requests.Session()
        session.mount("https://", _PixelfedAdapter())
        return Mastodon(
            api_base_url="https://gram.example",
            client_id="cid",
            client_secret="secret",
            access_token="token",
            version_check_mode="none",
            session=session,
        )

    def test_missing_ratelimit_reset_header_does_not_break_requests(self):
        """Pixelfed omits X-RateLimit-Reset, which made mastodon.py raise
        MastodonRatelimitError on every request (e.g. me() during login)."""
        account = self._mastodon().me()

        self.assertEqual(account["username"], "alice")

    def test_creates_session_with_hook_when_none_given(self):
        mastodon = Mastodon(api_base_url="https://gram.example", version_check_mode="none")

        self.assertEqual(len(mastodon.session.hooks["response"]), 1)


class MastodonAuthCallbackTests(TestCase):
    @patch("mastodon_auth.views.detect_account_moves")
    @patch("mastodon_auth.views.sync_following")
    @patch("mastodon_auth.views.Mastodon")
    def test_pleroma_granular_scope_mismatch_still_logs_in(self, mastodon_cls, sync_following, detect_account_moves):
        """Pleroma returns granular granted scopes, which makes mastodon.py's
        log_in() raise MastodonAPIError after the token exchange succeeded. We
        should fall back to the already-set access token rather than 500."""
        instance = Instance.objects.create(
            url="pleroma.example",
            client_id="cid",
            client_secret="secret",
            scopes="read follow",
        )
        state = "test-state"
        cache.set(f"oauth:{state}", instance.id)

        mastodon = MagicMock()
        mastodon.access_token = "the-token"
        mastodon.log_in.side_effect = MastodonAPIError(
            'Granted scopes "read:accounts follow" do not contain all of the requested scopes "read follow".'
        )
        mastodon.me.return_value = {
            "id": "42",
            "username": "alice",
            "acct": "alice",
            "display_name": "Alice",
            "locked": False,
            "bot": False,
            "group": False,
            "discoverable": True,
            "created_at": timezone.now(),
            "followers_count": 0,
            "following_count": 0,
            "statuses_count": 0,
            "note": "",
            "url": "https://pleroma.example/users/alice",
            "avatar": "https://pleroma.example/avatar.png",
            "avatar_static": "https://pleroma.example/avatar.png",
            "header": "https://pleroma.example/header.png",
            "header_static": "https://pleroma.example/header.png",
            "emojis": [],
            "fields": [],
            "roles": [],
        }
        mastodon_cls.return_value = mastodon

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.get("/mastodon_auth/", {"code": "abc", "state": state})

        self.assertEqual(response.status_code, 302)
        access = AccountAccess.objects.get()
        self.assertEqual(access.access_token, "the-token")
        sync_following.delay.assert_called_once()
        detect_account_moves.delay.assert_called_once_with(access.user_id)

    @patch("mastodon_auth.views.sync_following")
    @patch("mastodon_auth.views.Mastodon")
    def test_token_response_without_scope_still_logs_in(self, mastodon_cls, sync_following):
        """Servers on PHP's league/oauth2-server (Pixelfed and friends) omit "scope"
        from the token response. mastodon.py reads response["scope"] outside its own
        try block, so log_in() raises a bare KeyError after the token exchange
        succeeded. Fall back to the already-set access token rather than 500."""
        instance = Instance.objects.create(
            url="pixelfed.example",
            client_id="cid",
            client_secret="secret",
            scopes="read follow",
        )
        state = "test-state"
        cache.set(f"oauth:{state}", instance.id)

        mastodon = MagicMock()
        mastodon.access_token = "the-token"
        mastodon.log_in.side_effect = KeyError("scope")
        # Pixelfed-shaped verify_credentials: no group/roles/header/uri.
        mastodon.me.return_value = {
            "id": "42",
            "username": "alice",
            "acct": "alice",
            "display_name": "Alice",
            "locked": False,
            "bot": False,
            "discoverable": True,
            "created_at": timezone.now(),
            "followers_count": 0,
            "following_count": 0,
            "statuses_count": 0,
            "note": "",
            "url": "https://pixelfed.example/alice",
            "avatar": "https://pixelfed.example/avatar.png",
            "avatar_static": "https://pixelfed.example/avatar.png",
            "emojis": [],
            "fields": [],
        }
        mastodon_cls.return_value = mastodon

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.get("/mastodon_auth/", {"code": "abc", "state": state})

        self.assertEqual(response.status_code, 302)
        access = AccountAccess.objects.get()
        self.assertEqual(access.access_token, "the-token")
        account = Account.objects.get(account_id="42")
        self.assertFalse(account.group)
        self.assertEqual(account.roles, [])
        self.assertEqual(account.header, "")
        sync_following.delay.assert_called_once()

    @patch("mastodon_auth.views.Mastodon")
    def test_keyerror_without_token_errors(self, mastodon_cls):
        """A KeyError with no access token on the client is a genuine failure and
        must not log the user in."""
        instance = Instance.objects.create(
            url="pixelfed.example",
            client_id="cid",
            client_secret="secret",
            scopes="read follow",
        )
        state = "test-state"
        cache.set(f"oauth:{state}", instance.id)

        mastodon = MagicMock()
        mastodon.access_token = None
        mastodon.log_in.side_effect = KeyError("scope")
        mastodon_cls.return_value = mastodon

        response = self.client.get("/mastodon_auth/", {"code": "abc", "state": state})

        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertFalse(AccountAccess.objects.exists())

    @patch("mastodon_auth.views.sync_following")
    @patch("mastodon_auth.views.Mastodon")
    def test_pleroma_null_account_fields_are_coerced(self, mastodon_cls, sync_following):
        """Pleroma's verify_credentials returns null discoverable/group and omits
        counts/avatars. Those map to NOT NULL columns, so they must be coerced to
        safe defaults rather than crashing the account upsert with a 500."""
        instance = Instance.objects.create(
            url="dima.wiso.uni-hamburg.de",
            client_id="cid",
            client_secret="secret",
            scopes="read follow",
        )
        state = "test-state"
        cache.set(f"oauth:{state}", instance.id)

        mastodon = MagicMock()
        mastodon.access_token = "the-token"
        mastodon.log_in.return_value = "the-token"
        # Minimal Pleroma-shaped response: null booleans, missing counts/media.
        mastodon.me.return_value = {
            "id": "1",
            "username": "anze",
            "acct": "anze",
            "display_name": "anze",
            "locked": False,
            "bot": False,
            "group": None,
            "discoverable": None,
            "noindex": None,
            "created_at": timezone.now(),
            "url": "https://dima.wiso.uni-hamburg.de/users/anze",
        }
        mastodon_cls.return_value = mastodon

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.get("/mastodon_auth/", {"code": "abc", "state": state})

        self.assertEqual(response.status_code, 302)
        account = Account.objects.get(account_id="1")
        self.assertFalse(account.discoverable)
        self.assertFalse(account.group)
        self.assertEqual(account.followers_count, 0)
        self.assertEqual(account.following_count, 0)
        self.assertEqual(account.statuses_count, 0)
        self.assertEqual(account.note, "")
        self.assertEqual(account.avatar, "")
        self.assertEqual(account.emojis, [])
        self.assertEqual(account.roles, [])
        self.assertEqual(account.fields, [])
        self.assertEqual(AccountAccess.objects.get().access_token, "the-token")

    @patch("mastodon_auth.views.sync_following")
    @patch("mastodon_auth.views.Mastodon")
    def test_date_only_last_status_at_is_stored_as_aware(self, mastodon_cls, sync_following):
        """The mastodon.py client parses last_status_at (a bare date) into a *naive
        datetime object*. Passing it straight to the DateTimeField warned under
        active tz support; it must be coerced to an aware datetime instead."""
        instance = Instance.objects.create(
            url="mastodon.example",
            client_id="cid",
            client_secret="secret",
            scopes="read follow",
        )
        state = "test-state"
        cache.set(f"oauth:{state}", instance.id)

        mastodon = MagicMock()
        mastodon.access_token = "the-token"
        mastodon.log_in.return_value = "the-token"
        mastodon.me.return_value = {
            "id": "1",
            "username": "anze",
            "acct": "anze",
            "display_name": "anze",
            "locked": False,
            "created_at": timezone.now(),
            # mastodon.py hands us a naive datetime here, not an ISO string.
            "last_status_at": dt.datetime(2026, 6, 23, 0, 0),  # noqa: DTZ001 — naive on purpose
            "url": "https://mastodon.example/users/anze",
        }
        mastodon_cls.return_value = mastodon

        with warnings.catch_warnings():
            warnings.filterwarnings(
                "error",
                message=r"DateTimeField .* received a naive datetime",
                category=RuntimeWarning,
            )
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.get("/mastodon_auth/", {"code": "abc", "state": state})

        self.assertEqual(response.status_code, 302)
        account = Account.objects.get(account_id="1")
        self.assertIsNotNone(account.last_status_at.tzinfo)

    @patch("mastodon_auth.views.Mastodon")
    def test_token_exchange_failure_without_token_errors(self, mastodon_cls):
        """A genuine MastodonAPIError with no token must not log the user in."""
        instance = Instance.objects.create(
            url="pleroma.example",
            client_id="cid",
            client_secret="secret",
            scopes="read follow",
        )
        state = "test-state"
        cache.set(f"oauth:{state}", instance.id)

        mastodon = MagicMock()
        mastodon.access_token = None
        mastodon.log_in.side_effect = MastodonAPIError("nope")
        mastodon_cls.return_value = mastodon

        response = self.client.get("/mastodon_auth/", {"code": "abc", "state": state})

        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertFalse(AccountAccess.objects.exists())

    @patch("mastodon_auth.views.Mastodon")
    def test_invalid_grant_is_logged_as_warning_not_error(self, mastodon_cls):
        """An expired/reused authorization code (invalid_grant) is user-recoverable.
        It must not log at ERROR (which pages Sentry) and must redirect cleanly."""
        instance = Instance.objects.create(
            url="mastodon.uno",
            client_id="cid",
            client_secret="secret",
            scopes="read follow",
        )
        state = "test-state"
        cache.set(f"oauth:{state}", instance.id)

        mastodon = MagicMock()
        mastodon.log_in.side_effect = MastodonIllegalArgumentError(
            "Invalid access token or redirect_uris: ('Mastodon API returned error', "
            "400, 'Bad Request', 'invalid_grant')"
        )
        mastodon_cls.return_value = mastodon

        with self.assertLogs("mastodon_auth.views", level="WARNING") as logs:
            response = self.client.get("/mastodon_auth/", {"code": "abc", "state": state})

        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertFalse(AccountAccess.objects.exists())
        # Logged at WARNING, never ERROR.
        self.assertTrue(any("invalid_grant" in r.getMessage() for r in logs.records))
        self.assertFalse(any(r.levelname == "ERROR" for r in logs.records))

    def _log_in_fails_with(self, mastodon_cls, cause):
        """Run the callback with log_in() failing the way mastodon.py does: the
        original error wrapped in MastodonIllegalArgumentError."""
        instance = Instance.objects.create(
            url="mastodon.social",
            client_id="cid",
            client_secret="secret",
            scopes="read follow",
        )
        state = "test-state"
        cache.set(f"oauth:{state}", instance.id)
        error = MastodonIllegalArgumentError(f"Invalid access token or redirect_uris: {cause}")
        error.__context__ = cause
        mastodon_cls.return_value.log_in.side_effect = error
        return self.client.get("/mastodon_auth/", {"code": "abc", "state": state})

    @patch("mastodon_auth.views.Mastodon")
    def test_instance_unavailable_is_logged_as_warning_not_error(self, mastodon_cls):
        cause = MastodonServiceUnavailableError("Mastodon API returned error", 503, "Service Unavailable", None)
        with self.assertLogs("mastodon_auth.views", level="WARNING") as logs:
            response = self._log_in_fails_with(mastodon_cls, cause)

        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertFalse(AccountAccess.objects.exists())
        self.assertEqual(
            [str(m) for m in get_messages(response.wsgi_request)],
            ["Your instance is having trouble right now, please try again in a few minutes."],
        )
        self.assertFalse(any(r.levelname == "ERROR" for r in logs.records))

    @patch("mastodon_auth.views.Mastodon")
    def test_instance_rate_limit_is_logged_as_warning_not_error(self, mastodon_cls):
        with self.assertLogs("mastodon_auth.views", level="WARNING") as logs:
            response = self._log_in_fails_with(mastodon_cls, MastodonRatelimitError("Hit rate limit."))

        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertFalse(any(r.levelname == "ERROR" for r in logs.records))

    @patch("mastodon_auth.views.Mastodon")
    def test_other_illegal_argument_error_still_logged_at_error(self, mastodon_cls):
        """A genuine illegal-argument failure (not invalid_grant) is unexpected and
        must still be logged at ERROR so it surfaces."""
        instance = Instance.objects.create(
            url="mastodon.example",
            client_id="cid",
            client_secret="secret",
            scopes="read follow",
        )
        state = "test-state"
        cache.set(f"oauth:{state}", instance.id)

        mastodon = MagicMock()
        mastodon.log_in.side_effect = MastodonIllegalArgumentError("Invalid redirect_uris")
        mastodon_cls.return_value = mastodon

        with self.assertLogs("mastodon_auth.views", level="ERROR") as logs:
            response = self.client.get("/mastodon_auth/", {"code": "abc", "state": state})

        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertTrue(any(r.levelname == "ERROR" for r in logs.records))

    def test_oauth_error_redirect_is_surfaced(self):
        """A non-access_denied OAuth error redirect (?error=...) can point at an app
        misconfiguration, so it shows a clear message and is logged at ERROR (so it
        reaches Sentry)."""
        with self.assertLogs("mastodon_auth.views", level="ERROR") as logs:
            response = self.client.get(
                "/mastodon_auth/",
                {"error": "server_error", "error_description": "boom", "state": "x"},
            )
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, ["Login was cancelled or rejected by the instance. Please try again."])
        self.assertTrue(any("server_error" in m for m in logs.output))

    def test_oauth_access_denied_is_logged_as_warning_not_error(self):
        """The user clicking Cancel/Deny on the consent screen (?error=access_denied)
        is expected, user-recoverable behavior — log at WARNING so it doesn't page
        Sentry, never at ERROR."""
        with self.assertLogs("mastodon_auth.views", level="WARNING") as logs:
            response = self.client.get(
                "/mastodon_auth/",
                {"error": "access_denied", "error_description": "denied", "state": "x"},
            )
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, ["Login was cancelled or rejected by the instance. Please try again."])
        self.assertTrue(any("access_denied" in r.getMessage() for r in logs.records))
        self.assertFalse(any(r.levelname == "ERROR" for r in logs.records))

    def test_missing_code_state_is_logged_at_error(self):
        """A callback without code/state is a user-facing login failure and must be
        visible in the logs/Sentry (logged at ERROR with request context)."""
        with self.assertLogs("mastodon_auth.views", level="ERROR") as logs:
            response = self.client.get("/mastodon_auth/")
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, ["Invalid request, please try again"])
        self.assertTrue(any("missing code/state" in m for m in logs.output))

    def test_unknown_state_is_logged_as_warning_not_error(self):
        """A state with no cached entry (the handshake expired past OAUTH_STATE_TTL,
        was evicted, or a cache miss) is user-recoverable — log at WARNING so it
        doesn't page Sentry, never at ERROR."""
        with self.assertLogs("mastodon_auth.views", level="WARNING") as logs:
            response = self.client.get("/mastodon_auth/", {"code": "abc", "state": "never-cached"})
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        messages = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertEqual(messages, ["Your login session expired, please try again."])
        self.assertTrue(any("unknown/expired OAuth state" in r.getMessage() for r in logs.records))
        self.assertFalse(any(r.levelname == "ERROR" for r in logs.records))
