-- Deimos accounts: every signed-in user sees and changes only their own rows.
--
-- Run once in the Supabase SQL editor, after 001_search.sql. Safe to run again.
-- Until this has run, anyone holding the project's anon key can read every
-- user's memories, so run it before shipping that key in Deimos.

-- ── A users row for every account ───────────────────────────────────────────
-- The memory tables reference public.users(id); accounts live in auth.users.

CREATE OR REPLACE FUNCTION public.handle_new_user()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = public AS $$
BEGIN
    INSERT INTO public.users (id) VALUES (NEW.id) ON CONFLICT (id) DO NOTHING;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS on_auth_user_created ON auth.users;
CREATE TRIGGER on_auth_user_created
    AFTER INSERT ON auth.users
    FOR EACH ROW EXECUTE FUNCTION public.handle_new_user();

-- Accounts created before this migration
INSERT INTO public.users (id) SELECT id FROM auth.users ON CONFLICT (id) DO NOTHING;

-- ── Row Level Security ──────────────────────────────────────────────────────
-- (select auth.uid()) is evaluated once per query rather than per row.

ALTER TABLE public.users ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "own user row" ON public.users;
CREATE POLICY "own user row" ON public.users
    FOR SELECT TO authenticated USING (id = (SELECT auth.uid()));

DO $$
DECLARE t text;
BEGIN
    FOREACH t IN ARRAY ARRAY['conversations', 'semantic_memories', 'project_memories',
                             'episodic_memories', 'archive_memories'] LOOP
        EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', t);
        EXECUTE format('DROP POLICY IF EXISTS "own rows" ON public.%I', t);
        EXECUTE format('CREATE POLICY "own rows" ON public.%I FOR ALL TO authenticated '
                       'USING (user_id = (SELECT auth.uid())) WITH CHECK (user_id = (SELECT auth.uid()))', t);
        EXECUTE format('CREATE INDEX IF NOT EXISTS %I ON public.%I (user_id)', t || '_user_id_idx', t);
    END LOOP;
END;
$$;

-- Messages have no user_id; they belong to the user who owns the conversation
ALTER TABLE public.messages ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS "own conversation messages" ON public.messages;
CREATE POLICY "own conversation messages" ON public.messages
    FOR ALL TO authenticated
    USING (EXISTS (SELECT 1 FROM public.conversations c
                   WHERE c.id = conversation_id AND c.user_id = (SELECT auth.uid())))
    WITH CHECK (EXISTS (SELECT 1 FROM public.conversations c
                        WHERE c.id = conversation_id AND c.user_id = (SELECT auth.uid())));
CREATE INDEX IF NOT EXISTS messages_conversation_id_idx ON public.messages (conversation_id);
