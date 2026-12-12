"""Descriptor-confined filesystem operations and isolated user-credential workers."""

import errno
import io
import json
import os
import pwd
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
import tarfile
import zipfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO

from .integration_timeout import bounded_timeout_seconds


class FileManagerError(Exception):
    """A safe, user-facing filesystem failure."""


class FileAccessDenied(FileManagerError):
    """A path or POSIX permission prevents access."""


_NOFOLLOW = os.O_NOFOLLOW
_DIRECTORY = os.O_DIRECTORY
_TRAVERSE = getattr(os, "O_PATH", os.O_RDONLY)
_CODE_ROOT = str(Path(__file__).resolve().parents[2])
_SBATCH_EXTENSIONS = frozenset({".slurm", ".sh"})
_ARCHIVE_SUFFIXES = (
    ".tar.gz",
    ".tar.bz2",
    ".tar.xz",
    ".tgz",
    ".tbz2",
    ".txz",
    ".tar",
    ".zip",
    ".rar",
    ".7z",
)
_IMAGE_MIME_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}
_DEFAULT_MAX_EXTRACT_ENTRIES = 500_000
_DEFAULT_MAX_EXTRACT_BYTES = 50 * 1024 * 1024 * 1024
_DEFAULT_EXTRACT_TIMEOUT_SECONDS = 600
_SBATCH_PATH = "/usr/local/bin:/usr/bin:/bin:/usr/local/sbin:/usr/sbin:/sbin"
_SUBMITTED_JOB_ID_RE = re.compile(r"Submitted batch job\s+(\d+)")


def _configured_max_extract_entries() -> int:
    raw = os.getenv("FILE_EXTRACT_MAX_ENTRIES", str(_DEFAULT_MAX_EXTRACT_ENTRIES)).strip()
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_MAX_EXTRACT_ENTRIES
    return value if value >= 0 else _DEFAULT_MAX_EXTRACT_ENTRIES


def _configured_max_extract_bytes(max_upload_bytes: int) -> int:
    raw = os.getenv("FILE_EXTRACT_MAX_GB", "").strip()
    if raw:
        try:
            gb = int(raw)
            if gb > 0:
                return gb * 1024 * 1024 * 1024
        except ValueError:
            pass
    return max(_DEFAULT_MAX_EXTRACT_BYTES, max_upload_bytes * 10)


def _configured_extract_timeout_seconds() -> int:
    raw = os.getenv("FILE_EXTRACT_TIMEOUT_SECONDS", str(_DEFAULT_EXTRACT_TIMEOUT_SECONDS)).strip()
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_EXTRACT_TIMEOUT_SECONDS
    return max(30, min(value, 3600))


def _has_sbatch_extension(name: str) -> bool:
    return Path(name).suffix.lower() in _SBATCH_EXTENSIONS


def _archive_suffix(name: str) -> str:
    lower = name.lower()
    for suffix in _ARCHIVE_SUFFIXES:
        if lower.endswith(suffix) and len(lower) > len(suffix):
            return suffix
    return ""


def image_mime_type(name: str) -> str:
    return _IMAGE_MIME_TYPES.get(Path(name).suffix.lower(), "")


