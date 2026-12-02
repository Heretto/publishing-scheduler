"""Tests for bundle filename templates and how deliveries use them."""

import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.bundle_filename import (
    ditaval_ids_from_params,
    render_bundle_filename,
    strip_extension,
    timestamp_values,
    unknown_tokens,
    validate_template,
)

VALUES = {"document": "UserGuide", "ditaval": "Print", "schedule": "Weekly WI", "locale": "source"}


class TestRender:
    def test_fixed_prefix_plus_map_name(self):
        assert render_bundle_filename("AcmeDocs_{document}", VALUES) == \
            "AcmeDocs_UserGuide.zip"

    def test_each_map_gets_its_own_name(self):
        names = {
            render_bundle_filename("AcmeDocs_{document}", {"document": d})
            for d in ("UserGuide", "InstallGuide", "AdminGuide")
        }
        assert len(names) == 3

    def test_ditaval_token(self):
        assert render_bundle_filename("AcmeDocs{ditaval}_{document}", VALUES) == \
            "AcmeDocsPrint_UserGuide.zip"

    def test_zip_extension_not_doubled(self):
        assert render_bundle_filename("a_{document}.zip", VALUES).endswith("UserGuide.zip")
        assert not render_bundle_filename("a_{document}.ZIP", VALUES).endswith(".zip.zip")

    def test_unsafe_characters_in_values_and_text_are_replaced(self):
        out = render_bundle_filename("a b/{document}", {"document": "x/y\\z:*?"})
        assert "/" not in out and "\\" not in out and " " not in out and ":" not in out

    def test_path_traversal_is_neutralised(self):
        out = render_bundle_filename("../../{document}", {"document": "..\\evil"})
        assert ".." not in out and not out.startswith(".") and "/" not in out

    def test_missing_value_renders_empty(self):
        assert render_bundle_filename("A_{ditaval}_{document}", {"document": "m"}) == "A__m.zip"

    def test_date_and_timestamp(self):
        v = {**VALUES, **timestamp_values(datetime(2026, 11, 30, 20, 13, 49, tzinfo=timezone.utc))}
        assert render_bundle_filename("{date}_{timestamp}", v) == "20261130_20261130T201349Z.zip"

    def test_length_is_capped(self):
        assert len(render_bundle_filename("x" * 250, VALUES)) <= 200

    def test_empty_result_is_an_error(self):
        with pytest.raises(ValueError):
            render_bundle_filename("{ditaval}", {})


class TestValidate:
    def test_unknown_token_rejected_with_name(self):
        with pytest.raises(ValueError, match=r"\{docment\}"):
            validate_template("WI_{docment}")

    def test_unmatched_braces_rejected(self):
        for bad in ("WI_{document", "WI_document}", "{{document}"):
            with pytest.raises(ValueError):
                validate_template(bad)

    def test_valid_template_is_stripped(self):
        assert validate_template("  WI_{document} ") == "WI_{document}"

    def test_empty_is_allowed_and_means_default_naming(self):
        assert validate_template("") == ""

    def test_unknown_tokens_listed_once_in_order(self):
        assert unknown_tokens("{b}{document}{a}{b}") == ["b", "a"]


def test_strip_extension():
    assert strip_extension("lm_Guide.ditamap") == "lm_Guide"
    assert strip_extension("Print.DITAVAL") == "Print"
    assert strip_extension("notes.txt") == "notes.txt"


class TestDitavalIds:
    def test_picks_args_filter_file_params(self):
        params = [{"name": "transtype", "type": "string", "value": "scorm"},
                  {"name": "args.filter", "type": "file_uuid_picker", "value": "d1"}]
        assert ditaval_ids_from_params(params) == ["d1"]

    def test_matches_on_display_name_and_ignores_other_files(self):
        params = [{"name": "x", "displayName": "Product DITAVAL", "type": "file_picker", "value": "d2"},
                  {"name": "args.cssroot", "displayName": "CSS", "type": "file_picker", "value": "css"}]
        assert ditaval_ids_from_params(params) == ["d2"]

    def test_empty_and_none(self):
        assert ditaval_ids_from_params(None) == []
        assert ditaval_ids_from_params([{"name": "args.filter", "type": "file_picker", "value": ""}]) == []


