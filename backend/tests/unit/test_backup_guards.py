"""Operational credentials and restore archives fail closed."""

import io
import tarfile
from unittest.mock import patch

import pytest

from app.ops.backup import BackupError, client_from_environment, private_directory, unpack


@pytest.mark.parametrize(
    "uri",
    [
        "mongodb://db.university.edu/?tls=true",
        "mongodb://operator:private@db.university.edu/?tls=false",
        "mongodb://operator:private@db.university.edu/?tls=true&tlsAllowInvalidCertificates=true",
    ],
)
def test_production_backup_connection_rejects_insecure_uri(monkeypatch, uri):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("BACKUP_MONGO_URI", uri)
    monkeypatch.delenv("BACKUP_MONGO_URI_FILE", raising=False)
    with pytest.raises(BackupError, match="verified TLS"):
        client_from_environment()


async def test_production_backup_connection_reads_uri_file_without_app_secrets(
    monkeypatch, tmp_path
):
    path = tmp_path / "mongo-uri"
    path.write_text("mongodb://operator:private@db.university.edu/?tls=true")
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("BACKUP_MONGO_URI_FILE", str(path))
    monkeypatch.delenv("BACKUP_MONGO_URI", raising=False)
    client = client_from_environment()
    await client.close()
    monkeypatch.setenv("BACKUP_MONGO_URI", "mongodb://other")
    with pytest.raises(BackupError, match="not both"):
        client_from_environment()


def test_backup_directory_permissions_are_not_relaxed(tmp_path):
    directory = tmp_path / "storage"
    directory.mkdir(mode=0o755)
    with pytest.raises(BackupError, match="private"):
        private_directory(directory)
    assert directory.stat().st_mode & 0o777 == 0o755


def test_restore_rejects_tar_path_traversal_before_writing_files(tmp_path):
    clear = tmp_path / "snapshot.tar.gz"
    with tarfile.open(clear, "w:gz") as tar:
        info = tarfile.TarInfo("../outside")
        info.size = 4
        tar.addfile(info, io.BytesIO(b"evil"))
    with patch("app.ops.backup.run"):
        with pytest.raises(BackupError, match="Unsafe archive"):
            unpack("ignored", "ignored", "ignored", tmp_path, 5)
    assert not (tmp_path.parent / "outside").exists()
