"""The anonymizer on files too big to hold in memory: a JSON Lines file
(Discord's Activity events, gigabytes of them) is rewritten line by line and
cut to a sample, any other .json or .csv over the size limit is left empty with
a warning, and a job a restart cut off no longer shows "en cours" forever."""
import json
import os
import sys
import zipfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import anonymize  # noqa: E402
from app.database import anonymized_artifact  # noqa: E402


def _zip_text(dest, name):
    with zipfile.ZipFile(dest) as zf:
        return zf.read(name).decode("utf-8")


def test_json_lines_are_rewritten_line_by_line_and_cut_to_a_sample(tmp_path, monkeypatch):
    monkeypatch.setattr(anonymize, "MAX_JSON_LINES", 3)
    monkeypatch.setattr(anonymize, "MAX_JSON_LINES_PER_EVENT_TYPE", 2)
    root = tmp_path / "export"
    events = root / "Activité" / "analytics"
    events.mkdir(parents=True)
    # Nine of a common event, then a rare one: past the first lines, only an
    # event type not seen enough yet still gets in.
    lines = [
        json.dumps({"event_type": event_type, "username": "Le Vrai Pseudo", "timestamp": "2025-03-01T10:00:00Z"})
        for event_type in ["app_opened"] * 9 + ["join_voice_channel"]
    ]
    (events / "events-2025-00000-of-00001.json").write_text("\n".join(lines) + "\n", encoding="utf-8")

    dest = tmp_path / "out.zip"
    failures = anonymize.anonymize_export(root, dest)

    out = _zip_text(dest, "Activité/analytics/events-2025-00000-of-00001.json").splitlines()
    assert len(out) == 4
    records = [json.loads(line) for line in out]
    assert all("Le Vrai Pseudo" not in line for line in out)
    # Keys are kept, so the copy still has the export's shape.
    assert all(set(r) == {"event_type", "username", "timestamp"} for r in records)
    assert failures == ["Activité/analytics/events-2025-00000-of-00001.json: 4 lignes gardées sur 10"]


def test_a_regular_json_document_is_not_mistaken_for_json_lines(tmp_path):
    root = tmp_path / "export"
    root.mkdir()
    (root / "user.json").write_text(json.dumps({"username": "Le Vrai Pseudo", "id": "123"}, indent=2), encoding="utf-8")
    (root / "one_line.json").write_text(json.dumps({"username": "Le Vrai Pseudo"}), encoding="utf-8")

    dest = tmp_path / "out.zip"
    assert anonymize.anonymize_export(root, dest) == []

    for name in ("user.json", "one_line.json"):
        data = json.loads(_zip_text(dest, name))
        assert "username" in data and data["username"] != "Le Vrai Pseudo"


def test_a_minified_document_longer_than_a_line_is_not_read_as_json_lines(tmp_path, monkeypatch):
    monkeypatch.setattr(anonymize, "_MAX_JSON_LINE_BYTES", 64)
    path = tmp_path / "big.json"
    path.write_text(json.dumps({"messages": ["x" * 200]}) + "\n" + json.dumps({"a": 1}) + "\n", encoding="utf-8")
    assert anonymize._is_json_lines(path) is False


@pytest.mark.parametrize("name", ["huge.json", "huge.csv"])
def test_a_file_over_the_memory_limit_is_left_empty_with_a_warning(tmp_path, monkeypatch, name):
    monkeypatch.setattr(anonymize, "MAX_IN_MEMORY_FILE_BYTES", 100)
    root = tmp_path / "export"
    root.mkdir()
    (root / name).write_text(
        json.dumps({"rows": ["Le Vrai Pseudo"] * 50}, indent=2) if name.endswith(".json")
        else "name\n" + "Le Vrai Pseudo\n" * 50,
        encoding="utf-8",
    )

    dest = tmp_path / "out.zip"
    failures = anonymize.anonymize_export(root, dest)

    assert _zip_text(dest, name) == ""
    assert len(failures) == 1 and failures[0].startswith(f"{name}: ") and "laissé vide" in failures[0]


def test_an_anonymization_cut_off_by_a_restart_becomes_an_error(tmp_path):
    batch_id = 987654
    anonymized_artifact(batch_id, ".building").touch()
    anonymized_artifact(batch_id, ".zip.tmp").write_bytes(b"partial")
    assert anonymize.get_state(batch_id) == "building"

    assert anonymize.recover_interrupted_jobs() >= 1

    assert anonymize.get_state(batch_id) == "error"
    assert "redémarrage" in anonymize.get_error_detail(batch_id)
    assert not anonymized_artifact(batch_id, ".zip.tmp").exists()
    anonymize.delete_artifacts(batch_id)
