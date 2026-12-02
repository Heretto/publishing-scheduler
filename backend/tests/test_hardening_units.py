"""Unit tests for the hardening modules: host policy, startup checks, SQLite tuning,
pruning, the rate limiter's client address, the shared HTTP client and input rules."""

import zipfile
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

from clients import http as http_clients
from db_tuning import apply_sqlite_pragmas
from limiter import _client_ip
from security_checks import check_settings
from services import net_policy
from services.bundle_repack import repack_bundle
from validation import safe_id, safe_ids, safe_publish_parameters, safe_release_map


# ── which Heretto hosts a connection may use ─────────────────────────────────

class TestHerettoHostPolicy:
    @pytest.mark.parametrize("host", ["acme.heretto.com", "demo.heretto.com", "HERETTO.COM", "a.b.heretto.com"])
    def test_heretto_hosts_are_allowed(self, host):
        net_policy.assert_heretto_host(host)

    @pytest.mark.parametrize("host", ["evil.com", "heretto.com.evil.com", "evilheretto.com", "heretto.co", "localhost", ""])
    def test_other_hosts_are_refused(self, host):
        with pytest.raises(ValueError, match="not an allowed Heretto host"):
            net_policy.assert_heretto_host(host)

    def test_an_empty_allowlist_allows_any_public_host(self, mock_settings):
        mock_settings.heretto_allowed_hosts = ""
        net_policy.assert_heretto_host("docs.customer.example")

    def test_the_allowlist_can_name_several_domains(self, mock_settings):
        mock_settings.heretto_allowed_hosts = "heretto.com, .skyward.example"
        net_policy.assert_heretto_host("x.skyward.example")
        with pytest.raises(ValueError):
            net_policy.assert_heretto_host("x.other.example")

    def test_a_host_resolving_to_a_private_address_is_refused_even_if_allowed(self):
        with patch("services.net_policy.validate_server_url", side_effect=ValueError("URL must not point to a private or internal address")):
            with pytest.raises(ValueError, match="private"):
                net_policy.assert_heretto_host("internal.heretto.com")

    def test_a_good_hostname_is_only_resolved_once_in_a_while(self):
        calls = []
        with patch("services.net_policy.validate_server_url", side_effect=lambda u: calls.append(u) or u):
            net_policy.assert_heretto_host("acme.heretto.com")
            net_policy.assert_heretto_host("acme.heretto.com")
        assert calls == ["https://acme.heretto.com"]

    def test_a_refused_host_is_not_cached(self):
        outcomes = [ValueError("private"), None]

        def fake(url):
            result = outcomes.pop(0)
            if result:
                raise result
            return url

        with patch("services.net_policy.validate_server_url", side_effect=fake):
            with pytest.raises(ValueError):
                net_policy.assert_heretto_host("acme.heretto.com")
            net_policy.assert_heretto_host("acme.heretto.com")   # resolves fine next time


class TestDeliveryHostPolicy:
    def test_a_private_address_is_refused_with_a_hint(self):
        with patch("services.net_policy.validate_server_url", side_effect=ValueError("must not point to a private or internal address")):
            with pytest.raises(ValueError, match="DELIVERY_ALLOW_PRIVATE_HOSTS"):
                net_policy.assert_delivery_host("10.0.0.5")

    def test_a_public_host_is_fine(self):
        net_policy.assert_delivery_host("sftp.customer.example")

    def test_private_hosts_can_be_allowed(self, mock_settings):
        mock_settings.delivery_allow_private_hosts = True
        with patch("services.net_policy.validate_server_url", side_effect=ValueError("private")) as v:
            net_policy.assert_delivery_host("sftp-test")
        v.assert_not_called()

    def test_an_empty_host_is_refused(self):
        with pytest.raises(ValueError):
            net_policy.assert_delivery_host("")


# ── startup security checks ──────────────────────────────────────────────────

