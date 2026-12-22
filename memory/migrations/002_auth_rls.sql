-- Deimos accounts: every signed-in user sees and changes only their own rows.
--
-- Run once in the Supabase SQL editor, after 001_search.sql. Safe to run again.
-- Until this has run, anyone holding the project's anon key can read every
-- user's memories, so run it before shipping that key in Deimos.
--
-- It runs as one transaction: if anything fails, nothing changes. The result
-- shown at the end is a check list; every row should say OK.

BEGIN;

-- ── A users row for every account ───────────────────────────────────────────
-- The memory tables reference public.users(id); accounts live in auth.users.

CREATE OR REPLACE FUNCTION public.handle_new_user()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = '' AS $$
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

-- Policies are ORed together, so one leftover "allow all" policy would undo
-- everything below. Remove every existing policy on Deimos's tables first.
DO $$
DECLARE p record;
BEGIN
    FOR p IN SELECT tablename, policyname FROM pg_policies
             WHERE schemaname = 'public'
               AND tablename IN ('users', 'conversations', 'messages', 'semantic_memories',
                                 'project_memories', 'episodic_memories', 'archive_memories') LOOP
        RAISE NOTICE 'Replacing policy "%" on %', p.policyname, p.tablename;
        EXECUTE format('DROP POLICY %I ON public.%I', p.policyname, p.tablename);
    END LOOP;
END;
$$;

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

-- ── No access without signing in ────────────────────────────────────────────
-- The policies already hide every row from anon; without grants it can't even
-- query the tables, so a policy mistake later doesn't expose them again.

REVOKE ALL ON public.users, public.conversations, public.messages, public.semantic_memories,
    public.project_memories, public.episodic_memories, public.archive_memories FROM anon, PUBLIC;
REVOKE EXECUTE ON FUNCTION public.search_memories(uuid, text, int, uuid) FROM anon, PUBLIC;
GRANT EXECUTE ON FUNCTION public.search_memories(uuid, text, int, uuid) TO authenticated, service_role;

COMMIT;

-- ── Check list ──────────────────────────────────────────────────────────────
-- Covers every table in the public schema, including any Deimos doesn't use.

SELECT c.relname::text AS item,
       CASE WHEN NOT c.relrowsecurity THEN 'PROBLEM: row level security is off'
            WHEN has_table_privilege('anon', c.oid, 'SELECT') THEN 'CHECK: anon may query this; review its policies'
            ELSE 'OK' END AS status
FROM pg_class c
WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p')
UNION ALL
SELECT 'users without an account',
       CASE WHEN count(*) = 0 THEN 'OK'
            ELSE 'CHECK: ' || count(*) || ' old user(s) have no login; their rows are kept but nobody can see them' END
FROM public.users u WHERE NOT EXISTS (SELECT 1 FROM auth.users a WHERE a.id = u.id)
ORDER BY 1;
