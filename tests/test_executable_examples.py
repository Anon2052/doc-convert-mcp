"""Executable-example regression guard (PayAPI canary class, Dec 2026).

Directory checkers and agents copy tool-description, error-hint, and
discovery examples verbatim. A placeholder host in any of those surfaces
turns a paid call into a 422. Scan shipped copy (src + README) so no
placeholder example URL can creep back in.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLACEHOLDER_HOSTS = ("example-store.com", "example.com", "example.org", "example.net")
EXPECTED = "https://ioconnex.dev/trust"


def _shipped_text():
    files = list((ROOT / "src").rglob("*.py")) + [ROOT / "README.md"]
    return {str(p.relative_to(ROOT)): p.read_text(encoding="utf-8") for p in files if p.exists()}


def test_no_placeholder_example_hosts_in_shipped_copy():
    offenders = {
        name: [h for h in PLACEHOLDER_HOSTS if h in text] for name, text in _shipped_text().items()
    }
    offenders = {k: v for k, v in offenders.items() if v}
    assert not offenders, f"placeholder example hosts in shipped copy: {offenders}"


def test_executable_example_url_present():
    assert any(EXPECTED in text for text in _shipped_text().values())
