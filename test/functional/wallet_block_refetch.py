#!/usr/bin/env python3
# Copyright (c) 2026 The Bitcoin Knots developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or http://www.opensource.org/licenses/mit-license.php.
"""Test wallet rescans re-fetching pruned blocks from peers."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import http.client
import json
import shutil
import urllib.parse

from test_framework.descriptors import descsum_create
from test_framework.script_util import key_to_p2wpkh_script
from test_framework.test_framework import BitcoinTestFramework
from test_framework.util import (
    assert_equal,
    assert_raises_rpc_error,
    get_rpc_proxy,
    p2p_port,
    reset_http_connection,
    str_to_b64str,
)
from test_framework.wallet import MiniWallet
from test_framework.wallet_util import generate_keypair

PRUNED_NODE_ARGS = ["-fastprune", "-prune=1"]


class WalletBlockRefetchTest(BitcoinTestFramework):
    def add_options(self, parser):
        self.add_wallet_options(parser, legacy=False)

    def set_test_params(self):
        self.num_nodes = 2
        self.setup_clean_chain = True
        # node0: pruned, refetching; node1: archive peer
        self.extra_args = [PRUNED_NODE_ARGS, []]

    def skip_test_if_missing_module(self):
        self.skip_if_no_wallet()

    def run_test(self):
        node0, node1 = self.nodes
        # Give the funding blocks old timestamps, so that descriptor imports
        # with timestamp "now" (which look back two hours) don't rescan them.
        node1.setmocktime(node1.getblockheader(node1.getbestblockhash())["time"] + 1)
        self.wallet = MiniWallet(node1)
        self.generate(self.wallet, 200)

        self.privkey, pubkey = generate_keypair(wif=True)
        self.log.info("Back up wallets synced before the funding blocks")
        self.old_backup = self.create_backup(f"wpkh({self.privkey})", "old")

        self.wallet.send_to(from_node=node1, scriptPubKey=key_to_p2wpkh_script(pubkey), amount=100_000_000)
        self.generate(node1, 1)
        self.funding_height = node1.getblockcount()

        self.generate(node1, 419)
        node1.setmocktime(0)
        self.generate(node1, 300)

        self.log.info("Prune node0 well past the funding block")
        node0.pruneblockchain(500)
        assert node0.getblockchaininfo()["pruneheight"] > self.funding_height + 10

        # Re-fetched blocks are stored alongside recent blocks, so they stay
        # available: run tests needing specific pruned blocks first.
        self.test_rescanblockchain()
        self.test_load_options()
        self.test_import_rescan()
        self.test_load_wallet()

    def create_backup(self, desc, name):
        node0 = self.nodes[0]
        node0.createwallet(wallet_name=name, blank=True)
        wallet = node0.get_wallet_rpc(name)
        assert_equal(wallet.importdescriptors([{"desc": descsum_create(desc), "timestamp": "now"}])[0]["success"], True)
        backup = self.options.tmpdir + f"/{name}.bak"
        wallet.backupwallet(backup)
        node0.unloadwallet(name)
        return backup

    def copy_old_wallet(self, node, name):
        (node.wallets_path / name).mkdir()
        shutil.copyfile(self.old_backup, node.wallets_path / name / "wallet.dat")

    def import_wallet(self, name):
        node = self.nodes[0]
        node.createwallet(wallet_name=name, blank=True)
        wallet = node.get_wallet_rpc(name)
        assert_equal(wallet.importdescriptors([{"desc": descsum_create(f"wpkh({self.privkey})"), "timestamp": "now"}])[0]["success"], True)
        assert_equal(wallet.getbalance(), 0)
        return wallet

    def refetch_prune_locks(self, node):
        return [lock for lock in node.listprunelocks()["prune_locks"] if lock["desc"] == "Block refetch in progress"]

    def test_rescanblockchain(self):
        node0, node1 = self.nodes
        wallet = self.import_wallet("rescan")
        start, stop = self.funding_height - 1, self.funding_height + 1

        self.log.info("rescanblockchain fails on pruned blocks when refetching is disabled")
        assert_raises_rpc_error(-1, "Can't rescan beyond pruned data", wallet.rescanblockchain, start, stop, {"refetch_blocks": False})
        assert_raises_rpc_error(-1, "Can't rescan beyond pruned data", wallet.rescanblockchain, start_height=start, stop_height=stop, refetch_blocks=False)

        self.log.info("rescanblockchain fails once its cumulative refetch timeout expires")
        node0.setnetworkactive(False)
        assert_raises_rpc_error(-1, "Rescan failed", wallet.rescanblockchain, start, stop, {"refetch_timeout": 500})

        self.log.info("Aborting a rescan interrupts a pending block refetch")
        with ThreadPoolExecutor(max_workers=1) as executor:
            scan_rpc = get_rpc_proxy(node0.url + "/wallet/rescan", node0.index)
            scan = executor.submit(scan_rpc.rescanblockchain, start, stop)
            self.wait_until(lambda: wallet.getwalletinfo()["scanning"])
            assert_equal(wallet.abortrescan(), True)
            assert_raises_rpc_error(-1, "Rescan aborted", scan.result, timeout=5)
        node0.setnetworkactive(True)
        self.connect_nodes(0, 1)

        self.log.info("rescanblockchain re-fetches pruned blocks")
        assert_raises_rpc_error(-1, "pruned data", node0.getblock, node1.getblockhash(self.funding_height), 0, {"refetch_blocks": False})
        assert_equal(wallet.rescanblockchain(start, stop), {"start_height": start, "stop_height": stop})
        assert_equal(wallet.getbalance(), Decimal("1"))
        assert_equal(node0.getblock(node1.getblockhash(self.funding_height), 0, {"refetch_blocks": False}), node1.getblock(node1.getblockhash(self.funding_height), 0))
        self.disconnect_nodes(0, 1)
        node0.unloadwallet("rescan")

    def test_import_rescan(self):
        node0 = self.nodes[0]
        request = [{"desc": descsum_create(f"wpkh({self.privkey})"), "timestamp": 0}]

        self.log.info("importdescriptors fails to rescan pruned blocks when refetching is disabled")
        node0.createwallet(wallet_name="import_disabled", blank=True)
        result = node0.get_wallet_rpc("import_disabled").importdescriptors(request, [], {"refetch_blocks": False})[0]
        assert_equal(result["success"], False)
        assert "Rescan failed for descriptor with timestamp 0" in result["error"]["message"]
        node0.unloadwallet("import_disabled")

        self.log.info("importdescriptors re-fetches pruned blocks")
        self.connect_nodes(0, 1)
        node0.createwallet(wallet_name="import", blank=True)
        wallet = node0.get_wallet_rpc("import")
        assert_equal(wallet.importdescriptors(request)[0]["success"], True)
        assert_equal(wallet.getbalance(), Decimal("1"))
        node0.unloadwallet("import")
        self.disconnect_nodes(0, 1)

    def test_load_wallet(self):
        node0 = self.nodes[0]
        self.log.info("Loading an old wallet at startup re-fetches pruned blocks")
        self.stop_node(0)
        self.copy_old_wallet(node0, "startup")
        self.start_node(0, extra_args=PRUNED_NODE_ARGS + ["-wallet=startup", f"-connect=127.0.0.1:{p2p_port(1)}"])
        assert_equal(node0.get_wallet_rpc("startup").getbalance(), Decimal("1"))
        self.restart_node(0)

        self.log.info("loadwallet and restorewallet re-fetch pruned blocks")
        self.connect_nodes(0, 1)
        self.copy_old_wallet(node0, "load")
        node0.loadwallet("load")
        assert_equal(node0.get_wallet_rpc("load").getbalance(), Decimal("1"))
        node0.restorewallet("restored", self.old_backup)
        assert_equal(node0.get_wallet_rpc("restored").getbalance(), Decimal("1"))
        node0.unloadwallet("load")
        node0.unloadwallet("restored")
        self.disconnect_nodes(0, 1)

    def test_load_options(self):
        node0 = self.nodes[0]
        self.log.info("Wallet loads and restores without refetching fail and leave the wallet unloaded")
        self.copy_old_wallet(node0, "noload")
        assert_raises_rpc_error(-4, "last wallet synchronisation goes beyond pruned data", node0.loadwallet, "noload", {"refetch_blocks": False})
        assert "noload" not in node0.listwallets()
        assert_raises_rpc_error(-4, "last wallet synchronisation goes beyond pruned data", node0.restorewallet, "norestore", self.old_backup, {"refetch_blocks": False})
        assert "norestore" not in node0.listwallets()

        self.log.info("Wallet loads fail once their refetch timeout expires")
        assert_raises_rpc_error(-4, "Failed to rescan the wallet during initialization", node0.loadwallet, "noload", {"refetch_timeout": 500})
        assert "noload" not in node0.listwallets()

        self.log.info("Closing or resetting the connection during a wallet load leaves it unloaded")
        url = urllib.parse.urlparse(node0.url)
        authpair = f'{url.username}:{url.password}'

        def active_loadwallet():
            return any(command["method"] == "loadwallet" for command in node0.getrpcinfo()["active_commands"])

        for reset in (False, True):
            conn = http.client.HTTPConnection(url.hostname, url.port)
            conn.request('POST', '/', json.dumps({"method": "loadwallet", "params": ["noload", {"load_on_startup": False}]}),
                         {"Authorization": f"Basic {str_to_b64str(authpair)}"})
            self.wait_until(active_loadwallet, timeout=5)
            self.wait_until(lambda: self.refetch_prune_locks(node0), timeout=5)
            if reset:
                reset_http_connection(conn)
            else:
                conn.close()
            self.wait_until(lambda: not active_loadwallet(), timeout=5)
            assert "noload" not in node0.listwallets()


if __name__ == '__main__':
    WalletBlockRefetchTest(__file__).main()
