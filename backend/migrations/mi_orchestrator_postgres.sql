-- MI orchestrator durable state (Postgres / Supabase).
--
-- Today the orchestrator runs on the backend's existing Mongo through
-- mi_orchestrator.MongoStore. This migration is the target schema for moving
-- run state to Postgres/Supabase (the primary database), where claiming a
-- queued run can use SELECT ... FOR UPDATE SKIP LOCKED and state survives
-- backend migrations. Column shapes mirror the JSON documents the Mongo
-- store writes, so a backfill is a straight copy.
--
-- Apply manually in Supabase when ready; the backend does not require it.

create table if not exists public.mi_runs (
    id uuid primary key,
    objective text not null,
    user_email text not null,
    conversation_id text,
    route text not null default 'browser',
    status text not null default 'queued'
        check (status in ('queued','running','waiting_approval',
                          'waiting_user','completed','failed','cancelled')),
    budget jsonb not null default '{"max_steps":60,"max_seconds":1800,"max_tokens":400000}'::jsonb,
    checkpoint jsonb not null default '{}'::jsonb,
    result jsonb,
    error text,
    error_kind text check (error_kind in ('transient','permanent','ambiguous')),
    attempts integer not null default 0,
    steps_done integer not null default 0,
    tokens_used integer not null default 0,
    worker_id text,
    lease_expires_at timestamptz,
    heartbeat_at timestamptz,
    next_retry_at timestamptz,
    cancel_requested boolean not null default false,
    metadata jsonb not null default '{}'::jsonb,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    finished_at timestamptz
);
create index if not exists mi_runs_queue_idx
    on public.mi_runs (status, next_retry_at, created_at);
create index if not exists mi_runs_user_idx
    on public.mi_runs (user_email, created_at desc);
create index if not exists mi_runs_lease_idx
    on public.mi_runs (status, lease_expires_at);

create table if not exists public.mi_run_steps (
    id uuid primary key,
    run_id uuid not null references public.mi_runs(id) on delete cascade,
    seq integer not null,
    kind text not null,
    name text not null,
    summary text not null default '',
    status text not null default 'completed',
    duration_ms integer,
    signature text not null default '',
    at timestamptz not null default now(),
    unique (run_id, seq)
);

create table if not exists public.mi_run_events (
    id uuid primary key,
    run_id uuid not null references public.mi_runs(id) on delete cascade,
    kind text not null,
    data jsonb not null default '{}'::jsonb,
    at timestamptz not null default now()
);
create index if not exists mi_run_events_run_idx
    on public.mi_run_events (run_id, at);

create table if not exists public.mi_approvals (
    id uuid primary key,
    run_id uuid not null references public.mi_runs(id) on delete cascade,
    summary text not null,
    risk text not null default 'sensitive',
    status text not null default 'pending'
        check (status in ('pending','approved','denied','expired')),
    payload jsonb not null default '{}'::jsonb,
    decided_by text,
    decided_at timestamptz,
    expires_at timestamptz not null,
    created_at timestamptz not null default now()
);
create index if not exists mi_approvals_run_idx
    on public.mi_approvals (run_id, status);

-- Idempotency keys for side-effecting actions: one row per (run, key).
create table if not exists public.mi_run_actions (
    run_id uuid not null references public.mi_runs(id) on delete cascade,
    key text not null,
    status text not null default 'started',
    payload jsonb not null default '{}'::jsonb,
    result jsonb,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    primary key (run_id, key)
);

-- Local/cloud browser devices (mirrors mi_local_devices in Mongo).
create table if not exists public.mi_devices (
    id uuid primary key,
    user_email text not null,
    name text not null,
    token_hash text not null,
    active boolean not null default true,
    capabilities jsonb not null default '{}'::jsonb,
    agent_version text,
    last_seen timestamptz,
    created_at timestamptz not null default now(),
    revoked_at timestamptz
);
create index if not exists mi_devices_user_idx
    on public.mi_devices (user_email, active, last_seen desc);

-- Row level security: service role only; the backend enforces ownership.
alter table public.mi_runs enable row level security;
alter table public.mi_run_steps enable row level security;
alter table public.mi_run_events enable row level security;
alter table public.mi_approvals enable row level security;
alter table public.mi_run_actions enable row level security;
alter table public.mi_devices enable row level security;
