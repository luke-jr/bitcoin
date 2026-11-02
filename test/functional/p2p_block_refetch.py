#!/usr/bin/env python3
# Copyright (c) 2026 The Bitcoin Knots developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or http://www.opensource.org/licenses/mit-license.php.
"""Test -refetchblocks: transparent re-fetching of pruned block data.

A pruned node normally fails requests needing pruned block data. With
-refetchblocks (default on), the missing blocks are transparently
re-fetched from suitable peers, stored (until re-pruned), and the request
completes normally.
"""

from concurrent.futures import ThreadPoolExecutor

from test_framework.blocktools import create_block, create_coinbase
from test_framework.messages import (
    CBlock,
    CBlockHeader,
    NODE_BLAKE2B,
    NODE_NETWORK_LIMITED,
    NODE_WITNESS,
    from_hex,
    msg_block,
    msg_headers,
)
from test_framework.p2p import P2PDataStore, p2p_lock
from test_framework.test_framework import BitcoinTestFramework
from test_framework.util import (
    assert_equal,
    assert_raises_rpc_error,
    get_rpc_proxy,
)
from test_framework.wallet import MiniWallet

PRUNED_NODE_ARGS = ["-fastprune", "-prune=1"]


class RefetchPeer(P2PDataStore):
    def __init__(self):
        super().__init__()
        self.pending = []
        self.withhold = False

    def on_getheaders(self, message):
        # Do not announce these blocks through ordinary headers sync.
        self.send_message(msg_headers([]))

    def on_getdata(self, message):
        if self.withhold:
            self.pending.extend(message.inv)
        else:
            super().on_getdata(message)


