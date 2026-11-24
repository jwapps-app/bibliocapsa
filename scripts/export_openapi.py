#!/usr/bin/env python3
"""Write the API's OpenAPI schema to a file (default: openapi.json).

The schema is the contract both clients are generated from:
  web   cd web && npm run gen:types     -> web/src/lib/api-types.ts
  iOS   copy openapi.json to the app repo, then Scripts/sync-openapi.sh

No server, database or Calibre library is needed: the schema comes from the
route declarations alone.

    python scripts/export_openapi.py [output-path]
"""
import json
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DEBUG", "false")

from app.main import app  # noqa: E402

out = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ROOT / "openapi.json")
out.write_text(json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n")
print(f"wrote {out} ({len(app.openapi()['paths'])} paths)")
