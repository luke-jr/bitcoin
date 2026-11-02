#!/usr/bin/env python3
# Copyright (c) 2026 The Bitcoin Knots developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or http://www.opensource.org/licenses/mit-license.php.
"""Test -refetchblocks: transparent re-fetching of pruned block data.

A pruned node normally fails requests needing pruned block data. With
-refetchblocks (default on), the missing blocks are transparently
re-fetched from suitable peers, stored (until re-pruned), and the request
completes normally. Covers getblock, getrawtransaction, gettxoutproof, getblockstats, and REST.
"""

from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import urllib.parse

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
    reset_http_connection,
    str_to_b64str,
)
from test_framework.wallet import MiniWallet

PRUNED_NODE_ARGS = ["-fastprune", "-prune=1", "-rest"]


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

    def rest_block_status(self, node, blockhash, query=""):
        url = urllib.parse.urlparse(node.url)
        conn = http.client.HTTPConnection(url.hostname, url.port)
        conn.request('GET', f'/rest/block/{blockhash}.hex{query}')
        response = conn.getresponse()
        response.read()
        conn.close()
        return response.status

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
        self.test_timeout()
        self.test_client_disconnect()
        self.test_genesis()
        self.test_getrawtransaction()
        self.test_rest()
        self.test_gettxoutproof()
        self.test_getblockstats()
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

    def test_timeout(self):
        node0, node1 = self.nodes
        self.log.info("refetch_timeout limits how long to wait for block data")
        bh_timeout = node1.getblockhash(self.funding_height + 12)
        self.disconnect_nodes(0, 1)
        assert_raises_rpc_error(-1, "Block not available (pruned data)", node0.getblock, bh_timeout, 0, {"refetch_timeout": 100})
        rawtx_txid = node1.getblock(bh_timeout, 1)['tx'][0]
        assert_raises_rpc_error(-1, "Block not available", node0.getrawtransaction, rawtx_txid, 0, bh_timeout, {"refetch_timeout": 100})
        assert_raises_rpc_error(-8, "refetch_timeout must be non-negative", node0.getblock, bh_timeout, 0, {"refetch_timeout": -1})
        assert_raises_rpc_error(-8, "refetch_timeout is too large", node0.getblock, bh_timeout, 0, {"refetch_timeout": 2**63 - 1})
        assert_raises_rpc_error(-3, "JSON value of type string is not of expected type number", node0.getblock, bh_timeout, 0, {"refetch_timeout": "foo"})

        self.log.info("A zero refetch_timeout waits without limit")
        with ThreadPoolExecutor(max_workers=1) as executor:
            rpc = get_rpc_proxy(node0.url, node0.index)
            fetch = executor.submit(rpc.getblock, bh_timeout, 0, {"refetch_timeout": 0})
            self.wait_until(lambda: self.active_getblock(node0), timeout=5)
            self.connect_nodes(0, 1)
            assert_equal(fetch.result(timeout=15), node1.getblock(bh_timeout, 0))

    def test_client_disconnect(self):
        node0, node1 = self.nodes
        self.log.info("Closing or resetting an HTTP connection cancels its pending block fetch")
        bh_pending = node1.getblockhash(self.funding_height + 14)
        url = urllib.parse.urlparse(node0.url)
        authpair = f'{url.username}:{url.password}'
        self.disconnect_nodes(0, 1)
        for reset in (False, True):
            conn = http.client.HTTPConnection(url.hostname, url.port)
            conn.request('POST', '/', json.dumps({"method": "getblock", "params": [bh_pending, 0]}),
                         {"Authorization": f"Basic {str_to_b64str(authpair)}"})
            self.wait_until(lambda: self.active_getblock(node0), timeout=5)
            if reset:
                reset_http_connection(conn)
            else:
                conn.close()
            self.wait_until(lambda: not self.active_getblock(node0), timeout=5)
        assert_equal(self.refetch_prune_locks(node0), [])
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

    def test_rest(self):
        node0, node1 = self.nodes
        self.log.info("REST block requests also re-fetch pruned blocks")
        bh_rest = node1.getblockhash(self.funding_height + 16)
        self.disconnect_nodes(0, 1)
        assert_equal(self.rest_block_status(node0, bh_rest, "?refetch_blocks=false"), 404)
        assert_equal(self.rest_block_status(node0, bh_rest, "?refetch_timeout=100"), 404)
        for query in ["?refetch_blocks=maybe", "?refetch_timeout=-1", "?refetch_timeout=foo", "?refetch_timeout=9223372036854775807"]:
            assert_equal(self.rest_block_status(node0, bh_rest, query), 400)
        self.connect_nodes(0, 1)
        assert_equal(self.rest_block_status(node0, bh_rest), 200)

        self.log.info("Closing an HTTP connection cancels a pending REST block fetch")
        bh_pending = node1.getblockhash(self.funding_height + 17)
        self.disconnect_nodes(0, 1)
        url = urllib.parse.urlparse(node0.url)
        conn = http.client.HTTPConnection(url.hostname, url.port)
        conn.request('GET', f'/rest/block/{bh_pending}.hex')
        self.wait_until(lambda: len(self.refetch_prune_locks(node0)) == 1, timeout=5)
        conn.close()
        self.wait_until(lambda: not self.refetch_prune_locks(node0), timeout=5)
        self.connect_nodes(0, 1)

    def test_gettxoutproof(self):
        node0, node1 = self.nodes
        self.log.info("gettxoutproof with a block hash re-fetches pruned blocks")
        bh_proof = node1.getblockhash(self.funding_height + 21)
        proof_txid = node1.getblock(bh_proof, 1)['tx'][0]
        assert_raises_rpc_error(-1, "Block not available (pruned data)", node0.gettxoutproof, [proof_txid], bh_proof, {"refetch_blocks": False})
        proof = node0.gettxoutproof([proof_txid], bh_proof)
        assert_equal(node0.verifytxoutproof(proof), [proof_txid])

        self.log.info("gettxoutproof without a block hash also re-fetches pruned blocks")
        bh_nohash = node1.getblockhash(self.funding_height + 20)
        nohash_txid = node1.getblock(bh_nohash, 1)['tx'][0]
        assert_raises_rpc_error(-1, "Block not available (pruned data)", node0.gettxoutproof, [nohash_txid], None, {"refetch_blocks": False})
        proof = node0.gettxoutproof([nohash_txid], None, {"refetch_timeout": 5000})
        assert_equal(node0.verifytxoutproof(proof), [nohash_txid])

        self.log.info("gettxoutproof works offline on the re-fetched block")
        self.disconnect_nodes(0, 1)
        assert_equal(node0.verifytxoutproof(node0.gettxoutproof([proof_txid], bh_proof)), [proof_txid])
        self.connect_nodes(0, 1)

    def test_getblockstats(self):
        node0, node1 = self.nodes
        self.log.info("Block statistics only refetch when enabled")
        stats_height = self.funding_height + 18
        assert_raises_rpc_error(-1, "Block not available (pruned data)", node0.getblockstats, stats_height, ["txs"])
        assert_equal(node0.getblockstats(stats_height, ["txs"], {"refetch_blocks": True}), node1.getblockstats(stats_height, ["txs"]))

        self.log.info("Undo data cannot be re-fetched, so input statistics still fail")
        assert_raises_rpc_error(-1, "Undo data not available", node0.getblockstats, stats_height)
        self.log.info("Blocks are not re-fetched when their undo data is needed")
        undo_height = self.funding_height + 19
        assert_raises_rpc_error(-1, "Block not available (pruned data)", node0.getblockstats, undo_height, ["totalfee"], {"refetch_blocks": True})
        assert_raises_rpc_error(-1, "Block not available (pruned data)", node0.getblock, node1.getblockhash(undo_height), 0, {"refetch_blocks": False})

    def test_disabled(self):
        node0, node1 = self.nodes
        self.log.info("With refetch_blocks disabled via -refetchblocks=0, pruned data requests fail as before")
        self.restart_node(0, extra_args=PRUNED_NODE_ARGS + ["-refetchblocks=0"])
        self.connect_nodes(0, 1)
        bh_control = node1.getblockhash(self.funding_height + 24)
        assert_raises_rpc_error(-1, "Block not available (pruned data)", node0.getblock, bh_control)
        assert_equal(self.rest_block_status(node0, bh_control), 404)
        assert_equal(self.rest_block_status(node0, bh_control, "?refetch_blocks=1"), 200)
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

        self.log.info("A shared in-flight block survives one request timing out")
        timeout_hash = node1.getblockhash(self.funding_height + 152)
        timeout_block = from_hex(CBlock(), node1.getblock(timeout_hash, 0))
        timeout_block.calc_sha256()
        with p2p_lock:
            peer.block_store = {timeout_block.sha256: timeout_block}
            peer.pending.clear()
        with ThreadPoolExecutor(max_workers=2) as executor:
            rpc1 = get_rpc_proxy(node0.url, node0.index)
            rpc2 = get_rpc_proxy(node0.url, node0.index)
            first = executor.submit(rpc1.getblock, timeout_hash, 0, {"refetch_timeout": 1500})
            self.wait_until(lambda: len(peer.pending) == 1)
            second = executor.submit(rpc2.getblock, timeout_hash, 0, {"refetch_timeout": 5000})
            self.wait_until(lambda: len(self.refetch_prune_locks(node0)) == 2)
            assert_raises_rpc_error(-1, "Block not available (pruned data)", first.result, timeout=5)
            assert not second.done()
            with p2p_lock:
                assert_equal(len(peer.pending), 1)
                peer.send_message(msg_block(timeout_block))
            assert_equal(second.result(timeout=5), timeout_block.serialize().hex())
        peer.sync_with_ping()
        with p2p_lock:
            assert_equal(len(peer.pending), 1)
            peer.withhold = False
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

        self.log.info("Limited peers are not asked for blocks outside their recent range")
        old = self.fork_block(tip_height - 286, 1)
        with p2p_lock:
            limited.block_store[old.sha256] = old
        assert_raises_rpc_error(-1, "Block not available (not fully downloaded)", node0.getblock, old.hash, 0, {"refetch_timeout": 300})
        with p2p_lock:
            assert old.sha256 not in limited.getdata_requests

        self.log.info("The recent range of a limited peer follows its announced headers")
        ahead_boundary = self.fork_block(tip_height - 285, 2)
        future = []
        prev = node0.getblockheader(node0.getbestblockhash())
        prev_hash, prev_time = int(prev["hash"], 16), prev["time"]
        for height in (tip_height + 1, tip_height + 2):
            block = create_block(prev_hash, create_coinbase(height), prev_time + 1, height=height)
            block.solve()
            future.append(block)
            prev_hash, prev_time = block.sha256, block.nTime
        with p2p_lock:
            limited.block_store[ahead_boundary.sha256] = ahead_boundary
            limited.block_store.update({block.sha256: block for block in future})
            limited.withhold = True
            limited.send_message(msg_headers([CBlockHeader(block) for block in future]))
        self.wait_until(lambda: node0.getpeerinfo()[0]["synced_headers"] == tip_height + 2)
        assert_equal(node0.getblockcount(), tip_height)
        assert_raises_rpc_error(-1, "Block not available (not fully downloaded)", node0.getblock, ahead_boundary.hash, 0, {"refetch_timeout": 300})
        with p2p_lock:
            assert ahead_boundary.sha256 not in limited.getdata_requests
            assert ahead_boundary.sha256 not in [inv.hash for inv in limited.pending]
        node0.disconnect_p2ps()

        self.log.info("A peer without block-serving services is not used for refetch")
        unserved = self.fork_block(tip_height - 100, 1)
        unable = node0.add_p2p_connection(RefetchPeer(), services=NODE_WITNESS | NODE_BLAKE2B)
        with p2p_lock:
            unable.block_store = {unserved.sha256: unserved}
        assert_raises_rpc_error(-1, "Block not available (not fully downloaded)", node0.getblock, unserved.hash, 0, {"refetch_timeout": 300})
        with p2p_lock:
            assert unserved.sha256 not in unable.getdata_requests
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