# ── how the poller uses the template ─────────────────────────────────────────

def _row_job(entry=None, template="AcmeDocs_{document}", doc="UserGuide.ditamap"):
    job = MagicMock(id="abcdef12-0000")
    job.request_payload = json.dumps({"scenarioNames": {"44": "SCORM"}})
    job.publish_jobs = json.dumps([{"publishId": "pub-1", **(entry or {})}])
    schedule = MagicMock()
    schedule.name = "Weekly WI"
    target = MagicMock(config_encrypted=b"x")
    row = MagicMock(document_name=doc, publish_id="pub-1")
    return row, job, schedule, target, template


@pytest.mark.asyncio
class TestDeliveryFilename:
    async def _name(self, template, **kw):
        from services.delivery_poller import _delivery_filename
        row, job, schedule, target, template = _row_job(template=template, **kw)
        with patch("services.delivery_poller.decrypt_credentials", return_value={"filename_template": template}):
            return await _delivery_filename(row, job, schedule, target, MagicMock())

    async def test_template_uses_map_name_without_extension(self):
        assert await self._name("AcmeDocs_{document}") == \
            "AcmeDocs_UserGuide.zip"

    async def test_no_template_keeps_original_naming(self):
        name = await self._name("")
        assert name.startswith("UserGuide_ditamap_") and name.endswith("Z.zip")

    async def test_scenario_locale_schedule_and_job_tokens(self):
        name = await self._name("{schedule}-{scenario}-{locale}-{job_id}",
                                entry={"scenarioId": "44", "locale": "fr-FR"})
        assert name == "Weekly_WI-SCORM-fr-FR-abcdef12.zip"

    async def test_ditaval_token_looks_up_the_file_name(self):
        from services.delivery_poller import _delivery_filename
        row, job, schedule, target, template = _row_job(
            entry={"ditavalIds": ["d1"]}, template="AcmeDocs{ditaval}_{document}")
        ccms = MagicMock()
        ccms.get_document_info = AsyncMock(return_value={"title": "Print.ditaval"})
        with patch("services.delivery_poller.decrypt_credentials", return_value={"filename_template": template}), \
             patch("services.delivery_poller.HerettoCcmsClient", return_value=ccms):
            name = await _delivery_filename(row, job, schedule, target, MagicMock())
        assert name == "AcmeDocsPrint_UserGuide.zip"
        ccms.get_document_info.assert_awaited_once_with("d1")

    async def test_ditaval_not_looked_up_unless_the_template_uses_it(self):
        from services.delivery_poller import _delivery_filename
        row, job, schedule, target, template = _row_job(entry={"ditavalIds": ["d1"]})
        with patch("services.delivery_poller.decrypt_credentials", return_value={"filename_template": template}), \
             patch("services.delivery_poller.HerettoCcmsClient") as ccms_cls:
            await _delivery_filename(row, job, schedule, target, MagicMock())
        ccms_cls.assert_not_called()


