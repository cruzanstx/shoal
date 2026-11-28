#!/usr/bin/env python3
"""Landlock-based read-only sandbox: no bwrap, no root, no packages.

Landlock is a Linux LSM (5.13+). A process builds a ruleset, adds the paths it may
write, restricts itself with `landlock_restrict_self`, then execs the worker. The
kernel then denies writes everywhere else, so the live plugin is unwritable no
matter what the worker does -- and there is nothing to install, because the
enforcement lives in the kernel.

Usage: landlock_ro.py <writable-root> -- <command...>
"""
import ctypes
import os
import stat
import sys

# landlock syscall numbers (x86_64 / aarch64 share these)
SYS_CREATE, SYS_ADD_RULE, SYS_RESTRICT = 444, 445, 446
LANDLOCK_CREATE_RULESET_VERSION = 1
LANDLOCK_RULE_PATH_BENEATH = 1

# Access rights (ABI v1-v3)
FS_EXECUTE = 1 << 0
FS_WRITE_FILE = 1 << 1
FS_READ_FILE = 1 << 2
FS_READ_DIR = 1 << 3
FS_REMOVE_DIR = 1 << 4
FS_REMOVE_FILE = 1 << 5
FS_MAKE_CHAR = 1 << 6
FS_MAKE_DIR = 1 << 7
FS_MAKE_REG = 1 << 8
FS_MAKE_SOCK = 1 << 9
FS_MAKE_FIFO = 1 << 10
FS_MAKE_BLOCK = 1 << 11
FS_MAKE_SYM = 1 << 12
FS_REFER = 1 << 13
FS_TRUNCATE = 1 << 14
FS_IOCTL_DEV = 1 << 15
LANDLOCK_ACCESS_FS_ALL_V3 = (1 << 16) - 1

ALL_WRITE = (FS_WRITE_FILE | FS_REMOVE_DIR | FS_REMOVE_FILE | FS_MAKE_DIR
             | FS_MAKE_REG | FS_MAKE_SOCK | FS_MAKE_FIFO | FS_MAKE_SYM
             | FS_REFER | FS_TRUNCATE)

libc = ctypes.CDLL(None, use_errno=True)
libc.syscall.restype = ctypes.c_long
libc.prctl.restype = ctypes.c_int


def _check(rc, what):
    if rc < 0:
        err = ctypes.get_errno()
        sys.exit(f"landlock {what} failed: {os.strerror(err)}")
    return rc


def abi_version() -> int:
    v = libc.syscall(SYS_CREATE, 0, 0, LANDLOCK_CREATE_RULESET_VERSION)
    return 0 if v < 0 else v


class RulesetAttr(ctypes.Structure):
    _fields_ = [("handled_access_fs", ctypes.c_uint64)]


class PathBeneath(ctypes.Structure):
    # Linux struct landlock_path_beneath_attr is __attribute__((packed)) (12 bytes:
    # u64 allowed_access + s32 parent_fd). Setting _layout_ = "ms" explicitly avoids
    # Python 3.14's DeprecationWarning on _pack_ while preserving the exact 12-byte
    # packed layout on Python 3.10-3.14+ (x86_64/aarch64).
    _layout_ = "ms"
    _pack_ = 1
    _fields_ = [("allowed_access", ctypes.c_uint64),
                ("parent_fd", ctypes.c_int32)]


def main(argv: list[str]) -> int:
    if len(argv) < 3 or "--" not in argv:
        sys.exit("usage: landlock_ro.py <writable-root> -- <command...>")
    split = argv.index("--")
    writable_roots = [p for p in argv[1:split] if p]
    cmd = argv[split + 1:]
    if not writable_roots:
        sys.exit("no writable root given")
    if not cmd:
        sys.exit("no command after --")

    abi = abi_version()
    if abi < 1:
        sys.exit("landlock is not available in this kernel")
    handled = ALL_WRITE if abi >= 2 else (ALL_WRITE & ~(FS_REFER | FS_TRUNCATE))
    # A right may only appear in a rule if the RULESET handles it first; adding
    # IOCTL_DEV to a rule while the ruleset does not handle it is EINVAL, which is
    # how the /dev/null rule failed on ABI 6.
    if abi >= 3:
        handled |= FS_IOCTL_DEV

    # The ruleset handles all write-ish rights; we then grant them beneath exactly
    # the given paths. Anything outside is write-denied by the kernel.
    attr = RulesetAttr(handled_access_fs=handled)
    rs = _check(libc.syscall(SYS_CREATE, ctypes.byref(attr),
                             ctypes.sizeof(attr), 0), "create_ruleset")

    # A worker needs somewhere for its own scratch and the standard devices even
    # when the caller names only the snapshot; grant them explicitly rather than
    # making every caller remember (denying /dev/null breaks ordinary programs).
    for p in writable_roots + ["/tmp", "/dev/null", "/dev/zero", "/dev/full",
                               "/dev/random", "/dev/urandom", "/dev/tty"]:
        if not os.path.exists(p):
            continue
        # The rights in a rule must be compatible with the entry's type: a
        # directory accepts MAKE_*/REMOVE_*, a regular file or device accepts only
        # WRITE_FILE/TRUNCATE (plus IOCTL_DEV from ABI 3). Passing the directory
        # mask for /dev/null is EINVAL, not a silent no-op.
        if os.path.isdir(p):
            allowed = handled
        else:
            allowed = FS_WRITE_FILE
            if abi >= 2:
                allowed |= FS_TRUNCATE
            if abi >= 3 and stat.S_ISCHR(os.stat(p).st_mode):
                allowed |= FS_IOCTL_DEV
        wd = os.open(p, os.O_PATH | os.O_CLOEXEC)
        rule = PathBeneath(allowed_access=allowed, parent_fd=wd)
        _check(libc.syscall(SYS_ADD_RULE, rs, LANDLOCK_RULE_PATH_BENEATH,
                            ctypes.byref(rule), 0), f"add_rule({p})")
        os.close(wd)

    # no_new_privs is a hard prerequisite for landlock_restrict_self
    PR_SET_NO_NEW_PRIVS = 38
    _check(libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0), "prctl(NO_NEW_PRIVS)")
    _check(libc.syscall(SYS_RESTRICT, rs, 0), "restrict_self")
    os.close(rs)

    try:
        os.execvpe(cmd[0], cmd, os.environ)
    except OSError as exc:
        sys.exit(f"exec failed: {exc}")


if __name__ == "__main__":
    sys.exit(main(sys.argv))
