BEGIN;

-- Prevent tenant writes between the backfill and column removal.
LOCK TABLE public.tenants IN ACCESS EXCLUSIVE MODE;

CREATE TABLE public.tenant_agents (
  id text PRIMARY KEY,
  tenant_id uuid NOT NULL REFERENCES public.tenants (id) ON DELETE CASCADE,
  retell_secret_ref text NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now(),
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX ON public.tenant_agents (tenant_id);

ALTER TABLE public.tenant_agents ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.tenant_agents FROM public, anon, authenticated;
GRANT select ON public.tenant_agents TO service_role;

INSERT INTO public.tenant_agents (id, tenant_id, retell_secret_ref)
SELECT retell_agent_id, id, retell_secret_ref FROM public.tenants;

ALTER TABLE public.tenants
  DROP COLUMN retell_agent_id,
  DROP COLUMN retell_secret_ref;

COMMIT;
