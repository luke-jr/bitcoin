#!/usr/bin/env python3
# Copyright (c) 2026-present The Bitcoin Core developers
# Distributed under the MIT software license, see the accompanying
# file COPYING or https://www.opensource.org/licenses/mit-license.php.

import shutil

from test_framework.test_framework import BitcoinTestFramework
from test_framework.util import (
    assert_equal,
    assert_raises_rpc_error,
    assert_greater_than,
)

class WalletChainReprocess(BitcoinTestFramework):
    def add_options(self, parser):
        self.add_wallet_options(parser)

    def set_test_params(self):
        self.setup_clean_chain = True
        self.num_nodes = 2

    def skip_test_if_missing_module(self):
        self.skip_if_no_wallet()

    def test_process_all_blocks_after_unclean(self):
        self.log.info("Testing sequential wallet recovery after an unclean shutdown with lost chain data")
        self.nodes[0].createwallet("target")
        wallet = self.nodes[0].get_wallet_rpc("target")

        # Mine a mature coinbase and save a consistent, older chain state.
        self.generatetoaddress(self.nodes[0], 1, wallet.getnewaddress(), sync_fun=self.no_op)
        self.generate(self.nodes[0], 101, sync_fun=self.no_op)
        checkpoint_height = self.nodes[0].getblockcount()
        checkpoint_tip = self.nodes[0].getbestblockhash()
        self.stop_node(0)
        checkpoint_path = self.nodes[0].datadir_path / "chain_checkpoint"
        checkpoint_path.mkdir()
        for directory in ("blocks", "chainstate"):
            shutil.copytree(self.nodes[0].chain_path / directory, checkpoint_path / directory)
        self.start_node(0)
        self.connect_nodes(0, 1)
        self.nodes[0].loadwallet("target")
        wallet = self.nodes[0].get_wallet_rpc("target")

        # Mine a chain of wallet transactions. wallet_tests/LoadWalletChainAdvance covers
        # the separate race where the chain advances while the wallet is loading.
        txids = []
        for _ in range(0, 100):
            res = wallet.sendall([wallet.getnewaddress()])
            assert_equal(res["complete"], True)
            txids.append(res["txid"])
            self.generate(self.nodes[0], 1, sync_fun=self.no_op)

        # Restore the older chain checkpoint to model lost data; keep the newer wallet database.
        self.sync_all()
        tip_height = self.nodes[0].getblockchaininfo()["blocks"]
        wallet_height = wallet.getwalletinfo()["lastprocessedblock"]["height"]
        assert_equal(tip_height, wallet_height)
        assert_equal(tip_height, checkpoint_height + len(txids))
        wallet.unloadwallet()
        self.nodes[0].kill_process()
        for directory in ("blocks", "chainstate"):
            shutil.rmtree(self.nodes[0].chain_path / directory)
            shutil.copytree(checkpoint_path / directory, self.nodes[0].chain_path / directory)
        self.start_node(0)
        self.nodes[0].setnetworkactive(False)
        restart_tip_height = self.nodes[0].getblockchaininfo()["blocks"]
        assert_equal(restart_tip_height, checkpoint_height)
        assert_equal(self.nodes[0].getbestblockhash(), checkpoint_tip)
        assert_equal(self.nodes[0].getpeerinfo(), [])

        self.nodes[0].loadwallet("target")
        wallet = self.nodes[0].get_wallet_rpc("target")
        assert_equal(self.nodes[0].getblockcount(), restart_tip_height)
        assert_equal(wallet.getwalletinfo()["lastprocessedblock"]["height"], restart_tip_height)
        assert_equal(wallet.gettransaction(txids[-1])["confirmations"], 0)

        # Reconnect only after the wallet is loaded, then replay the missing blocks.
        self.nodes[0].setnetworkactive(True)
        self.connect_nodes(0, 1)
        self.sync_all()
        assert_equal(self.nodes[0].getblockcount(), tip_height)
        assert_equal(wallet.getwalletinfo()["lastprocessedblock"]["height"], self.nodes[0].getblockcount())

        # Check every transaction is confirmed
        for txid in txids:
            tx = wallet.gettransaction(txid)
            assert_greater_than(tx["confirmations"], 0)

            # None of these transactions can be abandoned either
            assert_raises_rpc_error(-5, "Transaction not eligible for abandonment", wallet.abandontransaction, txid)


    def run_test(self):
        self.test_process_all_blocks_after_unclean()

if __name__ == '__main__':
    WalletChainReprocess(__file__).main()
