CREATE TABLE public.retell_calls (
  id uuid PRIMARY KEY DEFAULT (gen_random_uuid()),
  tenant_id uuid NOT NULL,
  retell_call_id text UNIQUE NOT NULL,
  booking_confirmed boolean,
  call_summary text,
  call_status text NOT NULL,
  notification_data jsonb NOT NULL DEFAULT ('{}'),
  ended_at timestamptz,
  received_at timestamptz NOT NULL DEFAULT now(),
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (tenant_id, retell_call_id)
);

ALTER TABLE public.retell_calls ADD FOREIGN KEY (tenant_id) REFERENCES public.tenants (id) DEFERRABLE INITIALLY IMMEDIATE;

ALTER TABLE public.retell_calls ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.retell_calls FROM public, anon, authenticated;
GRANT select, insert ON public.retell_calls TO service_role;