def _settings(**over):
    base = dict(app_env="production", app_secret_key="a" * 64, jwt_secret_key="b" * 64, encryption_key="c" * 40,
                cookie_secure=True, app_debug=False, single_org_mode=False, sso_only=False,
                allowed_email_domains=None, members_can_edit=False)
    base.update(over)
    return MagicMock(**base)


class TestStartupChecks:
    def test_good_settings_have_no_problems(self):
        assert check_settings(_settings()) == ([], [])

    @pytest.mark.parametrize("name", ["app_secret_key", "jwt_secret_key"])
    def test_a_placeholder_signing_secret_stops_a_production_start(self, name):
        errors, _ = check_settings(_settings(**{name: "change-me-32-chars-minimum-secret"}))
        assert any(name.upper() in e and "placeholder" in e for e in errors)

    def test_a_short_secret_stops_a_production_start(self):
        errors, _ = check_settings(_settings(jwt_secret_key="short"))
        assert any("JWT_SECRET_KEY" in e and "shorter" in e for e in errors)

    def test_a_placeholder_encryption_key_is_an_error(self):
        errors, _ = check_settings(_settings(encryption_key="change-me-16-chars"))
        assert any("ENCRYPTION_KEY" in e for e in errors)

    def test_development_only_warns(self):
        errors, warnings = check_settings(_settings(app_env="development", jwt_secret_key="change-me-jwt"))
        assert errors == []
        assert any("JWT_SECRET_KEY" in w for w in warnings)

    def test_insecure_cookies_are_flagged_in_production(self):
        _, warnings = check_settings(_settings(cookie_secure=False))
        assert any("COOKIE_SECURE" in w for w in warnings)

    def test_open_sign_up_in_single_org_mode_is_flagged(self):
        _, warnings = check_settings(_settings(single_org_mode=True))
        assert any("register and join" in w for w in warnings)

    @pytest.mark.parametrize("restriction", [{"sso_only": True}, {"allowed_email_domains": "acme.com"}])
    def test_restricted_sign_up_is_not_flagged(self, restriction):
        _, warnings = check_settings(_settings(single_org_mode=True, **restriction))
        assert not any("register and join" in w for w in warnings)

    def test_members_can_edit_and_debug_are_flagged(self):
        _, warnings = check_settings(_settings(members_can_edit=True, app_debug=True))
        assert any("MEMBERS_CAN_EDIT" in w for w in warnings) and any("APP_DEBUG" in w for w in warnings)


# ── SQLite tuning ────────────────────────────────────────────────────────────

class TestSqliteTuning:
    def test_new_connections_use_wal_and_a_longer_busy_timeout(self, tmp_path):
        engine = create_engine(f"sqlite:///{tmp_path}/t.db")
        with engine.connect() as c:
            assert c.execute(text("PRAGMA journal_mode")).scalar() == "delete"      # the default
        assert apply_sqlite_pragmas(engine, wal=True, busy_timeout_ms=12345) is True
        with engine.connect() as c:
            assert c.execute(text("PRAGMA journal_mode")).scalar() == "wal"
            assert c.execute(text("PRAGMA busy_timeout")).scalar() == 12345

    def test_wal_can_be_turned_off(self, tmp_path):
        engine = create_engine(f"sqlite:///{tmp_path}/t.db")
        apply_sqlite_pragmas(engine, wal=False, busy_timeout_ms=999)
        with engine.connect() as c:
            assert c.execute(text("PRAGMA journal_mode")).scalar() == "delete"
            assert c.execute(text("PRAGMA busy_timeout")).scalar() == 999

    def test_other_databases_are_left_alone(self):
        engine = MagicMock()
        engine.dialect.name = "postgresql"
        assert apply_sqlite_pragmas(engine) is False
        engine.dispose.assert_not_called()

    def test_foreign_keys_stay_off(self, tmp_path):
        """Enforcing them would reject every schedule: org ids are stored in a different format."""
        engine = create_engine(f"sqlite:///{tmp_path}/t.db")
        apply_sqlite_pragmas(engine)
        with engine.connect() as c:
            assert c.execute(text("PRAGMA foreign_keys")).scalar() == 0


# ── pruning job history ──────────────────────────────────────────────────────

