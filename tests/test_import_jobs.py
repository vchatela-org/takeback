"""Import jobs: one job per batch at a time, whole extractions or none, writes
that do not wait behind an importer, deletions that leave nothing behind."""
import asyncio
import io
import re
import sqlite3
import threading
import time
import zipfile
from html import unescape

import pyzipper
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event

from app import anonymize, crud, importers, limits, processing
from app.config import settings
from app.database import SessionLocal, batch_extract_dir, batch_uploads, engine, new_batch_upload
from app.importers.base import BaseImporter, NormalizedItem
from app.main import app
from app.models import ImportBatch, ImportStatus, Item, MediaFile

client = TestClient(app)
PASSWORD = "example-passphrase"


class SlowImporter(BaseImporter):
    """Three items per .txt file, each after `delay` seconds."""
    key = "reddit"
    label = "Reddit"

    def __init__(self, n=3, delay=0.0):
        self.n = n
        self.delay = delay

    def detect(self, root):
        return True

    def parse(self, root):
        for index in range(self.n):
            if self.delay:
                time.sleep(self.delay)
            yield NormalizedItem(item_type="comment", category="c", title=f"item-{index}", raw={})


@pytest.fixture
def importer(monkeypatch):
    fake = SlowImporter()
    monkeypatch.setattr(importers, "detect", lambda root: fake)
    return fake


@pytest.fixture
def db():
    session = SessionLocal()
    yield session
    session.close()


def _batch(db, status, source=None, batch_id=None):
    batch = ImportBatch(id=batch_id, original_filename="export.zip", status=status, source=source)
    db.add(batch)
    db.commit()
    return batch


def _zip(**files):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def _start(name="export.zip"):
    return client.post("/imports/start", json={"filenames": [name]}).json()["batch_id"]


def _start_with_zip(data=None, name="export.zip"):
    batch_id = _start(name)
    assert client.post(f"/imports/{batch_id}/upload-file",
                       files={"file": (name, data or _zip(**{"export/fake.txt": "x"}))}).status_code == 200
    return batch_id


def _status(batch_id):
    with SessionLocal() as db:
        batch = db.get(ImportBatch, batch_id)
        return batch.status.value if batch else None


def _count(batch_id):
    with SessionLocal() as db:
        return db.query(Item).filter(Item.batch_id == batch_id).count()


