"""labtest front-end (CLI and stdio proxy; runs as the user in the project): parse + validate definitions,
resolve artifacts inside the git toplevel, build and upload the bundle, write reports to `dest`."""

from __future__ import annotations

import fnmatch
import glob
import hashlib
import io
import json
import os
import stat
import subprocess
import tarfile
import tempfile
from pathlib import Path

from .definition import validate
from .yamlload import DefinitionSyntaxError, load_definition_text

GLOB_CHARS = set("*?[")


class FrontendError(Exception):
    """Usage/definition problem detected before anything was submitted (CLI exit 64)."""

    def __init__(self, message: str, errors: list[dict] | None = None):
        super().__init__(message)
        self.errors = errors or []


def git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=30)


def git_toplevel(path: Path) -> Path | None:
    r = git(path if path.is_dir() else path.parent, "rev-parse", "--show-toplevel")
    return Path(r.stdout.strip()).resolve() if r.returncode == 0 and r.stdout.strip() else None


def project_info(root: Path | None) -> dict:
    if root is None:
        return {"name": None, "git_commit": None, "dirty": None}
    commit = git(root, "rev-parse", "--short", "HEAD")
    dirty = git(root, "status", "--porcelain")
    return {"name": root.name, "git_commit": commit.stdout.strip() or None if commit.returncode == 0 else None,
            "dirty": bool(dirty.stdout.strip()) if dirty.returncode == 0 else None}


def load(path: Path) -> tuple[dict, dict, str]:
    """→ (data, pointer→line map, text). Raises FrontendError with structured errors."""
    try:
        text = path.read_text()
    except OSError as e:
        raise FrontendError(f"cannot read {path}: {e}") from e
    try:
        data, lines = load_definition_text(text, path.name)
    except DefinitionSyntaxError as e:
        raise FrontendError(f"{path.name}: {e}", [e.as_dict()]) from e
    return data, lines, text


async def pool_images(client, tenant=None, caller=None) -> list[str] | None:
    """Image names of the daemon's pool, or None when the daemon is not reachable (check skipped)."""
    try:
        return [i["name"] for i in await client.call("images_list", tenant=tenant, caller=caller)]
    except Exception:  # noqa: BLE001
        return None


async def host_caps(client, tenant=None, caller=None) -> dict | None:
    """host_info of the daemon (tpm, secure_boot_modes), or None when it is not reachable."""
    try:
        return await client.call("host_info", tenant=tenant, caller=caller)
    except Exception:  # noqa: BLE001
        return None


def validate_path(path: Path, params: dict | None = None, images: list[str] | None = None,
                  host: dict | None = None) -> dict:
    try:
        data, lines, _ = load(path)
    except FrontendError as e:
        return {"valid": False, "errors": e.errors or [{"pointer": "", "line": None, "message": str(e)}]}
    errors = validate(data, lines, params=params, images=images, host=host)
    return {"valid": not errors, "errors": errors, "name": data.get("name") if isinstance(data, dict) else None,
            **({} if images is not None else {"note": "pool not reachable: image names were not checked"})}


def validate_inline(definition, params: dict | None = None, images: list[str] | None = None,
                    host: dict | None = None) -> dict:
    if isinstance(definition, str):
        try:
            definition, lines = load_definition_text(definition)
        except DefinitionSyntaxError as e:
            return {"valid": False, "errors": [e.as_dict()]}
    else:
        lines = {}
    errors = validate(definition, lines, params=params, images=images, host=host)
    return {"valid": not errors, "errors": errors}


# ---- artifacts ---------------------------------------------------------------------------------

def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def resolve_artifact(root: Path, src: str) -> tuple[Path, str]:
    """Resolve `from` inside the git toplevel → (real path, kind)."""
    if src.startswith("/") or any(part == ".." for part in Path(src).parts):
        raise FrontendError(f"artifact path {src!r} must be relative to the project and must not contain '..'")
    want_dir = src.endswith("/")
    if GLOB_CHARS & set(src):
        hits = sorted(glob.glob(str(root / src)))
        if len(hits) != 1:
            raise FrontendError(f"artifact glob {src!r} matches {len(hits)} paths (exactly 1 required)")
        cand = Path(hits[0])
    else:
        cand = root / src
    if not cand.exists() and not cand.is_symlink():
        raise FrontendError(f"artifact {src!r} not found in {root.name}")
    real = cand.resolve()
    if not _inside(real, root):
        raise FrontendError(f"artifact {src!r} leaves the project (symlink?)")
    if real.is_dir():
        return real, "dir"
    if want_dir:
        raise FrontendError(f"artifact {src!r} ends with '/' but is not a directory")
    if not stat.S_ISREG(real.stat().st_mode):
        raise FrontendError(f"artifact {src!r} is not a regular file")
    return real, "file"


def _norm(ti: tarfile.TarInfo) -> tarfile.TarInfo:
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = ""
    ti.mtime = 0
    return ti


