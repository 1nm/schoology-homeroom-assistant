"""Keep the photos of a learned child in a Google Photos album.

Off unless GPHOTOS_CLIENT_ID, GPHOTOS_CLIENT_SECRET and GPHOTOS_REFRESH_TOKEN are
set. What goes up is the original from the album mirror, not the downscaled or
reframed copy Slack gets. Each person has one album, created on first use, and
`.faces/gphotos.json` remembers what is already there, so a photo is uploaded once.

The only scope asked for is `photoslibrary.appendonly`: this can add to the library
and to albums it created, and can read nothing. That is also why the album id lives
in the state file -- with this scope there is no way to look an album up by name.

    python app/gphotos.py auth --client-secret-file client_secret.json   # once, on a machine with a browser
    python app/gphotos.py --data-dir ~/homeroom upload alex              # backfill everything matched so far
"""

from __future__ import annotations

import argparse
import json
import logging
import mimetypes
import os
import secrets
import urllib.parse
import webbrowser
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import requests

logger = logging.getLogger(__name__)

SCOPE = "https://www.googleapis.com/auth/photoslibrary.appendonly"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://photoslibrary.googleapis.com/v1"
BATCH = 50  # mediaItems:batchCreate takes at most 50 items
DEFAULT_ALBUM = "{person} at school"


class GooglePhotosError(RuntimeError):
    pass


@dataclass(frozen=True)
class Credentials:
    client_id: str
    client_secret: str
    refresh_token: str

    @classmethod
    def from_env(cls) -> "Credentials":
        return cls(*(os.environ.get(name, "").strip() for name in (
            "GPHOTOS_CLIENT_ID", "GPHOTOS_CLIENT_SECRET", "GPHOTOS_REFRESH_TOKEN")))

    @property
    def complete(self) -> bool:
        return bool(self.client_id and self.client_secret and self.refresh_token)


def _check(response: requests.Response, what: str) -> requests.Response:
    if response.status_code >= 400:
        raise GooglePhotosError(f"{what}: HTTP {response.status_code} {response.text[:300]}")
    return response


class Library:
    """One person's album, and the record of what has been put in it."""

    def __init__(self, data_dir: Path, credentials: Credentials,
                 album_title: str = DEFAULT_ALBUM, timeout: int = 30) -> None:
        self.data_dir = data_dir
        self.credentials = credentials
        self.album_title = album_title or DEFAULT_ALBUM
        self.timeout = timeout
        self._state_path = data_dir / ".faces" / "gphotos.json"
        self._token = ""

    # --- state -----------------------------------------------------------------

    def state(self) -> dict:
        """{"albums": {person: album_id}, "uploaded": {person: {photo_path: media_item_id}}}."""
        if self._state_path.exists():
            return json.loads(self._state_path.read_text())
        return {"albums": {}, "uploaded": {}}

    def _save(self, state: dict) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False))
        tmp.replace(self._state_path)

    # --- API -------------------------------------------------------------------

    def _headers(self) -> dict:
        if not self._token:
            c = self.credentials
            payload = _check(requests.post(TOKEN_URL, data={
                "client_id": c.client_id, "client_secret": c.client_secret,
                "refresh_token": c.refresh_token, "grant_type": "refresh_token",
            }, timeout=self.timeout), "Google refused the refresh token").json()
            self._token = payload["access_token"]
        return {"Authorization": f"Bearer {self._token}"}

    def _create_album(self, person: str) -> str:
        title = self.album_title.format(person=person.title())
        album = _check(requests.post(
            f"{API}/albums", headers=self._headers(), json={"album": {"title": title}},
            timeout=self.timeout), "Could not create the album").json()
        logger.info("Google Photos: created album %r", title)
        return album["id"]

    def _upload_bytes(self, path: Path) -> str:
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        with path.open("rb") as handle:
            return _check(requests.post(
                f"{API}/uploads", data=handle, timeout=self.timeout * 4,
                headers={**self._headers(), "Content-Type": "application/octet-stream",
                         "X-Goog-Upload-Content-Type": mime, "X-Goog-Upload-Protocol": "raw"},
            ), f"Could not upload {path.name}").text

    def _add(self, album_id: str, items: list[tuple[str, Path, str]]) -> requests.Response:
        return requests.post(f"{API}/mediaItems:batchCreate", headers=self._headers(), json={
            "albumId": album_id,
            "newMediaItems": [
                {"description": rel, "simpleMediaItem": {"uploadToken": token, "fileName": path.name}}
                for rel, path, token in items
            ],
        }, timeout=self.timeout * 2)

    # --- the one thing callers do ----------------------------------------------

    def upload(self, person: str, photo_paths: list[str]) -> int:
        """Put the photos (paths relative to the data dir) in the person's album,
        skipping the ones already there. Returns how many were added. Progress is
        saved per batch, so a failure part-way leaves nothing to be uploaded twice."""
        state = self.state()
        done = state["uploaded"].setdefault(person, {})
        todo = [p for p in dict.fromkeys(photo_paths)
                if p not in done and (self.data_dir / p).is_file()]
        if not todo:
            return 0
        added = 0
        for start in range(0, len(todo), BATCH):
            items = [(rel, self.data_dir / rel, self._upload_bytes(self.data_dir / rel))
                     for rel in todo[start:start + BATCH]]
            album_id = state["albums"].get(person)
            response = self._add(album_id, items) if album_id else None
            if response is None or response.status_code in (400, 403, 404):
                # No album yet, or the one on record was deleted in Google Photos.
                # Keep the new album only if it is what made the request work, so a
                # request that fails for another reason does not leave an album a run.
                fresh = self._create_album(person)
                response = self._add(fresh, items)
                if response.status_code < 400 or not album_id:
                    state["albums"][person] = fresh
                    self._save(state)
            results = _check(response, "Could not add the photos to the album").json()
            for (rel, _, _), result in zip(items, results.get("newMediaItemResults", [])):
                item = result.get("mediaItem")
                if item and item.get("id"):
                    done[rel] = item["id"]
                    added += 1
                else:
                    logger.warning("Google Photos did not take %s: %s", rel,
                                   result.get("status", {}).get("message", "no reason given"))
            self._save(state)
        logger.info("Google Photos: %d photo(s) of %s added", added, person)
        return added


