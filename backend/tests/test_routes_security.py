"""HTTP-level tests of who may do what, and what the API accepts."""

from unittest.mock import MagicMock, patch

import pytest

from hop_core.models.enums import OrganizationRole
from models import Schedule
from routes import schedules, settings as settings_routes
from tests.api_helpers import ORG_ID, SCHEDULE, make_client


@pytest.fixture(autouse=True)
def _no_scheduler():
    """Keep the real APScheduler out of these tests."""
    fake = MagicMock()
    fake.next_run_time.return_value = None
    with patch("routes.schedules.sched", fake):
        yield fake


@pytest.fixture
def admin(tmp_path):
    return make_client(tmp_path, [schedules.router, settings_routes.router], OrganizationRole.ADMIN)


@pytest.fixture
def member(tmp_path):
    return make_client(tmp_path, [schedules.router, settings_routes.router], OrganizationRole.MEMBER)


def _add_schedule(session_factory, **fields):
    db = session_factory()
    s = Schedule(org_id=str(ORG_ID), name="Existing", cron_expression="0 0 * * 0", scenario_id='["44"]', **fields)
    db.add(s)
    db.commit()
    sid = str(s.id)
    db.close()
    return sid


SFTP = {"type": "sftp", "host": "sftp.example.com", "username": "u", "password": "hunter2",
        "host_key": "ssh-ed25519 AAAA"}


# ── roles ────────────────────────────────────────────────────────────────────

class TestMembersCannotChangeThings:
    def test_a_member_cannot_create_a_schedule(self, member):
        client, _ = member
        assert client.post("/api/v1/schedules/", json=SCHEDULE).status_code == 403

    def test_a_member_cannot_modify_or_delete_or_toggle_or_run_a_schedule(self, member):
        client, Session = member
        sid = _add_schedule(Session)
        assert client.put(f"/api/v1/schedules/{sid}", json={"name": "x"}).status_code == 403
        assert client.delete(f"/api/v1/schedules/{sid}").status_code == 403
        assert client.patch(f"/api/v1/schedules/{sid}/toggle", json={"enabled": False}).status_code == 403
        assert client.post(f"/api/v1/schedules/{sid}/trigger").status_code == 403

    def test_a_member_cannot_set_or_remove_a_delivery_target(self, member):
        client, Session = member
        sid = _add_schedule(Session)
        assert client.put(f"/api/v1/schedules/{sid}/delivery-target", json=SFTP).status_code == 403
        assert client.delete(f"/api/v1/schedules/{sid}/delivery-target").status_code == 403

    def test_a_member_cannot_change_status_exclusions(self, member):
        client, _ = member
        assert client.post("/api/v1/settings/status-exclusions", json={"value": "Draft"}).status_code == 403
        assert client.delete("/api/v1/settings/status-exclusions/Draft").status_code == 403

    def test_a_member_can_still_read(self, member):
        client, Session = member
        sid = _add_schedule(Session)
        assert client.get("/api/v1/schedules/").status_code == 200
        assert client.get(f"/api/v1/schedules/{sid}").status_code == 200
        assert client.get("/api/v1/settings/status-exclusions").status_code == 200

    def test_an_admin_can_create(self, admin):
        client, _ = admin
        assert client.post("/api/v1/schedules/", json=SCHEDULE).status_code == 201

    def test_members_can_edit_switches_the_restriction_off(self, member, mock_settings):
        client, _ = member
        mock_settings.members_can_edit = True
        assert client.post("/api/v1/schedules/", json=SCHEDULE).status_code == 201


# ── input rules ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("field,bad", [
    ("document_ids", ["x/../../../rest/branches"]),
    ("document_ids", ["abc?x=1#"]),
    ("document_ids", ["../x"]),
    ("document_ids", ["with space"]),
    ("folder_ids", ["a/b"]),
    ("scenario_ids", ["44/../45"]),
    ("locales", ["fr/FR"]),
    ("branch", "master/../x"),
    ("deployment_id", "dep?x"),
    ("document_releases", {"good": "bad/value"}),
    ("document_releases", {"bad key": "ok"}),
])
def test_ids_that_could_alter_a_heretto_url_are_rejected(admin, field, bad):
    client, _ = admin
    response = client.post("/api/v1/schedules/", json={**SCHEDULE, field: bad})
    assert response.status_code == 422


