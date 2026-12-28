import json
from datetime import date
from pathlib import Path

import pytest
from prepare_release import ReleaseError, next_version, prepare

ON = date(2027, 2, 1)
FIXES = "### Corrigé\n\n- Un défaut."


def project(root: Path, notes: str) -> Path:
    (root / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## [Non publié]\n\n{notes}\n\n## [0.5.0](url) - 2026-12-27\n\n- Avant.\n"
    )
    (root / "pyproject.toml").write_text('[project]\nname = "x"\nversion = "0.5.0"\n')
    return root


def test_the_version_is_written_everywhere(tmp_path: Path) -> None:
    assert prepare(project(tmp_path, FIXES), None, ON) == "0.5.1"

    changelog = (tmp_path / "CHANGELOG.md").read_text()
    assert "## [Non publié]\n\n## [0.5.1](https://github.com/silamir/" in changelog
    assert "v0.5.1) - 2027-02-01\n\n### Corrigé\n\n- Un défaut.\n\n## [0.5.0]" in changelog
    assert 'version = "0.5.1"' in (tmp_path / "pyproject.toml").read_text()
    manifest = (tmp_path / ".release-please-manifest.json").read_text()
    assert json.loads(manifest) == {".": "0.5.1"}


def test_only_fixes_make_a_patch() -> None:
    assert next_version("0.5.0", FIXES) == "0.5.1"
    assert next_version("0.5.1", f"{FIXES}\n\n### Ajouté\n\n- Neuf.") == "0.6.0"
    assert next_version("0.5.1", "- Sans rubrique.") == "0.6.0"


@pytest.mark.parametrize(
    ("notes", "wanted", "message"),
    [
        ("", None, "nothing"),
        ("", "0.6.0", "nothing"),
        (FIXES, "0.5.0", "does not follow"),
        (FIXES, "v0.6", "X.Y.Z"),
    ],
)
def test_a_wrong_release_changes_nothing(
    tmp_path: Path, notes: str, wanted: str | None, message: str
) -> None:
    root = project(tmp_path, notes)
    before = {path.name: path.read_text() for path in root.iterdir()}
    with pytest.raises(ReleaseError, match=message):
        prepare(root, wanted, ON)
    assert {path.name: path.read_text() for path in root.iterdir()} == before
