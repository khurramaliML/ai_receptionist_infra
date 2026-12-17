-- Commit the new label before any index or check uses it.
-- Postgres rejects an enum value in the same transaction that adds it (55P04).
alter type public.alert_type add value 'credit_exhausted';
