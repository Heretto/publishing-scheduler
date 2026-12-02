"""Rewrite a Heretto bundle ZIP so its files sit in one folder with a chosen name.

Every bundle Heretto produces has the same wrapper folders, ``ot-output/<format>/...``.
Several bundles extracted into one directory therefore clash on ``ot-output`` and the
operating system renames the later ones ("ot-output 2"). Repacking drops the wrapper
folders and puts the files under a folder named for the bundle instead, so
``ot-output/scorm/imsmanifest.xml`` in ``AcmeDocs_UserGuide.zip`` becomes
``AcmeDocs_UserGuide/imsmanifest.xml``.
"""

import re
import zipfile

# Heretto bundles are ``ot-output/<output format>/...``: at most this many leading
# folders are treated as wrappers. Anything deeper is real content and is kept.
WRAPPER_LEVELS = 2

_COPY_CHUNK = 1024 * 1024
_REGULAR_FILE = 0o100644 << 16
_DIRECTORY = (0o040755 << 16) | 0x10
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _split(name: str) -> list[str]:
    """Path segments of a ZIP entry name, or ValueError if it could escape its folder."""
    normalised = name.replace("\\", "/")
    if normalised.startswith("/") or _DRIVE_RE.match(normalised):
        raise ValueError(f"Unsafe path in bundle: {name!r}")
    parts = [p for p in normalised.split("/") if p not in ("", ".")]
    if ".." in parts:
        raise ValueError(f"Unsafe path in bundle: {name!r}")
    return parts


def _wrapper_depth(file_paths: list[list[str]]) -> int:
    """How many leading folders (up to WRAPPER_LEVELS) every file in the bundle shares."""
    if not file_paths:
        return 0
    depth = 0
    for level in range(1, WRAPPER_LEVELS + 1):
        first = file_paths[0][:level]
        if all(len(p) > level and p[:level] == first for p in file_paths):
            depth = level
        else:
            break
    return depth


def repack_bundle(
    src_path: str, dest_path: str, folder_name: str,
    max_uncompressed_bytes: int | None = None, max_files: int | None = None,
) -> int:
    """Copy *src_path* to *dest_path* with every file under ``folder_name/``.

    The wrapper folders common to all files (``ot-output/scorm`` for a SCORM bundle) are
    removed first. File contents are copied unchanged, streamed in chunks so large
    bundles do not sit in memory. Returns the number of files written.

    A bundle that unpacks to more than *max_uncompressed_bytes* or holds more than
    *max_files* files is refused (a tiny ZIP can expand to fill the disk). The size is
    counted as the data is copied, not taken from the sizes the ZIP declares, which a crafted
    file can understate.

    Raises ValueError for an unusable folder name, an entry path that could escape the
    folder, a bundle over those limits, or a bundle with no files in it.
    """
    if (not folder_name or folder_name in (".", "..")
            or "/" in folder_name or "\\" in folder_name):
        raise ValueError(f"Invalid bundle folder name: {folder_name!r}")

    with zipfile.ZipFile(src_path) as zin:
        entries = [(info, _split(info.filename)) for info in zin.infolist()]
        if max_files is not None and len(entries) > max_files:
            raise ValueError(f"Bundle holds {len(entries)} entries, over the limit of {max_files}")
        remaining = max_uncompressed_bytes
        depth = _wrapper_depth([parts for info, parts in entries if parts and not info.is_dir()])

        written = 0
        with zipfile.ZipFile(dest_path, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zout:
            for info, parts in entries:
                rest = parts[depth:]
                if not rest:
                    continue  # a wrapper folder's own entry
                target = f"{folder_name}/{'/'.join(rest)}"
                if info.is_dir():
                    folder = zipfile.ZipInfo(target + "/", info.date_time)
                    folder.external_attr = _DIRECTORY
                    zout.writestr(folder, b"")
                    continue
                out = zipfile.ZipInfo(target, info.date_time)
                out.compress_type = zipfile.ZIP_DEFLATED
                out.external_attr = _REGULAR_FILE  # never carry over symlink or odd modes
                with zin.open(info) as reader, \
                        zout.open(out, "w", force_zip64=info.file_size >= zipfile.ZIP64_LIMIT) as writer:
                    while chunk := reader.read(_COPY_CHUNK):
                        if remaining is not None:
                            remaining -= len(chunk)
                            if remaining < 0:
                                raise ValueError(
                                    f"Bundle unpacks to more than the limit of {max_uncompressed_bytes} bytes"
                                )
                        writer.write(chunk)
                written += 1
        if written == 0:
            raise ValueError("Bundle contains no files")
    return written
