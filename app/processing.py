import itertools
import json
import logging
import re
import shutil
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import importers, anonymize, dedup, limits
from app.database import SessionLocal, batch_extract_dir, batch_uploads
from app.importers.utils import forget_media_paths
from app.models import ImportBatch, ImportStatus, Item, MediaFile

logger = logging.getLogger(__name__)

# Called with a platform key once an import, a re-analysis or a deletion
# has changed what that platform holds (app/scheduler.py hooks the
# InfluxDB refresh here). Never allowed to fail the import itself.
on_platform_changed: List[Callable[[str], None]] = []


# Statuses that mean a background task is (or was) working on the batch.
IN_PROGRESS = (ImportStatus.pending, ImportStatus.extracting, ImportStatus.parsing)


def claim(db: Session, batch_id: int, status: ImportStatus, first_run: bool = False) -> bool:
    """Mark a batch as taken by a job about to start, in one statement: of
    two requests arriving together, only one gets it. Every job adds its own
    items, so a second one would double each record. `first_run`: an import
    just uploaded, still pending; otherwise any batch no job works on.

    Flipped here rather than in the background task for the page too: it can
    be served before the task starts, and rendered as "done" it never polls."""
    query = db.query(ImportBatch).filter(ImportBatch.id == batch_id)
    if first_run:
        query = query.filter(ImportBatch.status == ImportStatus.pending)
    else:
        query = query.filter(ImportBatch.status.notin_(IN_PROGRESS))
    claimed = query.update({"status": status, "error_message": None}, synchronize_session=False)
    db.commit()
    return claimed == 1


def notify_platform_changed(source: Optional[str]) -> None:
    if not source:
        return
    for callback in on_platform_changed:
        try:
            callback(source)
        except Exception:
            logger.exception("Platform-changed hook failed for %s", source)


# Pauses between the tries of _mark_failed, in seconds; each try waits up to
# 30 s more for a locked database (app/database.py).
_RETRY_PAUSES = (1, 5, 15, 60)


def _mark_failed(batch_id: int, message: str) -> None:
    """Record that a job failed, trying again when the database refuses the
    write (locked, disk full). Left "en cours" with no job working on it, the
    batch could be neither deleted nor started again before a restart."""
    for pause in (*_RETRY_PAUSES, None):
        db = SessionLocal()
        try:
            batch = db.get(ImportBatch, batch_id)
            if batch:
                batch.status = ImportStatus.error
                batch.error_message = message[:2000]
                db.commit()
            return
        except Exception:
            logger.exception("Batch %s: could not record its failure", batch_id)
        finally:
            db.close()
        if pause is not None:
            time.sleep(pause)


def _extract(upload_paths: List[Path], extract_dir: Path, password: Optional[str]) -> None:
    """Extract the uploaded zips, all of them or nothing: a tree extracted in
    part would be offered for re-analysis, and end as "done" with some of the
    data missing."""
    extract_dir.mkdir(parents=True, exist_ok=True)
    try:
        # Bounded, and every member's target path checked to be inside
        # extract_dir: see app/limits.py for why not `extractall`.
        limits.extract_archive(upload_paths, extract_dir, password=password)
    except Exception:
        shutil.rmtree(extract_dir, ignore_errors=True)
        raise


