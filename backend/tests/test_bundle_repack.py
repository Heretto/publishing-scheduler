"""Tests for repacking a bundle into a named folder, and how deliveries use it."""

import os
import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.bundle_repack import repack_bundle


def _make_zip(path, files, dirs=()):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for d in dirs:
            z.writestr(d, b"")
        for name, data in files.items():
            z.writestr(name, data)
    return str(path)


def _names(path):
    with zipfile.ZipFile(path) as z:
        return sorted(z.namelist())


class TestRepackBundle:
    def test_strips_ot_output_and_format_folders(self, tmp_path):
        src = _make_zip(tmp_path / "in.zip", {
            "ot-output/scorm/imsmanifest.xml": b"<m/>",
            "ot-output/scorm/images/a.png": b"png",
        }, dirs=["ot-output/", "ot-output/scorm/"])
        out = str(tmp_path / "out.zip")
        assert repack_bundle(src, out, "AcmeDocs_UserGuide") == 2
        assert _names(out) == ["AcmeDocs_UserGuide/images/a.png", "AcmeDocs_UserGuide/imsmanifest.xml"]

    def test_file_contents_are_unchanged(self, tmp_path):
        data = os.urandom(5000)
        src = _make_zip(tmp_path / "in.zip", {"ot-output/pdf/guide.pdf": data})
        out = str(tmp_path / "out.zip")
        repack_bundle(src, out, "Guide")
        with zipfile.ZipFile(out) as z:
            assert z.read("Guide/guide.pdf") == data
            assert z.testzip() is None

    def test_different_formats_keep_their_folder_so_nothing_collides(self, tmp_path):
        src = _make_zip(tmp_path / "in.zip", {
            "ot-output/scorm/index.html": b"a",
            "ot-output/pdf/index.html": b"b",
        })
        out = str(tmp_path / "out.zip")
        repack_bundle(src, out, "Guide")
        assert _names(out) == ["Guide/pdf/index.html", "Guide/scorm/index.html"]

    def test_content_folders_below_the_wrappers_are_kept(self, tmp_path):
        src = _make_zip(tmp_path / "in.zip", {
            "ot-output/html5/css/site.css": b"c",
            "ot-output/html5/js/app.js": b"j",
        })
        out = str(tmp_path / "out.zip")
        repack_bundle(src, out, "Guide")
        assert _names(out) == ["Guide/css/site.css", "Guide/js/app.js"]

    def test_bundle_without_wrapper_folders_is_wrapped_as_is(self, tmp_path):
        src = _make_zip(tmp_path / "in.zip", {"a.txt": b"a", "sub/b.txt": b"b"})
        out = str(tmp_path / "out.zip")
        repack_bundle(src, out, "Guide")
        assert _names(out) == ["Guide/a.txt", "Guide/sub/b.txt"]

    def test_a_single_wrapper_level_is_stripped(self, tmp_path):
        src = _make_zip(tmp_path / "in.zip", {"ot-output/a.txt": b"a", "ot-output/b.txt": b"b"})
        out = str(tmp_path / "out.zip")
        repack_bundle(src, out, "Guide")
        assert _names(out) == ["Guide/a.txt", "Guide/b.txt"]

    def test_two_bundles_extract_side_by_side(self, tmp_path):
        for name in ("MapA", "MapB"):
            src = _make_zip(tmp_path / f"{name}-in.zip", {"ot-output/scorm/index.html": name.encode()})
            repack_bundle(src, str(tmp_path / f"{name}.zip"), name)
            with zipfile.ZipFile(tmp_path / f"{name}.zip") as z:
                z.extractall(tmp_path / "all")
        assert sorted(os.listdir(tmp_path / "all")) == ["MapA", "MapB"]

    @pytest.mark.parametrize("bad", ["../evil.txt", "ot-output/../../evil.txt", "/abs/evil.txt", "C:/evil.txt",
                                     "ot-output\\..\\evil.txt"])
    def test_unsafe_entry_paths_are_rejected(self, tmp_path, bad):
        src = _make_zip(tmp_path / "in.zip", {bad: b"x"})
        with pytest.raises(ValueError, match="Unsafe path"):
            repack_bundle(src, str(tmp_path / "out.zip"), "Guide")

    @pytest.mark.parametrize("bad", ["", ".", "..", "a/b", "a\\b"])
    def test_invalid_folder_names_are_rejected(self, tmp_path, bad):
        src = _make_zip(tmp_path / "in.zip", {"a.txt": b"a"})
        with pytest.raises(ValueError, match="folder name"):
            repack_bundle(src, str(tmp_path / "out.zip"), bad)

    def test_empty_bundle_is_an_error(self, tmp_path):
        src = _make_zip(tmp_path / "in.zip", {}, dirs=["ot-output/"])
        with pytest.raises(ValueError, match="no files"):
            repack_bundle(src, str(tmp_path / "out.zip"), "Guide")

    def test_entries_are_plain_files_never_symlinks(self, tmp_path):
        src = tmp_path / "in.zip"
        with zipfile.ZipFile(src, "w") as z:
            link = zipfile.ZipInfo("ot-output/scorm/link")
            link.external_attr = 0o120777 << 16  # a symlink
            z.writestr(link, "/etc/passwd")
        out = str(tmp_path / "out.zip")
        repack_bundle(str(src), out, "Guide")
        with zipfile.ZipFile(out) as z:
            mode = z.getinfo("Guide/link").external_attr >> 16
        assert mode == 0o100644


