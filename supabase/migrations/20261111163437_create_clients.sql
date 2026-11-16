CREATE TABLE public.clients (
  id uuid PRIMARY KEY DEFAULT (gen_random_uuid()),
  tenant_id uuid NOT NULL,
  phone_number text NOT NULL,
  email text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX ON public.clients (tenant_id, phone_number);

CREATE INDEX ON public.clients (phone_number);

COMMENT ON TABLE public.clients IS 'Saved when a booking is made. On reschedule/cancel, look up email by phone, then fetch bookings from cal.com by email.';

COMMENT ON COLUMN public.clients.phone_number IS 'E.164 format, e.g. +923001234567';

ALTER TABLE public.clients ADD FOREIGN KEY (tenant_id) REFERENCES public.tenants (id) DEFERRABLE INITIALLY IMMEDIATE;

ALTER TABLE public.clients ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.clients FROM public, anon, authenticated;
GRANT select, insert ON public.clients TO service_role;
