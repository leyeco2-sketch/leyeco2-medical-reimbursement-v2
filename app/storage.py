"""File storage abstraction: local disk in dev (Vercel's filesystem is
read-only except /tmp, which doesn't survive between requests), Vercel Blob
in production. Which one is active is decided purely by whether
BLOB_READ_WRITE_TOKEN is set -- nothing else needs to know or care which
mode it's in.

save() returns a string that's stored verbatim in ClaimDocument.filepath /
Prescription.document_filepath: a local filesystem path in dev, a Vercel
Blob https:// URL in production. serve() turns that string back into a
Flask response for the two download routes.
"""
import os
import uuid

import requests
from flask import abort, redirect, send_file

_BLOB_API_BASE = "https://blob.vercel-storage.com"


def _blob_token():
    return os.environ.get("BLOB_READ_WRITE_TOKEN")


def is_remote():
    return bool(_blob_token())


def save(file_storage, subdir, filename):
    """file_storage is a werkzeug FileStorage (a form's uploaded file).
    subdir groups related uploads (e.g. "claim_123", "prescriptions/prescription_45")
    the same way the old local-disk layout did, so Blob pathnames stay
    predictable and collisions across claims/prescriptions can't happen."""
    token = _blob_token()
    if not token:
        upload_dir = os.path.join(_local_upload_dir(), subdir)
        os.makedirs(upload_dir, exist_ok=True)
        # Prefixed with a short unique token, same as the Blob branch below --
        # a claim can now receive uploads at several separate stages (filing,
        # Checker, Audit, Admin Edit), so two stages picking the same filename
        # (e.g. a generic "scan.pdf") must not silently overwrite each other.
        # The original filename is still shown to users via ClaimDocument.filename;
        # this prefix only affects the on-disk path.
        path = os.path.join(upload_dir, f"{uuid.uuid4().hex[:8]}-{filename}")
        file_storage.save(path)
        return path

    pathname = f"{subdir}/{uuid.uuid4().hex}-{filename}"
    resp = requests.put(
        f"{_BLOB_API_BASE}/?pathname={pathname}",
        headers={
            "access": "public",
            "authorization": f"Bearer {token}",
            "x-api-version": "10",
            "x-content-type": file_storage.mimetype or "application/octet-stream",
        },
        data=file_storage.read(),
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["url"]


def delete(stored_path):
    """Best-effort -- called when a claim/document is deleted. Never raises,
    since a leftover blob/file is a storage cost, not a correctness issue."""
    if not stored_path:
        return
    if stored_path.startswith("https://"):
        token = _blob_token()
        if not token:
            return
        try:
            requests.post(
                f"{_BLOB_API_BASE}/delete",
                headers={"authorization": f"Bearer {token}", "x-api-version": "10"},
                json={"urls": [stored_path]},
                timeout=30,
            )
        except requests.RequestException:
            pass
    else:
        try:
            os.remove(stored_path)
        except OSError:
            pass


def serve(stored_path, download_name):
    if not stored_path:
        abort(404)
    if stored_path.startswith("https://"):
        return redirect(stored_path)
    if not os.path.isfile(stored_path):
        abort(404)
    return send_file(stored_path, as_attachment=True, download_name=download_name)


def _local_upload_dir():
    from flask import current_app
    return current_app.config["UPLOAD_DIR"]