class BlockRefetchTest(BitcoinTestFramework):
    def set_test_params(self):
        self.num_nodes = 2
        self.setup_clean_chain = True
        # node0: pruned, refetching; node1: archive peer
        self.extra_args = [PRUNED_NODE_ARGS, []]

    def active_getblock(self, node):
        return any(command["method"] == "getblock" for command in node.getrpcinfo()["active_commands"])

    def refetch_prune_locks(self, node):
        return [lock for lock in node.listprunelocks()["prune_locks"] if lock["desc"] == "Block refetch in progress"]

    def run_test(self):
        node0, node1 = self.nodes
        self.wallet = MiniWallet(node1)
        self.generate(self.wallet, 200)
        self.wallet.send_self_transfer(from_node=node1)
        self.generate(node1, 1)
        self.funding_height = node1.getblockcount()
        self.generate(node1, 714)

        self.log.info("Prune node0 well past the funding block")
        node0.pruneblockchain(500)
        assert node0.getblockchaininfo()['pruneheight'] > self.funding_height + 10

        self.test_getblock()
        self.test_genesis()
        self.test_getrawtransaction()
        self.test_disabled()
        self.test_shared_request()
        self.test_limited_peers()

    def test_getblock(self):
        node0, node1 = self.nodes
        self.log.info("Refetching waits for networking to be re-enabled")
        bh_offline = node1.getblockhash(self.funding_height + 10)
        node0.setnetworkactive(False)
        with ThreadPoolExecutor(max_workers=1) as executor:
            rpc = get_rpc_proxy(node0.url, node0.index)
            fetch = executor.submit(rpc.getblock, bh_offline, 0)
            self.wait_until(lambda: self.active_getblock(node0), timeout=5)
            node0.setnetworkactive(True)
            self.connect_nodes(0, 1)
            assert_equal(fetch.result(timeout=5), node1.getblock(bh_offline, 0))

        self.log.info("getblock on a pruned block transparently re-fetches it")
        bh_getblock = node1.getblockhash(self.funding_height + 8)
        with node0.assert_debug_log([f"Re-fetched block {bh_getblock}"]):
            block_hex = node0.getblock(bh_getblock, 0)
        assert_equal(block_hex, node1.getblock(bh_getblock, 0))
        assert_equal(self.refetch_prune_locks(node0), [])

        self.log.info("The re-fetched block is stored locally until re-pruned")
        self.disconnect_nodes(0, 1)
        assert_equal(node0.getblock(bh_getblock, 0), block_hex)
        self.connect_nodes(0, 1)

    def test_genesis(self):
        node0, node1 = self.nodes
        self.log.info("The pruned genesis block is restored without peers")
        genesis = node1.getblockhash(0)
        assert_raises_rpc_error(-1, "Block not available (pruned data)", node0.getblock, genesis, 0, {"refetch_blocks": False})
        self.disconnect_nodes(0, 1)
        assert_equal(node0.getblock(genesis, 0), node1.getblock(genesis, 0))
        self.connect_nodes(0, 1)

    def test_getrawtransaction(self):
        node0, node1 = self.nodes
        self.log.info("getrawtransaction with a block hash re-fetches pruned blocks")
        bh_rawtx = node1.getblockhash(self.funding_height)
        rawtx_txid = node1.getblock(bh_rawtx, 1)['tx'][1]
        assert_raises_rpc_error(-1, "Block not available", node0.getrawtransaction, rawtx_txid, 0, bh_rawtx, {"refetch_blocks": False})
        assert_equal(node0.getrawtransaction(rawtx_txid, 0, bh_rawtx), node1.getrawtransaction(rawtx_txid, 0, bh_rawtx))
        rawtx = node0.getrawtransaction(rawtx_txid, 2, bh_rawtx)
        assert_equal(rawtx["blockhash"], bh_rawtx)
        assert "fee" not in rawtx and "prevout" not in rawtx["vin"][0]

    def test_disabled(self):
        node0, node1 = self.nodes
        self.log.info("With refetch_blocks disabled via -refetchblocks=0, pruned data requests fail as before")
        self.restart_node(0, extra_args=PRUNED_NODE_ARGS + ["-refetchblocks=0"])
        self.connect_nodes(0, 1)
        bh_control = node1.getblockhash(self.funding_height + 24)
        assert_raises_rpc_error(-1, "Block not available (pruned data)", node0.getblock, bh_control)
        assert_equal(node0.getblock(bh_control, 0, {"refetch_blocks": True}), node1.getblock(bh_control, 0))

        self.log.info("Explicit options override -refetchblocks=1")
        self.restart_node(0, extra_args=PRUNED_NODE_ARGS + ["-refetchblocks=1"])
        self.connect_nodes(0, 1)
        bh_explicit = node1.getblockhash(self.funding_height + 28)
        assert_raises_rpc_error(-1, "Block not available (pruned data)", node0.getblock, bh_explicit, 0, {"refetch_blocks": False})
        assert_equal(node0.getblock(bh_explicit, 0), node1.getblock(bh_explicit, 0))

    def test_shared_request(self):
        node0, node1 = self.nodes
        self.log.info("Concurrent requests share an in-flight block")
        self.restart_node(0, extra_args=PRUNED_NODE_ARGS)
        peer = node0.add_p2p_connection(RefetchPeer())
        shared_hash = node1.getblockhash(self.funding_height + 150)
        shared_block = from_hex(CBlock(), node1.getblock(shared_hash, 0))
        shared_block.calc_sha256()
        with p2p_lock:
            peer.block_store = {shared_block.sha256: shared_block}
            peer.withhold = True
        with ThreadPoolExecutor(max_workers=2) as executor:
            rpc1 = get_rpc_proxy(node0.url, node0.index)
            rpc2 = get_rpc_proxy(node0.url, node0.index)
            first = executor.submit(rpc1.getblock, shared_hash, 0)
            self.wait_until(lambda: len(peer.pending) == 1)
            second = executor.submit(rpc2.getblock, shared_hash, 0)
            self.wait_until(lambda: len(self.refetch_prune_locks(node0)) == 2)
            with p2p_lock:
                peer.send_message(msg_block(shared_block))
            assert_equal(first.result(timeout=5), shared_block.serialize().hex())
            assert_equal(second.result(timeout=5), shared_block.serialize().hex())
        peer.sync_with_ping()
        with p2p_lock:
            assert_equal(len(peer.pending), 1)
        node0.disconnect_p2ps()

    def fork_block(self, height, time_offset):
        node0 = self.nodes[0]
        parent = node0.getblockheader(node0.getblockhash(height - 1))
        block = create_block(int(parent["hash"], 16), create_coinbase(height), parent["time"] + time_offset, height=height)
        block.solve()
        node0.submitheader(CBlockHeader(block).serialize().hex())
        return block

    def test_limited_peers(self):
        node0 = self.nodes[0]
        self.log.info("Limited peers serve recent blocks")
        tip_height = node0.getblockcount()
        recent = self.fork_block(tip_height - 285, 1)
        limited = node0.add_p2p_connection(RefetchPeer(), services=NODE_NETWORK_LIMITED | NODE_WITNESS | NODE_BLAKE2B)
        with p2p_lock:
            limited.block_store = {recent.sha256: recent}
        assert_equal(node0.getblock(recent.hash, 0), recent.serialize().hex())
        node0.disconnect_p2ps()

        self.log.info("Blocks only known by their header are fetched too")
        fork = self.fork_block(tip_height - 10, 1)
        peer = node0.add_p2p_connection(RefetchPeer())
        with p2p_lock:
            peer.block_store = {fork.sha256: fork}
        assert_equal(node0.getblock(fork.hash, 0), fork.serialize().hex())
        node0.disconnect_p2ps()


if __name__ == '__main__':
    BlockRefetchTest(__file__).main()
