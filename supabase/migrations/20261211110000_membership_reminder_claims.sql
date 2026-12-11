SET LOCAL lock_timeout = '2000ms';
SET LOCAL statement_timeout = '30000ms';

CREATE TABLE IF NOT EXISTS public.membership_reminder_claims (
    id BIGSERIAL PRIMARY KEY,
    player_id INTEGER NOT NULL REFERENCES public.players(id),
    period TEXT NOT NULL,
    claim_token TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (
        status IN ('processing', 'sending', 'sent', 'failed', 'uncertain')
    ),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(player_id, period)
);

ALTER TABLE public.membership_reminder_claims
    ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.membership_reminder_claims
    FROM PUBLIC, anon, authenticated;

REVOKE ALL ON SEQUENCE public.membership_reminder_claims_id_seq
    FROM PUBLIC, anon, authenticated;
