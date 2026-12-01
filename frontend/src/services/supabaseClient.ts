import { createClient } from '@supabase/supabase-js';

const supabaseUrl = import.meta.env.VITE_SUPABASE_URL;
const supabaseAnonKey = import.meta.env.VITE_SUPABASE_ANON_KEY;

if (!supabaseUrl || !supabaseAnonKey) {
  throw new Error(
    'Missing required environment variables: VITE_SUPABASE_URL and VITE_SUPABASE_ANON_KEY must be configured.'
  );
}

const storageKey = `sb-${new URL(supabaseUrl).hostname.split('.')[0]}-auth-token`;
localStorage.removeItem(storageKey);
localStorage.removeItem(`${storageKey}-code-verifier`);

export const supabase = createClient(supabaseUrl, supabaseAnonKey, {
  auth: { storage: sessionStorage, storageKey },
});
