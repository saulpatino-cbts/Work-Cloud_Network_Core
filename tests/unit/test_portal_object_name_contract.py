"""The portal object name has two ends, in two languages (board CORE #260).

``_slugify_filename`` in ``apps/cna-api/main.py`` (Python, the api image)
CHOOSES the name an engagement's deliverable is stored under.
``PORTAL_OBJECT_NAME`` in ``apps/cna-web/lib/blob.ts`` (TypeScript, the web
image) DECIDES whether a presented name may be signed for. Before CORE #260
there was no reader at all — the name went straight into a blob name or an S3
key — so nothing made the two agree.

They have already disagreed once. ``str.isalnum`` is Unicode-aware, so a
deliverable titled "Café Ltd" slugified to ``café-ltd`` and one beginning
"_Draft" to ``_draft``; the reader refuses both. Because every portal refusal
is deliberately the same 404 with the same body, the client would have seen
"This delivery portal link is not available" on every download, and the
appliance's own trail would have recorded ``object-not-permitted`` with no
hint that the publisher had produced an unreadable name.

So this file does not restate the rule — it READS the regex out of the
TypeScript source and applies it to the Python function's real output. A
change to either end that the other does not match fails here, which is the
same technique ``test_credential_crypto.py`` uses to keep ``crypto.ts`` and
``credential_crypto.py`` byte-compatible.
"""

from __future__ import annotations

import importlib.util
import re
import sys
import types
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_API_MAIN = _REPO_ROOT / "apps" / "cna-api" / "main.py"
_BLOB_TS = _REPO_ROOT / "apps" / "cna-web" / "lib" / "blob.ts"


def _import_or_skip_reason() -> str | None:
    for dep in ("fastapi", "pydantic", "psycopg2"):
        if importlib.util.find_spec(dep) is None:
            return f"{dep} not installed in this environment"
    if not _API_MAIN.exists():
        return f"{_API_MAIN} not found"
    if not _BLOB_TS.exists():
        return f"{_BLOB_TS} not found"
    return None


_SKIP_REASON = _import_or_skip_reason()
pytestmark = pytest.mark.skipif(
    _SKIP_REASON is not None,
    reason=f"the portal object-name contract needs the API deps: {_SKIP_REASON}",
)


def _load_api_module() -> types.ModuleType:
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))
    module_name = "cna_api_main_under_test"
    if module_name in sys.modules:
        return sys.modules[module_name]
    spec = importlib.util.spec_from_file_location(module_name, _API_MAIN)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _reader_pattern() -> re.Pattern[str]:
    """The reader's rule, read out of ``lib/blob.ts`` rather than restated."""
    source = _BLOB_TS.read_text(encoding="utf-8")
    match = re.search(r"const PORTAL_OBJECT_NAME = /(.+?)/;", source)
    assert match, (
        "PORTAL_OBJECT_NAME is no longer declared in lib/blob.ts in the form this "
        "test reads. The contract still exists — update this reader, do not delete it."
    )
    # The declaration is deliberately plain: a character class, anchors and a
    # bounded quantifier, all of which mean the same thing in both flavours.
    return re.compile(match.group(1))


#: Titles an engagement can really carry. Each must slugify to a name the
#: reader accepts, or the client gets a dead download link that looks exactly
#: like a revoked one.
_TITLES = [
    "Contoso Ltd — Executive Summary",
    "Café Ltd — Interactive Assessment",
    "東京 Branch Report",
    "_Draft Summary",
    "-Draft Summary",
    "   ",
    "!!!",
    "Ünïcödé Ãccents Everywhere",
    "A" * 300,
    "Network/Topology: Review (2026)",
    "naïve café résumé",
    "Report #1 — 50% complete",
]


@pytest.mark.parametrize("title", _TITLES)
@pytest.mark.parametrize("extension", [".md", ".html"])
def test_every_name_the_publisher_chooses_is_one_the_reader_accepts(title, extension):
    api_main = _load_api_module()
    name = api_main._slugify_filename(title, extension)
    assert _reader_pattern().fullmatch(name), (
        f"_slugify_filename({title!r}) produced {name!r}, which "
        f"PORTAL_OBJECT_NAME in lib/blob.ts refuses. An appliance-mediated "
        f"portal would answer 404 for this deliverable forever."
    )


def test_the_index_name_is_accepted_too():
    # /publish writes the portal page as index.html and records that name on
    # the token row; if the reader refused it the whole portal would be dead.
    assert _reader_pattern().fullmatch("index.html")


def test_a_name_is_always_produced_even_for_an_empty_title():
    api_main = _load_api_module()
    assert api_main._slugify_filename("", ".md") == "deliverable.md"
    assert api_main._slugify_filename("___", ".md") == "deliverable.md"


def test_the_reader_still_refuses_what_it_is_there_to_refuse():
    # Guards the extraction itself: if the regex were read wrongly and became
    # permissive, every test above would pass vacuously.
    pattern = _reader_pattern()
    for hostile in ["../other", "a/b", "a\\b", "%2e%2e", "", ".hidden", "-lead", "a" * 200]:
        assert not pattern.fullmatch(hostile), f"the reader should refuse {hostile!r}"
