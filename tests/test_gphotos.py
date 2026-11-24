"""Google Photos is a copy of the matches: off by default, each photo once, never fatal."""

import json
from dataclasses import replace

import pytest

import gphotos
import main
from faces import Match

CREDS = gphotos.Credentials("id", "secret", "refresh")


class FakeResponse:
    def __init__(self, payload=None, status=200, text=""):
        self.payload, self.status_code = payload or {}, status
        self.text = text or json.dumps(self.payload)

    def json(self):
        return self.payload


class FakeGoogle:
    """Answers the four endpoints; `missing_albums` are ids Google no longer has."""

    def __init__(self):
        self.calls, self.albums, self.missing_albums, self.reject = [], [], set(), set()

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if url == gphotos.TOKEN_URL:
            return FakeResponse({"access_token": "access"})
        if url.endswith("/albums"):
            self.albums.append(kwargs["json"]["album"]["title"])
            return FakeResponse({"id": f"album-{len(self.albums)}"})
        if url.endswith("/uploads"):
            return FakeResponse(text=f"token:{kwargs['data'].read().decode()}")
        if url.endswith("mediaItems:batchCreate"):
            body = kwargs["json"]
            if body["albumId"] in self.missing_albums:
                return FakeResponse({"error": "gone"}, status=400)
            return FakeResponse({"newMediaItemResults": [
                {"status": {"message": "Failed"}} if item["description"] in self.reject
                else {"status": {"message": "Success"}, "mediaItem": {"id": "m-" + item["description"]}}
                for item in body["newMediaItems"]
            ]})
        raise AssertionError(url)

    def count(self, suffix):
        return sum(1 for url, _ in self.calls if url.endswith(suffix))


@pytest.fixture
def google(monkeypatch):
    fake = FakeGoogle()
    monkeypatch.setattr(gphotos.requests, "post", fake.post)
    return fake


@pytest.fixture
def photos(tmp_path):
    album = tmp_path / "materials" / "Photos" / "Week 4"
    album.mkdir(parents=True)
    paths = []
    for name in ("a.jpg", "b.jpg", "c.jpg"):
        (album / name).write_bytes(name.encode())
        paths.append(f"materials/Photos/Week 4/{name}")
    return paths


def test_uploads_the_originals_into_one_album(tmp_path, google, photos):
    library = gphotos.Library(tmp_path, CREDS)
    assert library.upload("kid", photos) == 3
    assert google.albums == ["Kid at school"]
    create = next(k["json"] for u, k in google.calls if u.endswith("batchCreate"))
    assert create["albumId"] == "album-1"
    assert [i["simpleMediaItem"] for i in create["newMediaItems"]] == [
        {"uploadToken": "token:a.jpg", "fileName": "a.jpg"},
        {"uploadToken": "token:b.jpg", "fileName": "b.jpg"},
        {"uploadToken": "token:c.jpg", "fileName": "c.jpg"},
    ]
    assert library.state()["uploaded"]["kid"][photos[0]] == f"m-{photos[0]}"


def test_a_photo_goes_up_once(tmp_path, google, photos):
    gphotos.Library(tmp_path, CREDS).upload("kid", photos[:2])
    assert gphotos.Library(tmp_path, CREDS).upload("kid", photos) == 1
    assert google.albums == ["Kid at school"]          # the album is reused
    assert google.count("/uploads") == 3
    assert gphotos.Library(tmp_path, CREDS).upload("kid", photos) == 0


def test_a_refused_photo_is_tried_again_next_time(tmp_path, google, photos):
    google.reject = {photos[1]}
    library = gphotos.Library(tmp_path, CREDS)
    assert library.upload("kid", photos) == 2
    google.reject = set()
    assert library.upload("kid", photos) == 1


def test_a_deleted_album_is_replaced(tmp_path, google, photos):
    library = gphotos.Library(tmp_path, CREDS)
    library.upload("kid", photos[:1])
    google.missing_albums = {"album-1"}
    assert library.upload("kid", photos) == 2
    assert library.state()["albums"]["kid"] == "album-2"


def test_a_failing_request_does_not_leave_the_new_album_on_record(tmp_path, google, photos):
    library = gphotos.Library(tmp_path, CREDS)
    library.upload("kid", photos[:1])
    google.missing_albums = {"album-1", "album-2"}
    with pytest.raises(gphotos.GooglePhotosError):
        library.upload("kid", photos)
    assert library.state()["albums"]["kid"] == "album-1"


def test_missing_files_and_custom_titles(tmp_path, google, photos):
    library = gphotos.Library(tmp_path, CREDS, "KIST — {person}")
    assert library.upload("kid", photos[:1] + ["materials/Photos/Week 4/gone.jpg"]) == 1
    assert google.albums == ["KIST — Kid"]


def test_off_without_credentials(settings, google, photos):
    assert gphotos.upload_matches(settings, "kid", photos) == 0
    assert google.calls == []


def test_a_failure_never_stops_the_sync(settings, monkeypatch, photos):
    on = replace(settings, gphotos_client_id="id", gphotos_client_secret="s",
                 gphotos_refresh_token="r")
    monkeypatch.setattr(gphotos.requests, "post",
                        lambda url, **k: FakeResponse({"error": "invalid_grant"}, status=400))
    assert gphotos.upload_matches(on, "kid", photos) == 0


def test_settings_read_the_credentials(monkeypatch, settings):
    import config
    monkeypatch.setenv("GPHOTOS_CLIENT_ID", "id")
    monkeypatch.setenv("GPHOTOS_ALBUM", "{person}")
    loaded = config.Settings.load()
    assert (loaded.gphotos_client_id, loaded.gphotos_album) == ("id", "{person}")
    assert settings.gphotos_refresh_token == ""


def test_client_secret_file(tmp_path):
    path = tmp_path / "client.json"
    path.write_text(json.dumps({"installed": {"client_id": "i", "client_secret": "s"}}))
    assert gphotos._read_client_secret(str(path)) == ("i", "s")