def _wait_for(batch_id, statuses, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _status(batch_id) in statuses:
            return
        time.sleep(0.02)
    raise AssertionError(f"batch {batch_id} never reached {statuses}")


def _race(call, times=2):
    """Status codes of `times` calls made at once, in threads."""
    codes = []
    threads = [threading.Thread(target=lambda: codes.append(call().status_code)) for _ in range(times)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return sorted(codes)


# --- Deleting -----------------------------------------------------------------

def test_deleted_import_takes_its_zips_with_it(db):
    old = _start_with_zip(_zip(**{"old/secret.txt": "old import"}))
    old_zips = batch_uploads(old)
    assert old_zips
    assert client.post(f"/imports/{old}/delete", follow_redirects=False).status_code == 303
    assert not any(path.exists() for path in old_zips)

    # The next import given the same id only holds its own zip.
    _batch(db, ImportStatus.pending, batch_id=old)
    new_zip = new_batch_upload(old)
    new_zip.write_bytes(_zip(**{"new/fake.txt": "x"}))
    assert batch_uploads(old) == [new_zip]


def test_an_encrypted_import_refused_then_deleted_does_not_block_the_next(db, importer):
    failed = _batch(db, ImportStatus.pending)
    with pyzipper.AESZipFile(new_batch_upload(failed.id), "w", encryption=pyzipper.WZ_AES) as archive:
        archive.setpassword(PASSWORD.encode())
        archive.writestr("export/fake.txt", "x")
    processing.process_import(failed.id, batch_uploads(failed.id))
    assert _status(failed.id) == "error"

    assert client.post(f"/imports/{failed.id}/delete", follow_redirects=False).status_code == 303

    _batch(db, ImportStatus.pending, batch_id=failed.id)
    plain = new_batch_upload(failed.id)
    plain.write_bytes(_zip(**{"export/fake.txt": "x"}))
    processing.process_import(failed.id, batch_uploads(failed.id))
    assert _status(failed.id) == "done"


def test_delete_is_refused_while_an_import_is_working(db, importer):
    busy = _batch(db, ImportStatus.extracting)
    assert client.post(f"/imports/{busy.id}/delete", follow_redirects=False).status_code == 409
    assert client.delete(f"/api/imports/{busy.id}").status_code == 409
    assert _status(busy.id) == "extracting"

    importer.n, importer.delay = 20, 0.05
    batch_id = _start_with_zip()
    worker = threading.Thread(target=client.post, args=(f"/imports/{batch_id}/finalize",))
    worker.start()
    _wait_for(batch_id, {"parsing"})
    assert client.post(f"/imports/{batch_id}/delete", follow_redirects=False).status_code == 409
    assert client.delete(f"/api/imports/{batch_id}").status_code == 409
    worker.join()
    assert _status(batch_id) == "done"

    assert client.delete(f"/api/imports/{batch_id}").status_code == 204
    assert _status(batch_id) is None


def test_delete_and_anonymize_are_refused_while_a_copy_is_built(db):
    batch = _batch(db, ImportStatus.done, source="reddit")
    batch_extract_dir(batch.id).mkdir(parents=True, exist_ok=True)
    assert anonymize.claim(batch.id)
    try:
        assert client.post(f"/imports/{batch.id}/delete", follow_redirects=False).status_code == 409
        assert client.delete(f"/api/imports/{batch.id}").status_code == 409
        assert client.post(f"/imports/{batch.id}/anonymize", follow_redirects=False).status_code == 409
        assert client.post(f"/api/imports/{batch.id}/anonymize").status_code == 409
        assert _status(batch.id) == "done"
    finally:
        anonymize.delete_artifacts(batch.id)


# --- Starting -----------------------------------------------------------------

def test_finalize_twice_runs_the_import_once(importer):
    importer.delay = 0.05
    batch_id = _start_with_zip()
    assert _race(lambda: client.post(f"/imports/{batch_id}/finalize")) == [200, 409]
    assert _count(batch_id) == importer.n


def test_api_reanalyze_twice_runs_once(importer):
    batch_id = _start_with_zip()
    assert client.post(f"/imports/{batch_id}/finalize").status_code == 200
    importer.delay = 0.05
    assert _race(lambda: client.post(f"/api/imports/{batch_id}/reanalyze")) == [202, 409]
    assert _count(batch_id) == importer.n


def test_upload_to_an_import_already_started_is_refused(db):
    batch = _batch(db, ImportStatus.extracting)
    response = client.post(f"/imports/{batch.id}/upload-file", files={"file": ("a.zip", b"zip")})
    assert response.status_code == 409
    assert batch_uploads(batch.id) == []


def test_a_file_refused_for_the_batch_total_leaves_nothing_behind(monkeypatch):
    monkeypatch.setattr(settings, "max_batch_upload_mb", 1)
    batch_id = _start()
    assert client.post(f"/imports/{batch_id}/upload-file",
                       files={"file": ("a.zip", b"x" * 600_000)}).status_code == 200
    response = client.post(f"/imports/{batch_id}/upload-file", files={"file": ("b.zip", b"x" * 600_000)})
    assert response.status_code == 413
    assert len(batch_uploads(batch_id)) == 1


def test_a_corrupt_zip_leaves_no_half_extracted_tree(importer):
    batch_id = _start()
    client.post(f"/imports/{batch_id}/upload-file", files={"file": ("a.zip", _zip(**{"export/fake.txt": "x"}))})
    client.post(f"/imports/{batch_id}/upload-file", files={"file": ("b.zip", b"not a zip")})
    assert client.post(f"/imports/{batch_id}/finalize").status_code == 200

    assert _status(batch_id) == "error"
    assert not batch_extract_dir(batch_id).exists()
    assert f"/imports/{batch_id}/reanalyze" not in client.get(f"/imports/{batch_id}").text


# --- Restarts ---------------------------------------------------------------------

def test_a_restart_says_what_an_interrupted_upload_lost(db):
    pending = _batch(db, ImportStatus.pending)
    with open(new_batch_upload(pending.id), "wb") as fh:
        fh.write(_zip(**{"notes/readme.txt": "x"}))
    extracting = _batch(db, ImportStatus.extracting)
    with open(new_batch_upload(extracting.id), "wb") as fh:
        fh.write(_zip(**{"notes/readme.txt": "x"}))

    processing.recover_interrupted_imports()

    db.refresh(pending)
    db.refresh(extracting)
    assert pending.error_message == processing.INTERRUPTED_UPLOAD
    assert extracting.error_message == processing.INTERRUPTED_RESUME


# --- Database lock -----------------------------------------------------------------

def _write_from_outside(batch_id):
    """A write from another connection, as another import or a deletion would make."""
    try:
        connection = sqlite3.connect(engine.url.database, timeout=0.5)
        try:
            connection.execute("UPDATE import_batches SET item_count = item_count WHERE id = ?", (batch_id,))
            connection.commit()
        finally:
            connection.close()
        return True
    except sqlite3.OperationalError:
        return False


def test_the_database_is_free_while_an_importer_reads(db, monkeypatch):
    batch = _batch(db, ImportStatus.pending)
    with open(new_batch_upload(batch.id), "wb") as fh:
        fh.write(_zip(**{"export/fake.txt": "x"}))
    attempts = []

    class Reading(SlowImporter):
        def parse(self, root):
            for index in range(4):
                if index == 3:
                    attempts.append(_write_from_outside(batch.id))
                yield NormalizedItem(item_type="comment", category="c", title=f"item-{index}", raw={})

    monkeypatch.setattr(importers, "detect", lambda root: Reading())
    processing.process_import(batch.id, batch_uploads(batch.id))

    assert attempts == [True]
    assert _status(batch.id) == "done"
    assert _count(batch.id) == 4


# --- Size limit while the body arrives ------------------------------------------------

def _drive(scope_headers, chunks, limit_app_max_mb=1):
    """Run a POST through BodyLimit into an app that reads its body chunk by
    chunk. Returns the status it answered with and the sizes it read."""
    seen = []
    sent = []

    async def reader(scope, receive, send):
        while True:
            message = await receive()
            seen.append(len(message.get("body", b"")))
            if not message.get("more_body"):
                break

    pending = list(chunks)

    async def receive():
        body = pending.pop(0)
        return {"type": "http.request", "body": body, "more_body": bool(pending)}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/imports/1/upload-file", "headers": scope_headers}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(settings, "max_upload_mb", limit_app_max_mb)
        asyncio.run(limits.BodyLimit(reader)(scope, receive, send))
    status = next(message["status"] for message in sent if message["type"] == "http.response.start")
    return status, seen


def test_a_chunked_body_is_refused_before_it_is_read_in_full():
    chunk = b"x" * (1024 * 1024)
    status, seen = _drive([], [chunk] * 3)
    assert status == 413
    assert len(seen) == 2  # 2 MiB is the limit: the third chunk is refused


def test_a_declared_body_too_large_is_refused_on_its_first_read():
    status, seen = _drive([(b"content-length", b"3000000")], [b"x" * 10])
    assert status == 413
    assert seen == []


def test_an_oversized_upload_is_refused_with_413_through_the_app(monkeypatch):
    monkeypatch.setattr(settings, "max_upload_mb", 1)
    batch_id = _start()
    response = client.post(f"/imports/{batch_id}/upload-file",
                           files={"file": ("a.zip", b"x" * 3_000_000)})
    assert response.status_code == 413
    assert batch_uploads(batch_id) == []


# --- Search -------------------------------------------------------------------------

def test_search_folds_case_beyond_ascii_and_takes_wildcards_as_text(db):
    batch = _batch(db, ImportStatus.done, source="reddit")
    for title in ("École", "Été", "100% bio", "a_b", "ab"):
        db.add(Item(batch_id=batch.id, source="reddit", item_type="note", title=title,
                    raw_json="{}", is_duplicate=False))
    db.commit()

    def found(q):
        return sorted(item.title for item in crud.search_items(db, batch_id=batch.id, q=q)[0])

    assert found("école") == ["École"]
    assert found("ÉTÉ") == ["Été"]
    assert found("été") == ["Été"]
    assert found("%") == ["100% bio"]
    assert found("_") == ["a_b"]


# --- Imported files -----------------------------------------------------------------

def test_imported_pages_are_sandboxed_and_odd_file_names_are_reachable(db):
    batch = _batch(db, ImportStatus.done, source="reddit")
    folder = batch_extract_dir(batch.id)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "page.html").write_text("<script>1</script>")
    (folder / "photo #1 100%.jpg").write_bytes(b"jpg")
    item = Item(batch_id=batch.id, source="reddit", item_type="photo", title="Photo",
                raw_json="{}", is_duplicate=False)
    db.add(item)
    db.flush()
    db.add(MediaFile(item_id=item.id, relative_path="photo #1 100%.jpg", media_type="photo"))
    db.commit()

    page = client.get(f"/media/{batch.id}/page.html")
    assert page.headers["content-security-policy"] == "sandbox"
    picture = client.get(f"/media/{batch.id}/photo%20%231%20100%25.jpg")
    assert picture.status_code == 200
    assert "content-security-policy" not in picture.headers

    item_page = client.get(f"/items/{item.id}").text
    src = unescape(re.search(r'<img src="(/media/[^"]+)"', item_page).group(1))
    assert client.get(src).status_code == 200


def test_a_delete_from_another_site_is_refused(db):
    batch = _batch(db, ImportStatus.done, source="reddit")
    refused = client.post(f"/imports/{batch.id}/delete", headers={"sec-fetch-site": "cross-site"},
                          follow_redirects=False)
    assert refused.status_code == 403
    assert client.get(f"/api/imports/{batch.id}").status_code == 200

    accepted = client.post(f"/imports/{batch.id}/delete", follow_redirects=False)
    assert accepted.status_code == 303
    assert client.get(f"/api/imports/{batch.id}").status_code == 404


def test_an_app_that_answers_before_reading_keeps_its_answer():
    """The limit stops a body only while the app has not answered: then the
    app's own answer goes out, once, and the body is not refused."""
    sent = []

    async def answers_first(scope, receive, send):
        await send({"type": "http.response.start", "status": 202, "headers": []})
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        await receive()

    async def receive():
        return {"type": "http.request", "body": b"x" * (3 * 1024 * 1024), "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "method": "POST", "path": "/imports/1/upload-file", "headers": []}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(settings, "max_upload_mb", 1)
        asyncio.run(limits.BodyLimit(answers_first)(scope, receive, send))
    starts = [message for message in sent if message["type"] == "http.response.start"]
    assert [message["status"] for message in starts] == [202]


def test_an_import_started_while_the_last_one_is_deleted_keeps_its_zips(importer, monkeypatch):
    """SQLite gives the new import the id just freed, while the old tree is
    still being removed."""
    old = _start_with_zip(_zip(**{"old.txt": "x"}))
    client.post(f"/imports/{old}/finalize")
    tree = batch_extract_dir(old)
    assert tree.exists()
    removing, go_on = threading.Event(), threading.Event()
    rmtree = processing.shutil.rmtree

    def slow_rmtree(path, *args, **kwargs):
        if path == tree:
            removing.set()
            go_on.wait(10)
        return rmtree(path, *args, **kwargs)

    monkeypatch.setattr(processing.shutil, "rmtree", slow_rmtree)
    deletion = threading.Thread(target=client.post, args=(f"/imports/{old}/delete",),
                                kwargs={"follow_redirects": False})
    deletion.start()
    assert removing.wait(10)
    new = _start_with_zip(_zip(**{"first.txt": "x"}))
    go_on.set()
    deletion.join(10)
    client.post(f"/imports/{new}/upload-file", files={"file": ("second.zip", _zip(**{"second.txt": "x"}))})
    assert client.post(f"/imports/{new}/finalize").status_code == 200
    assert sorted(p.name for p in batch_extract_dir(new).iterdir()) == ["first.txt", "second.txt"]


@pytest.mark.parametrize("left", ["zip", "tree"])
def test_files_left_by_a_deleted_import_do_not_join_the_next(importer, left):
    """Left by an earlier version, or by a restart in the middle of a deletion."""
    old = _start()
    assert client.post(f"/imports/{old}/delete", follow_redirects=False).status_code == 303
    if left == "zip":
        new_batch_upload(old).write_bytes(_zip(**{"old.txt": "x"}))
    else:
        batch_extract_dir(old).mkdir()
        (batch_extract_dir(old) / "old.txt").write_text("x")
    new = _start_with_zip(_zip(**{"new.txt": "x"}))
    assert client.post(f"/imports/{new}/finalize").status_code == 200
    assert [p.name for p in batch_extract_dir(new).iterdir()] == ["new.txt"]


def _short_wait(dbapi_connection, _record, _proxy):
    dbapi_connection.execute("PRAGMA busy_timeout = 50")


def _usual_wait(dbapi_connection, _record):
    dbapi_connection.execute("PRAGMA busy_timeout = 30000")


@pytest.mark.parametrize("job", ["import", "reanalyze", "resume"])
def test_a_failed_job_ends_even_when_the_database_is_locked(importer, monkeypatch, db, job):
    """Left "en cours", the import could not be deleted before a restart."""
    batch_id = _start_with_zip(_zip(**{"a.txt": "x"}))
    if job == "reanalyze":
        client.post(f"/imports/{batch_id}/finalize")
    elif job == "resume":
        db.query(ImportBatch).filter(ImportBatch.id == batch_id).update({"status": ImportStatus.error})
        db.commit()
    db.close()
    lock = sqlite3.connect(engine.url.database, isolation_level=None, check_same_thread=False)
    pauses = []

    def locked(*_args):
        lock.execute("BEGIN IMMEDIATE")
        raise ValueError("the job failed")

    def pause(seconds):
        pauses.append(seconds)
        lock.execute("ROLLBACK")

    if job == "import":
        monkeypatch.setattr(importer, "parse", locked)
    else:
        monkeypatch.setattr(processing, "_clear_items", locked)
    monkeypatch.setattr(processing.time, "sleep", pause)
    event.listen(engine, "checkout", _short_wait)
    event.listen(engine, "checkin", _usual_wait)
    try:
        client.post(f"/imports/{batch_id}/{'finalize' if job == 'import' else job}", follow_redirects=False)
    finally:
        event.remove(engine, "checkout", _short_wait)
        event.remove(engine, "checkin", _usual_wait)
        lock.close()
    assert len(pauses) == 1
    assert _status(batch_id) == "error"
    assert client.post(f"/imports/{batch_id}/delete", follow_redirects=False).status_code == 303