@pytest.mark.asyncio
class TestProcessRowWithTemplate:
    def _setup(self):
        from tests.test_delivery_poller import _make_row
        return _make_row()

    async def test_delivers_under_the_templated_name(self, mock_settings, heretto_conn):
        from services.delivery_poller import _process_row
        row = self._setup()
        client = MagicMock(deliver=AsyncMock())
        with patch("services.delivery_poller.get_heretto_connection", return_value=heretto_conn), \
             patch("services.delivery_poller._delivery_filename", AsyncMock(return_value="WI_Map.zip")), \
             patch("services.delivery_poller._download_bundle", AsyncMock(return_value=True)), \
             patch("services.delivery_poller.decrypt_credentials", return_value={}), \
             patch("services.delivery_poller._make_delivery_client", return_value=client):
            await _process_row(row, MagicMock(), 60)
        assert row.status == "completed"
        assert client.deliver.await_args.args[0] == "WI_Map.zip"

    async def test_unusable_template_fails_the_delivery_without_downloading(self, mock_settings, heretto_conn):
        from services.delivery_poller import _process_row
        row = self._setup()
        download = AsyncMock()
        with patch("services.delivery_poller.get_heretto_connection", return_value=heretto_conn), \
             patch("services.delivery_poller._delivery_filename", AsyncMock(side_effect=ValueError("empty name"))), \
             patch("services.delivery_poller._download_bundle", download):
            await _process_row(row, MagicMock(), 60)
        assert row.status == "failed" and "Bundle filename" in row.error
        download.assert_not_awaited()

    async def test_failed_ditaval_lookup_retries_instead_of_failing(self, mock_settings, heretto_conn):
        from services.delivery_poller import _process_row
        row = self._setup()
        download = AsyncMock()
        with patch("services.delivery_poller.get_heretto_connection", return_value=heretto_conn), \
             patch("services.delivery_poller._delivery_filename", AsyncMock(side_effect=RuntimeError("502"))), \
             patch("services.delivery_poller._download_bundle", download):
            await _process_row(row, MagicMock(), 60)
        assert row.status == "pending" and "Could not work out" in row.error
        download.assert_not_awaited()


class TestTargetBodies:
    SFTP = dict(type="sftp", host="h", username="u", password="p", host_key="ssh-ed25519 AAAA")
    S3 = dict(type="s3", bucket="my-bucket", region="us-east-1", access_key_id="a", secret_access_key="s")

    @pytest.mark.parametrize("fields", [SFTP, S3])
    def test_valid_template_accepted_and_defaults_to_empty(self, fields):
        from routes.schedules import S3TargetBody, SFTPTargetBody
        body_cls = SFTPTargetBody if fields["type"] == "sftp" else S3TargetBody
        assert body_cls(**fields).filename_template == ""
        assert body_cls(**fields, filename_template=" WI_{document} ").filename_template == "WI_{document}"

    @pytest.mark.parametrize("fields", [SFTP, S3])
    def test_unknown_token_is_rejected(self, fields):
        from pydantic import ValidationError
        from routes.schedules import S3TargetBody, SFTPTargetBody
        body_cls = SFTPTargetBody if fields["type"] == "sftp" else S3TargetBody
        with pytest.raises(ValidationError, match="docment"):
            body_cls(**fields, filename_template="WI_{docment}")


@pytest.mark.asyncio
async def test_executor_records_what_a_filename_template_needs(monkeypatch):
    """Scenario, locale and DITAVAL ids are stored per publish for the delivery poller."""
    from tests.test_job_executor import _make_db, _make_schedule
    from services.job_executor import JobExecutorService

    params = '[[{"name":"args.filter","type":"file_uuid_picker","value":"d1"}]]'
    schedule = _make_schedule(publish_parameters=params, scenario_id='["44"]')
    db, job = _make_db(schedule)
    client = MagicMock()
    client.get_scenarios = AsyncMock(return_value=[])
    client.trigger_publishing_job = AsyncMock(return_value=[{"id": "p1", "fileId": "doc-1", "status": "submitted"}])
    svc = JobExecutorService()
    with patch("services.job_executor.get_heretto_connection"), \
         patch("services.job_executor.HerettoClient", return_value=client), \
         patch("services.job_executor.HerettoCcmsClient") as ccms_cls, \
         patch("services.job_executor.JobHistory") as MockJob:
        ccms_cls.return_value.get_document_info = AsyncMock(return_value={"title": "Doc"})
        MockJob.return_value = job
        await svc.execute("sched-1", db)

    entry = json.loads(job.publish_jobs)[0]
    assert entry["scenarioId"] == "44" and entry["locale"] == "source" and entry["ditavalIds"] == ["d1"]
