"""Runtime configuration. Risk numbers live here and nowhere else."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from decimal import Decimal


def _dec(name: str, default: str) -> Decimal:
    return Decimal(os.environ.get(name, default))


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, str(default)))


WINDOW_MS = 900_000


@dataclass(frozen=True)
class Risk:
    risk_per_trade: Decimal = field(default_factory=lambda: _dec("HALO_RISK_PER_TRADE", "0.03"))
    max_leverage: Decimal = field(default_factory=lambda: _dec("HALO_MAX_LEVERAGE", "2"))
    internal_cap: Decimal = field(default_factory=lambda: _dec("HALO_INTERNAL_CAP", "0.98"))
    min_stop_pct: Decimal = field(default_factory=lambda: _dec("HALO_MIN_STOP_PCT", "0.005"))
    collar: Decimal = field(default_factory=lambda: _dec("HALO_COLLAR", "0.003"))
    stop_worst_pct: Decimal = field(default_factory=lambda: _dec("HALO_STOP_WORST_PCT", "0.015"))
    close_worst_pct: Decimal = field(default_factory=lambda: _dec("HALO_CLOSE_WORST_PCT", "0.03"))
    drift_max: Decimal = field(default_factory=lambda: _dec("HALO_DRIFT_MAX", "0.0025"))
    max_risk_growth: Decimal = field(default_factory=lambda: _dec("HALO_MAX_RISK_GROWTH", "1.5"))
    daily_loss: Decimal = field(default_factory=lambda: _dec("HALO_DAILY_LOSS", "0.06"))
    max_drawdown: Decimal = field(default_factory=lambda: _dec("HALO_MAX_DRAWDOWN", "0.30"))
    min_tp_cost_mult: Decimal = field(default_factory=lambda: _dec("HALO_MIN_TP_COST_MULT", "3"))
    max_equity_usd: Decimal = field(default_factory=lambda: _dec("HALO_MAX_EQUITY_USD", "400"))
    max_deposit_usd: Decimal = field(default_factory=lambda: _dec("HALO_MAX_DEPOSIT_USD", "200"))
    min_deposit_usd: Decimal = field(default_factory=lambda: _dec("HALO_MIN_DEPOSIT_USD", "50"))
    # Checks the agent sits out after a losing exit. 0: it may enter at its next check (TEST since
    # 2026-12-04, for the hackathon's trading volume; the page then says nothing of a rest). One entry
    # per check (window) stays whatever this is: the whole money path keys an entry by its window.
    cooldown_windows: int = field(default_factory=lambda: _int("HALO_COOLDOWN_WINDOWS", 2))


@dataclass(frozen=True)
class Settings:
    db_path: str = field(default_factory=lambda: os.environ.get("HALO_DB_PATH", "halo.sqlite"))
    chain_backend: str = field(default_factory=lambda: os.environ.get("HALO_CHAIN_BACKEND", "mock"))
    network: str = field(default_factory=lambda: os.environ.get("HALO_NETWORK", "testnet"))
    candle_network: str = field(default_factory=lambda: os.environ.get("HALO_CANDLE_NETWORK", ""))  # empty means `network`
    candle_source: str = field(default_factory=lambda: os.environ.get("HALO_CANDLE_SOURCE", ""))  # "binance", or empty for the chain's own chart
    market_ticker: str = field(default_factory=lambda: os.environ.get("HALO_MARKET_TICKER", "BTC/USDC PERP"))
    grantee_key_path: str = field(default_factory=lambda: os.environ.get("HALO_GRANTEE_KEY_PATH", ""))
    alert_webhook: str = field(default_factory=lambda: os.environ.get("HALO_ALERT_WEBHOOK", ""))
    # Operator alerts in a Telegram chat, through the service's own bot (needs the bot token). The
    # chat's number is what the bot answers to /chatid there.
    alert_telegram_chat: str = field(default_factory=lambda: os.environ.get("HALO_ALERT_TELEGRAM_CHAT", ""))
    public_base_url: str = field(default_factory=lambda: os.environ.get("HALO_PUBLIC_BASE_URL", "http://127.0.0.1:18080"))
    trusted_proxy: str = field(default_factory=lambda: os.environ.get("HALO_TRUSTED_PROXY", ""))  # comma-separated IPs/CIDRs; empty = none
    max_users: int = field(default_factory=lambda: _int("HALO_MAX_USERS", 20))
    # Invite only: the wallets (0x addresses, comma-separated) that may join and start an agent. Empty: any
    # wallet. Required on mainnet (startup.py). A wallet taken off the list can still sign in to stop,
    # close and revoke; it cannot start again.
    allowed_wallets: str = field(default_factory=lambda: os.environ.get("HALO_ALLOWED_WALLETS", ""))
    # The wallets that hear and speak with the agents (comma-separated 0x addresses, as above): the
    # team's, for demonstrations. Set, every other wallet and every visitor gets the agents in writing
    # only, the voice controls hidden. Empty: every owner may use the voice, as before.
    voice_wallets: str = field(default_factory=lambda: os.environ.get("HALO_VOICE_WALLETS", ""))
    tx_timeout_blocks: int = field(default_factory=lambda: _int("HALO_TX_TIMEOUT_BLOCKS", 20))
    watch_interval_s: int = field(default_factory=lambda: _int("HALO_WATCH_INTERVAL_S", 5))  # wallets with a position or an unfinished order
    watch_flat_interval_s: int = field(default_factory=lambda: _int("HALO_WATCH_FLAT_INTERVAL_S", 60))  # everyone else; 0 means every tick
    watch_concurrency: int = field(default_factory=lambda: _int("HALO_WATCH_CONCURRENCY", 20))
    chain_rps: int = field(default_factory=lambda: _int("HALO_CHAIN_RPS", 15))  # all chain requests, one IP
    # The Injective endpoints, when not the network's public ones: a paid RPC or our own node. Each empty
    # keeps the public endpoint. gRPC ones are host:port over TLS; LCD and the Tendermint socket are URLs.
    chain_grpc: str = field(default_factory=lambda: os.environ.get("HALO_CHAIN_GRPC", ""))
    chain_exchange_grpc: str = field(default_factory=lambda: os.environ.get("HALO_CHAIN_EXCHANGE_GRPC", ""))
    chain_explorer_grpc: str = field(default_factory=lambda: os.environ.get("HALO_CHAIN_EXPLORER_GRPC", ""))
    chain_stream_grpc: str = field(default_factory=lambda: os.environ.get("HALO_CHAIN_STREAM_GRPC", ""))
    chain_lcd: str = field(default_factory=lambda: os.environ.get("HALO_CHAIN_LCD", ""))
    chain_tm_websocket: str = field(default_factory=lambda: os.environ.get("HALO_CHAIN_TM_WEBSOCKET", ""))
    # The chain stream tells which wallets changed in each block, so a read nothing has touched is used
    # again instead of repeated, for at most `stream_reuse_s`. "0" turns it off: every read is fresh.
    chain_stream: bool = field(default_factory=lambda: os.environ.get("HALO_CHAIN_STREAM", "1") != "0")
    stream_reuse_s: int = field(default_factory=lambda: _int("HALO_STREAM_REUSE_S", 60))
    indexer_rps: int = field(default_factory=lambda: _int("HALO_INDEXER_RPS", 30))
    stop_grace_blocks: int = field(default_factory=lambda: _int("HALO_STOP_GRACE_BLOCKS", 5))
    grantee_min_inj: Decimal = field(default_factory=lambda: _dec("HALO_GRANTEE_MIN_INJ", "0.05"))
    allow_mainnet: bool = field(default_factory=lambda: os.environ.get("HALO_ALLOW_MAINNET", "") == "yes-real-money")
    # Hosted agent. Empty key or model means the agent cannot start, and nothing else changes.
    llm_base_url: str = field(default_factory=lambda: os.environ.get("HALO_LLM_BASE_URL", "https://openrouter.ai/api/v1"))
    llm_api_key: str = field(default_factory=lambda: os.environ.get("HALO_LLM_API_KEY", ""))
    llm_model: str = field(default_factory=lambda: os.environ.get("HALO_LLM_MODEL", ""))
    llm_timeout_s: int = field(default_factory=lambda: _int("HALO_LLM_TIMEOUT_S", 45))  # two tries must fit OBSERVATION_MAX_AGE_MS
    llm_daily_calls: int = field(default_factory=lambda: _int("HALO_LLM_DAILY_CALLS", 3000))  # decision lane only, all users, UTC day
    llm_user_daily_calls: int = field(default_factory=lambda: _int("HALO_LLM_USER_DAILY_CALLS", 200))  # decision lane only
    decision_interval_s: int = field(default_factory=lambda: _int("HALO_DECISION_INTERVAL_S", 900))
    decision_concurrency: int = field(default_factory=lambda: _int("HALO_DECISION_CONCURRENCY", 10))
    decision_max_per_tick: int = field(default_factory=lambda: _int("HALO_DECISION_MAX_PER_TICK", 30))
    # Price-event wakeups: one shared loop that can only bring a wallet's next cycle forward.
    monitor_interval_s: int = field(default_factory=lambda: _int("HALO_MONITOR_INTERVAL_S", 3))
    wake_move_atr: Decimal = field(default_factory=lambda: _dec("HALO_WAKE_MOVE_ATR", "1.0"))
    wake_stop_atr: Decimal = field(default_factory=lambda: _dec("HALO_WAKE_STOP_ATR", "0.5"))
    wake_cooldown_s: int = field(default_factory=lambda: _int("HALO_WAKE_COOLDOWN_S", 300))
    # A scheduled cycle with nothing new makes no LLM call.
    skip_move_atr: Decimal = field(default_factory=lambda: _dec("HALO_SKIP_MOVE_ATR", "0.25"))
    max_skip_s: int = field(default_factory=lambda: _int("HALO_MAX_SKIP_S", 3600))
    # The market desk: one shared loop over public market data and headlines. HALO_DESK_ENABLED=0 turns it off.
    desk_enabled: bool = field(default_factory=lambda: os.environ.get("HALO_DESK_ENABLED", "1") != "0")
    # Market history for backtests, kept apart from the live database. Empty: nothing is recorded.
    archive_dir: str = field(default_factory=lambda: os.environ.get("HALO_ARCHIVE_DIR", ""))
    # Where the app-backup service writes its copies (backup.py). Set, the watcher alerts when the
    # newest copy is older than a few hours. Empty: no copies are expected, and nothing is checked.
    app_backup_dir: str = field(default_factory=lambda: os.environ.get("HALO_APP_BACKUP_DIR", ""))
    # The market database, read-only role, for backtests (docs/RUNBOOK.md 9d). Empty: backtests read Binance.
    marketdb_read_url: str = field(default_factory=lambda: os.environ.get("HALO_MARKETDB_READ_URL", ""), repr=False)
    # The backtest lab's screens (docs/RUNBOOK.md 9f): the wallets that may sign in, comma-separated
    # 0x addresses, and the role that may queue and cancel studies and nothing else. Either empty: no lab.
    lab_operators: str = field(default_factory=lambda: os.environ.get("HALO_LAB_OPERATORS", ""))
    marketdb_lab_submit_url: str = field(default_factory=lambda: os.environ.get("HALO_MARKETDB_LAB_SUBMIT_URL", ""), repr=False)
    archive_book_s: int = field(default_factory=lambda: _int("HALO_ARCHIVE_BOOK_S", 5))
    archive_min_free_mb: int = field(default_factory=lambda: _int("HALO_ARCHIVE_MIN_FREE_MB", 2048))
    # Each of these lanes has its own pools, so none of them can spend a decision's budget.
    research_daily_calls: int = field(default_factory=lambda: _int("HALO_RESEARCH_DAILY_CALLS", 6000))
    research_user_daily_calls: int = field(default_factory=lambda: _int("HALO_RESEARCH_USER_DAILY_CALLS", 300))
    reflect_daily_calls: int = field(default_factory=lambda: _int("HALO_REFLECT_DAILY_CALLS", 480))
    reflect_user_daily_calls: int = field(default_factory=lambda: _int("HALO_REFLECT_USER_DAILY_CALLS", 24))
    analyst_daily_calls: int = field(default_factory=lambda: _int("HALO_ANALYST_DAILY_CALLS", 96))  # service-level, not per wallet
    # Telegram. Empty token means no bot: no link button, no webhook, no notifications.
    telegram_bot_token: str = field(default_factory=lambda: os.environ.get("HALO_TELEGRAM_BOT_TOKEN", ""))
    telegram_bot_username: str = field(default_factory=lambda: os.environ.get("HALO_TELEGRAM_BOT_USERNAME", ""))
    telegram_webhook_secret: str = field(default_factory=lambda: os.environ.get("HALO_TELEGRAM_WEBHOOK_SECRET", ""))
    chat_daily_limit: int = field(default_factory=lambda: _int("HALO_CHAT_DAILY_LIMIT", 30))
    chat_max_steps: int = field(default_factory=lambda: _int("HALO_CHAT_MAX_STEPS", 4))
    # The chat lane's own pools: chat can never spend a decision's budget.
    chat_global_daily_calls: int = field(default_factory=lambda: _int("HALO_CHAT_GLOBAL_DAILY_CALLS", 600))
    chat_user_daily_tokens: int = field(default_factory=lambda: _int("HALO_CHAT_USER_DAILY_TOKENS", 300000))
    # Making a strategy by talking (studio.py): every wallet's calls together, a day. Each wallet also
    # has chat_daily_limit messages a day there.
    studio_daily_calls: int = field(default_factory=lambda: _int("HALO_STUDIO_DAILY_CALLS", 600))
    studio_guest_daily: int = field(default_factory=lambda: _int("HALO_STUDIO_GUEST_DAILY", 200))  # messages from visitors with no wallet, all together, UTC day; 0 = sign in to talk
    # HALO_CHAT_ACTS=on: the dashboard's chat acts on what the owner says, at once and with no wallet
    # signature (open, close, stop, start, change settings, a rule for the agent's own trading), and
    # the decision lane reads that rule. For demonstrations on the test network: refused on mainnet.
    chat_acts: bool = field(default_factory=lambda: os.environ.get("HALO_CHAT_ACTS", "") == "on")
    # The agent's face and voice in the chat panel. HALO_VOICE=on with a key speaks and hears through
    # ElevenLabs; anything else gives the same replies and lines as text. Voice ids are named by each
    # character's own file (characters/<id>/character.json), e.g. HALO_VOICE_ID_MIO.
    voice_on: bool = field(default_factory=lambda: os.environ.get("HALO_VOICE", "") == "on")
    elevenlabs_api_key: str = field(default_factory=lambda: os.environ.get("HALO_ELEVENLABS_API_KEY", ""), repr=False)
    voice_model: str = field(default_factory=lambda: os.environ.get("HALO_VOICE_MODEL", "eleven_flash_v2_5"))
    voice_daily_chars: int = field(default_factory=lambda: _int("HALO_VOICE_DAILY_CHARS", 20000))  # all speech, UTC day
    voice_per_min: int = field(default_factory=lambda: _int("HALO_VOICE_PER_MIN", 12))  # lines per client per minute
    voice_daily_hears: int = field(default_factory=lambda: _int("HALO_VOICE_DAILY_HEARS", 400))  # spoken questions turned to text, all owners, UTC day
    # Each wallet's own share of those, so a few owners cannot spend everyone's day: what its agent says
    # aloud (chat replies and its announcements) and how many questions it may ask aloud, UTC day.
    voice_user_daily_chars: int = field(default_factory=lambda: _int("HALO_VOICE_USER_DAILY_CHARS", 2000))
    voice_user_daily_hears: int = field(default_factory=lambda: _int("HALO_VOICE_USER_DAILY_HEARS", 20))
    # The example account (/demo) asks aloud and answers aloud, signed in or not. Off by default; its own caps.
    demo_voice: bool = field(default_factory=lambda: os.environ.get("HALO_DEMO_VOICE", "") == "on")
    demo_voice_daily_chars: int = field(default_factory=lambda: _int("HALO_DEMO_VOICE_DAILY_CHARS", 10000))  # UTC day
    demo_voice_daily_hears: int = field(default_factory=lambda: _int("HALO_DEMO_VOICE_DAILY_HEARS", 200))  # UTC day
    # Bringing USDC from another chain inside the site (bridge.py). HALO_BRIDGE=on shows it in the deposit
    # step; anything else and no route is asked for and nothing is shown. Amounts are in USD per transfer.
    # The network fee of the owner's own transactions (deposit, grant, revoke, withdrawal) paid by the
    # grantee through Injective's fee delegation (gas.py). HALO_PAY_USER_GAS=on offers it.
    pay_user_gas: bool = field(default_factory=lambda: os.environ.get("HALO_PAY_USER_GAS", "") == "on")
    pay_user_gas_daily: int = field(default_factory=lambda: _int("HALO_PAY_USER_GAS_DAILY", 100))  # per wallet, UTC day
    pay_user_gas_global_daily: int = field(default_factory=lambda: _int("HALO_PAY_USER_GAS_GLOBAL_DAILY", 20000))  # every wallet together
    bridge_on: bool = field(default_factory=lambda: os.environ.get("HALO_BRIDGE", "") == "on")
    bridge_min_usd: Decimal = field(default_factory=lambda: _dec("HALO_BRIDGE_MIN_USD", "5"))
    # Up to the most a route takes in one transfer: what is brought beyond the trading account's room
    # stays in the owner's wallet on Injective, theirs to trade on Helix or anywhere (2026-12-04: the
    # hackathon counts what comes into Injective, so nothing here holds it back).
    bridge_max_usd: Decimal = field(default_factory=lambda: _dec("HALO_BRIDGE_MAX_USD", "10000"))
    # deBridge takes a flat fee in the source chain's coin (0.005 BNB) on top of its share, so a small transfer loses most to it.
    bridge_debridge_min_usd: Decimal = field(default_factory=lambda: _dec("HALO_BRIDGE_DEBRIDGE_MIN_USD", "50"))
    bridge_wallet_daily: int = field(default_factory=lambda: _int("HALO_BRIDGE_WALLET_DAILY", 0))  # transfers one wallet may send, UTC day; 0 = no limit
    # Our referral code at deBridge: written into each order on chain, so the orders that came through
    # this site can be told apart by anyone. Empty: orders carry none.
    bridge_debridge_referral: str = field(default_factory=lambda: os.environ.get("HALO_BRIDGE_DEBRIDGE_REFERRAL", ""))
    bridge_skip_key: str = field(default_factory=lambda: os.environ.get("HALO_BRIDGE_SKIP_KEY", ""), repr=False)  # Skip Go API key; empty uses its keyless limits
    # LI.FI (mainnet only): the quick route for USDC, and USDT or ETH swapped into USDC on the way. It
    # keeps about 0.3%, with a floor that makes a very small transfer dear, hence its own minimum.
    bridge_lifi_min_usd: Decimal = field(default_factory=lambda: _dec("HALO_BRIDGE_LIFI_MIN_USD", "10"))
    # Without a key LI.FI answers one address about 75 quotes in two hours, for every visitor together.
    bridge_lifi_key: str = field(default_factory=lambda: os.environ.get("HALO_BRIDGE_LIFI_KEY", ""), repr=False)
    # The name each transfer carries on chain (LI.FI's own event names it), so those that came through this site can be told apart.
    bridge_lifi_integrator: str = field(default_factory=lambda: os.environ.get("HALO_BRIDGE_LIFI_INTEGRATOR", "halotrade"))
    # Connecting a wallet app through Reown's AppKit (WalletConnect), as HaloArena's site does: the
    # project's id from Reown's dashboard. It is public, sent to every page. Empty: that way of
    # connecting is not offered and the page's security policy names none of Reown's addresses.
    reown_project_id: str = field(default_factory=lambda: os.environ.get("HALO_REOWN_PROJECT_ID", ""))
    # Bitget Wallet's browser extension on a computer. Off (the default, the team's decision of 12-04:
    # the extension does not work with the Bitget Wallet app): with a Reown project a computer connects
    # only by scanning the QR code with the Bitget Wallet app. Phones keep the app's own browser either
    # way, and with no Reown project the extension stays, being then the only way in.
    wallet_extension: bool = field(default_factory=lambda: os.environ.get("HALO_WALLET_EXTENSION", "") == "on")
    characters_dir: str = field(default_factory=lambda: os.environ.get("HALO_CHARACTERS_DIR", ""))  # empty: the repository's characters/
    # A folder holding Live2D's Cubism Core and Web Framework (vendor/live2dcubismcore@6.0.1/,
    # vendor/cubism-framework@5-r.5/), served at /vendor/. Empty: no Live2D player. Live2D's files are
    # not in the repository: their licence allows development, and publishing needs a release licence.
    live2d_vendor_dir: str = field(default_factory=lambda: os.environ.get("HALO_LIVE2D_VENDOR_DIR", ""))
    # Hourly rounds (rounds.py, docs/ROUNDS.md). HALO_ROUNDS=on runs them; anything else and no round
    # opens, no pick is taken and the page shows none. A joined wallet's position is its balance times
    # `rounds_size_mult` (never above HALO_MAX_LEVERAGE), with a stop `rounds_stop_pct` away.
    rounds_on: bool = field(default_factory=lambda: os.environ.get("HALO_ROUNDS", "") == "on")
    rounds_size_mult: Decimal = field(default_factory=lambda: _dec("HALO_ROUNDS_SIZE_MULT", "2"))
    rounds_stop_pct: Decimal = field(default_factory=lambda: _dec("HALO_ROUNDS_STOP_PCT", "0.05"))
    rounds_daily_loss: Decimal = field(default_factory=lambda: _dec("HALO_ROUNDS_DAILY_LOSS", "0.10"))  # realized, of the UTC day's start
    rounds_seats: int = field(default_factory=lambda: _int("HALO_ROUNDS_SEATS", 150))  # picks one round takes
    rounds_max_members: int = field(default_factory=lambda: _int("HALO_ROUNDS_MAX_MEMBERS", 300))
    # The first round's hour, "2026-12-06T03" (UTC). Empty: the next hour once rounds are on.
    rounds_from: str = field(default_factory=lambda: os.environ.get("HALO_ROUNDS_FROM", ""))
    # Hours with no round, comma-separated "2026-12-09T18,2026-12-09T19" (UTC): a scheduled news release.
    rounds_skip: str = field(default_factory=lambda: os.environ.get("HALO_ROUNDS_SKIP", ""))
    # The characters' debate (docs/ROUNDS.md "The debate"): with the model configured, Mio reads the
    # market and makes the call, Lobi argues the other side, and both talk the round through. Calls are
    # per round, never per wallet. HALO_ROUNDS_TALK=off, no model, or a failed call: fixed lines.
    rounds_talk: bool = field(default_factory=lambda: os.environ.get("HALO_ROUNDS_TALK", "on") != "off")
    rounds_talk_daily_calls: int = field(default_factory=lambda: _int("HALO_ROUNDS_TALK_DAILY_CALLS", 200))  # about 5 a round
    rounds_voice_daily_chars: int = field(default_factory=lambda: _int("HALO_ROUNDS_VOICE_DAILY_CHARS", 30000))  # the lines spoken aloud, UTC day
    risk: Risk = field(default_factory=Risk)

    @property
    def chain_endpoints(self) -> dict[str, str]:
        """The endpoints set to replace the network's public ones, by the SDK's own names."""
        named = {
            "grpc_endpoint": self.chain_grpc, "grpc_exchange_endpoint": self.chain_exchange_grpc,
            "grpc_explorer_endpoint": self.chain_explorer_grpc, "chain_stream_endpoint": self.chain_stream_grpc,
            "lcd_endpoint": self.chain_lcd, "tm_websocket_endpoint": self.chain_tm_websocket,
        }
        return {name: value for name, value in named.items() if value}

    @property
    def llm_configured(self) -> bool:
        return bool(self.llm_api_key and self.llm_model)

    @property
    def telegram_configured(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_bot_username and self.telegram_webhook_secret)