def process_import(batch_id: int, upload_paths: List[Path], password: Optional[str] = None) -> None:
    """Runs in a FastAPI BackgroundTask: extract every uploaded zip into the
    SAME directory, detect the source module, parse the merged tree into
    Item/MediaFile rows, and update the batch status throughout so the UI
    can poll progress.

    Large exports (Facebook in particular) get split into several numbered
    zips that only form a complete export once extracted together -- so a
    batch is always "one or more zips extracted into one tree", never
    processed one zip at a time.

    `password` decrypts an encrypted export (Doctolib's). It lives only in
    this call: an import missing it, or given a wrong one, stops with its zips
    kept, and its page asks for the password to resume from them."""
    db = SessionLocal()
    extract_dir = batch_extract_dir(batch_id)
    keep_uploads = False
    failure = None
    try:
        batch = db.get(ImportBatch, batch_id)
        batch.status = ImportStatus.extracting
        db.commit()

        try:
            for upload_path in upload_paths:
                size = upload_path.stat().st_size if upload_path.exists() else -1
                logger.info("Extracting %s (%d bytes on disk)", upload_path.name, size)
            _extract(upload_paths, extract_dir, password)
        except limits.ArchivePasswordError as exc:
            logger.info("Batch %s: encrypted archive, %s", batch_id,
                        "wrong password" if password else "no password given")
            keep_uploads = True
            batch.status = ImportStatus.error
            batch.error_message = str(exc)
            db.commit()
            return
        except zipfile.BadZipFile:
            batch.status = ImportStatus.error
            batch.error_message = "Un des fichiers n'est pas une archive .zip valide."
            db.commit()
            return
        except limits.UploadTooLarge as exc:
            batch.status = ImportStatus.error
            batch.error_message = str(exc)
            db.commit()
            return

        top_level = sorted(p.name for p in extract_dir.iterdir())
        total_files = sum(1 for _ in extract_dir.rglob("*") if _.is_file())
        logger.info(
            "Batch %s: extraction done, %d total files on disk, top-level entries: %s",
            batch_id, total_files, top_level,
        )

        _detect_and_parse(db, batch, extract_dir)
    except Exception as exc:
        logger.exception("Import processing failed for batch %s", batch_id)
        failure = str(exc)
    finally:
        # Closed first: its transaction would hold the lock _mark_failed needs.
        db.close()
        try:
            if not keep_uploads:
                for upload_path in upload_paths:
                    upload_path.unlink(missing_ok=True)
        finally:
            # After the zips: on a full disk, they are the room it needs.
            if failure is not None:
                _mark_failed(batch_id, failure)


def reanalyze_import(batch_id: int) -> None:
    """Re-run detection+parsing against files already extracted on disk from
    a previous import, without touching the uploaded zips at all. Existing
    Item/MediaFile rows for the batch are discarded and replaced.

    For an export that took a long time to upload (large Facebook exports in
    particular), this is what makes it possible to pick up a parser fix and
    see the result without pushing everything again -- the extracted tree
    from the first upload is kept around for exactly this."""
    db = SessionLocal()
    extract_dir = batch_extract_dir(batch_id)
    previous_source = None
    try:
        batch = db.get(ImportBatch, batch_id)
        if not batch:
            return
        if not extract_dir.exists() or not any(extract_dir.iterdir()):
            batch.status = ImportStatus.error
            batch.error_message = "Aucun fichier extrait à réanalyser (relancez un import complet)."
            db.commit()
            return

        logger.info("Batch %s: reanalyzing %s (no re-upload)", batch_id, extract_dir)

        previous_source = batch.source
        _clear_items(db, batch_id)
        # Older imports of the same platform take over the items this one
        # held while it's being parsed again.
        dedup.refresh_duplicates(db, batch.source)
        batch.status = ImportStatus.parsing
        batch.error_message = None
        batch.item_count = 0
        db.commit()

        _detect_and_parse(db, batch, extract_dir)
    except Exception as exc:
        logger.exception("Reanalysis failed for batch %s", batch_id)
        db.rollback()
        _mark_failed(batch_id, str(exc))
    finally:
        try:
            _notify_previous_platform(db, batch_id, previous_source)
        finally:
            db.close()


