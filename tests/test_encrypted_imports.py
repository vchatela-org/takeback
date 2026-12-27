"""Encrypted exports (Doctolib's comes as an AES zip, its password sent apart):
the import asks for the password, extracts with it, and never keeps it."""
import zipfile
from pathlib import Path

import pytest
import pyzipper
from fastapi.testclient import TestClient

from app import limits, processing
from app.database import SessionLocal, batch_extract_dir, batch_uploads, new_batch_upload
from app.main import app
from app.models import ImportBatch, ImportStatus

PASSWORD = "correct horse battery staple"
ENTRIES = [("export/notes/readme.txt", b"not an export any module reads")]


def write_encrypted(path: Path, password: str = PASSWORD, entries=ENTRIES) -> Path:
    with pyzipper.AESZipFile(path, "w", compression=pyzipper.ZIP_DEFLATED, encryption=pyzipper.WZ_AES) as archive:
        archive.setpassword(password.encode())
        for name, payload in entries:
            archive.writestr(name, payload)
    return path


# --- Extraction --------------------------------------------------------------

def test_an_aes_archive_extracts_with_its_password(tmp_path):
    archive = write_encrypted(tmp_path / "a.zip")
    limits.extract_archive([archive], tmp_path / "out", password=PASSWORD)
    assert (tmp_path / "out" / ENTRIES[0][0]).read_bytes() == ENTRIES[0][1]


def test_an_encrypted_archive_without_a_password_asks_for_it(tmp_path):
    archive = write_encrypted(tmp_path / "a.zip")
    with pytest.raises(limits.ArchivePasswordError) as raised:
        limits.extract_archive([archive], tmp_path / "out")
    assert str(raised.value) == limits.PASSWORD_REQUIRED


def test_a_wrong_password_is_told_apart(tmp_path):
    archive = write_encrypted(tmp_path / "a.zip")
    with pytest.raises(limits.ArchivePasswordError) as raised:
        limits.extract_archive([archive], tmp_path / "out", password="not it")
    assert str(raised.value) == limits.PASSWORD_WRONG


def test_a_password_does_not_get_in_the_way_of_a_plain_archive(tmp_path):
    archive = tmp_path / "plain.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("export/a.json", b"[]")
    limits.extract_archive([archive], tmp_path / "out", password=PASSWORD)
    assert (tmp_path / "out" / "export" / "a.json").read_bytes() == b"[]"


def test_the_budget_holds_on_a_decrypted_archive(monkeypatch, tmp_path):
    from app.config import settings
    monkeypatch.setattr(settings, "max_extract_gb", 1 / 1024)  # 1 MiB
    archive = write_encrypted(tmp_path / "bomb.zip", entries=[("big.txt", b"\0" * (2 * 1024 * 1024))])
    with pytest.raises(limits.UploadTooLarge):
        limits.extract_archive([archive], tmp_path / "out", password=PASSWORD)


def test_the_path_check_holds_on_a_decrypted_archive(tmp_path):
    archive = write_encrypted(tmp_path / "a.zip", entries=[("../escaped.json", b"{}")])
    with pytest.raises(limits.UploadTooLarge):
        limits.extract_archive([archive], tmp_path / "out", password=PASSWORD)
    assert not (tmp_path / "escaped.json").exists()


def test_a_corrupt_archive_opened_with_a_password_is_still_a_bad_zip(tmp_path):
    archive = tmp_path / "broken.zip"
    archive.write_bytes(b"PK\x03\x04 not really a zip")
    with pytest.raises(zipfile.BadZipFile):
        limits.extract_archive([archive], tmp_path / "out", password=PASSWORD)


# --- The import: asked for, then resumed with it ------------------------------

@pytest.fixture
def db():
    session = SessionLocal()
    yield session
    session.close()


@pytest.fixture
def no_background(monkeypatch):
    """The routes' task, recorded instead of run: the tests call it by hand."""
    calls = []
    monkeypatch.setattr("fastapi.BackgroundTasks.add_task", lambda self, fn, *a, **k: calls.append((fn, a)))
    return calls


