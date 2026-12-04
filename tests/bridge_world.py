"""The outside world of `bridge.py`, for tests: Skip Go, deBridge, LI.FI and each chain's node behind
one httpx mock transport, answering in the shapes recorded from the real ones (tests/fixtures/bridge).
Shared by the unit tests and the browser run's own server."""
from __future__ import annotations

import copy
import json
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from halo_trade import bridge

FIXTURES = Path(__file__).parent / "fixtures" / "bridge"
FIXTURE_WALLET = "1111111111111111111111111111111111111111"
ARB_SEPOLIA = bridge.SOURCES["testnet"][0]
TEST_DEST = bridge.DESTS["testnet"]
MAIN_DEST = bridge.DESTS["mainnet"]
LIFI_DIAMOND = "0x1231deb6f5749ef6ce6943a275a1d3e7486f4eae"
LIFI_RECORDED = ("lifi_quote_base_usdc", "lifi_quote_base_eth", "lifi_quote_arb_usdt")
ETH_USD = 1527_11000000  # the price feed's answer the recorded ETH quote agrees with: 0.02 ETH worth 30.54 dollars
# LI.FI serves no test network. For a test that needs its route where the rest of the stage is, a
# stand-in on Arbitrum Sepolia: the same USDC with a quick route, and that chain's coin.
SEPOLIA_FAST = replace(ARB_SEPOLIA, fast="lifi")
SEPOLIA_ETH = replace(ARB_SEPOLIA, symbol="ETH", token=bridge.NATIVE, decimals=18, provider="lifi", feed="0x" + "fe" * 20)
TX = "0x" + "a1" * 32
MINT = "0x" + "b2" * 32


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def word(value) -> str:
    return "0x" + bridge._word(value)


def transfer_log(token: str, to: str, amount: int, sender: str = "0x" + "00" * 20) -> dict:
    return {"address": token, "topics": [bridge.TRANSFER_TOPIC, word(sender), word(to)], "data": hex(amount)}


