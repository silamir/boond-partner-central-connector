"""Prepare a release in a branch: changelog, version, manifest and lock file.

Usage, from an up-to-date ``main``::

    uv run python scripts/prepare_release.py           # version deduced from the changelog
    uv run python scripts/prepare_release.py 1.0.0     # version chosen

It creates the branch ``release/X.Y.Z`` with one commit, and pushes nothing. A person opens
the pull request (the organization forbids GitHub Actions to open one), then creates the
GitHub release, which publishes the package on PyPI (``.github/workflows/publish.yml``).

Without a version: a « Non publié » section with only fixes gives a patch, anything else a
minor version.
"""

import json
import re
import subprocess
import sys
from datetime import UTC, date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RELEASES = "https://github.com/silamir/boond-partner-central-connector/releases/tag"
UNRELEASED = "## [Non publié]\n"
PATCH_SECTIONS = {"Corrigé", "Sécurité"}
_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_PROJECT_VERSION = re.compile(r'^version = "([^"]+)"$', re.MULTILINE)


class ReleaseError(ValueError):
    """The release cannot be prepared; the message says why."""


def parts(version: str) -> tuple[int, int, int]:
    found = _VERSION.fullmatch(version)
    if found is None:
        raise ReleaseError(f"version X.Y.Z expected: {version!r}")
    major, minor, patch = map(int, found.groups())
    return major, minor, patch


def unreleased(changelog: str) -> str:
    """Text of the « Non publié » section."""
    _, found, rest = changelog.partition(UNRELEASED)
    notes = re.split(r"^## ", rest, maxsplit=1, flags=re.MULTILINE)[0].strip()
    if not found or not notes:
        raise ReleaseError("CHANGELOG.md: nothing in the « Non publié » section")
    return notes


def next_version(current: str, notes: str) -> str:
    major, minor, patch = parts(current)
    sections = set(re.findall(r"^### (.+)$", notes, re.MULTILINE))
    if sections and sections <= PATCH_SECTIONS:
        return f"{major}.{minor}.{patch + 1}"
    return f"{major}.{minor + 1}.0"


def released(changelog: str, version: str, on: date) -> str:
    """The changelog with its « Non publié » section released as ``version``."""
    heading = f"## [{version}]({RELEASES}/v{version}) - {on.isoformat()}\n"
    return changelog.replace(UNRELEASED, f"{UNRELEASED}\n{heading}", 1)


def prepare(root: Path, wanted: str | None, on: date) -> str:
    """Write the new version in the files of ``root``; return it."""
    changelog, project = root / "CHANGELOG.md", root / "pyproject.toml"
    text, settings = changelog.read_text(), project.read_text()
    found = _PROJECT_VERSION.search(settings)
    if found is None:
        raise ReleaseError("pyproject.toml: no version")
    current = found.group(1)
    version = wanted or next_version(current, unreleased(text))
    unreleased(text)
    if parts(version) <= parts(current):
        raise ReleaseError(f"{version} does not follow {current}")
    changelog.write_text(released(text, version, on))
    project.write_text(_PROJECT_VERSION.sub(f'version = "{version}"', settings, count=1))
    manifest = json.dumps({".": version}, indent=2)
    (root / ".release-please-manifest.json").write_text(f"{manifest}\n")
    return version


def _run(*command: str) -> str:
    done = subprocess.run(  # noqa: S603 (fixed commands, no shell)
        command, cwd=ROOT, check=True, capture_output=True, text=True
    )
    return done.stdout


def main(arguments: list[str]) -> None:
    if len(arguments) > 1:
        sys.exit(__doc__)
    if _run("git", "status", "--porcelain", "--untracked-files=no"):
        sys.exit("Commit or stash your changes first.")
    try:
        version = prepare(ROOT, arguments[0] if arguments else None, datetime.now(UTC).date())
    except ReleaseError as error:
        sys.exit(str(error))
    _run("uv", "lock")
    branch = f"release/{version}"
    _run("git", "switch", "-c", branch)
    _run("git", "commit", "-am", f"chore: release {version}")
    print(
        f"Branch {branch} is ready. Next:\n"
        f"  git push -u origin {branch}\n"
        f'  gh pr create --title "chore: release {version}" --fill\n'
        "Once it is merged, publish the release (and the package on PyPI):\n"
        f"  gh release create v{version} --target main --title v{version} --generate-notes"
    )


if __name__ == "__main__":
    main(sys.argv[1:])
