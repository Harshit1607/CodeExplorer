"""
Which source files stay out of the search index: tests, generated files and vendored copies.

Tests and generated files are what the shared path classifier (path_classifier.py) says they
are; this module only adds what indexing also leaves out: vendored dependencies and a few
generated-code conventions the classifier keeps as product code (Django migrations, `-min.js`
and `.chunk.js` bundles), and Django's `tests.py` app modules. Paths are repository-relative with forward slashes.
"""
import re
from typing import Optional

from app.services.path_classifier import GENERATED, TEST, classify_path

_GENERATED_EXTRA_RE = re.compile(r"(^|/)migrations/|-min\.js$|\.chunk\.js$")
_TEST_EXTRA_RE = re.compile(r"(^|/)tests\.py$")

_VENDORED_DIR_RE = re.compile(
    r"(^|/)(vendor|vendors|vendored|third_party|third-party|thirdparty|3rdparty|node_modules"
    r"|bower_components|site-packages)/")


def is_vendored_path(path: str) -> bool:
    return bool(_VENDORED_DIR_RE.search(path))


def non_primary_reason(path: str) -> Optional[str]:
    """'vendored' | 'generated' | 'test' when the file is left out of the index, else None."""
    if is_vendored_path(path):
        return "vendored"
    category = classify_path(path)
    if category == GENERATED or _GENERATED_EXTRA_RE.search(path):
        return "generated"
    if category == TEST or _TEST_EXTRA_RE.search(path):
        return "test"
    return None
