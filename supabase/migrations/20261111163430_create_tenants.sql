CREATE TABLE public.tenants (
  id uuid PRIMARY KEY DEFAULT (gen_random_uuid()),
  name text NOT NULL,
  address text NOT NULL,
  business_phone text NOT NULL,
  timezone text NOT NULL,
  owner_email text NOT NULL,
  email_from_name text NOT NULL,
  retell_agent_id text UNIQUE NOT NULL,
  retell_secret_ref text NOT NULL,
  is_active boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE public.tenants ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.tenants FROM public, anon, authenticated;
GRANT select ON public.tenants TO service_role;
