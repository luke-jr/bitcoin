// Copyright (c) 2020 The Bitcoin Core developers
// Distributed under the MIT software license, see the accompanying
// file COPYING or http://www.opensource.org/licenses/mit-license.php.

#ifndef BITCOIN_RPC_MINING_H
#define BITCOIN_RPC_MINING_H

#include <interfaces/mining.h>

#include <functional>

/** Default max iterations to try in RPC generatetodescriptor, generatetoaddress, and generateblock. */
static const uint64_t DEFAULT_MAX_TRIES{1000000};

std::optional<interfaces::BlockRef> WaitForTipChange(interfaces::Mining& miner, const uint256& tip, MillisecondsDouble timeout, const std::function<bool()>& client_disconnected);

#endif // BITCOIN_RPC_MINING_H
