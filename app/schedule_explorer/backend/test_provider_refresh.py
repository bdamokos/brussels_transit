"""Offline tests for provider discovery after datasets change on disk."""

import json
import shutil
from unittest.mock import Mock
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from . import main

PROVIDER_ID = "mdb-1859"


@pytest.fixture
def provider_catalog(tmp_path, monkeypatch, synthetic_feed):
    metadata_file = tmp_path / "datasets_metadata.json"
    records = {}

    def add_dataset(dataset_id, provider_id=PROVIDER_ID):
        path = tmp_path / f"{provider_id}_Test_Transit" / dataset_id
        path.mkdir(parents=True)
        for name in ("stops", "routes", "trips", "stop_times", "calendar_dates"):
            (path / f"{name}.txt").touch()
        records[dataset_id] = {
            "provider_id": provider_id,
            "provider_name": "Test Transit",
            "dataset_id": dataset_id,
            "download_path": str(path),
            "download_date": "2026-01-01",
            "file_hash": "test",
            "source_url": "https://example.test/feed.zip",
        }
        metadata_file.write_text(json.dumps(records))
        return path

    monkeypatch.setattr(main, "DOWNLOAD_DIR", tmp_path)
    monkeypatch.setattr(main, "available_providers", [])
    monkeypatch.setattr(main, "providers_metadata_version", None)
    monkeypatch.setattr(main, "feed", None)
    monkeypatch.setattr(main, "current_provider", None)
    db = Mock(spec=main.MobilityAPI, datasets={})
    load = Mock(return_value=synthetic_feed)
    monkeypatch.setattr(main, "db", db)
    monkeypatch.setattr(main, "load_feed", load)
    # Do not enter the lifespan, which would replace the mocked API client.
    client = TestClient(main.app)
    yield client, db, load, add_dataset
    client.close()


@pytest.mark.parametrize("other_worker", [False, True])
@pytest.mark.parametrize("already_loaded", [False, True])
def test_provider_selection_after_download(provider_catalog, other_worker, already_loaded):
    client, db, load, add_dataset = provider_catalog
    old_path = add_dataset("2025-feed")
    main.refresh_available_providers()
    old_catalog = main.available_providers
    old_version = main.providers_metadata_version
    if already_loaded:
        assert client.post(f"/provider/{PROVIDER_ID}").status_code == 200
        load.assert_called_once_with(str(old_path))
        load.reset_mock()

    def download(provider_id, download_dir):
        assert provider_id == PROVIDER_ID
        new_path = add_dataset("2026-feed-replacement")
        shutil.rmtree(old_path)
        return new_path

    db.download_latest_dataset.side_effect = download
    assert client.post(f"/api/download/{PROVIDER_ID}").status_code == 200
    assert main.available_providers[0].latest_dataset.id == "2026-feed-replacement"
    if other_worker:
        # A separate worker starts this request with its own cached catalog.
        main.available_providers = old_catalog
        main.providers_metadata_version = old_version

    alias = old_catalog[0].id if other_worker else PROVIDER_ID
    assert client.post(f"/provider/{alias}").status_code == 200
    load.assert_called_once_with(str(old_path.with_name("2026-feed-replacement")))
    response = client.get(
        f"/api/{PROVIDER_ID}/stations/search", params={"query": "Origin"}
    )
    assert response.status_code == 200
    assert response.json()[0]["id"] == "origin"
    assert load.call_count == 1


@pytest.mark.parametrize(
    ("route", "operation"),
    [
        (f"/api/datasets/{PROVIDER_ID}/feed", "delete_dataset"),
        (f"/api/datasets/{PROVIDER_ID}", "delete_provider_datasets"),
        ("/api/datasets", "delete_all_datasets"),
    ],
)
def test_dataset_deletion_refreshes_discovery(provider_catalog, route, operation):
    client, db, load, add_dataset = provider_catalog
    path = add_dataset("feed")
    assert client.post(f"/provider/{PROVIDER_ID}").status_code == 200

    def delete(*args):
        shutil.rmtree(path)
        return True

    getattr(db, operation).side_effect = delete
    assert client.delete(route).status_code == 200
    assert main.available_providers == []
    assert client.post(f"/provider/{PROVIDER_ID}").status_code == 404
    assert load.call_count == 1


def test_provider_lookup_miss_rescans_other_providers(provider_catalog):
    client, _, load, add_dataset = provider_catalog
    add_dataset("first-feed")
    second_provider = "mdb-2020"
    path = add_dataset("second-feed", second_provider)
    hidden = path.rename(path.with_name("pending"))
    main.refresh_available_providers()
    assert len(main.available_providers) == 1

    hidden.rename(path)
    assert client.post(f"/provider/{second_provider}").status_code == 200
    load.assert_called_once_with(str(path))


def test_deleted_dataset_is_not_reused_by_download(provider_catalog):
    client, db, _, add_dataset = provider_catalog
    path = add_dataset("feed")
    shutil.rmtree(path)
    db.datasets["feed"] = SimpleNamespace(download_path=path)

    def download(*args):
        assert db.datasets == {}
        return add_dataset("feed")

    db.download_latest_dataset.side_effect = download
    assert client.post(f"/api/download/{PROVIDER_ID}").status_code == 200
    assert client.post(f"/provider/{PROVIDER_ID}").status_code == 200
