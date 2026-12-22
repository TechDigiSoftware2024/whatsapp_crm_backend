-- ============================================================
-- 021 — Self-hosted Postgres (no Supabase)
--
-- * public.app_users replaces Supabase Auth (auth.users).
-- * Foreign keys that pointed at auth.users are dropped so new users
--   can be created without the Supabase auth schema.
-- * auth.uid() stub so restored Supabase functions/policies that
--   reference it still compile (it returns NULL outside Supabase).
-- * public.realtime_changes + triggers replace Supabase Realtime; the
--   frontend polls GET /api/realtime/poll.
--
-- Idempotent — safe to run multiple times.
-- ============================================================

-- gen_random_uuid() is built in since Postgres 13; extensions are best-effort
-- because a non-superuser owner may not be allowed to create them.
DO $$
BEGIN
  CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
EXCEPTION WHEN insufficient_privilege THEN
  RAISE NOTICE 'skipping uuid-ossp (insufficient privilege)';
END $$;

-- ------------------------------------------------------------
-- Users
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.app_users (
  id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
  email TEXT NOT NULL,
  password_hash TEXT NOT NULL,
  full_name TEXT,
  banned_until TIMESTAMPTZ,
  token_version INTEGER NOT NULL DEFAULT 0,
  last_sign_in_at TIMESTAMPTZ,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS app_users_email_lower_idx
  ON public.app_users (lower(email));

-- ------------------------------------------------------------
-- Drop FKs to auth.users (only exists if the Supabase auth schema
-- was restored with the dump).
-- ------------------------------------------------------------
DO $$
DECLARE
  r RECORD;
BEGIN
  IF to_regclass('auth.users') IS NULL THEN
    RETURN;
  END IF;
  FOR r IN
    SELECT conrelid::regclass AS tbl, conname
    FROM pg_constraint
    WHERE contype = 'f'
      AND confrelid = to_regclass('auth.users')
  LOOP
    EXECUTE format('ALTER TABLE %s DROP CONSTRAINT IF EXISTS %I', r.tbl, r.conname);
  END LOOP;
END $$;

-- ------------------------------------------------------------
-- auth.uid() stub
-- ------------------------------------------------------------
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname = 'auth') THEN
    EXECUTE 'CREATE SCHEMA auth';
  END IF;
  IF NOT EXISTS (
    SELECT 1
    FROM pg_proc p
    JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = 'auth' AND p.proname = 'uid'
  ) THEN
    EXECUTE $fn$
      CREATE FUNCTION auth.uid() RETURNS UUID
      LANGUAGE sql STABLE
      AS $body$
        SELECT NULLIF(current_setting('request.jwt.claim.sub', true), '')::uuid
      $body$
    $fn$;
  END IF;
EXCEPTION WHEN insufficient_privilege THEN
  RAISE NOTICE 'skipping auth.uid() stub (insufficient privilege)';
END $$;

-- ------------------------------------------------------------
-- Row-level security off: policies depend on auth.uid(), which is
-- always NULL here. The FastAPI backend scopes every query by user_id.
-- ------------------------------------------------------------
DO $$
DECLARE
  r RECORD;
BEGIN
  FOR r IN
    SELECT c.relname
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relrowsecurity
  LOOP
    EXECUTE format('ALTER TABLE public.%I DISABLE ROW LEVEL SECURITY', r.relname);
  END LOOP;
END $$;

-- ------------------------------------------------------------
-- Realtime change log (polled by the frontend)
-- ------------------------------------------------------------
CREATE TABLE IF NOT EXISTS public.realtime_changes (
  id BIGSERIAL PRIMARY KEY,
  user_id UUID,
  table_name TEXT NOT NULL,
  op TEXT NOT NULL,
  new_row JSONB,
  old_row JSONB,
  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS realtime_changes_user_id_idx
  ON public.realtime_changes (user_id, id);
CREATE INDEX IF NOT EXISTS realtime_changes_created_at_idx
  ON public.realtime_changes (created_at);

CREATE OR REPLACE FUNCTION public.realtime_capture()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
DECLARE
  owner UUID;
  conv_id UUID;
BEGIN
  IF TG_TABLE_NAME = 'conversations' THEN
    IF TG_OP = 'DELETE' THEN
      owner := OLD.user_id;
    ELSE
      owner := NEW.user_id;
    END IF;
  ELSE
    IF TG_OP = 'DELETE' THEN
      conv_id := OLD.conversation_id;
    ELSE
      conv_id := NEW.conversation_id;
    END IF;
    SELECT c.user_id INTO owner FROM public.conversations c WHERE c.id = conv_id;
  END IF;

  INSERT INTO public.realtime_changes (user_id, table_name, op, new_row, old_row)
  VALUES (
    owner,
    TG_TABLE_NAME,
    TG_OP,
    CASE WHEN TG_OP = 'DELETE' THEN NULL ELSE to_jsonb(NEW) END,
    CASE WHEN TG_OP = 'INSERT' THEN NULL ELSE to_jsonb(OLD) END
  );

  IF TG_OP = 'DELETE' THEN
    RETURN OLD;
  END IF;
  RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS realtime_capture_conversations ON public.conversations;
CREATE TRIGGER realtime_capture_conversations
  AFTER INSERT OR UPDATE OR DELETE ON public.conversations
  FOR EACH ROW EXECUTE FUNCTION public.realtime_capture();

DROP TRIGGER IF EXISTS realtime_capture_messages ON public.messages;
CREATE TRIGGER realtime_capture_messages
  AFTER INSERT OR UPDATE OR DELETE ON public.messages
  FOR EACH ROW EXECUTE FUNCTION public.realtime_capture();

DROP TRIGGER IF EXISTS realtime_capture_message_reactions ON public.message_reactions;
CREATE TRIGGER realtime_capture_message_reactions
  AFTER INSERT OR UPDATE OR DELETE ON public.message_reactions
  FOR EACH ROW EXECUTE FUNCTION public.realtime_capture();
