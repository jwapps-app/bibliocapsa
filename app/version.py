"""The release version. `web/package.json` is where a release is numbered; this
constant must match it, and tests/test_version.py fails the build when it
doesn't (the backend image contains only `app/`, so it cannot read that file
at runtime)."""

__version__ = "1.24.1"
