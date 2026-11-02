#!/usr/bin/env python3
# Copyright (c) 2017-2022 The Bitcoin Core developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or http://www.opensource.org/licenses/mit-license.php.
"""Test wallet load on startup.

Verify that a bitcoind node can maintain list of wallets loading on startup
"""
import os
import stat

from test_framework.test_framework import BitcoinTestFramework
from test_framework.util import (
    assert_equal,
    assert_raises_rpc_error,
    is_dir_writable,
)


class WalletStartupTest(BitcoinTestFramework):
    def add_options(self, parser):
        self.add_wallet_options(parser)

    def set_test_params(self):
        self.setup_clean_chain = True
        self.num_nodes = 1
        self.supports_cli = True

    def skip_test_if_missing_module(self):
        self.skip_if_no_wallet()

    def setup_nodes(self):
        self.add_nodes(self.num_nodes)
        self.start_nodes()

    def test_load_unwritable_wallet(self, node):
        self.log.info("Test wallet load failure due to non-writable directory")
        wallet_name = "bad_permissions"

        node.createwallet(wallet_name)
        node.unloadwallet(wallet_name)

        dir_path = node.wallets_path / wallet_name
        original_dir_perms = dir_path.stat().st_mode
        os.chmod(dir_path, original_dir_perms & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))

        if is_dir_writable(dir_path):
            self.log.warning("Skipping load non-writable directory test: unable to enforce read-only permissions")
        else:
            # Ensure we don't load a wallet located in a non-writable directory.
            # The node will crash later on if we cannot write to disk.
            assert_raises_rpc_error(-4, f"Failed to open database in directory '{str(dir_path)}': directory is not writable", node.loadwallet, wallet_name)

        # Reset directory permissions for cleanup
        dir_path.chmod(original_dir_perms)

    def test_refetch_option_compatibility(self, node):
        self.log.info("Test legacy and options-object load_on_startup parameters")
        baseline = set(node.listwallets())
        node.createwallet(wallet_name="compat_source", load_on_startup=False)
        backup = node.datadir_path / "compat_source.bak"
        node.get_wallet_rpc("compat_source").backupwallet(backup)
        node.unloadwallet("compat_source", False)

        load_names = ["compat_load_positional", "compat_load_named", "compat_load_object"]
        for name in load_names:
            node.createwallet(wallet_name=name, load_on_startup=False)
            node.unloadwallet(name, False)
        node.loadwallet(load_names[0], True)
        node.loadwallet(filename=load_names[1], load_on_startup=True)
        node.loadwallet(load_names[2], {"load_on_startup": True, "refetch_blocks": False})

        restore_names = ["compat_restore_positional", "compat_restore_named", "compat_restore_object"]
        node.restorewallet(restore_names[0], backup, True)
        node.restorewallet(wallet_name=restore_names[1], backup_file=backup, load_on_startup=True)
        node.restorewallet(restore_names[2], backup, {"load_on_startup": True, "refetch_blocks": False})

        wallet = node.get_wallet_rpc(load_names[0])
        assert_equal(wallet.rescanblockchain(0, 0, {"refetch_blocks": False}), {"start_height": 0, "stop_height": 0})
        assert_equal(wallet.rescanblockchain(start_height=0, stop_height=0, refetch_blocks=False), {"start_height": 0, "stop_height": 0})

        self.restart_node(0)
        assert_equal(set(node.listwallets()), baseline | set(load_names + restore_names))
        for name in load_names + restore_names:
            node.unloadwallet(name, False)

    def run_test(self):
        self.log.info('Should start without any wallets')
        assert_equal(self.nodes[0].listwallets(), [])
        assert_equal(self.nodes[0].listwalletdir(), {'wallets': []})

        self.log.info('New default wallet should load by default when there are no other wallets')
        self.nodes[0].createwallet(wallet_name='', load_on_startup=False)
        self.restart_node(0)
        assert_equal(self.nodes[0].listwallets(), [''])

        self.log.info('Test load on startup behavior')
        self.nodes[0].createwallet(wallet_name='w0', load_on_startup=True)
        self.nodes[0].createwallet(wallet_name='w1', load_on_startup=False)
        self.nodes[0].createwallet(wallet_name='w2', load_on_startup=True)
        self.nodes[0].createwallet(wallet_name='w3', load_on_startup=False)
        self.nodes[0].createwallet(wallet_name='w4', load_on_startup=False)
        self.nodes[0].unloadwallet(wallet_name='w0', load_on_startup=False)
        self.nodes[0].unloadwallet(wallet_name='w4', load_on_startup=False)
        self.nodes[0].loadwallet(filename='w4', load_on_startup=True)
        assert_equal(set(self.nodes[0].listwallets()), set(('', 'w1', 'w2', 'w3', 'w4')))
        self.restart_node(0)
        assert_equal(set(self.nodes[0].listwallets()), set(('', 'w2', 'w4')))
        self.nodes[0].unloadwallet(wallet_name='', load_on_startup=False)
        self.nodes[0].unloadwallet(wallet_name='w4', load_on_startup=False)
        self.nodes[0].loadwallet(filename='w3', load_on_startup=True)
        self.nodes[0].loadwallet(filename='')
        self.restart_node(0)
        assert_equal(set(self.nodes[0].listwallets()), set(('w2', 'w3')))

        self.test_load_unwritable_wallet(self.nodes[0])
        self.test_refetch_option_compatibility(self.nodes[0])

if __name__ == '__main__':
    WalletStartupTest(__file__).main()