class World:
    """Skip Go, deBridge, and each chain's node. Remembers every request; a test sets what each knows."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, object]] = []
        self.balances: dict[tuple[int, str], int] = {}
        self.wallet_balances: dict[tuple[str, int, str], int] = {}  # one wallet's own, over the figure everybody has
        self.coins: dict[int, int] = {}
        self.wallet_coins: dict[tuple[str, int], int] = {}  # one wallet's own, likewise
        self.allowances: dict[int, int] = {}
        self.txs: dict[str, dict] = {}
        self.logs: list[dict] = []  # on the source chains: what eth_getLogs finds, by address and topics
        self.block = 1_000_000  # every chain's newest block, made just now
        self.gas_price = 10**9
        self.receipts: dict[str, dict] = {}
        self.skip_quote: dict | None = fixture("skip_msgs_testnet")
        route = self.skip_quote["route"]  # what was recorded, kept apart from anything a test then spoils in it
        self._recorded_for = (route["amount_in"], route["source_asset_denom"].lower(), route["source_asset_chain_id"])
        self.skip_quote_status = 200
        self.skip_status: dict[str, dict] = {}
        self.tracked: list[str] = []
        self.debridge_quote: tuple[int, dict] = (200, fixture("debridge_create_bsc")["response"])
        self.debridge_status: dict[str, str] = {}
        self.debridge_orders: dict[str, str] = {}
        self.lifi_quotes: dict[tuple[str, str, str], dict] = {}
        for name in LIFI_RECORDED:
            answer = fixture(name)["response"]
            action = answer["action"]
            self.lifi_quotes[(str(action["fromChainId"]), action["fromToken"]["address"].lower(), action["fromAmount"])] = answer
        self.lifi_quote_status = 200
        self.lifi_spoil = None  # a test's change to whatever LI.FI answers next
        self.lifi_status: dict[str, dict] = {}
        self.lifi_keys: list[str | None] = []  # the key each quote was asked with
        self.eth_usd = ETH_USD
        self.feed_age_s = 60
        self.now_s = lambda: int(time.time())  # a test with its own clock sets this, so the price feed's time is that clock's
        self.down: set[str] = set()
        self.rpc_hosts = {urlsplit(source.rpc).netloc: source.chain_id for sources in bridge.SOURCES.values() for source in sources}
        self.rpc_hosts.update({urlsplit(dest.rpc).netloc: dest.evm_chain_id for dest in bridge.DESTS.values()})
        self.rpc_hosts.update({urlsplit(rpc).netloc: chain for chain, rpc in bridge.LOGS_RPC.items()})

    def asked(self, host: str) -> list[object]:
        return [body for seen, _path, body in self.calls if seen == host]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        body = json.loads(request.content) if request.content else dict(request.url.params)
        self.calls.append((host, path, body))
        if host in self.down:
            raise httpx.ConnectError("down")
        if host in self.rpc_hosts:
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": self._rpc(self.rpc_hosts[host], body["method"], body["params"])})
        if host == "api.skip.build":
            return self._skip(path, body)
        if host == "dln.debridge.finance":
            return self._debridge(path)
        if host == "li.quest":
            return self._lifi(path, body, request.headers.get("x-lifi-api-key"))
        if host == "stats-api.dln.trade":
            order = path.rsplit("/", 1)[-1]
            found = self.debridge_orders.get(order)
            return httpx.Response(200, json={"fulfilledDstEventMetadata": {"transactionHash": {"stringValue": found}} if found else None})
        return httpx.Response(404, json={})

    def _rpc(self, chain: int, method: str, params: list):
        if method == "eth_getBalance":
            return hex(self.wallet_coins.get((params[0].lower(), chain), self.coins.get(chain, 10**16)))
        if method == "eth_call":
            data = params[0]["data"]
            if data == bridge.LATEST_ROUND:  # Chainlink's feed: roundId, answer, startedAt, updatedAt, answeredInRound
                stamp = self.now_s() - self.feed_age_s
                return "0x" + "".join(bridge._word(value) for value in (1, self.eth_usd, stamp, stamp, 1))
            if data.startswith(bridge.BALANCE_OF):
                token = params[0]["to"]
                return hex(self.wallet_balances.get(("0x" + data[-40:], chain, token), self.balances.get((chain, token), 0)))
            return hex(self.allowances.get(chain, 0))
        if method == "eth_getTransactionByHash":
            return self.txs.get(params[0])
        if method == "eth_gasPrice":
            return hex(self.gas_price)
        if method == "eth_blockNumber":
            return hex(self.block)
        if method == "eth_getBlockByNumber":
            return {"number": params[0], "timestamp": hex(self.now_s())}
        if method == "eth_getLogs":
            want = params[0]
            return [log for log in self.logs if log["address"] == want["address"] and log["topics"][:len(want["topics"])] == want["topics"]
                    and int(want["fromBlock"], 16) <= int(log["blockNumber"], 16) <= int(want["toBlock"], 16)]
        if method == "eth_getTransactionReceipt":
            return self.receipts.get(params[0])
        raise AssertionError(method)

    def _skip(self, path: str, body: dict) -> httpx.Response:
        if path == "/v2/fungible/msgs_direct":
            if self.skip_quote_status != 200 or self.skip_quote is None:
                return httpx.Response(self.skip_quote_status, json={"code": 5, "message": "no routes found"})
            wallet = body["chain_ids_to_addresses"][body["source_asset_chain_id"]]
            return httpx.Response(200, content=json.dumps(self._skip_for(body)).replace(FIXTURE_WALLET, wallet[2:]))
        if path == "/v2/tx/track":
            self.tracked.append(body["tx_hash"])
            return httpx.Response(200, json={"tx_hash": body["tx_hash"]})
        if path == "/v2/tx/status":
            known = self.skip_status.get(body["tx_hash"])
            return httpx.Response(200, json=known) if known else httpx.Response(404, json={"code": 5, "message": "tx not found"})
        return httpx.Response(404, json={})

    def _skip_for(self, body: dict) -> dict:
        """The recorded route as it is for the recorded amount and source; for another, the same route with that one's figures."""
        recorded = self.skip_quote
        asked = (body["amount_in"], body["source_asset_denom"], body["source_asset_chain_id"])
        if asked == self._recorded_for:
            return recorded
        quote = copy.deepcopy(recorded)
        amount, token, chain = asked
        out = str(int(amount) - 332)  # Skip Go's relay fee on the recorded route
        (contract,) = bridge.CONTRACTS["circle"][int(chain)]
        route, evm = quote["route"], quote["txs"][0]["evm_tx"]
        route.update(amount_in=amount, amount_out=out, estimated_amount_out=out, source_asset_denom=token, source_asset_chain_id=chain)
        quote["min_amount_out"] = out
        evm.update(chain_id=chain, to=contract, required_erc20_approvals=[{"token_contract": token, "spender": contract, "amount": amount}])
        return quote

    def _debridge(self, path: str) -> httpx.Response:
        if path == "/v1.0/dln/order/create-tx":
            return httpx.Response(self.debridge_quote[0], json=self.debridge_quote[1])
        order = path.split("/")[-2]
        status = self.debridge_status.get(order)
        return httpx.Response(200, json={"status": status, "orderId": order}) if status else httpx.Response(404, json={})

    def _lifi(self, path: str, body: dict, key: str | None = None) -> httpx.Response:
        if path == "/v1/quote":
            self.lifi_keys.append(key)
            answer = self._lifi_for(body) if self.lifi_quote_status == 200 else None
            if answer is None:
                return httpx.Response(self.lifi_quote_status if self.lifi_quote_status != 200 else 404, json={"message": "No available quotes for the requested transfer", "code": 1002})
            if self.lifi_spoil is not None:
                answer = copy.deepcopy(answer)
                self.lifi_spoil(answer)
            return httpx.Response(200, content=json.dumps(answer).replace(FIXTURE_WALLET, body["fromAddress"][2:]))
        if path == "/v1/status":
            known = self.lifi_status.get(body["txHash"])
            return httpx.Response(200, json=known) if known else httpx.Response(404, json={"message": "Not found", "code": 1011})
        return httpx.Response(404, json={})

    def _lifi_for(self, body: dict) -> dict | None:
        """The recorded answer for the amount and token it was recorded for. For another, on a chain
        LI.FI is listed for, the same route with that one's figures: its fee of 0.25%, then the
        Polymer and Circle fees, and for a coin the swap at the price feed's price."""
        chain, token, amount = body["fromChain"], body["fromToken"].lower(), int(body["fromAmount"])
        recorded = self.lifi_quotes.get((chain, token, str(amount)))
        if recorded is not None:
            return recorded
        (contract,) = bridge.CONTRACTS["lifi"].get(int(chain), (None,))
        usdc = bridge.LIFI_USDC.get(int(chain))
        if contract is None or usdc is None:
            return None
        coin = token == bridge.NATIVE
        quote = copy.deepcopy(fixture("lifi_quote_base_eth" if coin else "lifi_quote_base_usdc")["response"])
        kept = amount - amount * 25 // 10_000  # after LI.FI's own fee
        crossing = kept * self.eth_usd // 10**20 if coin else kept  # in USDC's units: 18 + 8 decimals down to 6
        least = crossing * 995 // 1000 if coin else crossing
        fee = crossing // 10_000
        data = quote["transactionRequest"]["data"]
        words = [data[10:][index:index + 64] for index in range(0, len(data) - 10, 64)]
        bridge_at, swaps_at, polymer_at = (int(words[index], 16) // 32 for index in range(3))
        first = swaps_at + 1 + int(words[swaps_at + 1], 16) // 32
        for index, value in ((bridge_at + 4, usdc), (bridge_at + 6, least), (bridge_at + 7, int(body["toChain"])), (first + 2, token), (first + 3, token),
                             (first + 4, amount), (polymer_at, fee), (polymer_at + 1, fee)):
            words[index] = bridge._word(value)
        quote["transactionRequest"].update(chainId=int(chain), to=contract, data=data[:10] + "".join(words), value=hex(amount) if coin else "0x0")
        quote["action"].update(fromChainId=int(chain), fromAmount=str(amount), toChainId=int(body["toChain"]))
        quote["action"]["fromToken"]["address"] = token
        quote["action"]["toToken"]["address"] = body["toToken"]
        quote["estimate"].update(toAmount=str(crossing - 2 * fee), toAmountMin=str(least - 2 * fee), approvalAddress=contract, fromAmount=str(amount))
        return quote

    # What a test says happened.

    def source_tx(self, wallet: str, quote: dict, tx_hash: str = TX, *, ok: bool = True) -> None:
        send = quote["steps"][-1]
        self.txs[tx_hash] = {"hash": tx_hash, "from": wallet, "to": send["to"], "input": send["data"]}
        self.receipts[tx_hash] = {"status": "0x1" if ok else "0x0", "logs": []}

    def replaced(self, wallet: str, quote: dict, tx_hash: str, *, block: int | None = None) -> None:
        """The wallet sent the quote's transaction again under another hash (sped up), and that one went through, moving the token to the contract."""
        self.source_tx(wallet, quote, tx_hash)
        send, token = quote["steps"][-1], quote["steps"][0]["to"]
        log = transfer_log(token, send["to"], 1, sender=wallet)
        self.logs.append({**log, "transactionHash": tx_hash, "blockNumber": hex(self.block if block is None else block)})

    def skip_received(self, tx_hash: str, mint: str, dest: bridge.Dest = TEST_DEST) -> None:
        # As Skip Go answers for a finished transfer (fixtures/bridge/skip_status_arrived.json): one CCTP hop, with the transaction on each side.
        self.skip_status[tx_hash] = {"state": "STATE_COMPLETED_SUCCESS", "transfers": [{
            "state": "STATE_COMPLETED_SUCCESS",
            "transfer_sequence": [{"cctp_transfer_v2": {
                "from_chain_id": str(ARB_SEPOLIA.chain_id), "to_chain_id": str(dest.evm_chain_id), "state": "CCTP_TRANSFER_RECEIVED",
                "txs": {"send_tx": {"chain_id": str(ARB_SEPOLIA.chain_id), "tx_hash": tx_hash}, "receive_tx": {"chain_id": str(dest.evm_chain_id), "tx_hash": mint}},
            }}],
            "transfer_asset_release": {"chain_id": str(dest.evm_chain_id), "denom": dest.usdc, "released": True}, "error": None,
        }]}

    def lifi_received(self, tx_hash: str, mint: str, dest: bridge.Dest = MAIN_DEST, *, status: str = "DONE", substatus: str = "COMPLETED") -> None:
        # As LI.FI answers for a finished transfer (fixtures/bridge/lifi_status_done.json), with this one's transactions.
        known = fixture("lifi_status_done")["response"]
        known["sending"]["txHash"] = tx_hash
        known["receiving"].update(txHash=mint, chainId=dest.evm_chain_id)
        known.update(status=status, substatus=substatus)
        self.lifi_status[tx_hash] = known

    def minted(self, wallet: str, amount: int, mint: str = MINT, dest: bridge.Dest = TEST_DEST) -> None:
        self.receipts[mint] = {"status": "0x1", "logs": [transfer_log(dest.usdc, wallet, amount)]}




def stand_in_lifi(service: bridge.Bridge, setitem=dict.__setitem__) -> None:
    """Puts LI.FI's route on a test-network stage: a quick route for Arbitrum Sepolia's USDC and that
    chain's coin as a source, sent to LI.FI's own contract address. `setitem` is how the module's
    lists are added to: a test passes monkeypatch.setitem, so they are as they were afterwards."""
    setitem(bridge.CONTRACTS["lifi"], ARB_SEPOLIA.chain_id, frozenset({LIFI_DIAMOND}))
    setitem(bridge.LIFI_USDC, ARB_SEPOLIA.chain_id, ARB_SEPOLIA.token)
    service.dest = replace(service.dest, lifi=True)
    service.sources = (SEPOLIA_FAST, *(source for source in service.sources if source.key != ARB_SEPOLIA.key), SEPOLIA_ETH)
