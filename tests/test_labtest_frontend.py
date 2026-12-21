import hashlib
import io
import subprocess
import tarfile

import pytest

from mcp_qemu_lab.labtest.frontend import (FrontendError, build_bundle, dir_tar, parse_params, resolve_artifact,
                                           validate_path, write_reports)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "proj"
    (root / "dist" / "sub").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "dist" / "app-1.0.tar.gz").write_bytes(b"\x1f\x8b binary")
    (root / "dist" / "sub" / "run.sh").write_text("#!/bin/sh\necho hi\n")
    (root / "dist" / "sub" / "run.sh").chmod(0o755)
    (root / "dist" / "link").symlink_to("sub/run.sh")
    (tmp_path / "secret").write_text("x")
    (root / "escape").symlink_to(tmp_path / "secret")
    (root / "fifo-dir").mkdir()
    return root.resolve()


def test_resolve_rules(repo):
    assert resolve_artifact(repo, "dist/app-1.0.tar.gz") == (repo / "dist/app-1.0.tar.gz", "file")
    assert resolve_artifact(repo, "dist/app-*.tar.gz")[0].name == "app-1.0.tar.gz"
    assert resolve_artifact(repo, "dist/")[1] == "dir"
    for bad, msg in (("../secret", "must not contain"), ("/etc/passwd", "relative"), ("escape", "leaves"),
                     ("dist/*", "matches"), ("nope.txt", "not found"), ("dist/app-1.0.tar.gz/", "not a directory")):
        with pytest.raises(FrontendError, match=msg):
            resolve_artifact(repo, bad)


def test_dir_tar_is_deterministic_and_keeps_modes(repo):
    (a, n), (b, _) = dir_tar(repo, repo / "dist"), dir_tar(repo, repo / "dist")
    assert a == b and n == 3
    with tarfile.open(fileobj=io.BytesIO(a)) as tf:
        names = {m.name: m for m in tf.getmembers()}
    assert names["sub/run.sh"].mode & 0o777 == 0o755 and names["sub/run.sh"].mtime == 0
    assert names["link"].issym() and names["link"].linkname == "sub/run.sh"
    (repo / "dist" / "bad").symlink_to("/etc/passwd")
    with pytest.raises(FrontendError, match="leaves the artifact directory"):
        dir_tar(repo, repo / "dist")


def test_bundle_adds_resolved_hashes(repo, tmp_path):
    d = {"artifacts": [{"id": "pkg", "from": "dist/app-1.0.tar.gz", "to": {"vm": "a", "path": "/x"}},
                       {"id": "tree", "from": "dist/sub/", "to": {"vm": "a", "path": "/y/"}}]}
    out = tmp_path / "b.tar"
    build_bundle(d, repo, out, 10 * 2**20)
    pkg, tree = d["artifacts"][0]["resolved"], d["artifacts"][1]["resolved"]
    assert pkg == {"kind": "file", "sha256": hashlib.sha256(b"\x1f\x8b binary").hexdigest(), "size": 9, "files": 1}
    assert tree["kind"] == "dir" and tree["files"] == 1 and pkg["files"] == 1
    with tarfile.open(out) as tf:
        assert sorted(tf.getnames()) == ["pkg", "tree.tar"]
    with pytest.raises(FrontendError, match="larger than"):
        build_bundle(d, repo, out, 5)


def test_write_reports_only_into_ignored_dirs(repo):
    dest = repo / "out" / "labtest"
    written = write_reports(dest, {"record.json": "{}"})
    assert (dest / ".gitignore").read_text() == "*\n" and len(written) == 1
    r = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True, text=True).stdout
    assert "out/" not in r  # nothing from dest shows up in git


def test_validate_path_reports_lines(tmp_path):
    p = tmp_path / "t.yaml"
    p.write_text("apiVersion: labtest/v1\nname: t\nvms:\n  - {id: a, image: x, bogus: 1}\n")
    res = validate_path(p)
    assert not res["valid"] and res["errors"][0]["line"] == 4
    p.write_text("a: on\n")
    assert validate_path(p)["errors"][0]["message"].startswith("ambiguous")


def test_params():
    assert parse_params(["a=b=c", "x="]) == {"a": "b=c", "x": ""}
    with pytest.raises(FrontendError):
        parse_params(["novalue"])


def test_directory_artifacts_honour_gitignore_and_exclude(repo):
    tests = repo / "tests" / "lab"
    (tests / "results").mkdir(parents=True)
    (tests / "run.sh").write_text("x")
    (tests / "tracked.txt").write_text("t")
    (tests / "results" / "old.log").write_text("previous run")
    (tests / "scratch.tmp").write_text("tmp")
    (tests / "keep.cfg").write_text("c")
    (repo / ".gitignore").write_text("tests/lab/results/\n")
    subprocess.run(["git", "-C", str(repo), "add", "tests/lab/tracked.txt"], check=True)
    from mcp_qemu_lab.labtest.frontend import artifact_files
    assert artifact_files(repo, tests) == ["keep.cfg", "run.sh", "scratch.tmp", "tracked.txt"]  # no results/
    assert artifact_files(repo, tests, ["*.tmp", "keep*"]) == ["run.sh", "tracked.txt"]
    (tests / "sub").mkdir()
    (tests / "sub" / "deep.txt").write_text("d")
    assert "sub/deep.txt" not in artifact_files(repo, tests, ["sub"])
    assert "sub/deep.txt" in artifact_files(repo, tests, ["sub/other"])
    data, n = dir_tar(repo, tests, ["*.tmp"])
    with tarfile.open(fileobj=io.BytesIO(data)) as tf:
        names = tf.getnames()
    assert n == 4 and "results/old.log" not in names and "sub" in names and "sub/deep.txt" in names
    d = {"artifacts": [{"id": "f", "from": "dist/app-1.0.tar.gz", "exclude": ["x"], "to": {"vm": "a", "path": "/"}}]}
    with pytest.raises(FrontendError, match="only applies to directory"):
        build_bundle(d, repo, repo / "b.tar", 2**20)


def test_outside_git_takes_everything(tmp_path):
    d = tmp_path / "plain"
    (d / "a").mkdir(parents=True)
    (d / "a" / "f").write_text("1")
    (d / "g.log").write_text("2")
    from mcp_qemu_lab.labtest.frontend import artifact_files
    assert artifact_files(tmp_path, d) == ["a/f", "g.log"]
    assert artifact_files(tmp_path, d, ["*.log"]) == ["a/f"]