def _validate_archive_member_path(member_name: str, dest_dir: Path) -> Path:
    """Reject absolute paths, drive letters, NUL bytes, and .. traversal."""
    if not member_name or "\x00" in member_name:
        raise FileManagerError("压缩包包含非法文件路径")
    normalized = member_name.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise FileManagerError(f"压缩包包含绝对路径，已拒绝解压：{member_name}")
    parts = [p for p in normalized.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise FileManagerError(f"压缩包包含越界路径，已拒绝解压：{member_name}")
    target = dest_dir.joinpath(*parts) if parts else dest_dir
    dest_resolved = dest_dir.resolve()
    target_resolved = target.resolve(strict=False)
    try:
        target_resolved.relative_to(dest_resolved)
    except ValueError as exc:
        raise FileManagerError(f"压缩包包含目标目录之外的路径：{member_name}") from exc
    return target


def _sample_is_utf8_text(sample: bytes) -> bool:
    if b"\x00" in sample:
        return False
    for trim in range(4):
        chunk = sample if trim == 0 else sample[:-trim]
        try:
            chunk.decode("utf-8")
            return True
        except UnicodeDecodeError:
            if trim == 3 or len(sample) <= trim:
                return False
    return False


class FileManager:
    """Operate within a pinned virtual root, never following an unchecked pathname."""

    def __init__(self, max_upload_bytes=1024 * 1024 * 1024, max_edit_bytes=2 * 1024 * 1024):
        self.max_upload_bytes = max_upload_bytes
        self.max_edit_bytes = max_edit_bytes

    def scope_root(self, user: dict, ldap_manager) -> Path:
        if user.get("is_admin"):
            return Path("/")
        username = str(user.get("username") or "").strip()
        record = ldap_manager.get_user(username) if username else None
        home = str((record or {}).get("home") or "").strip()
        if not home or not Path(home).is_absolute():
            raise FileManagerError("用户未配置有效的 Home 目录")
        try:
            root = Path(home).resolve(strict=True)
            if not root.is_dir():
                raise FileManagerError("用户 Home 路径不是目录")
        except (OSError, RuntimeError) as exc:
            raise FileManagerError("用户 Home 目录不存在或不可访问") from exc
        return root

    def for_user(self, user: dict, ldap_manager):
        """Run operations in the caller's credential context.

        Admins keep the system-root scope, but are executed through the same
        dropped-credential worker as regular users, so uploads, edits, and
        ownership stay bound to the admin's own system identity instead of the
        portal process (root). A verified root admin retains the root context.
        """
        username = str(user.get("username") or "").strip()
        record = ldap_manager.get_user(username) if username else None
        try:
            uid, gid = int(record["uid"]), int(record["gid"])
        except (TypeError, ValueError, KeyError) as exc:
            raise FileAccessDenied("用户缺少有效的系统 UID/GID") from exc
        if uid < 0 or gid < 0:
            raise FileAccessDenied("用户缺少有效的系统 UID/GID")
        if uid == 0:
            if not user.get("is_admin") or os.geteuid() != 0:
                raise FileAccessDenied("文件服务无法使用该用户身份")
            try:
                identity = pwd.getpwnam(username)
            except KeyError as exc:
                raise FileAccessDenied("用户系统身份不存在") from exc
            if (identity.pw_uid, identity.pw_gid) != (uid, gid):
                raise FileAccessDenied("用户系统身份与账户记录不一致")
            # Only a verified root administrator may retain the root portal identity.
            return self
        return _UserFiles(self, username, uid, gid)

    @staticmethod
    def _parts(value: str, base=()):
        parts = list(base)
        for part in value.split("/"):
            if not part or part == ".":
                continue
            if part == "..":
                if not parts:
                    raise FileAccessDenied("无权访问 Home 目录之外的路径")
                parts.pop()
            elif "\x00" in part:
                raise FileAccessDenied("路径包含非法字符")
            else:
                parts.append(part)
        return parts

    @contextmanager
    def _root_fd(self, root: Path):
        """Open even the root's ancestors without following a raced symlink."""
        fd = os.open("/", _TRAVERSE | _DIRECTORY)
        try:
            for part in Path(root).parts[1:]:
                next_fd = os.open(part, _TRAVERSE | _DIRECTORY | _NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = next_fd
        except PermissionError as exc:
            os.close(fd)
            raise FileAccessDenied("没有访问该目录的系统权限") from exc
        except OSError as exc:
            os.close(fd)
            raise FileManagerError("文件管理根目录不存在或不可访问") from exc
        try:
            yield fd
        finally:
            os.close(fd)

    @contextmanager
    def _item(self, value: str, root: Path, *, directory=False, traverse=False, access=os.O_RDONLY):
        """Follow in-scope symlinks by readlinkat, opening every component O_NOFOLLOW.

        Relative links are interpreted against the pinned parent; absolute links
        must lexically remain under the canonical virtual root. No check/open gap
        or ambient process-cwd resolution occurs for any component.
        """
        pending = self._parts((value or "/").strip())
        resolved = []
        depth = 0
        with self._root_fd(root) as root_fd:
            fd = os.dup(root_fd)
            try:
                while pending:
                    part = pending.pop(0)
                    flags = (_TRAVERSE if pending or traverse else access) | _NOFOLLOW
                    if not pending and not traverse:
                        flags |= getattr(os, "O_NONBLOCK", 0)
                    if pending or directory:
                        flags |= _DIRECTORY
                    try:
                        next_fd = os.open(part, flags, dir_fd=fd)
                    except OSError as exc:
                        if exc.errno not in (errno.ELOOP, errno.ENOTDIR) or not stat.S_ISLNK(
                            os.stat(part, dir_fd=fd, follow_symlinks=False).st_mode
                        ):
                            raise
                        depth += 1
                        if depth > 40:
                            raise FileManagerError("路径包含过多符号链接") from exc
                        link = os.readlink(part, dir_fd=fd)
                        if link.startswith("/"):
                            target = Path(link)
                            if root != Path("/"):
                                try:
                                    target = target.relative_to(root)
                                except ValueError as error:
                                    raise FileAccessDenied("无权访问 Home 目录之外的路径") from error
                            resolved = []
                            link = str(target)
                        pending = self._parts(link, resolved) + pending
                        resolved = []
                        os.close(fd)
                        fd = os.dup(root_fd)
                        continue
                    os.close(fd)
                    fd = next_fd
                    resolved.append(part)
                if not pending and directory and not resolved and not traverse:
                    opened = os.open(".", os.O_RDONLY | _DIRECTORY, dir_fd=fd)
                    os.close(fd)
                    fd = opened
                yield fd, tuple(resolved)
            except PermissionError as exc:
                raise FileAccessDenied("没有访问该路径的系统权限") from exc
            except FileManagerError:
                raise
            except OSError as exc:
                raise FileManagerError("文件或目录不存在或无法访问") from exc
            finally:
                os.close(fd)

    @contextmanager
    def _parent(self, value: str, root: Path):
        parts = self._parts((value or "/").strip())
        if not parts:
            raise FileManagerError("不能操作根目录")
        with self._item("/" + "/".join(parts[:-1]), root, directory=True, traverse=True) as (fd, canonical):
            yield fd, canonical, parts[-1]

    def resolve(self, virtual_path: str, root: Path, *, strict: bool = True) -> Path:
        # Retained for callers that need a display path; NEVER use its result to open.
        with self._item(virtual_path, root) as (_, parts):
            return root.joinpath(*parts)

    @staticmethod
    def virtual_path(path: Path, root: Path) -> str:
        if root == Path("/"):
            return str(path)
        relative = path.relative_to(root)
        return "/" if str(relative) == "." else f"/{relative.as_posix()}"

    def list_directory(self, virtual_path: str, root: Path, *, show_hidden=False, cursor=0, limit=100):
        if cursor < 0:
            raise FileManagerError("分页游标无效")
        if limit < 1 or limit > 200:
            raise FileManagerError("每页数量必须在 1 到 200 之间")
        with self._item(virtual_path, root, directory=True) as (fd, parts):
            entries = []
            visible = 0
            has_more = False
            try:
                with os.scandir(fd) as children:
                    for child in children:
                        if not show_hidden and child.name.startswith("."):
                            continue
                        if visible < cursor:
                            visible += 1
                            continue
                        if len(entries) >= limit:
                            has_more = True
                            break
                        visible += 1
                        try:
                            info = child.stat(follow_symlinks=False)
                            is_link = stat.S_ISLNK(info.st_mode)
                            is_dir = stat.S_ISDIR(info.st_mode)
                            is_submittable = False
                            if is_link:
                                try:
                                    with self._item("/" + "/".join((*parts, child.name)), root) as (target_fd, _):
                                        target_info = os.fstat(target_fd)
                                        is_dir = stat.S_ISDIR(target_info.st_mode)
                                        if not is_dir and _has_sbatch_extension(child.name):
                                            is_submittable = self._fd_is_submittable_text(target_fd, target_info)
                                except FileManagerError:
                                    pass
                            elif not is_dir and _has_sbatch_extension(child.name) and stat.S_ISREG(info.st_mode):
                                is_submittable = self._child_is_submittable_text(fd, child.name, info)
                            entries.append({
                                "name": child.name,
                                "path": self.virtual_path(root.joinpath(*parts, child.name), root),
                                "is_directory": is_dir,
                                "is_symlink": is_link,
                                "is_submittable_script": is_submittable,
                                "is_archive": (not is_dir) and bool(_archive_suffix(child.name)),
                                "is_image": (not is_dir) and bool(image_mime_type(child.name)),
                                "size": None if is_dir else info.st_size,
                                "modified_at": datetime.fromtimestamp(info.st_mtime, tz=timezone.utc).isoformat(),
                                "mode": stat.filemode(info.st_mode),
                            })
                        except OSError:
                            continue
            except PermissionError as exc:
                raise FileAccessDenied("没有读取该目录的系统权限") from exc
            except OSError as exc:
                raise FileManagerError("目录读取失败") from exc
            return {
                "path": self.virtual_path(root.joinpath(*parts), root),
                "parent": self.virtual_path(root.joinpath(*parts[:-1]), root) if parts else None,
                "entries": entries,
                "cursor": cursor,
                "next_cursor": visible if has_more else None,
                "has_more": has_more,
                "limit": limit,
                "show_hidden": show_hidden,
            }

    def read_text(self, virtual_path: str, root: Path) -> dict:
        with self._item(virtual_path, root) as (fd, parts):
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise FileManagerError("仅支持编辑普通文本文件")
            if info.st_size > self.max_edit_bytes:
                raise FileManagerError("文件过大，请下载后使用专用工具编辑")
            with os.fdopen(os.dup(fd), "rb") as source:
                content = source.read(self.max_edit_bytes + 1)
        if len(content) > self.max_edit_bytes:
            raise FileManagerError("文件过大，请下载后使用专用工具编辑")
        if b"\x00" in content:
            raise FileManagerError("二进制文件不能在线编辑，请下载后处理")
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise FileManagerError("文件不是 UTF-8 文本，不能在线编辑") from exc
        return {"path": self.virtual_path(root.joinpath(*parts), root), "name": parts[-1] if parts else root.name,
                "content": text, "size": len(content), "max_bytes": self.max_edit_bytes}

    def _fd_is_submittable_text(self, fd: int, info: os.stat_result) -> bool:
        if not stat.S_ISREG(info.st_mode) or info.st_size > self.max_edit_bytes:
            return False
        try:
            sample = os.pread(fd, 4096, 0)
        except OSError:
            return False
        return _sample_is_utf8_text(sample)

    def _child_is_submittable_text(self, parent_fd: int, name: str, info: os.stat_result) -> bool:
        if info.st_size > self.max_edit_bytes:
            return False
        try:
            child_fd = os.open(
                name,
                os.O_RDONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0),
                dir_fd=parent_fd,
            )
        except OSError:
            return False
        try:
            return self._fd_is_submittable_text(child_fd, os.fstat(child_fd))
        finally:
            os.close(child_fd)

    def submit_sbatch(self, virtual_path: str, root: Path) -> dict:
        """Validate a .slurm/.sh text script and submit it via sbatch as the current user."""
        with self._item(virtual_path, root) as (fd, parts):
            if not parts:
                raise FileManagerError("请选择有效的作业脚本文件")
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise FileManagerError("仅支持提交普通文本脚本文件")
            filename = parts[-1]
            if not _has_sbatch_extension(filename):
                raise FileManagerError("仅支持提交 .slurm 或 .sh 后缀的脚本文件")
            if info.st_size > self.max_edit_bytes:
                raise FileManagerError("脚本文件过大，无法提交")
            with os.fdopen(os.dup(fd), "rb") as source:
                content = source.read(self.max_edit_bytes + 1)
            if len(content) > self.max_edit_bytes:
                raise FileManagerError("脚本文件过大，无法提交")
            if b"\x00" in content:
                raise FileManagerError("二进制文件不能作为作业脚本提交")
            try:
                content.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise FileManagerError("文件不是 UTF-8 文本，不能作为作业脚本提交") from exc
            resolved_path = root.joinpath(*parts)

        script_arg = f"./{resolved_path.name}" if resolved_path.name.startswith("-") else resolved_path.name
        workdir = str(resolved_path.parent)
        try:
            account = pwd.getpwuid(os.geteuid())
            env = {
                "PATH": _SBATCH_PATH,
                "LANG": os.environ.get("LANG", "C.UTF-8"),
                "HOME": account.pw_dir,
                "USER": account.pw_name,
                "LOGNAME": account.pw_name,
            }
        except KeyError:
            env = {
                "PATH": _SBATCH_PATH,
                "LANG": os.environ.get("LANG", "C.UTF-8"),
            }

        timeout = bounded_timeout_seconds("SLURM_COMMAND_TIMEOUT_SECONDS", 15)
        try:
            proc = subprocess.run(
                ["sbatch", script_arg],
                cwd=workdir,
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise FileManagerError("系统未安装或未找到 sbatch 命令") from exc
        except subprocess.TimeoutExpired as exc:
            raise FileManagerError(f"提交作业超时（>{timeout} 秒），请检查 Slurm 控制器状态") from exc
        except OSError as exc:
            raise FileManagerError(f"执行 sbatch 失败：{exc}") from exc

        stdout = (proc.stdout or "").strip()
        stderr = (proc.stderr or "").strip()
        if proc.returncode != 0:
            detail = stderr or stdout or f"sbatch 返回退出码 {proc.returncode}"
            raise FileManagerError(f"提交作业失败：{detail[:1000]}")

        match = _SUBMITTED_JOB_ID_RE.search(stdout)
        job_id = match.group(1) if match else ""
        return {
            "job_id": job_id,
            "output": stdout,
            "path": self.virtual_path(resolved_path, root),
            "workdir": workdir,
        }

    def extract_archive(
        self, virtual_path: str, root: Path, *, into_subdir: bool = True
    ) -> dict:
        """Safely extract zip/tar/tgz/tar.gz/rar/7z archives inside the user's scope."""
        with self._item(virtual_path, root) as (fd, parts):
            if not parts:
                raise FileManagerError("请选择有效的压缩包文件")
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise FileManagerError("仅支持解压普通压缩包文件")
            filename = parts[-1]
            suffix = _archive_suffix(filename)
            if not suffix:
                raise FileManagerError("不支持的压缩包格式，仅支持 zip / tgz / tar.gz / tar / rar / 7z")
            archive_path = root.joinpath(*parts)

        parent_dir = archive_path.parent
        if into_subdir:
            stem = filename[: -len(suffix)].strip().strip(".") or "extracted"
            if "/" in stem or "\\" in stem or stem in {".", ".."}:
                stem = "extracted"
            dest_dir = parent_dir / stem
            try:
                dest_dir.mkdir(parents=False, exist_ok=True)
            except PermissionError as exc:
                raise FileAccessDenied("没有创建解压目录的系统权限") from exc
            except OSError as exc:
                raise FileManagerError(f"无法创建解压目录：{exc}") from exc
        else:
            dest_dir = parent_dir

        max_bytes = _configured_max_extract_bytes(self.max_upload_bytes)
        max_entries = _configured_max_extract_entries()
        if suffix == ".zip":
            extracted_count = self._extract_zip(archive_path, dest_dir, max_bytes, max_entries)
        elif suffix in {".tar", ".tgz", ".tar.gz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz"}:
            extracted_count = self._extract_tar(archive_path, dest_dir, max_bytes, max_entries)
        else:
            extracted_count = self._extract_external_archive(
                archive_path, dest_dir, suffix, max_bytes, max_entries
            )

        return {
            "path": self.virtual_path(archive_path, root),
            "extracted_to": self.virtual_path(dest_dir, root),
            "files_count": extracted_count,
            "format": suffix.lstrip("."),
        }

    @staticmethod
    def _extract_zip(archive_path: Path, dest_dir: Path, max_bytes: int, max_entries: int) -> int:
        try:
            with zipfile.ZipFile(archive_path, "r") as zf:
                infos = zf.infolist()
                if max_entries > 0 and len(infos) > max_entries:
                    raise FileManagerError(f"压缩包内文件数超过上限（{max_entries}）")
                total_written = 0
                count = 0
                for item in infos:
                    # Skip symlinks inside zip archives (Unix mode 0o120000)
                    unix_mode = (item.external_attr >> 16) & 0o170000
                    if unix_mode == stat.S_IFLNK:
                        raise FileManagerError(f"为安全起见，拒绝解压包含符号链接的 ZIP 条目：{item.filename}")
                    target = _validate_archive_member_path(item.filename, dest_dir)
                    if item.is_dir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(item, "r") as src, open(target, "wb") as dst:
                        while True:
                            chunk = src.read(256 * 1024)
                            if not chunk:
                                break
                            total_written += len(chunk)
                            if total_written > max_bytes:
                                raise FileManagerError("解压后的文件总大小超出允许上限")
                            dst.write(chunk)
                    count += 1
                return count
        except zipfile.BadZipFile as exc:
            raise FileManagerError("ZIP 压缩包损坏或格式无效") from exc
        except PermissionError as exc:
            raise FileAccessDenied("没有写入目标目录的系统权限") from exc
        except FileManagerError:
            raise
        except OSError as exc:
            raise FileManagerError(f"解压 ZIP 失败：{exc}") from exc

    @staticmethod
    def _extract_tar(archive_path: Path, dest_dir: Path, max_bytes: int, max_entries: int) -> int:
        try:
            with tarfile.open(archive_path, "r:*") as tf:
                members = tf.getmembers()
                if max_entries > 0 and len(members) > max_entries:
                    raise FileManagerError(f"压缩包内文件数超过上限（{max_entries}）")
                total_written = 0
                count = 0
                for member in members:
                    if member.isdev() or member.isfifo() or member.issym() or member.islnk():
                        raise FileManagerError(
                            f"为安全起见，拒绝解压包含链接或特殊设备的归档条目：{member.name}"
                        )
                    target = _validate_archive_member_path(member.name, dest_dir)
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                        continue
                    if not member.isfile():
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    extracted = tf.extractfile(member)
                    if extracted is None:
                        continue
                    with extracted, open(target, "wb") as dst:
                        while True:
                            chunk = extracted.read(256 * 1024)
                            if not chunk:
                                break
                            total_written += len(chunk)
                            if total_written > max_bytes:
                                raise FileManagerError("解压后的文件总大小超出允许上限")
                            dst.write(chunk)
                    count += 1
                return count
        except tarfile.TarError as exc:
            raise FileManagerError("TAR/TGZ 压缩包损坏或格式无效") from exc
        except PermissionError as exc:
            raise FileAccessDenied("没有写入目标目录的系统权限") from exc
        except FileManagerError:
            raise
        except OSError as exc:
            raise FileManagerError(f"解压 TAR 归档失败：{exc}") from exc

    @staticmethod
    def _extract_external_archive(
        archive_path: Path, dest_dir: Path, suffix: str, max_bytes: int, max_entries: int
    ) -> int:
        seven_zip = next(
            (shutil.which(cmd, path=_SBATCH_PATH) for cmd in ("7z", "7za", "7zz") if shutil.which(cmd, path=_SBATCH_PATH)),
            None,
        )
        unrar = shutil.which("unrar", path=_SBATCH_PATH) if suffix == ".rar" else None
        tool = seven_zip or unrar
        if not tool:
            raise FileManagerError(
                f"系统未安装解压 {suffix} 所需的工具（请安装 p7zip / 7z 或 unrar）"
            )
        timeout = _configured_extract_timeout_seconds()
        env = {"PATH": _SBATCH_PATH, "LANG": os.environ.get("LANG", "C.UTF-8")}

        if seven_zip:
            list_proc = subprocess.run(
                [seven_zip, "l", "-slt", "--", str(archive_path)],
                capture_output=True,
                text=True,
                env=env,
                timeout=timeout,
                check=False,
            )
            if list_proc.returncode != 0:
                detail = (list_proc.stderr or list_proc.stdout or "").strip()
                raise FileManagerError(f"无法读取压缩包内容：{detail[:500] or '格式不支持或已损坏'}")
            file_count = 0
            total_size = 0
            in_entries = False
            for line in list_proc.stdout.splitlines():
                if line.strip() == "----------":
                    in_entries = True
                    continue
                if not in_entries:
                    continue
                if line.startswith("Path = "):
                    member_path = line[len("Path = "):].strip()
                    if member_path:
                        _validate_archive_member_path(member_path, dest_dir)
                        file_count += 1
                        if max_entries > 0 and file_count > max_entries:
                            raise FileManagerError(f"压缩包内文件数超过上限（{max_entries}）")
                elif line.startswith("Size = "):
                    raw_sz = line[len("Size = "):].strip()
                    if raw_sz.isdigit():
                        total_size += int(raw_sz)
                        if total_size > max_bytes:
                            raise FileManagerError("解压后的文件总大小超出允许上限")
                elif line.startswith("Symbolic Link = ") and line[len("Symbolic Link = "):].strip():
                    raise FileManagerError("为安全起见，拒绝解压包含符号链接的压缩包")

            extract_proc = subprocess.run(
                [seven_zip, "x", "-y", f"-o{dest_dir}", "--", str(archive_path)],
                capture_output=True,
                text=True,
                env=env,
                timeout=timeout,
                check=False,
            )
            if extract_proc.returncode != 0:
                detail = (extract_proc.stderr or extract_proc.stdout or "").strip()
                raise FileManagerError(f"解压失败：{detail[:500] or '请检查压缩包完整性'}")
            return file_count

        # Fallback to unrar for .rar when 7z is unavailable
        list_proc = subprocess.run(
            [unrar, "lb", "--", str(archive_path)],
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
            check=False,
        )
        if list_proc.returncode != 0:
            detail = (list_proc.stderr or list_proc.stdout or "").strip()
            raise FileManagerError(f"无法读取 RAR 压缩包：{detail[:500]}")
        members = [line.strip() for line in list_proc.stdout.splitlines() if line.strip()]
        if max_entries > 0 and len(members) > max_entries:
            raise FileManagerError(f"压缩包内文件数超过上限（{max_entries}）")
        for member in members:
            _validate_archive_member_path(member, dest_dir)
        extract_proc = subprocess.run(
            [unrar, "x", "-o+", "-y", "--", str(archive_path), str(dest_dir) + "/"],
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
            check=False,
        )
        if extract_proc.returncode != 0:
            detail = (extract_proc.stderr or extract_proc.stdout or "").strip()
            raise FileManagerError(f"解压 RAR 失败：{detail[:500]}")
        return len(members)

    def write_text(self, virtual_path: str, content: str, root: Path) -> None:
        encoded = content.encode("utf-8")
        if len(encoded) > self.max_edit_bytes:
            raise FileManagerError("编辑内容超过大小限制")
        # A symlink to an in-scope file is permitted; the resolved filename is
        # pinned to its parent directory before replacement.
        with self._item(virtual_path, root, access=os.O_WRONLY) as (fd, parts):
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise FileManagerError("仅支持编辑普通文本文件")
            with self._parent("/" + "/".join(parts), root) as (parent_fd, _, name):
                # O_WRONLY checks the *file's* permissions, not just its parent.
                try:
                    writable = os.open(name, os.O_WRONLY | _NOFOLLOW | getattr(os, "O_NONBLOCK", 0), dir_fd=parent_fd)
                    try:
                        current = os.fstat(writable)
                        if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                            raise FileManagerError("文件已发生变化，请重试")
                    finally:
                        os.close(writable)
                    temporary = self._temporary(parent_fd, ".edit-")
                    try:
                        with os.fdopen(os.dup(temporary[0]), "wb") as output:
                            output.write(encoded)
                            output.flush()
                            os.fsync(output.fileno())
                        os.fchmod(temporary[0], stat.S_IMODE(info.st_mode) & 0o777)
                        if os.geteuid() == 0:
                            os.fchown(temporary[0], info.st_uid, info.st_gid)
                        os.replace(temporary[1], name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
                    finally:
                        os.close(temporary[0])
                        self._unlink_temp(parent_fd, temporary[1])
                except PermissionError as exc:
                    raise FileAccessDenied("没有修改该文件的系统权限") from exc

    @staticmethod
    def _validate_name(name: str) -> str:
        value = (name or "").strip()
        if not value or value in {".", ".."} or "/" in value or "\x00" in value:
            raise FileManagerError("名称无效")
        return value

    @staticmethod
    def _temporary(parent_fd, prefix):
        for _ in range(10):
            name = prefix + secrets.token_hex(12)
            try:
                return os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600, dir_fd=parent_fd), name
            except FileExistsError:
                continue
        raise FileManagerError("无法创建临时文件")

    @staticmethod
    def _unlink_temp(fd, name):
        try:
            os.unlink(name, dir_fd=fd)
        except FileNotFoundError:
            pass

    def create_directory(self, virtual_parent: str, name: str, root: Path) -> str:
        name = self._validate_name(name)
        with self._item(virtual_parent, root, directory=True, traverse=True) as (fd, parts):
            try:
                os.mkdir(name, 0o750, dir_fd=fd)
            except FileExistsError as exc:
                raise FileManagerError("同名文件或目录已存在") from exc
            except PermissionError as exc:
                raise FileAccessDenied("没有在该目录中新建内容的系统权限") from exc
            return self.virtual_path(root.joinpath(*parts, name), root)

    def upload(self, virtual_parent: str, filename: str, source: BinaryIO, root: Path) -> str:
        name = self._validate_name(filename)
        with self._item(virtual_parent, root, directory=True, traverse=True) as (fd, parts):
            try:
                temporary_fd, temporary_name = self._temporary(fd, ".upload-")
                try:
                    total = 0
                    with os.fdopen(os.dup(temporary_fd), "wb") as output:
                        while True:
                            chunk = source.read(1024 * 1024)
                            if not chunk:
                                break
                            total += len(chunk)
                            if total > self.max_upload_bytes:
                                raise FileManagerError("上传文件超过大小限制")
                            output.write(chunk)
                    os.fchmod(temporary_fd, 0o640)
                    os.link(temporary_name, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                finally:
                    os.close(temporary_fd)
                    self._unlink_temp(fd, temporary_name)
            except FileExistsError as exc:
                raise FileManagerError("同名文件或目录已存在") from exc
            except PermissionError as exc:
                raise FileAccessDenied("没有在该目录中上传文件的系统权限") from exc
            return self.virtual_path(root.joinpath(*parts, name), root)

    def rename(self, virtual_path: str, new_name: str, root: Path) -> str:
        if not self._parts((virtual_path or "/").strip()):
            raise FileManagerError("不能重命名根目录")
        name = self._validate_name(new_name)
        with self._parent(virtual_path, root) as (fd, parts, old):
            try:
                os.stat(old, dir_fd=fd, follow_symlinks=False)
                try:
                    os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    raise FileManagerError("同名文件或目录已存在")
                os.rename(old, name, src_dir_fd=fd, dst_dir_fd=fd)
            except PermissionError as exc:
                raise FileAccessDenied("没有重命名该项目的系统权限") from exc
            return self.virtual_path(root.joinpath(*parts, name), root)

    @classmethod
    def _remove_tree(cls, parent_fd, name):
        fd = os.open(name, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=parent_fd)
        try:
            with os.scandir(fd) as entries:
                for child in entries:
                    if child.is_dir(follow_symlinks=False):
                        cls._remove_tree(fd, child.name)
                    else:
                        os.unlink(child.name, dir_fd=fd)
        finally:
            os.close(fd)
        os.rmdir(name, dir_fd=parent_fd)

    def delete(self, virtual_path: str, root: Path) -> None:
        if not self._parts((virtual_path or "/").strip()):
            raise FileManagerError("不能删除根目录")
        with self._parent(virtual_path, root) as (fd, _, name):
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    self._remove_tree(fd, name)
                else:
                    os.unlink(name, dir_fd=fd)
            except PermissionError as exc:
                raise FileAccessDenied("没有删除该项目的系统权限") from exc

    @contextmanager
    def open_download(self, virtual_path: str, root: Path):
        with self._item(virtual_path, root) as (fd, parts):
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise FileManagerError("目标路径不是文件")
            with os.fdopen(os.dup(fd), "rb") as source:
                yield source, (parts[-1] if parts else root.name)


def _stop_worker(proc):
    """Reap a worker even if its socket is abandoned during a disconnect."""
    try:
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=1)


class _FramedSource:
    """Require an explicit end marker before committing a streamed edit/upload."""

    def __init__(self, wire):
        self.wire = wire

    def read(self, size):
        header = self.wire.read(4)
        if len(header) != 4:
            raise FileManagerError("上传数据传输中断")
        length = int.from_bytes(header, "big")
        if length > min(size, 1024 * 1024):
            raise FileManagerError("上传数据帧无效")
        if not length:
            return b""
        data = self.wire.read(length)
        if len(data) != length:
            raise FileManagerError("上传数据传输中断")
        return data


class _UserFiles:
    """Request-scoped adapter that runs each operation in a dropped-credential child."""

    def __init__(self, manager, username, uid, gid):
        self.manager, self.username, self.uid, self.gid = manager, username, uid, gid

    def _request(self, action, root, args, source=None):
        parent, child = socket.socketpair()
        command = [sys.executable, "-I", "-c",
                   "import sys; sys.path.insert(0, sys.argv.pop(1)); "
                   "from openhpc_webui.services.file_manager import _worker; _worker()",
                   _CODE_ROOT, str(child.fileno()), self.username, str(self.uid), str(self.gid),
                   str(root), action, str(self.manager.max_upload_bytes),
                   str(self.manager.max_edit_bytes), json.dumps(args)]
        try:
            proc = subprocess.Popen(command, pass_fds=(child.fileno(),), stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    cwd="/", env={"PATH": os.defpath, "LANG": "C.UTF-8"})
        except OSError as exc:
            parent.close()
            child.close()
            raise FileManagerError("无法启动用户文件服务") from exc
        child.close()
        reader = parent.makefile("rb")
        streaming = False
        try:
            if source is not None:
                total = 0
                limit = self.manager.max_upload_bytes if action == "upload" else self.manager.max_edit_bytes
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > limit:
                        raise FileManagerError("上传文件超过大小限制" if action == "upload" else "编辑内容超过大小限制")
                    parent.sendall(len(chunk).to_bytes(4, "big"))
                    parent.sendall(chunk)
                parent.sendall(b"\x00\x00\x00\x00")
            parent.shutdown(socket.SHUT_WR)
            header_limit = 1024 * 1024
            if action == "read":
                header_limit = max(header_limit, 6 * self.manager.max_edit_bytes + 65536)
            header = reader.readline(header_limit + 1)
            if not header.endswith(b"\n"):
                raise FileManagerError("用户文件服务异常结束")
            response = json.loads(header)
            if "error" in response:
                error = FileAccessDenied if response.get("denied") else FileManagerError
                raise error(response["error"])
            if action == "download":
                streaming = True
                return reader, parent, proc, response["name"]
            return response["result"]
        except (OSError, ValueError) as exc:
            raise FileManagerError("用户文件服务异常结束") from exc
        finally:
            if not streaming:
                reader.close()
                parent.close()
                _stop_worker(proc)

    def list_directory(self, path, root, *, show_hidden=False, cursor=0, limit=100):
        return self._request("list", root, [path, show_hidden, cursor, limit])

    def read_text(self, path, root):
        return self._request("read", root, [path])

    def write_text(self, path, content, root):
        self._request("write", root, [path], source=io.BytesIO(content.encode("utf-8")))

    def create_directory(self, path, name, root):
        return self._request("mkdir", root, [path, name])

    def upload(self, path, filename, source, root):
        return self._request("upload", root, [path, filename], source=source)

    def rename(self, path, name, root):
        return self._request("rename", root, [path, name])

    def delete(self, path, root):
        self._request("delete", root, [path])

    def submit_sbatch(self, path, root):
        return self._request("sbatch", root, [path])

    def extract_archive(self, path, root, *, into_subdir=True):
        return self._request("extract", root, [path, bool(into_subdir)])

    @contextmanager
    def open_download(self, path, root):
        reader, conn, proc, name = self._request("download", root, [path])
        try:
            yield reader, name
        finally:
            if proc.poll() is None:
                proc.terminate()
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            reader.close()
            conn.close()
            _stop_worker(proc)


def _worker():
    sock_fd, username, uid, gid, root, action, upload_limit, edit_limit, raw_args = sys.argv[1:]
    sock = socket.socket(fileno=int(sock_fd))
    try:
        uid, gid = int(uid), int(gid)
        if os.geteuid() == 0:
            identity = pwd.getpwnam(username)
            if identity.pw_uid != uid or identity.pw_gid != gid or uid == 0:
                raise FileAccessDenied("用户系统身份与账户记录不一致")
            os.setgroups(os.getgrouplist(username, gid))
            os.setgid(gid)
            os.setuid(uid)
        else:
            if (os.getuid(), os.geteuid(), os.getegid()) != (uid, uid, gid):
                raise FileAccessDenied("文件服务无法切换至用户身份")
            local = pwd.getpwuid(uid)
            if local.pw_gid != gid or not set(os.getgroups()).issubset(
                os.getgrouplist(local.pw_name, gid)
            ):
                raise FileAccessDenied("用户系统身份与账户记录不一致")
        manager = FileManager(int(upload_limit), int(edit_limit))
        root = Path(root)
        args = json.loads(raw_args)
        if action == "list":
            result = manager.list_directory(args[0], root, show_hidden=args[1], cursor=args[2], limit=args[3])
        elif action == "read":
            result = manager.read_text(args[0], root)
        elif action == "write":
            with sock.makefile("rb") as wire:
                source = _FramedSource(wire)
                chunks = []
                total = 0
                while True:
                    chunk = source.read(min(1024 * 1024, manager.max_edit_bytes + 1))
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > manager.max_edit_bytes:
                        raise FileManagerError("编辑内容超过大小限制")
                    chunks.append(chunk)
            manager.write_text(args[0], b"".join(chunks).decode("utf-8"), root)
            result = None
        elif action == "mkdir":
            result = manager.create_directory(args[0], args[1], root)
        elif action == "upload":
            with sock.makefile("rb") as wire:
                result = manager.upload(args[0], args[1], _FramedSource(wire), root)
        elif action == "rename":
            result = manager.rename(args[0], args[1], root)
        elif action == "delete":
            result = manager.delete(args[0], root)
        elif action == "sbatch":
            result = manager.submit_sbatch(args[0], root)
        elif action == "extract":
            result = manager.extract_archive(args[0], root, into_subdir=bool(args[1]))
        elif action == "download":
            with manager.open_download(args[0], root) as (source, name):
                sock.sendall(json.dumps({"name": name}).encode() + b"\n")
                with source:
                    shutil.copyfileobj(source, sock.makefile("wb", buffering=0), 1024 * 1024)
            return
        else:
            raise FileManagerError("无效文件操作")
        sock.sendall(json.dumps({"result": result}).encode() + b"\n")
    except (FileManagerError, OSError, KeyError, UnicodeError) as exc:
        error = str(exc) if isinstance(exc, FileManagerError) else "文件操作失败"
        try:
            sock.sendall(json.dumps({"error": error, "denied": isinstance(exc, (FileAccessDenied, PermissionError))}).encode() + b"\n")
        except OSError:
            pass
    finally:
        sock.close()