@pytest.mark.parametrize("field,good", [
    ("document_ids", ["30e733ae-4caa-4e12-8777-cdf883b5f0f1", "12345"]),
    ("locales", ["", "fr-FR", "zh_Hans", "pt-BR"]),
    ("scenario_ids", ["44", "500004"]),
    ("branch", "live-stevetest"),
    ("document_releases", {"30e733ae-4caa-4e12-8777-cdf883b5f0f1": "snapshot-uuid-1"}),
])
def test_real_ids_are_accepted(admin, field, good):
    client, _ = admin
    assert client.post("/api/v1/schedules/", json={**SCHEDULE, field: good}).status_code == 201


class TestPublishParameters:
    def _post(self, client, params):
        return client.post("/api/v1/schedules/", json={**SCHEDULE, "publish_parameters": params})

    def test_normal_parameters_are_accepted(self, admin):
        client, _ = admin
        params = [[{"name": "transtype", "type": "string", "value": "scorm"},
                   {"name": "args.filter", "type": "file_picker", "value": "34be22a7"},
                   {"name": "tool-kit-name", "value": ["a", "b"], "displayName": None}]]
        assert self._post(client, params).status_code == 201

    def test_a_parameter_without_a_usable_name_is_rejected(self, admin):
        client, _ = admin
        assert self._post(client, [[{"value": "x"}]]).status_code == 422
        assert self._post(client, [[{"name": "bad name!", "value": "x"}]]).status_code == 422

    def test_nested_or_oversized_values_are_rejected(self, admin):
        client, _ = admin
        assert self._post(client, [[{"name": "p", "value": {"a": 1}}]]).status_code == 422
        assert self._post(client, [[{"name": "p", "value": "x" * 5000}]]).status_code == 422
        assert self._post(client, [[{"name": "p", "value": [[1]]}]]).status_code == 422

    def test_the_total_size_is_bounded(self, admin):
        client, _ = admin
        sets = [[{"name": f"p{j}", "value": "y" * 4000} for j in range(40)] for _ in range(2)]
        assert self._post(client, sets).status_code == 422


def test_an_empty_name_is_rejected(admin):
    client, _ = admin
    assert client.post("/api/v1/schedules/", json={**SCHEDULE, "name": ""}).status_code == 422


def test_an_exclusion_value_has_a_size_limit(admin):
    client, _ = admin
    assert client.post("/api/v1/settings/status-exclusions", json={"value": "x" * 300}).status_code == 422
    assert client.post("/api/v1/settings/status-exclusions", json={"value": ""}).status_code == 422
    assert client.post("/api/v1/settings/status-exclusions", json={"value": "Draft"}).status_code == 201


def test_validation_errors_do_not_echo_submitted_secrets(admin):
    client, Session = admin
    sid = _add_schedule(Session)
    bad = {**SFTP, "host": ""}                      # invalid, and carries a password
    response = client.put(f"/api/v1/schedules/{sid}/delivery-target", json=bad)
    assert response.status_code == 422
    assert "hunter2" not in response.text
    assert "input" not in response.json()["detail"][0]


# ── manual runs ──────────────────────────────────────────────────────────────

class TestTrigger:
    def test_a_manual_run_starts_in_the_background(self, admin):
        client, Session = admin
        sid = _add_schedule(Session)
        executor = MagicMock(is_running=MagicMock(return_value=False), has_active_job=MagicMock(return_value=False))
        with patch("routes.schedules.get_executor", return_value=executor), \
             patch("routes.schedules.start_run") as start:
            response = client.post(f"/api/v1/schedules/{sid}/trigger")
        assert response.status_code == 202
        assert response.json() == {"status": "accepted", "schedule_id": sid}
        start.assert_called_once_with(sid, "manual")

    def test_it_is_refused_while_a_run_is_in_progress(self, admin):
        client, Session = admin
        sid = _add_schedule(Session)
        executor = MagicMock(is_running=MagicMock(return_value=False), has_active_job=MagicMock(return_value=True))
        with patch("routes.schedules.get_executor", return_value=executor), \
             patch("routes.schedules.start_run") as start:
            assert client.post(f"/api/v1/schedules/{sid}/trigger").status_code == 409
        start.assert_not_called()

    def test_an_unknown_schedule_is_a_404(self, admin):
        client, _ = admin
        assert client.post("/api/v1/schedules/nope/trigger").status_code == 404


# ── the circuit breaker ──────────────────────────────────────────────────────

