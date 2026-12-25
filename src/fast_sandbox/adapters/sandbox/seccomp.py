"""Build the seccomp filter (classic BPF) that bwrap loads with ``--seccomp``.

Allow by default, deny system calls that reach the kernel's mount, tracing, module and key
interfaces, and deny creating further user namespaces.
"""

from __future__ import annotations

import struct

_LOAD = 0x20  # BPF_LD | BPF_W | BPF_ABS
_JEQ = 0x15
_JGE = 0x35
_JSET = 0x45
_RET = 0x06
_ALLOW = 0x7FFF0000
_KILL = 0x80000000
_ERRNO = 0x00050000
_CLONE_NEWUSER = 0x10000000
# Linux values; the errno module would give those of the machine building the filter.
_EPERM = 1
_ENOSYS = 38

_ARCH = {"x86_64": 0xC000003E, "aarch64": 0xC00000B7}
# name: (x86_64, aarch64)
_DENIED = {
    "ptrace": (101, 117),
    "process_vm_readv": (310, 270),
    "process_vm_writev": (311, 271),
    "mount": (165, 40),
    "umount2": (166, 39),
    "pivot_root": (155, 41),
    "open_tree": (428, 428),
    "move_mount": (429, 429),
    "fsopen": (430, 430),
    "fsconfig": (431, 431),
    "fsmount": (432, 432),
    "fspick": (433, 433),
    "mount_setattr": (442, 442),
    "setns": (308, 268),
    "keyctl": (250, 219),
    "add_key": (248, 217),
    "request_key": (249, 218),
    "bpf": (321, 280),
    "perf_event_open": (298, 241),
    "userfaultfd": (323, 282),
    "kexec_load": (246, 104),
    "kexec_file_load": (320, 294),
    "init_module": (175, 105),
    "finit_module": (313, 273),
    "delete_module": (176, 106),
    "open_by_handle_at": (304, 265),
    "reboot": (169, 142),
    "swapon": (167, 224),
    "swapoff": (168, 225),
}
_CLONE = (56, 220)
_UNSHARE = (272, 97)
_CLONE3 = 435


def _op(code: int, value: int, jt: int = 0, jf: int = 0) -> bytes:
    return struct.pack("=HBBI", code, jt, jf, value)


def build_filter(machine: str) -> bytes:
    if machine not in _ARCH:
        raise ValueError(f"unsupported architecture for seccomp: {machine}")
    column = 0 if machine == "x86_64" else 1
    deny = _ERRNO | _EPERM
    program = [
        _op(_LOAD, 4),  # seccomp_data.arch
        _op(_JEQ, _ARCH[machine], jt=1),
        _op(_RET, _KILL),
        _op(_LOAD, 0),  # seccomp_data.nr
    ]
    if machine == "x86_64":  # the x32 ABI would bypass the numbers below
        program += [_op(_JGE, 0x40000000, jf=1), _op(_RET, deny)]
    for numbers in _DENIED.values():
        program += [_op(_JEQ, numbers[column], jf=1), _op(_RET, deny)]
    # clone3 passes flags in memory that BPF cannot read; ENOSYS makes libc use clone.
    program += [_op(_JEQ, _CLONE3, jf=1), _op(_RET, _ERRNO | _ENOSYS)]
    for numbers in (_CLONE, _UNSHARE):
        program += [
            _op(_JEQ, numbers[column], jf=4),
            _op(_LOAD, 16),  # low word of args[0]
            _op(_JSET, _CLONE_NEWUSER, jf=1),
            _op(_RET, deny),
            _op(_RET, _ALLOW),
        ]
    program.append(_op(_RET, _ALLOW))
    return b"".join(program)