def upload_matches(settings, person: str, photo_paths: list[str]) -> int:
    """Called by the sync after a face match. Like Slack, never fatal: the photos
    stay in the mirror and the next `upload` backfill picks up what was missed."""
    credentials = Credentials(settings.gphotos_client_id, settings.gphotos_client_secret,
                              settings.gphotos_refresh_token)
    if not credentials.complete:
        return 0
    try:
        return Library(settings.data_dir, credentials, settings.gphotos_album,
                       settings.http_timeout).upload(person, photo_paths)
    except Exception:  # noqa: BLE001 - see the docstring
        logger.exception("Could not upload the photos to Google Photos")
        return 0


# --- one-time sign-in -----------------------------------------------------------

def authorize(client_id: str, client_secret: str, open_browser: bool = True) -> str:
    """The installed-app flow: Google redirects the browser to a port on this
    machine with a code, which is exchanged for a refresh token."""
    received: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - the name http.server looks for
            received.update(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"Done. You can close this tab and go back to the terminal.")

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    redirect = f"http://127.0.0.1:{server.server_port}"
    nonce = secrets.token_urlsafe(16)
    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id, "redirect_uri": redirect, "response_type": "code",
        "scope": SCOPE, "state": nonce,
        # Both are needed for Google to hand out a refresh token every time.
        "access_type": "offline", "prompt": "consent",
    })
    print(f"Open this in a browser and allow access:\n\n{url}\n")
    if open_browser:
        webbrowser.open(url)
    while "code" not in received and "error" not in received:
        server.handle_request()
    server.server_close()
    if "error" in received:
        raise GooglePhotosError(f"Google did not grant access: {received['error']}")
    if received.get("state") != nonce:
        raise GooglePhotosError("The reply did not come from the request this run started")
    payload = _check(requests.post(TOKEN_URL, data={
        "client_id": client_id, "client_secret": client_secret, "code": received["code"],
        "redirect_uri": redirect, "grant_type": "authorization_code",
    }, timeout=30), "Could not exchange the code").json()
    if "refresh_token" not in payload:
        raise GooglePhotosError("Google returned no refresh token")
    return payload["refresh_token"]


def _read_client_secret(path: str) -> tuple[str, str]:
    data = json.loads(Path(path).expanduser().read_text())
    client = data.get("installed") or data.get("web") or data
    return client["client_id"], client["client_secret"]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data-dir", default=".")
    sub = parser.add_subparsers(dest="command", required=True)
    auth = sub.add_parser("auth", help="sign in once and print the lines for .env")
    auth.add_argument("--client-secret-file",
                      help="the JSON downloaded from Google Cloud for a Desktop OAuth client")
    auth.add_argument("--no-browser", action="store_true", help="only print the URL")
    upload = sub.add_parser("upload", help="upload every recorded match of a person not yet uploaded")
    upload.add_argument("person")
    upload.add_argument("--threshold", type=float, default=None)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    from dotenv import find_dotenv, load_dotenv
    load_dotenv(find_dotenv(usecwd=True))

    if args.command == "auth":
        if args.client_secret_file:
            client_id, client_secret = _read_client_secret(args.client_secret_file)
        else:
            env = Credentials.from_env()
            client_id, client_secret = env.client_id, env.client_secret
        if not client_id or not client_secret:
            parser.error("pass --client-secret-file, or set GPHOTOS_CLIENT_ID and GPHOTOS_CLIENT_SECRET")
        token = authorize(client_id, client_secret, not args.no_browser)
        print("\nAdd these to .env on the machine that runs the sync:\n")
        print(f"GPHOTOS_CLIENT_ID={client_id}")
        print(f"GPHOTOS_CLIENT_SECRET={client_secret}")
        print(f"GPHOTOS_REFRESH_TOKEN={token}")
    elif args.command == "upload":
        import faces  # heavy (numpy, the detector), and `auth` must run without it

        credentials = Credentials.from_env()
        if not credentials.complete:
            parser.error("GPHOTOS_CLIENT_ID, GPHOTOS_CLIENT_SECRET and GPHOTOS_REFRESH_TOKEN must be set")
        data_dir = Path(args.data_dir).expanduser().resolve()
        threshold = args.threshold if args.threshold is not None else float(
            os.environ.get("FACE_THRESHOLD") or faces.DEFAULT_THRESHOLD)
        found = faces.FaceIndex(data_dir).photos_of(args.person, threshold)
        library = Library(data_dir, credentials, os.environ.get("GPHOTOS_ALBUM", ""))
        added = library.upload(args.person, [m.path for m in found])
        print(json.dumps({"person": args.person, "matches": len(found), "added": added}))


if __name__ == "__main__":
    main()
