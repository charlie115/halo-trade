-- The Trading Cup's record (docs/RUNBOOK.md 9p): every trade the registered wallets make on
-- Injective's exchange, as the public indexer reports it, what they paid or received in funding, and
-- what their accounts held over time. Rows are added, or refreshed with what a later read adds; the
-- scores are computed from these rows on demand and are never stored as the record.
CREATE SCHEMA IF NOT EXISTS cup;

-- A wallet taking part. Its trades count from `registered_at`.
CREATE TABLE cup.wallets (
    address       text        PRIMARY KEY,          -- inj1...
    evm           text        NOT NULL UNIQUE,      -- the same account as 0x..., lowercase
    label         text,                             -- a handle from the sign-up
    account       text,                             -- the HaloArena account its CP goes to
    registered_at timestamptz NOT NULL,
    source        text        NOT NULL,             -- where the registration came from: form, haloarena, halotrade
    active        boolean     NOT NULL DEFAULT true,
    added_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT wallet_address CHECK (address ~ '^inj1[02-9ac-hj-np-z]{38}$'),
    CONSTRAINT wallet_evm CHECK (evm ~ '^0x[0-9a-f]{40}$')
);

-- A scored stretch of time, e.g. the cup's first and second rounds.
CREATE TABLE cup.windows (
    name      text        PRIMARY KEY,
    starts_at timestamptz NOT NULL,
    ends_at   timestamptz NOT NULL,
    CONSTRAINT window_order CHECK (ends_at > starts_at)
);

-- One fill, as the indexer reported it, in human units: every perpetual is quoted in USDC; a spot
-- market in its own quote asset. `notional_usd` is set when that asset is a dollar coin.
CREATE TABLE cup.fills (
    kind           text        NOT NULL,            -- derivative | spot
    trade_id       text        NOT NULL,            -- "<block>_<n>", one per fill
    subaccount_id  text        NOT NULL,
    address        text        NOT NULL REFERENCES cup.wallets (address),
    market_id      text        NOT NULL,
    ticker         text,
    order_hash     text        NOT NULL,            -- the pieces of one order share it
    cid            text,
    direction      text        NOT NULL,            -- buy | sell
    execution_side text        NOT NULL,            -- maker | taker
    execution_type text        NOT NULL,
    price          numeric     NOT NULL,
    quantity       numeric     NOT NULL,
    notional       numeric     NOT NULL,            -- price x quantity, in the quote asset
    quote          text        NOT NULL,
    notional_usd   numeric,
    fee            numeric     NOT NULL,            -- in the quote asset
    pnl            numeric,                         -- derivatives: the price-difference result Injective reports; NULL for spot
    is_liquidation boolean     NOT NULL DEFAULT false,
    height         bigint      NOT NULL,
    executed_at    timestamptz NOT NULL,
    seen_at        timestamptz NOT NULL,
    -- Who was on the other side, read from the same block of the same market. For information only:
    -- nothing is left out of a score for it. NULL until looked up.
    counterparties text[],
    self_trade     boolean,
    PRIMARY KEY (kind, trade_id, subaccount_id),
    CONSTRAINT fill_kind CHECK (kind IN ('derivative', 'spot')),
    CONSTRAINT fill_direction CHECK (direction IN ('buy', 'sell')),
    CONSTRAINT fill_amounts CHECK (price > 0 AND quantity > 0 AND notional > 0)
);
CREATE INDEX fills_address_time ON cup.fills (address, executed_at);
CREATE INDEX fills_time ON cup.fills (executed_at);
CREATE INDEX fills_unmatched ON cup.fills (executed_at) WHERE counterparties IS NULL;

-- Hourly funding settled on a position: received (+) or paid (-), in USDC.
CREATE TABLE cup.funding (
    subaccount_id text        NOT NULL,
    market_id     text        NOT NULL,
    paid_at       timestamptz NOT NULL,
    address       text        NOT NULL REFERENCES cup.wallets (address),
    amount        numeric     NOT NULL,
    seen_at       timestamptz NOT NULL,
    PRIMARY KEY (subaccount_id, market_id, paid_at)
);
CREATE INDEX funding_address_time ON cup.funding (address, paid_at);

-- What the account held in dollar coins at one read: the wallet's bank balance, every subaccount,
-- and each open position's margin plus its unrealized result at the mark. Other assets are not valued.
CREATE TABLE cup.account_values (
    address   text        NOT NULL REFERENCES cup.wallets (address),
    seen_at   timestamptz NOT NULL,
    value_usd numeric     NOT NULL,
    detail    jsonb       NOT NULL,
    PRIMARY KEY (address, seen_at)
);

-- How far each wallet's history has been read, per stream.
CREATE TABLE cup.cursors (
    address    text        NOT NULL REFERENCES cup.wallets (address),
    stream     text        NOT NULL,                -- derivative | spot | funding
    done_until timestamptz NOT NULL,
    PRIMARY KEY (address, stream)
);
