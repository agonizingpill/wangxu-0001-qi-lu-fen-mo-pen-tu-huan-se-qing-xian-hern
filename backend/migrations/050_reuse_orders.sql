CREATE TABLE reuse_orders (
    code text PRIMARY KEY,
    old_color text NOT NULL CHECK (old_color IN ('ivory', 'oxide', 'graphite', 'teal')),
    requested_grams integer NOT NULL CHECK (requested_grams BETWEEN 1 AND 30000),
    risk_limit_grams double precision NOT NULL CHECK (risk_limit_grams >= 0),
    status text NOT NULL DEFAULT 'reserved' CHECK (status IN ('reserved', 'unfilled', 'issued', 'cancelled')),
    unfilled_reason text CHECK (unfilled_reason IN ('short', 'over_limit')),
    risk_grams double precision NOT NULL DEFAULT 0 CHECK (risk_grams >= 0),
    opened_by text NOT NULL,
    opened_at timestamptz NOT NULL DEFAULT now(),
    closed_at timestamptz
);

CREATE TABLE reuse_reservations (
    order_code text NOT NULL REFERENCES reuse_orders(code),
    changeover_code text NOT NULL,
    round smallint NOT NULL,
    probability double precision NOT NULL CHECK (probability BETWEEN 0 AND 1),
    reserved_grams integer NOT NULL CHECK (reserved_grams >= 0),
    issued_grams integer NOT NULL DEFAULT 0 CHECK (issued_grams >= 0),
    PRIMARY KEY (order_code, changeover_code, round),
    FOREIGN KEY (changeover_code, round) REFERENCES powder_isolations(changeover_code, round)
);

CREATE INDEX reuse_reservations_by_bin ON reuse_reservations(changeover_code, round);
