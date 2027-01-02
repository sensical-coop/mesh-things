"""scripts/release-version.sh decides which version a release of the API publishes."""
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "release-version.sh"


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    path = tmp_path_factory.mktemp("release")
    _git(path, "init", "--quiet")
    _git(path, "remote", "add", "origin", str(path))
    _git(path, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "--quiet", "--allow-empty", "-m", "t")
    return path


def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout.strip()


def _check(repo, version, commit="another"):
    (repo / "VERSION").write_text(f"{version}\n")
    return subprocess.run([SCRIPT], cwd=repo, capture_output=True, text=True, env={**os.environ, "GITHUB_SHA": commit})


def test_a_release_is_higher_than_the_last_one(repo):
    # The package's own tags are not releases of the API.
    _git(repo, "tag", "mesh-things-v9.0.0")
    assert _check(repo, "1.0.0").stdout == "1.0.0\n"

    for tag in ("v1.9.0", "v1.10.0"):
        _git(repo, "tag", tag)
    for version, accepted in {"1.10.1": True, "2.0.0": True, "1.9.1": False, "1.10.0": False}.items():
        assert (_check(repo, version).returncode == 0) is accepted, version

    # Deploying the last release again is fine; an older one is not.
    sha = _git(repo, "rev-parse", "HEAD")
    assert _check(repo, "1.10.0", sha).returncode == 0
    assert _check(repo, "1.9.0", sha).returncode == 1


@pytest.mark.parametrize("version", ["", "2.0", "v2.0.0", "2.0.0-rc.1", "02.0.0"])
def test_a_version_is_three_plain_numbers(repo, version):
    assert _check(repo, version).returncode == 1
