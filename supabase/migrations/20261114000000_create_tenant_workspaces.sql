BEGIN;

CREATE TABLE public.tenant_workspaces (
  id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  tenant_id uuid NOT NULL REFERENCES public.tenants (id) ON DELETE CASCADE,
  name text NOT NULL,
  secret_key_ref text NOT NULL,
  sender_name text NOT NULL,
  sender_email text,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, id)
);

ALTER TABLE public.tenant_workspaces ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.tenant_workspaces FROM public, anon, authenticated;
GRANT SELECT ON public.tenant_workspaces TO service_role;

-- Adding the column locks tenant_agents through the backfill and column removal.
ALTER TABLE public.tenant_agents ADD COLUMN workspace_id uuid;

-- Existing agents share a workspace when their tenant and signing-key reference match.
-- Leave sender_email unset so migrated workspaces inherit the deployment's HOST_EMAIL.
INSERT INTO public.tenant_workspaces (tenant_id, name, secret_key_ref, sender_name)
SELECT DISTINCT tenant.id, tenant.name, agent.retell_secret_ref, tenant.email_from_name
FROM public.tenant_agents AS agent
JOIN public.tenants AS tenant ON tenant.id = agent.tenant_id;

UPDATE public.tenant_agents AS agent
SET workspace_id = workspace.id
FROM public.tenant_workspaces AS workspace
WHERE workspace.tenant_id = agent.tenant_id
  AND workspace.secret_key_ref = agent.retell_secret_ref;

ALTER TABLE public.tenant_agents
  ALTER COLUMN workspace_id SET NOT NULL,
  ADD CONSTRAINT tenant_agents_workspace_fkey
    FOREIGN KEY (tenant_id, workspace_id) REFERENCES public.tenant_workspaces (tenant_id, id),
  DROP COLUMN retell_secret_ref;

CREATE INDEX ON public.tenant_agents (workspace_id, tenant_id);

COMMIT;