class TestPruning:
    @pytest.fixture
    def db(self, tmp_path):
        from hop_core.db import Base
        import hop_core.models  # noqa: F401
        import models  # noqa: F401
        engine = create_engine(f"sqlite:///{tmp_path}/p.db")
        Base.metadata.create_all(bind=engine)
        session = sessionmaker(bind=engine, autoflush=False)()
        yield session
        session.close()

    def _job(self, db, age_days, status="completed"):
        from models import JobHistory, PendingDelivery
        job = JobHistory(schedule_id="11111111-1111-1111-1111-111111111111", status=status,
                         started_at=datetime.now(timezone.utc) - timedelta(days=age_days))
        db.add(job)
        db.flush()
        db.add(PendingDelivery(job_history_id=job.id, file_id="f", publish_id=f"p{job.id}", document_name="d"))
        db.commit()
        return job.id

    def test_old_jobs_and_their_deliveries_are_removed_and_recent_ones_kept(self, db):
        from models import JobHistory, PendingDelivery
        from services.retention import prune_old_jobs
        old, recent = self._job(db, 120), self._job(db, 5)
        assert prune_old_jobs(db, retention_days=90) == 1
        assert {j.id for j in db.query(JobHistory).all()} == {recent}
        assert {d.job_history_id for d in db.query(PendingDelivery).all()} == {recent}

    def test_a_job_still_running_is_never_pruned(self, db):
        from models import JobHistory
        from services.retention import prune_old_jobs
        waiting = self._job(db, 400, status="running")
        prune_old_jobs(db, retention_days=90)
        assert [j.id for j in db.query(JobHistory).all()] == [waiting]

    def test_orphaned_delivery_rows_are_cleaned_up(self, db):
        from models import PendingDelivery
        from services.retention import prune_old_jobs
        db.add(PendingDelivery(job_history_id="22222222-2222-2222-2222-222222222222", file_id="f",
                               publish_id="orphan", document_name="d"))
        db.commit()
        prune_old_jobs(db, retention_days=90)
        assert db.query(PendingDelivery).count() == 0


# ── the address rate limits are counted against ──────────────────────────────

def _request(peer, forwarded=None):
    request = MagicMock()
    request.client.host = peer
    request.headers = {"X-Forwarded-For": forwarded} if forwarded is not None else {}
    return request


class TestClientIp:
    def test_without_a_header_it_is_the_peer(self):
        assert _client_ip(_request("203.0.113.7")) == "203.0.113.7"

    def test_a_header_from_an_untrusted_peer_is_ignored(self):
        """Anyone connecting directly can write whatever they like into it."""
        assert _client_ip(_request("203.0.113.7", "1.2.3.4")) == "203.0.113.7"

    def test_behind_a_trusted_proxy_the_forwarded_client_is_used(self):
        assert _client_ip(_request("172.20.0.3", "198.51.100.9")) == "198.51.100.9"

    def test_a_client_cannot_choose_its_address_by_prepending_to_the_list(self):
        # nginx appends the address it saw; a client-supplied "1.2.3.4" sits to the left of it.
        assert _client_ip(_request("172.20.0.3", "1.2.3.4, 198.51.100.9")) == "198.51.100.9"

    def test_several_trusted_proxies_are_skipped(self):
        assert _client_ip(_request("172.20.0.3", "198.51.100.9, 10.1.1.1, 172.20.0.2")) == "198.51.100.9"

    def test_if_every_hop_is_trusted_it_falls_back_to_the_peer(self):
        assert _client_ip(_request("172.20.0.3", "10.0.0.1, 192.168.1.1")) == "172.20.0.3"

    def test_a_garbage_header_does_not_break_it(self):
        assert _client_ip(_request("172.20.0.3", "not-an-ip")) == "not-an-ip"

    def test_the_trusted_networks_are_configurable(self, mock_settings):
        mock_settings.trusted_proxies = "203.0.113.0/24"
        assert _client_ip(_request("203.0.113.7", "198.51.100.9")) == "198.51.100.9"
        assert _client_ip(_request("172.20.0.3", "198.51.100.9")) == "172.20.0.3"