def _excluded(rel: str, patterns: list[str]) -> bool:
    """fnmatch against the path relative to the artifact root and against each of its parent dirs."""
    parts = rel.split("/")
    candidates = [rel] + ["/".join(parts[:i]) for i in range(1, len(parts))]
    return any(fnmatch.fnmatchcase(c, p.rstrip("/")) for c in candidates for p in patterns)


def artifact_files(root: Path, d: Path, exclude: list[str] | None = None) -> list[str]:
    """Files of a directory artifact, relative to it. Inside a git repo: tracked + untracked-not-ignored
    (`git ls-files -co --exclude-standard`), so ignored build output never reaches the guests."""
    exclude = exclude or []
    rel_dir = d.relative_to(root).as_posix()
    files: list[str] | None = None
    if git_toplevel(d) == root:
        r = git(root, "ls-files", "-z", "-co", "--exclude-standard", "--", rel_dir if rel_dir != "." else ".")
        if r.returncode == 0:
            prefix = "" if rel_dir == "." else rel_dir + "/"
            files = sorted({f[len(prefix):] for f in r.stdout.split("\0") if f and f.startswith(prefix)})
            files = [f for f in files if (d / f).exists() or (d / f).is_symlink()]  # deleted but tracked
    if files is None:  # not in git: everything below the directory
        files = sorted(Path(dp, n).relative_to(d).as_posix() for dp, _, fs in os.walk(d) for n in fs)
    return [f for f in files if not _excluded(f, exclude)]


def dir_tar(root: Path, d: Path, exclude: list[str] | None = None) -> tuple[bytes, int]:
    """Deterministic tar of a directory artifact → (bytes, file count). Regular files and symlinks that
    stay inside the directory; parent directories are added implicitly."""
    buf = io.BytesIO()
    names = artifact_files(root, d, exclude)
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        dirs_done: set[str] = set()
        for rel in names:
            p = d / rel
            parent = Path(rel).parent.as_posix()
            for i, _part in enumerate(Path(parent).parts if parent != "." else ()):
                sub = "/".join(Path(parent).parts[: i + 1])
                if sub not in dirs_done:
                    dirs_done.add(sub)
                    tf.addfile(_norm(tf.gettarinfo(str(d / sub), sub)))
            if p.is_symlink():
                if not _inside(p.resolve(), d):
                    raise FrontendError(f"symlink {p.relative_to(root)} leaves the artifact directory")
                ti = tarfile.TarInfo(rel)
                ti.type = tarfile.SYMTYPE
                ti.linkname = os.readlink(p)
                tf.addfile(_norm(ti))
            elif p.is_file():
                with open(p, "rb") as f:
                    tf.addfile(_norm(tf.gettarinfo(str(p), rel)), f)
            else:
                raise FrontendError(f"{p.relative_to(root)}: not a regular file")
    return buf.getvalue(), len(names)


def build_bundle(definition: dict, root: Path, out: Path, max_bytes: int) -> dict:
    """Resolve all artifacts, add `resolved` to the definition (in place), write the bundle tar."""
    total = 0
    with tarfile.open(out, "w", format=tarfile.PAX_FORMAT) as tf:
        for a in definition.get("artifacts", []):
            real, kind = resolve_artifact(root, a["from"])
            if kind == "file":
                if a.get("exclude"):
                    raise FrontendError(f"artifact {a['id']!r}: exclude only applies to directory artifacts")
                data, count = real.read_bytes(), 1
            else:
                data, count = dir_tar(root, real, a.get("exclude"))
            total += len(data)
            if total > max_bytes:
                raise FrontendError(f"artifact bundle larger than the daemon limit ({max_bytes // 2**20} MiB)")
            a["resolved"] = {"kind": kind, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data),
                             "files": count}
            ti = tarfile.TarInfo(a["id"] if kind == "file" else f"{a['id']}.tar")
            ti.size = len(data)
            tf.addfile(_norm(ti), io.BytesIO(data))
    return {"bytes": out.stat().st_size}


# ---- submission --------------------------------------------------------------------------------

def parse_params(items: list[str] | None) -> dict[str, str]:
    out = {}
    for it in items or []:
        if "=" not in it:
            raise FrontendError(f"--param needs key=value, got {it!r}")
        k, v = it.split("=", 1)
        out[k] = v
    return out


