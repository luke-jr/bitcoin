#!/usr/bin/env python3
# Copyright (c) 2026-present The Bitcoin Knots developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or https://www.opensource.org/licenses/mit-license.php.
"""Test NOCOW selection for block and undo files."""

import array
import ctypes
import errno
import os
from pathlib import Path
import sys

from test_framework.test_framework import BitcoinTestFramework
from test_framework.util import assert_equal


FS_NOCOW_FL = 0x00800000
FS_COMPR_FL = 0x00000004
BTRFS_SUPER_MAGIC = 0x9123683E
UNSUPPORTED_WARNING = "NOCOW was requested with -setnocow, but is not supported on this platform; continuing without setting NOCOW."


def supports_flag_ioctls():
    return sys.platform == "linux" and os.uname().machine in ("x86_64", "aarch64", "riscv64")


def is_btrfs(path):
    statfs = ctypes.CDLL(None, use_errno=True).statfs
    statfs.argtypes = [ctypes.c_char_p, ctypes.c_void_p]
    statfs.restype = ctypes.c_int
    result = (ctypes.c_long * 64)()
    if statfs(os.fsencode(path), ctypes.byref(result)):
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), path)
    return result[0] & 0xFFFFFFFF == BTRFS_SUPER_MAGIC


def file_flags(path):
    import fcntl
    getflags = 0x80000000 | (ctypes.sizeof(ctypes.c_long) << 16) | (ord('f') << 8) | 1
    flags = array.array('i', [0, 0])
    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.ioctl(fd, getflags, flags, True)
    finally:
        os.close(fd)
    return flags[0]


def set_file_flags(path, flags):
    import fcntl
    setflags = 0x40000000 | (ctypes.sizeof(ctypes.c_long) << 16) | (ord('f') << 8) | 2
    fd = os.open(path, os.O_RDONLY)
    try:
        fcntl.ioctl(fd, setflags, array.array('i', [flags, 0]))
    finally:
        os.close(fd)