# ── the shared HTTP client ───────────────────────────────────────────────────

@pytest.mark.asyncio
class TestSharedClient:
    async def test_ids_cannot_change_the_path_they_are_placed_in(self):
        assert http_clients.segment("x/../../rest/branches") == "x%2F..%2F..%2Frest%2Fbranches"
        assert http_clients.segment("abc?x=1#") == "abc%3Fx%3D1%23"
        assert http_clients.segment("5f1c-uuid") == "5f1c-uuid"
        assert http_clients.segment(500004) == "500004"
        req = httpx.Client(base_url="https://h/api/v2").build_request("GET", f"/files/{http_clients.segment('x/../../y')}/publishes")
        # raw_path is what goes on the wire; url.path would show the decoded form
        assert req.url.raw_path.decode() == "/api/v2/files/x%2F..%2F..%2Fy/publishes"

    async def test_the_same_endpoint_reuses_one_client(self):
        await http_clients.close_shared_clients()
        a = http_clients.shared_client("https://h/api", ("u", "t"), {"Accept": "x"})
        b = http_clients.shared_client("https://h/api", ("u", "t"), {"Accept": "x"})
        async with a as ca, b as cb:
            assert ca is cb
        await http_clients.close_shared_clients()

    async def test_different_credentials_or_headers_get_their_own_client(self):
        await http_clients.close_shared_clients()
        async with http_clients.shared_client("https://h/api", ("u", "t"), {"Accept": "x"}) as c1, \
                   http_clients.shared_client("https://h/api", ("u", "OTHER"), {"Accept": "x"}) as c2, \
                   http_clients.shared_client("https://h/api", ("u", "t"), {"Accept": "y"}) as c3:
            assert len({id(c1), id(c2), id(c3)}) == 3
        await http_clients.close_shared_clients()

    async def test_leaving_the_with_block_does_not_close_the_shared_client(self):
        await http_clients.close_shared_clients()
        async with http_clients.shared_client("https://h/api", ("u", "t"), {}) as c:
            pass
        assert c.is_closed is False
        await http_clients.close_shared_clients()
        assert c.is_closed is True


# ── input rules ──────────────────────────────────────────────────────────────

class TestInputRules:
    @pytest.mark.parametrize("good", ["30e733ae-4caa-4e12-8777-cdf883b5f0f1", "12345", "fr-FR", "zh_Hans", "live-stevetest", "a.b"])
    def test_plain_ids_pass(self, good):
        assert safe_id(good) == good

    @pytest.mark.parametrize("bad", ["", " ", "a b", "a/b", "../x", "a..b", "a?b", "a#b", "-lead", ".lead", "x" * 256, "a\nb", "a;b", "a%2Fb"])
    def test_anything_that_could_alter_a_url_is_refused(self, bad):
        with pytest.raises(ValueError):
            safe_id(bad)

    def test_empty_locales_are_allowed_when_asked(self):
        assert safe_ids(["", "fr-FR"], allow_empty=True) == ["", "fr-FR"]
        with pytest.raises(ValueError):
            safe_ids([""], allow_empty=False)

    def test_release_maps_are_bounded_and_checked(self):
        assert safe_release_map({"a": "b"}) == {"a": "b"}
        with pytest.raises(ValueError):
            safe_release_map({f"k{i}": "v" for i in range(501)})
        with pytest.raises(ValueError):
            safe_release_map({"a/b": "v"})

    def test_parameters_with_nested_objects_are_refused(self):
        with pytest.raises(ValueError):
            safe_publish_parameters([[{"name": "p", "value": {"a": 1}}]])
        assert safe_publish_parameters([[{"name": "p", "value": ["a", "b"], "type": "option"}]])


# ── bundle download and repack limits ────────────────────────────────────────