class TestReenablingResetsTheFailureCount:
    def _failures(self, Session, sid):
        db = Session()
        try:
            return db.query(Schedule).filter(Schedule.id == sid).one().consecutive_failures
        finally:
            db.close()

    def test_toggling_on_resets_it(self, admin):
        client, Session = admin
        sid = _add_schedule(Session, enabled=False, consecutive_failures=5)
        assert client.patch(f"/api/v1/schedules/{sid}/toggle", json={"enabled": True}).status_code == 200
        assert self._failures(Session, sid) == 0

    def test_updating_enabled_resets_it(self, admin):
        client, Session = admin
        sid = _add_schedule(Session, enabled=False, consecutive_failures=5)
        assert client.put(f"/api/v1/schedules/{sid}", json={"enabled": True}).status_code == 200
        assert self._failures(Session, sid) == 0

    def test_pausing_does_not_reset_it(self, admin):
        client, Session = admin
        sid = _add_schedule(Session, enabled=True, consecutive_failures=3)
        client.patch(f"/api/v1/schedules/{sid}/toggle", json={"enabled": False})
        assert self._failures(Session, sid) == 3

    def test_saving_an_already_enabled_schedule_keeps_the_count(self, admin):
        client, Session = admin
        sid = _add_schedule(Session, enabled=True, consecutive_failures=3)
        client.put(f"/api/v1/schedules/{sid}", json={"name": "Renamed", "enabled": True})
        assert self._failures(Session, sid) == 3


# ── delivery targets ─────────────────────────────────────────────────────────

class TestDeliveryTargetRules:
    def test_an_sftp_host_on_a_private_address_is_rejected(self, admin):
        client, Session = admin
        sid = _add_schedule(Session)
        with patch("routes.schedules.assert_delivery_host", side_effect=ValueError("private or internal address")):
            response = client.put(f"/api/v1/schedules/{sid}/delivery-target", json=SFTP)
        assert response.status_code == 422
        assert "not allowed" in response.json()["detail"]

    def test_a_public_sftp_host_is_accepted_and_the_password_is_masked(self, admin):
        client, Session = admin
        sid = _add_schedule(Session)
        stored = {}
        with patch("routes.schedules.assert_delivery_host"), \
             patch("clients.sftp_delivery._parse_host_key"), \
             patch("routes.schedules.encrypt_credentials", side_effect=lambda cfg: stored.update(cfg) or b"enc"), \
             patch("routes.schedules.decrypt_credentials", side_effect=lambda _blob: dict(stored)):
            response = client.put(f"/api/v1/schedules/{sid}/delivery-target", json=SFTP)
        assert response.status_code == 200
        assert stored["password"] == "hunter2"              # kept for delivery...
        assert response.json()["config"]["password"] == "***"   # ...but never returned

    @pytest.mark.parametrize("bad", [
        {"host": "evil host"}, {"host": "a/b"}, {"host": "x;y"},
    ])
    def test_odd_sftp_host_names_are_rejected(self, admin, bad):
        client, Session = admin
        sid = _add_schedule(Session)
        assert client.put(f"/api/v1/schedules/{sid}/delivery-target", json={**SFTP, **bad}).status_code == 422

    @pytest.mark.parametrize("bad", [{"bucket": "B"}, {"bucket": "a/b/c"}, {"bucket": "UPPER_case"},
                                     {"region": "us east"}, {"region": "x"}])
    def test_odd_s3_names_are_rejected(self, admin, bad):
        client, Session = admin
        sid = _add_schedule(Session)
        s3 = {"type": "s3", "bucket": "my-bucket", "region": "us-east-1", "access_key_id": "a", "secret_access_key": "s"}
        assert client.put(f"/api/v1/schedules/{sid}/delivery-target", json={**s3, **bad}).status_code == 422


class TestPermissionsEndpoint:
    def test_an_admin_can_edit(self, admin):
        client, _ = admin
        assert client.get("/api/v1/settings/permissions").json() == {"can_edit": True}

    def test_a_member_cannot(self, member):
        client, _ = member
        assert client.get("/api/v1/settings/permissions").json() == {"can_edit": False}

    def test_a_member_can_when_members_can_edit_is_on(self, member, mock_settings):
        client, _ = member
        mock_settings.members_can_edit = True
        assert client.get("/api/v1/settings/permissions").json() == {"can_edit": True}