class BlocksNoCowTest(BitcoinTestFramework):
    def set_test_params(self):
        self.setup_clean_chain = True
        self.num_nodes = 7

    def setup_network(self):
        self.add_nodes(self.num_nodes)
        self.blocksdir = Path(self.options.tmpdir) / "external-blocks"
        self.blocksdir.mkdir()
        self.compressed_auto = Path(self.options.tmpdir) / "compressed-auto"
        self.compressed_force = Path(self.options.tmpdir) / "compressed-force"
        self.compressed_all = Path(self.options.tmpdir) / "compressed-all"
        for path in (self.compressed_auto, self.compressed_force, self.compressed_all):
            path.mkdir()
            if supports_flag_ioctls() and is_btrfs(path):
                flags = file_flags(path)
                if flags & FS_NOCOW_FL:
                    flags &= ~FS_NOCOW_FL
                    set_file_flags(path, flags)
                set_file_flags(path, flags | FS_COMPR_FL)
        for node in self.nodes[1:3]:
            with node.bitcoinconf.open("a", encoding="utf-8") as conf:
                conf.write("\nsetnocow=0\n")
        with self.nodes[5].bitcoinconf.open("a", encoding="utf-8") as conf:
            conf.write("\nsetnocow=blocks\n")
        self.start_nodes([
            [f"-blocksdir={self.blocksdir}", "-blockfilterindex=1"],
            [],
            [f"-blocksdir={self.compressed_force}", "-setnocow=blocks"],
            ["-nosetnocow"],
            ["-setnocow=1"],
            [f"-blocksdir={self.compressed_auto}", "-setnocow=auto"],
            [f"-blocksdir={self.compressed_all}", "-setnocow=all"],
        ])

    def run_test(self):
        for node in self.nodes:
            self.generatetoaddress(node, 2, node.get_deterministic_priv_key().address, sync_fun=self.no_op)
        self.wait_until(lambda: self.nodes[0].getindexinfo()["basic block filter index"]["synced"])

        block_dirs = [
            self.blocksdir / self.chain / "blocks",
            self.nodes[1].blocks_path,
            self.compressed_force / self.chain / "blocks",
            self.nodes[3].blocks_path,
            self.nodes[4].blocks_path,
            self.compressed_auto / self.chain / "blocks",
            self.compressed_all / self.chain / "blocks",
        ]
        for block_dir in block_dirs:
            assert (block_dir / "blk00000.dat").is_file()
            assert (block_dir / "rev00000.dat").is_file()

        self.stop_node(1)
        for value in ("invalid", "blocks,wallets"):
            self.nodes[1].assert_start_raises_init_error(
                [f"-setnocow={value}"],
                f"Error: Invalid -setnocow value {value} (expected auto, 0, 1, blocks, or all).",
            )
        self.start_node(1, ["-setnocow=auto"])

        supported = self.config["components"].getboolean("HAVE_FILE_NOCOW", fallback=False)
        for i, node in enumerate(self.nodes):
            log = (node.chain_path / "debug.log").read_text(encoding="utf-8")
            assert_equal(log.count(UNSUPPORTED_WARNING), int(not supported and i in (2, 4, 6)))
        if not supported:
            for i in range(self.num_nodes):
                self.stop_node(i, expected_stderr=f"Warning: {UNSUPPORTED_WARNING}" if i in (2, 4, 6) else "")
            return

        if not supports_flag_ioctls():
            self.log.info("File-attribute checks require a supported Linux ioctl ABI")
            return

        try:
            parent_flags = [file_flags(path) for path in block_dirs]
        except OSError as error:
            if error.errno not in (errno.ENOTTY, errno.EOPNOTSUPP, errno.ENOSYS) or any(is_btrfs(path) for path in block_dirs):
                raise
            self.log.info("Filesystem does not expose file attributes")
            return

        for i, block_dir in enumerate(block_dirs):
            btrfs = is_btrfs(block_dir)
            preserves_compression = False
            if btrfs and i in (2, 5, 6):
                probe = block_dir / "nocow-probe"
                probe.touch()
                try:
                    try:
                        set_file_flags(probe, file_flags(probe) | FS_NOCOW_FL)
                    except OSError as error:
                        if error.errno not in (errno.EINVAL, errno.EOPNOTSUPP):
                            raise
                    else:
                        flags = file_flags(probe)
                        preserves_compression = bool(flags & FS_NOCOW_FL) and bool(flags & FS_COMPR_FL)
                finally:
                    probe.unlink()
            for name in ("blk00000.dat", "rev00000.dat"):
                flags = file_flags(block_dir / name)
                actual = bool(flags & FS_NOCOW_FL)
                inherited_nocow = bool(parent_flags[i] & FS_NOCOW_FL)
                if i in (2, 4, 6) and not btrfs:
                    if not actual and not inherited_nocow:
                        assert "NOCOW" in (self.nodes[i].chain_path / "debug.log").read_text(encoding="utf-8")
                    continue
                auto = i in (0, 5) and (preserves_compression or not (parent_flags[i] & FS_COMPR_FL))
                expected = inherited_nocow or (btrfs and (auto or i in (2, 4, 6)))
                assert_equal(actual, expected)
                if btrfs and i in (2, 5, 6):
                    assert_equal(bool(flags & FS_COMPR_FL), i == 5 or preserves_compression)

        index_dir = self.nodes[0].chain_path / "indexes" / "blockfilter" / "basic"
        filter_files = list(index_dir.glob("fltr*.dat"))
        assert_equal(len(filter_files), 1)
        assert_equal(bool(file_flags(filter_files[0]) & FS_NOCOW_FL), bool(file_flags(index_dir) & FS_NOCOW_FL))


if __name__ == '__main__':
    BlocksNoCowTest(__file__).main()