@pytest.mark.asyncio
class TestBundleDownload:
    URL = "https://test.heretto.com/ezdnxtgen/api/v2/files/f1/publishes/p1/assets-all"

    async def _download(self, heretto_conn, tmp_path, response):
        import respx
        from services.delivery_poller import _download_bundle
        with respx.mock() as mock:
            mock.get(self.URL).mock(return_value=response)
            return await _download_bundle(heretto_conn, "f1", "p1", str(tmp_path / "b.zip"))

    @pytest.mark.parametrize("code", [401, 403])
    async def test_refused_credentials_are_an_error_not_a_wait(self, heretto_conn, tmp_path, code):
        with pytest.raises(PermissionError, match="refused the connection's credentials"):
            await self._download(heretto_conn, tmp_path, httpx.Response(code))

    @pytest.mark.parametrize("code", [404, 409, 429])
    async def test_other_client_errors_still_mean_not_ready_yet(self, heretto_conn, tmp_path, code):
        assert await self._download(heretto_conn, tmp_path, httpx.Response(code)) is False

    async def test_a_declared_size_over_the_limit_is_refused_before_downloading(self, heretto_conn, tmp_path, mock_settings):
        mock_settings.delivery_max_bundle_bytes = 100
        response = httpx.Response(200, content=b"x" * 10, headers={"content-length": "5000"})
        with pytest.raises(ValueError, match="over the limit"):
            await self._download(heretto_conn, tmp_path, response)

    async def test_a_body_over_the_limit_is_cut_off(self, heretto_conn, tmp_path, mock_settings):
        mock_settings.delivery_max_bundle_bytes = 100
        # The server understates the size; the body is still cut off once it passes the limit.
        lying = httpx.Response(200, content=b"x" * 500, headers={"content-length": "10"})
        with pytest.raises(ValueError, match="larger than the limit"):
            await self._download(heretto_conn, tmp_path, lying)

    async def test_a_normal_bundle_downloads(self, heretto_conn, tmp_path):
        assert await self._download(heretto_conn, tmp_path, httpx.Response(200, content=b"zip-data")) is True
        assert (tmp_path / "b.zip").read_bytes() == b"zip-data"


class TestRepackLimits:
    def _zip(self, path, files):
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            for name, data in files.items():
                z.writestr(name, data)
        return str(path)

    def test_a_bundle_that_unpacks_too_large_is_refused(self, tmp_path):
        src = self._zip(tmp_path / "in.zip", {"ot-output/a.bin": b"\0" * 2_000_000})   # tiny when zipped
        with pytest.raises(ValueError, match="more than the limit"):
            repack_bundle(src, str(tmp_path / "out.zip"), "X", max_uncompressed_bytes=500_000)

    def test_too_many_entries_are_refused(self, tmp_path):
        src = self._zip(tmp_path / "in.zip", {f"ot-output/{i}.txt": b"x" for i in range(10)})
        with pytest.raises(ValueError, match="over the limit"):
            repack_bundle(src, str(tmp_path / "out.zip"), "X", max_files=5)

    def test_within_the_limits_it_works(self, tmp_path):
        src = self._zip(tmp_path / "in.zip", {"ot-output/a.txt": b"hello"})
        assert repack_bundle(src, str(tmp_path / "out.zip"), "X", max_uncompressed_bytes=1000, max_files=10) == 1


@pytest.mark.asyncio
class TestDeliveryPollerHardening:
    async def test_a_delivery_whose_job_was_pruned_is_failed_not_crashed(self, mock_settings):
        from services.delivery_poller import _process_row
        row = MagicMock(job_history=None, status="pending")
        db = MagicMock()
        await _process_row(row, db, 60)
        assert row.status == "failed" and "no longer exists" in row.error
        db.commit.assert_called()



def test_an_sftp_host_is_checked_again_when_delivering():
    from services.delivery_poller import _make_delivery_client
    target = MagicMock(type="sftp", config_encrypted=b"x")
    with patch("services.delivery_poller.decrypt_credentials", return_value={"host": "10.0.0.5"}), \
         patch("services.delivery_poller.assert_delivery_host", side_effect=ValueError("private")):
        with pytest.raises(ValueError, match="private"):
            _make_delivery_client(target)
