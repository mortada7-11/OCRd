"""The local storage driver against the backend contract, and the workspace object layout."""

import io

import pytest
from storage_contract import KEY, BrokenStream, StorageBackendContract

from ocrd_v2.errors import ConfigurationError
from ocrd_v2.storage import LocalStorage, artifact_key, quarantine_key, source_key


class TestLocalStorage(StorageBackendContract):
    @pytest.fixture
    def storage(self, tmp_path):
        return LocalStorage(tmp_path / "storage")


def test_local_objects_survive_reopening_the_directory(tmp_path):
    LocalStorage(tmp_path / "storage").put(KEY, io.BytesIO(b"scan"))

    with LocalStorage(tmp_path / "storage").get(KEY) as stream:
        assert stream.read() == b"scan"


def test_a_failed_local_put_leaves_no_partial_file(tmp_path):
    with pytest.raises(ConnectionError):
        LocalStorage(tmp_path).put(KEY, BrokenStream())

    assert [path for path in tmp_path.rglob("*") if path.is_file()] == []


def test_a_storage_directory_that_cannot_be_created_is_a_configuration_error(tmp_path):
    (tmp_path / "file").write_bytes(b"")

    with pytest.raises(ConfigurationError, match="OCRD_STORAGE_DIR"):
        LocalStorage(tmp_path / "file")


def test_the_object_layout_separates_quarantine_sources_and_artifacts_by_kind():
    assert quarantine_key("upl_1") == "quarantine/uploads/upl_1"
    assert source_key("src_1") == "documents/source/src_1"
    assert artifact_key("markdown", "art_1") == "artifacts/markdown/art_1"
    assert artifact_key("pdf_searchable", "art_2") == "artifacts/pdf_searchable/art_2"
