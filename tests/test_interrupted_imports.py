"""Imports a restart cut off: recovered at startup, then resumed or
re-analyzed from the page instead of polling "en cours" forever."""
import zipfile

import pytest
from fastapi.testclient import TestClient

from app import processing
from app.database import SessionLocal, batch_extract_dir, batch_uploads, new_batch_upload
from app.main import app
from app.models import ImportBatch, ImportStatus, Item


@pytest.fixture
def db():
    session = SessionLocal()
    yield session
    session.close()


def _batch(db, status, source=None):
    batch = ImportBatch(original_filename="export.zip", status=status, source=source)
    db.add(batch)
    db.commit()
    return batch


def _upload(batch_id):
    path = new_batch_upload(batch_id)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("notes/readme.txt", "not an export any module reads")
    return path


def _extracted(batch_id):
    folder = batch_extract_dir(batch_id)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "partial.txt").write_text("half extracted")
    return folder


def test_startup_marks_in_progress_imports_interrupted(db):
    with_zips = _batch(db, ImportStatus.extracting)
    _upload(with_zips.id)
    extracted_only = _batch(db, ImportStatus.parsing)
    _extracted(extracted_only.id)
    nothing = _batch(db, ImportStatus.pending)
    finished = _batch(db, ImportStatus.done)

    assert processing.recover_interrupted_imports() >= 3

    for batch in (with_zips, extracted_only, nothing, finished):
        db.refresh(batch)
    assert with_zips.status == ImportStatus.error
    assert with_zips.error_message == processing.INTERRUPTED_RESUME
    assert extracted_only.error_message == processing.INTERRUPTED_REANALYZE
    assert nothing.error_message == processing.INTERRUPTED_LOST
    assert finished.status == ImportStatus.done and finished.error_message is None


def test_an_interrupted_import_resumes_from_its_zips(db, monkeypatch):
    # Nothing runs in the background: the task is called by hand below.
    monkeypatch.setattr("fastapi.BackgroundTasks.add_task", lambda self, *a, **k: None)
    batch = _batch(db, ImportStatus.parsing, source="google")
    _upload(batch.id)
    stale = _extracted(batch.id) / "partial.txt"
    db.add(Item(batch_id=batch.id, source="google", item_type="half_written", raw_json="{}"))
    db.commit()
    processing.recover_interrupted_imports()

    client = TestClient(app)
    page = client.get(f"/imports/{batch.id}")
    assert "/resume" in page.text and f"/imports/{batch.id}/reanalyze" not in page.text

    response = client.post(f"/imports/{batch.id}/resume", follow_redirects=False)
    assert response.status_code == 303
    db.refresh(batch)
    assert batch.status == ImportStatus.extracting
    # Already in progress: a second click is refused.
    assert client.post(f"/imports/{batch.id}/resume", follow_redirects=False).status_code == 409

    processing.resume_import(batch.id)
    db.refresh(batch)
    assert batch.status == ImportStatus.unrecognized  # the whole pipeline ran again
    assert not stale.exists()
    assert (batch_extract_dir(batch.id) / "notes" / "readme.txt").exists()
    assert db.query(Item).filter(Item.batch_id == batch.id).count() == 0
    assert batch_uploads(batch.id) == []
    # Zips consumed: nothing left to resume from, re-analysis is offered.
    page = client.get(f"/imports/{batch.id}")
    assert f"/imports/{batch.id}/resume" not in page.text and f"/imports/{batch.id}/reanalyze" in page.text


def test_an_interrupted_reanalysis_can_be_run_again(db, monkeypatch):
    monkeypatch.setattr("fastapi.BackgroundTasks.add_task", lambda self, *a, **k: None)
    batch = _batch(db, ImportStatus.parsing)
    _extracted(batch.id)
    client = TestClient(app)
    # Still marked in progress: refused, by the page and by the API alike.
    assert client.post(f"/imports/{batch.id}/reanalyze", follow_redirects=False).status_code == 409
    assert client.post(f"/api/imports/{batch.id}/reanalyze").status_code == 409

    processing.recover_interrupted_imports()
    page = client.get(f"/imports/{batch.id}")
    assert processing.INTERRUPTED_REANALYZE.split(":")[0].replace("'", "&#39;") in page.text
    assert f"/imports/{batch.id}/reanalyze" in page.text
    assert client.post(f"/imports/{batch.id}/reanalyze", follow_redirects=False).status_code == 303


def test_resume_needs_its_zips(db):
    batch = _batch(db, ImportStatus.error)
    response = TestClient(app).post(f"/imports/{batch.id}/resume", follow_redirects=False)
    assert response.status_code == 400