@pytest.mark.asyncio
class TestDeliveryWithNamedFolder:
    async def _deliver(self, config, tmp_path, make_bundle=True):
        from tests.test_delivery_poller import _make_row
        from services.delivery_poller import _process_row
        row = _make_row()
        delivered = {}

        async def fake_download(conn, file_id, publish_id, dest):
            if make_bundle:
                _make_zip(dest, {"ot-output/scorm/index.html": b"hi"})
            return True

        async def fake_deliver(filename, path):
            with zipfile.ZipFile(path) as z:
                delivered.update(filename=filename, names=sorted(z.namelist()))

        client = MagicMock(deliver=AsyncMock(side_effect=fake_deliver))
        conn = MagicMock()
        with patch("services.delivery_poller.get_heretto_connection", return_value=conn), \
             patch("services.delivery_poller.decrypt_credentials", return_value=config), \
             patch("services.delivery_poller._delivery_filename", AsyncMock(return_value="AcmeDocs_UserGuide.zip")), \
             patch("services.delivery_poller._download_bundle", side_effect=fake_download), \
             patch("services.delivery_poller._make_delivery_client", return_value=client):
            await _process_row(row, MagicMock(), 60)
        return row, delivered

    async def test_option_on_delivers_a_repacked_zip_named_folder(self, mock_settings, tmp_path):
        row, delivered = await self._deliver({"named_folder": True}, tmp_path)
        assert row.status == "completed"
        assert delivered["filename"] == "AcmeDocs_UserGuide.zip"
        assert delivered["names"] == ["AcmeDocs_UserGuide/index.html"]

    async def test_option_off_delivers_the_bundle_untouched(self, mock_settings, tmp_path):
        row, delivered = await self._deliver({}, tmp_path)
        assert row.status == "completed"
        assert delivered["names"] == ["ot-output/scorm/index.html"]

    async def test_a_bundle_that_cannot_be_repacked_fails_the_delivery(self, mock_settings, tmp_path):
        from tests.test_delivery_poller import _make_row
        from services.delivery_poller import _process_row
        row = _make_row()
        client = MagicMock(deliver=AsyncMock())

        async def bad_download(conn, file_id, publish_id, dest):
            _make_zip(dest, {"../evil.txt": b"x"})
            return True

        with patch("services.delivery_poller.get_heretto_connection", return_value=MagicMock()), \
             patch("services.delivery_poller.decrypt_credentials", return_value={"named_folder": True}), \
             patch("services.delivery_poller._delivery_filename", AsyncMock(return_value="X.zip")), \
             patch("services.delivery_poller._download_bundle", side_effect=bad_download), \
             patch("services.delivery_poller._make_delivery_client", return_value=client):
            await _process_row(row, MagicMock(), 60)
        assert row.status == "failed" and "Unsafe path" in row.error
        client.deliver.assert_not_awaited()

    async def test_temp_files_are_cleaned_up(self, mock_settings, tmp_path):
        seen = []
        real_unlink = os.unlink
        with patch("services.delivery_poller.os.unlink", side_effect=lambda p: (seen.append(p), real_unlink(p))[1]):
            await self._deliver({"named_folder": True}, tmp_path)
        assert any(p.endswith(".repacked") for p in seen) and any(p.endswith(".zip") for p in seen)
        assert not any(os.path.exists(p) for p in seen)


class TestNamedFolderOnTargetBodies:
    def test_defaults_to_off_and_accepts_on(self):
        from routes.schedules import S3TargetBody, SFTPTargetBody
        s3 = dict(type="s3", bucket="my-bucket", region="us-east-1", access_key_id="a", secret_access_key="s")
        sftp = dict(type="sftp", host="h", username="u", password="p", host_key="ssh-ed25519 AAAA")
        assert SFTPTargetBody(**sftp).named_folder is False
        assert SFTPTargetBody(**sftp, named_folder=True).named_folder is True
        assert S3TargetBody(**s3, named_folder=True).named_folder is True