def resume_import(batch_id: int, password: Optional[str] = None) -> None:
    """Start an interrupted import over from the zips it had received.

    Also how an encrypted import goes on once its password is given.

    process_import deletes the uploaded zips only once it ends, so an import
    cut off by a restart still has them on disk. Its extraction may be
    partial and its items half written: both are dropped first, then the
    zips go through the whole import again, as if just uploaded."""
    upload_paths = batch_uploads(batch_id)
    if not upload_paths:
        _mark_failed(batch_id, "Plus aucune archive reçue pour cet import : relancez un import complet")
        return
    db = SessionLocal()
    try:
        batch = db.get(ImportBatch, batch_id)
        if not batch:
            return
        logger.info("Batch %s: resuming from %d uploaded file(s)", batch_id, len(upload_paths))
        _clear_items(db, batch_id)
        batch.item_count = 0
        batch.error_message = None
        db.commit()
    except Exception as exc:
        logger.exception("Resuming failed for batch %s", batch_id)
        db.rollback()
        _mark_failed(batch_id, str(exc))
        return
    finally:
        db.close()
    shutil.rmtree(batch_extract_dir(batch_id), ignore_errors=True)
    process_import(batch_id, upload_paths, password=password)


INTERRUPTED_RESUME = ("L'import a été interrompu par un redémarrage de l'application. "
                      "Les archives reçues sont toujours là : vous pouvez le reprendre.")
INTERRUPTED_UPLOAD = ("L'import a été interrompu par un redémarrage de l'application pendant l'envoi de ses fichiers : "
                      "il en manque peut-être. Le reprendre n'importe que ceux déjà reçus ; pour un export complet, "
                      "supprimez-le et relancez l'import.")
INTERRUPTED_REANALYZE = ("L'analyse a été interrompue par un redémarrage de l'application. "
                         "Les fichiers extraits sont toujours là : vous pouvez la relancer.")
INTERRUPTED_LOST = ("L'import a été interrompu par un redémarrage de l'application, avant d'avoir "
                    "reçu ses fichiers : supprimez-le et relancez l'import.")


def recover_interrupted_imports() -> int:
    """Run once at startup, before any request: imports run in a background
    task of this process, so none can be running yet. A batch still marked
    pending, extracting or parsing was cut off by a restart (a redeploy, a
    crash) and would otherwise show "en cours" and poll forever, with its
    re-analysis hidden. It becomes an error saying how to pick it up again:
    resume it from its zips when they are still there, re-analyze its
    extracted files otherwise. A pending batch with zips was cut off while
    still uploading (INTERRUPTED_UPLOAD). Returns how many batches were recovered."""
    db = SessionLocal()
    try:
        batches = db.query(ImportBatch).filter(ImportBatch.status.in_(IN_PROGRESS)).all()
        for batch in batches:
            extract_dir = batch_extract_dir(batch.id)
            if batch_uploads(batch.id):
                # A pending batch never got its last request: some of its
                # files may be missing, which the message says.
                message = INTERRUPTED_UPLOAD if batch.status == ImportStatus.pending else INTERRUPTED_RESUME
            elif extract_dir.exists() and any(extract_dir.iterdir()):
                message = INTERRUPTED_REANALYZE
            else:
                message = INTERRUPTED_LOST
            logger.warning("Batch %s was left %s by a restart: marked interrupted", batch.id, batch.status.value)
            batch.status = ImportStatus.error
            batch.error_message = message
        db.commit()
        return len(batches)
    except Exception:
        # Never keep the app from starting over this.
        logger.exception("Could not recover the imports interrupted by a restart")
        db.rollback()
        return 0
    finally:
        db.close()


def _notify_previous_platform(db: Session, batch_id: int, previous_source: Optional[str]) -> None:
    """The items a re-analysis cleared belonged to `previous_source`. A
    successful parse into that same platform has refreshed it already
    (_detect_and_parse); any other ending -- unrecognized, an error, another
    platform -- must refresh it too, or its points outlive its items."""
    if not previous_source:
        return
    try:
        batch = db.get(ImportBatch, batch_id)
        if batch is None or batch.status != ImportStatus.done or batch.source != previous_source:
            notify_platform_changed(previous_source)
    except Exception:
        logger.exception("Batch %s: could not refresh %s after the re-analysis", batch_id, previous_source)


