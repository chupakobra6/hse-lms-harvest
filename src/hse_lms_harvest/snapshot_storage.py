"""Share unchanged render blocks using independent copy-on-write files when supported."""

from __future__ import annotations

import ctypes
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


def clone_file(source: Path, destination: Path) -> bool:
    """Use macOS clonefile; unsupported platforms and filesystems use normal output."""
    if sys.platform != "darwin":
        return False
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        clone = libc.clonefile
        clone.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
        clone.restype = ctypes.c_int
        return (
            clone(os.fsencode(source), os.fsencode(destination), 0xA) == 0
        )  # CLONE_NOFOLLOW_ANY | CLONE_NOOWNERCOPY
    except (AttributeError, OSError):
        return False


def xattrs(path: Path) -> dict[bytes, bytes]:
    """Read Darwin extended attributes for conservative comparison."""
    libc = ctypes.CDLL(None, use_errno=True)
    list_xattr = libc.listxattr
    list_xattr.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
    list_xattr.restype = ctypes.c_ssize_t
    get = libc.getxattr
    get.argtypes = [
        ctypes.c_char_p,
        ctypes.c_char_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_uint32,
        ctypes.c_int,
    ]
    get.restype = ctypes.c_ssize_t
    name = os.fsencode(path)
    size = list_xattr(name, None, 0, 0)
    if size < 0:
        raise OSError(ctypes.get_errno(), "listxattr failed")
    if not size:
        return {}
    buf = ctypes.create_string_buffer(size)
    read = list_xattr(name, buf, size, 0)
    if read < 0:
        raise OSError(ctypes.get_errno(), "listxattr failed")
    result = {}
    for key in filter(None, buf.raw[:read].split(b"\0")):
        length = get(name, key, None, 0, 0, 0)
        if length < 0:
            raise OSError(ctypes.get_errno(), "getxattr failed")
        value = ctypes.create_string_buffer(length)
        if get(name, key, value, length, 0, 0) != length:
            raise OSError(ctypes.get_errno(), "getxattr failed")
        result[key] = value.raw[:length]
    return result


def has_acl(path: Path) -> bool:
    import errno

    libc = ctypes.CDLL(None, use_errno=True)
    get_acl = libc.acl_get_link_np
    get_acl.argtypes = [ctypes.c_char_p, ctypes.c_int]
    get_acl.restype = ctypes.c_void_p
    free = libc.acl_free
    free.argtypes = [ctypes.c_void_p]
    ctypes.set_errno(0)
    acl = get_acl(os.fsencode(path), 0x100)  # ACL_TYPE_EXTENDED
    if acl:
        free(acl)
        return True
    if ctypes.get_errno() == errno.ENOENT:
        return False
    raise OSError(ctypes.get_errno(), "acl_get_link_np failed")


class RenderWriter:
    def __init__(self, out_dir: Path, previous_dir: Path | None) -> None:
        self.out_dir = out_dir
        self.previous_dir = previous_dir
        self.count = 0
        self.shared_bytes = 0

    def write(self, path: Path, text: str) -> None:
        if self.out_dir.is_symlink() or path.is_symlink() or path.parent.is_symlink():
            raise OSError("render destination must not be a symlink")
        path.parent.mkdir(parents=True, exist_ok=True)
        data = text.encode("utf-8")
        if path.exists():
            # Rerenders follow the existing contract; no post-publication clone replacement.
            path.write_bytes(data)
            return
        if self.previous_dir and sys.platform == "darwin":
            previous = self.previous_dir / path.relative_to(self.out_dir)
            try:
                if (
                    not self.previous_dir.is_symlink()
                    and not previous.parent.is_symlink()
                    and not previous.is_symlink()
                    and previous.is_file()
                    and previous.read_bytes() == data
                ):
                    with TemporaryDirectory(prefix=".snapshot-clone-", dir=path.parent) as tmp:
                        tmpdir = Path(tmp)
                        probe = tmpdir / "permissions"
                        probe.touch(mode=0o666)
                        probe_stat = probe.stat()
                        default_mode = probe_stat.st_mode & 0o7777
                        cloned = tmpdir / "cloned"
                        if (
                            clone_file(previous, cloned)
                            and not cloned.is_symlink()
                            and cloned.read_bytes() == data
                        ):
                            os.chmod(cloned, default_mode)
                            os.utime(cloned, ns=(probe_stat.st_atime_ns, probe_stat.st_mtime_ns))
                            # Use normal writes when inherited ACLs or metadata differ.
                            clone_stat = cloned.stat()
                            if (
                                probe_stat.st_flags != clone_stat.st_flags
                                or probe_stat.st_uid != clone_stat.st_uid
                                or probe_stat.st_gid != clone_stat.st_gid
                                or has_acl(path.parent)
                                or has_acl(probe)
                                or has_acl(cloned)
                                or xattrs(cloned) != xattrs(probe)
                            ):
                                raise OSError("clone metadata differs from a fresh file")
                            # link is only an exclusive publication of this private clone;
                            # the temporary link is immediately unlinked on context exit.
                            os.link(cloned, path)
                            self.count += 1
                            self.shared_bytes += len(data)
                            return
            except FileExistsError:
                raise
            except (OSError, AttributeError):
                # Unsupported clone/xattrs: write the full independent output below.
                pass
        # Exclusive creation prevents a concurrent file from being replaced.
        with path.open("xb") as stream:
            stream.write(data)
