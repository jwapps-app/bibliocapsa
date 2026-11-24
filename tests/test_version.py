"""One release number: web/package.json sets it, the backend must agree."""
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_backend_version_matches_package_json(client):
    from app.version import __version__
    assert __version__ == json.loads((ROOT / "web" / "package.json").read_text())["version"], \
        "bump app/version.py together with web/package.json"
    assert client.get("/api/health").json()["version"] == __version__