# Items written per transaction.
WRITE_CHUNK = 200


def _read_ahead(records, size: int = WRITE_CHUNK):
    """The records, read by whole groups before any of a group is handed
    out. An importer can spend a minute in one large file; asked for its next
    record in the middle of a transaction, it would keep the database locked
    for that long, and every other write (another import, a deletion) waits
    30 s then fails. Groups line up with the commits of _detect_and_parse."""
    iterator = iter(records)
    while group := list(itertools.islice(iterator, size)):
        yield from group


def _clear_items(db: Session, batch_id: int) -> None:
    """Bulk-delete: plain Query.delete() skips ORM cascades, and SQLite
    doesn't enforce foreign keys by default, so MediaFile rows are deleted
    explicitly first rather than relying on either to clean them up."""
    item_ids = select(Item.id).where(Item.batch_id == batch_id)
    db.query(MediaFile).filter(MediaFile.item_id.in_(item_ids)).delete(synchronize_session=False)
    db.query(Item).filter(Item.batch_id == batch_id).delete(synchronize_session=False)
    db.commit()


_SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


def _text(value: Any) -> Optional[str]:
    """A text column's value as the database can store it. JSON can hold half
    an emoji (a text cut in its middle by the platform): valid there, refused
    by SQLite, and one of them would end the import. A value that is no text
    (a title written as a number or an object) is kept as its JSON."""
    if value is None:
        return None
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, default=str)
    return _SURROGATE_RE.sub("\ufffd", value)


def _utc(value: Optional[datetime]) -> Optional[datetime]:
    """The column holds no zone: a time that carries one is brought to UTC
    first, or its offset would just be dropped."""
    if value is None or value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _detect_and_parse(db: Session, batch: ImportBatch, extract_dir: Path) -> None:
    importer = importers.detect(extract_dir)
    if importer is None:
        batch.status = ImportStatus.unrecognized
        batch.error_message = "Aucun module d'import ne reconnaît ce format d'export."
        db.commit()
        return

    batch.source = importer.key
    batch.status = ImportStatus.parsing
    db.commit()

    forget_media_paths()
    count = 0
    for normalized in _read_ahead(importer.parse(extract_dir)):
        item = Item(
            batch_id=batch.id,
            source=importer.key,
            category=_text(normalized.category),
            item_type=normalized.item_type,
            timestamp=_utc(normalized.timestamp),
            title=_text(normalized.title),
            content=_text(normalized.content),
            author=_text(normalized.author),
            context=_text(normalized.context),
            fields_json=_text(json.dumps(normalized.fields, ensure_ascii=False, default=str))
            if normalized.fields else None,
            raw_json=_text(json.dumps(normalized.raw, ensure_ascii=False, default=str)),
        )
        db.add(item)
        db.flush()
        for relative_path, media_type in normalized.media:
            db.add(MediaFile(
                item_id=item.id,
                relative_path=relative_path,
                media_type=media_type,
                original_name=Path(relative_path).name,
            ))
        count += 1
        if count % WRITE_CHUNK == 0:
            db.commit()
    db.commit()
    forget_media_paths()

    # Before flagging the batch done, so its items show up in the platform
    # views already deduplicated against the other imports of that platform.
    dedup.finalize_batch(db, batch.id, importer.key)

    batch.item_count = count
    batch.status = ImportStatus.done
    batch.completed_at = datetime.utcnow()
    db.commit()
    notify_platform_changed(importer.key)


def delete_batch_files(batch_id: int) -> None:
    # The zips of an import deleted before its end would otherwise stay on
    # disk, and join the next import given the same id.
    for upload_path in batch_uploads(batch_id):
        upload_path.unlink(missing_ok=True)
    anonymize.delete_artifacts(batch_id)
    # The tree last: it can take minutes, and while it is there no new import
    # is given this id (crud.create_batch).
    shutil.rmtree(batch_extract_dir(batch_id), ignore_errors=True)