def _batch(db):
    batch = ImportBatch(original_filename="export.zip", status=ImportStatus.pending)
    db.add(batch)
    db.commit()
    return batch


def test_without_its_password_the_import_keeps_its_zips_and_asks_for_it(db, no_background):
    batch = _batch(db)
    write_encrypted(new_batch_upload(batch.id))

    processing.process_import(batch.id, batch_uploads(batch.id))
    db.refresh(batch)
    assert batch.status == ImportStatus.error
    assert batch.error_message == limits.PASSWORD_REQUIRED
    assert batch_uploads(batch.id), "the zips are what the password resumes from"
    assert not batch_extract_dir(batch.id).exists()

    client = TestClient(app)
    page = client.get(f"/imports/{batch.id}")
    assert 'name="password"' in page.text and "Archive chiffrée" in page.text

    assert client.post(f"/imports/{batch.id}/resume", data={"password": "not it"},
                       follow_redirects=False).status_code == 303
    fn, args = no_background[-1]
    assert fn is processing.resume_import and args == (batch.id, "not it")
    fn(*args)
    db.refresh(batch)
    assert batch.error_message == limits.PASSWORD_WRONG
    assert batch_uploads(batch.id)
    assert 'name="password"' in client.get(f"/imports/{batch.id}").text

    client.post(f"/imports/{batch.id}/resume", data={"password": PASSWORD}, follow_redirects=False)
    fn, args = no_background[-1]
    fn(*args)
    db.refresh(batch)
    assert batch.status == ImportStatus.unrecognized  # extracted, then the whole pipeline ran
    assert (batch_extract_dir(batch.id) / ENTRIES[0][0]).exists()
    assert batch_uploads(batch.id) == []
    assert 'name="password"' not in client.get(f"/imports/{batch.id}").text


def test_the_import_form_sends_the_password_with_finalize(db, no_background):
    client = TestClient(app)
    page = client.get("/imports")
    assert 'id="uploadPassword"' in page.text

    batch_id = client.post("/imports/start", json={"filenames": ["export.zip"]}).json()["batch_id"]
    archive = write_encrypted(Path(batch_extract_dir(batch_id).parent) / f"src-{batch_id}.zip")
    with open(archive, "rb") as fh:
        assert client.post(f"/imports/{batch_id}/upload-file", files={"file": ("export.zip", fh)}).status_code == 200
    archive.unlink()

    assert client.post(f"/imports/{batch_id}/finalize", data={"password": PASSWORD}).status_code == 200
    fn, args = no_background[-1]
    assert fn is processing.process_import and args[2] == PASSWORD
    fn(*args)
    batch = db.get(ImportBatch, batch_id)
    db.refresh(batch)
    assert batch.status == ImportStatus.unrecognized
    assert (batch_extract_dir(batch_id) / ENTRIES[0][0]).exists()


def test_finalize_without_a_password_passes_none(db, no_background):
    client = TestClient(app)
    batch = _batch(db)
    write_encrypted(new_batch_upload(batch.id))
    assert client.post(f"/imports/{batch.id}/finalize").status_code == 200
    assert no_background[-1][1][2] is None
    # An empty field is no password either (its own import: one finalize each).
    other = _batch(db)
    write_encrypted(new_batch_upload(other.id))
    assert client.post(f"/imports/{other.id}/finalize", data={"password": ""}).status_code == 200
    assert no_background[-1][1][2] is None


def test_the_api_takes_the_password_with_the_files(no_background, tmp_path):
    archive = write_encrypted(tmp_path / "export.zip")
    with open(archive, "rb") as fh:
        response = TestClient(app).post("/api/imports/", files={"files": ("export.zip", fh)},
                                        data={"password": PASSWORD})
    assert response.status_code == 201
    assert no_background[-1][1][2] == PASSWORD
