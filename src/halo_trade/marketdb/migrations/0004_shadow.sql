-- The shadow book (docs/RUNBOOK.md 9g): a strategy followed on live market data with no orders.
-- Every four hours each coin's book since the start is replayed and what it said is added here,
-- stamped with the decision it was for; rows are only ever added, so the record shows what the
-- strategy said at the time and not what hindsight would. Written by the halo_lab role.

CREATE TABLE lab.shadow_books (
    id bigserial PRIMARY KEY,
    name text NOT NULL UNIQUE,
    start_ms bigint NOT NULL,  -- the first decision followed
    config jsonb NOT NULL,     -- the rule, the coins, the sleeve, the risk and the costs assumed
    created_at timestamptz NOT NULL DEFAULT now()
);

-- One coin at one decision: its book since the start, as that decision's replay left it.
CREATE TABLE lab.shadow_ticks (
    book_id bigint NOT NULL REFERENCES lab.shadow_books (id),
    decided_at timestamptz NOT NULL,
    coin text NOT NULL,
    computed_at timestamptz NOT NULL DEFAULT now(),
    net_usd numeric NOT NULL,   -- the closed trades since the start
    open_usd numeric,           -- the open position, as if closed at the last bar
    position jsonb,             -- the open position: side, entry, stop, size, when it opened
    trades integer NOT NULL,    -- closed since the start
    signal jsonb NOT NULL,      -- what the rule saw and did at this decision
    data jsonb NOT NULL,        -- the bars read and the data version
    PRIMARY KEY (book_id, decided_at, coin)
);

-- A closed trade, kept from the first replay that closed it. A later replay that disagrees is an
-- error the tick records; this row is not changed.
CREATE TABLE lab.shadow_trades (
    book_id bigint NOT NULL REFERENCES lab.shadow_books (id),
    coin text NOT NULL,
    opened_ms bigint NOT NULL,
    closed_ms bigint NOT NULL,
    side text NOT NULL,
    entry numeric NOT NULL,
    exit numeric NOT NULL,
    reason text NOT NULL,
    pnl_usd numeric NOT NULL,
    r real,
    first_seen_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (book_id, coin, opened_ms)
);

-- Injective mainnet's book for each coin, every 15 minutes: what a market order of each size would
-- have cost, in bps from the mid (half the spread included), against the costs the book assumes.
CREATE TABLE lab.shadow_costs (
    seen_at timestamptz NOT NULL,
    coin text NOT NULL,
    market_id text NOT NULL,
    mid numeric NOT NULL,
    spread_bps real NOT NULL,
    costs jsonb NOT NULL,  -- {"100": {"buy": bps, "sell": bps}, ...}; a side the book could not fill is null
    PRIMARY KEY (seen_at, coin)
);