async def submit(client, tenant, caller, *, path: Path | None = None, definition=None, project_root: Path | None,
                 params: dict | None = None, only: list[str] | None = None, keep_on_failure: bool | None = None,
                 fail_on_skip: bool = False, tmpdir: Path) -> dict:
    """Front-end side of test_run: validate, resolve + upload artifacts, submit. → daemon reply."""
    if path is not None:
        path = (Path(project_root or Path.cwd()) / path).resolve() if not Path(path).is_absolute() else Path(path)
        data, lines, text = load(path)
        root = git_toplevel(path) or (project_root.resolve() if project_root else path.parent)
        if project_root and not _inside(path, Path(project_root).resolve()):
            raise FrontendError("the definition must be inside the project")
        rel_path = path.relative_to(root).as_posix() if _inside(path, root) else path.name
        sha = hashlib.sha256(text.encode()).hexdigest()
    else:
        if isinstance(definition, str):
            try:
                data, lines = load_definition_text(definition)
            except DefinitionSyntaxError as e:
                raise FrontendError(str(e), [e.as_dict()]) from e
            sha = hashlib.sha256(definition.encode()).hexdigest()
        else:
            data, lines = definition, {}
            sha = hashlib.sha256(json.dumps(definition, sort_keys=True).encode()).hexdigest()
        root = Path(project_root).resolve() if project_root else None
        rel_path = None
    errors = validate(data, lines, params=params, images=await pool_images(client, tenant, caller),
                      host=await host_caps(client, tenant, caller))
    if errors:
        raise FrontendError("invalid definition", errors)
    slot = None
    if data.get("artifacts"):
        if root is None:
            raise FrontendError("artifacts need a project directory")
        prep = await client.call("run_prepare", tenant=tenant, caller=caller)
        with tempfile.TemporaryDirectory(prefix="labtest-") as td:  # 0700, removed afterwards
            bundle = Path(td) / "bundle.tar"
            build_bundle(data, root, bundle, prep["max_bytes"])
            await client.upload(prep["slot"], bundle, tenant=tenant)
        slot = prep["slot"]
    return await client.call("test_submit", tenant=tenant, caller=caller, definition=data, params=params or {},
                             only=only, keep_on_failure=keep_on_failure, fail_on_skip=fail_on_skip,
                             project=project_info(root), def_path=rel_path, def_sha=sha, slot=slot)


def write_reports(dest: Path, files: dict[str, str | bytes]) -> list[str]:
    """Write report files to `dest` only if git ignores it; otherwise create dest/.gitignore with '*'.
    Names under evidence/ (guest output) are written 0600 in a 0700 directory."""
    dest.mkdir(parents=True, exist_ok=True)
    top = git_toplevel(dest)
    ignored = top is not None and git(dest, "check-ignore", "-q", str(dest)).returncode == 0
    if top is not None and not ignored:
        gi = dest / ".gitignore"
        if not gi.exists():
            gi.write_text("*\n")
    written = []
    for name, content in files.items():
        if name.startswith("/") or ".." in Path(name).parts:
            raise FrontendError(f"refusing report path {name!r}")
        p = dest / name
        if name.startswith("evidence/"):
            p.parent.mkdir(mode=0o700, exist_ok=True)
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(content if isinstance(content, bytes) else content.encode())
            p.chmod(0o600)
        elif isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content)
        written.append(str(p))
    return written


REPORT_FILES = {"json": "record.json", "tap": "results.tap", "junit": "junit.xml", "ctrf": "ctrf.json"}


async def fetch_reports(client, tenant, caller, run_id: str) -> dict[str, str | bytes]:
    """Report files plus the evidence files the record lists (evidence/<name>, as in the record)."""
    import base64
    out: dict[str, str | bytes] = {}
    for fmt, name in REPORT_FILES.items():
        r = await client.call("test_report", tenant=tenant, caller=caller, run_id=run_id, format=fmt,
                              max_chars=64 * 2**20)
        out[name] = r["content"]
    for ev in json.loads(out["record.json"]).get("evidence", []):
        r = await client.call("test_evidence", tenant=tenant, caller=caller, run_id=run_id, path=ev["path"])
        out[r["path"]] = base64.b64decode(r["content_b64"])
    return out


async def handle(client, method: str, tenant, caller, params: dict, project_root: Path | None, tmpdir: Path):
    """Front-end part of the test_* MCP tools in the stdio proxy (path/definition/dest handling)."""
    root = Path(project_root).resolve() if project_root else None

    def in_project(p: str) -> Path:
        path = Path(p) if Path(p).is_absolute() else (root or Path.cwd()) / p
        path = path.resolve()
        if root and not _inside(path, root):
            raise FrontendError(f"{p!r} is outside the project {root.name}")
        return path

    try:
        if method == "test_validate":
            images = await pool_images(client, tenant, caller)
            host = await host_caps(client, tenant, caller)
            if params.get("path"):
                return validate_path(in_project(params["path"]), params.get("params"), images, host)
            return validate_inline(params.get("definition"), params.get("params"), images, host)
        if method == "test_run":
            return await submit(client, tenant, caller, path=in_project(params["path"]) if params.get("path") else None,
                                definition=params.get("definition"), project_root=root,
                                params=params.get("params"), only=params.get("only"),
                                keep_on_failure=params.get("keep_on_failure"),
                                fail_on_skip=bool(params.get("fail_on_skip")), tmpdir=tmpdir)
        if method == "test_report":
            dest = params.pop("dest", None)
            res = await client.call("test_report", tenant=tenant, caller=caller, **params)
            if dest:
                files = await fetch_reports(client, tenant, caller, params["run_id"])
                written = write_reports(in_project(dest), files)
                res["written"] = [str(Path(w).relative_to(root)) if root else w for w in written]
            return res
    except FrontendError as e:
        detail = "; ".join(f"line {x.get('line')}: {x.get('pointer') or '/'}: {x['message']}" for x in e.errors[:20])
        raise FrontendError(f"{e}{': ' + detail if detail else ''}", e.errors) from None
    raise ValueError(method)
