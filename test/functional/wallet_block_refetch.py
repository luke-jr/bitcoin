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
from test_framework.messages import CBlock, from_hex, msg_block
from test_framework.p2p import P2PDataStore, p2p_lock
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
FILTER_NODE_ARGS = PRUNED_NODE_ARGS + ["-blockfilterindex", "-keypool=1"]
RANGE_XPRV = "tprv8ZgxMBicQKsPd7Uf69XL1XwhmjHopUGep8GuEiJDZmbQz6o58LninorQAfcKZWARbtRtfnLcJ5MQ2AtHcQJCCRUcMRvmDUjyEmNUWwx8UbK"


class RefetchPeer(P2PDataStore):
    def __init__(self):
        super().__init__()
        self.pending = []
        self.withhold = False
        self.held_blocks = set()

    def on_getdata(self, message):
        for inv in message.inv:
            if self.withhold or inv.hash in self.held_blocks:
                self.pending.append(inv)
            else:
                self.getdata_requests.append(inv.hash)
                self.send_message(msg_block(self.block_store[inv.hash]))


class WalletBlockRefetchTest(BitcoinTestFramework):
    def add_options(self, parser):
        self.add_wallet_options(parser, legacy=False)

    def set_test_params(self):
        self.num_nodes = 3
        self.setup_clean_chain = True
        # node0: pruned, refetching; node1: archive peer; node2: pruned with block filters
        self.extra_args = [PRUNED_NODE_ARGS, [], FILTER_NODE_ARGS]

    def skip_test_if_missing_module(self):
        self.skip_if_no_wallet()

    def run_test(self):
        node0, node1, node2 = self.nodes
        # Give the funding blocks old timestamps, so that descriptor imports
        # with timestamp "now" (which look back two hours) don't rescan them.
        node1.setmocktime(node1.getblockheader(node1.getbestblockhash())["time"] + 1)
        self.wallet = MiniWallet(node1)
        self.generate(self.wallet, 200)

        self.privkey, pubkey = generate_keypair(wif=True)
        self.log.info("Back up wallets synced before the funding blocks")
        self.old_backup = self.create_backup(f"wpkh({self.privkey})", "old")
        other_privkey, _ = generate_keypair(wif=True)
        self.irrelevant_backup = self.create_backup(f"wpkh({other_privkey})", "irrelevant")

        self.wallet.send_to(from_node=node1, scriptPubKey=key_to_p2wpkh_script(pubkey), amount=100_000_000)
        self.generate(node1, 1)
        self.funding_height = node1.getblockcount()

        # Fund a ranged descriptor at indexes 0, 1 and 0 in consecutive blocks
        self.range_desc = descsum_create(f"wpkh({RANGE_XPRV}/0/*)")
        addresses = node1.deriveaddresses(self.range_desc, [0, 1])
        for address in (addresses[0], addresses[1], addresses[0]):
            self.wallet.send_to(from_node=node1, scriptPubKey=bytes.fromhex(node1.validateaddress(address)["scriptPubKey"]), amount=100_000_000)
            self.generate(node1, 1)
        self.range_height = self.funding_height + 1

        self.generate(node1, 416)
        node1.setmocktime(0)
        self.generate(node1, 300)

        self.log.info("Prune the pruned nodes well past the funding blocks")
        for node in (node0, node2):
            node.pruneblockchain(500)
            assert node.getblockchaininfo()["pruneheight"] > self.funding_height + 40
        self.disconnect_nodes(1, 2)

        # Re-fetched blocks are stored alongside recent blocks, so they stay
        # available: run tests needing specific pruned blocks first.
        self.test_rescanblockchain()
        self.test_parallel_rescan()
        self.test_load_options()
        self.test_import_rescan()
        self.test_load_wallet()
        self.test_descriptor_growth_lock()
        self.test_filter_index_without_refetch()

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

    def import_wallet(self, name, node=None):
        node = node or self.nodes[0]
        node.createwallet(wallet_name=name, blank=True)
        wallet = node.get_wallet_rpc(name)
        assert_equal(wallet.importdescriptors([{"desc": descsum_create(f"wpkh({self.privkey})"), "timestamp": "now"}])[0]["success"], True)
        assert_equal(wallet.getbalance(), 0)
        return wallet

    def refetch_prune_locks(self, node):
        return [lock for lock in node.listprunelocks()["prune_locks"] if lock["desc"] == "Block refetch in progress"]

    def test_rescanblockchain(self):
        node0, node1, _ = self.nodes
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

    def test_parallel_rescan(self):
        node0, node1, _ = self.nodes
        self.log.info("A rescan requests multiple blocks before receiving any")
        start, stop = self.funding_height + 30, self.funding_height + 36
        hashes = [node1.getblockhash(height) for height in range(start, stop + 1)]
        peer = node0.add_p2p_connection(RefetchPeer())
        with p2p_lock:
            peer.block_store = {int(blockhash, 16): from_hex(CBlock(), node1.getblock(blockhash, 0)) for blockhash in hashes}
            peer.withhold = True
        wallet = self.import_wallet("parallel")
        with ThreadPoolExecutor(max_workers=1) as executor:
            scan_rpc = get_rpc_proxy(node0.url + "/wallet/parallel", node0.index)
            scan = executor.submit(scan_rpc.rescanblockchain, start, stop)
            self.wait_until(lambda: len(peer.pending) == len(hashes))
            locks = self.refetch_prune_locks(node0)
            assert_equal(len(locks), 1)
            assert_equal(locks[0]["height"], [start, stop])
            assert_equal(locks[0]["temporary"], True)

            self.log.info("Aborting a rescan interrupts its pending parallel downloads")
            assert_equal(wallet.abortrescan(), True)
            assert_raises_rpc_error(-1, "Rescan aborted", scan.result, timeout=5)
        assert_equal(self.refetch_prune_locks(node0), [])

        with p2p_lock:
            peer.withhold = False
            peer.pending.clear()
        assert_equal(wallet.rescanblockchain(start, stop), {"start_height": start, "stop_height": stop})
        with p2p_lock:
            assert_equal(set(peer.getdata_requests), set(int(blockhash, 16) for blockhash in hashes))
        node0.unloadwallet("parallel")
        node0.disconnect_p2ps()

    def test_descriptor_growth_lock(self):
        _, node1, node2 = self.nodes
        self.log.info("Blocks matching a descriptor's range only once it grows are still fetched, without releasing the batch prune lock")
        start = self.range_height
        node2.createwallet(wallet_name="range", blank=True)
        wallet = node2.get_wallet_rpc("range")
        assert_equal(wallet.importdescriptors([{"desc": self.range_desc, "timestamp": "now", "active": True, "range": [0, 0]}])[0]["success"], True)
        hashes = [node1.getblockhash(height) for height in range(start, start + 3)]
        blocks = [from_hex(CBlock(), node1.getblock(blockhash, 0)) for blockhash in hashes]
        peer = node2.add_p2p_connection(RefetchPeer())
        with p2p_lock:
            peer.block_store = {int(blockhash, 16): block for blockhash, block in zip(hashes, blocks)}
            peer.held_blocks.add(int(hashes[1], 16))

        with ThreadPoolExecutor(max_workers=1) as executor:
            scan_rpc = get_rpc_proxy(node2.url + "/wallet/range", node2.index)
            scan = executor.submit(scan_rpc.rescanblockchain, start, start + 2)
            self.wait_until(lambda: len(peer.pending) == 1)
            assert_equal(sorted(lock["height"] for lock in self.refetch_prune_locks(node2)), [[start, start + 2], [start + 1, start + 1]])
            node2.pruneblockchain(500)
            with p2p_lock:
                peer.send_message(msg_block(blocks[1]))
                peer.pending.clear()
            assert_equal(scan.result(timeout=5), {"start_height": start, "stop_height": start + 2})
        assert_equal(wallet.getbalance(), Decimal("3"))
        assert_equal(self.refetch_prune_locks(node2), [])
        node2.unloadwallet("range")
        node2.disconnect_p2ps()

    def test_filter_index_without_refetch(self):
        node2 = self.nodes[2]
        self.restart_node(2, extra_args=FILTER_NODE_ARGS + ["-refetchblocks=0"])
        self.log.info("Without refetching, a block filter index allows rescanning pruned blocks irrelevant to the wallet")
        wallet = self.import_wallet("filter", node2)
        start, stop = self.funding_height + 10, self.funding_height + 20
        assert_equal(wallet.rescanblockchain(start, stop), {"start_height": start, "stop_height": stop})
        assert_raises_rpc_error(-1, "Rescan failed", wallet.rescanblockchain, self.funding_height - 1, self.funding_height + 1)

        self.log.info("Without refetching, a block filter index allows loading wallets missing only irrelevant pruned blocks")
        node2.restorewallet("irrelevant", self.irrelevant_backup)
        assert_raises_rpc_error(-4, "Failed to rescan the wallet during initialization", node2.restorewallet, "old", self.old_backup)
        assert "old" not in node2.listwallets()


if __name__ == '__main__':
    WalletBlockRefetchTest(__file__).main()
