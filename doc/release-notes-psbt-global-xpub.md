Wallet and descriptor PSBT RPCs now populate `PSBT_GLOBAL_XPUB` records from
descriptor key origins. By default, xpubs are added for unfinished multi-key
inputs and multi-key outputs; RPCs with a `bip32derivs` option only add them
when that option is enabled.

The `walletprocesspsbt`, `walletcreatefundedpsbt`, `descriptorprocesspsbt`, and
`utxoupdatepsbt` RPCs accept an `include_xpubs` entry in their options objects.
Setting it to `true` forces applicable input and output xpubs to be included,
while `false` suppresses adding new global xpub records.
