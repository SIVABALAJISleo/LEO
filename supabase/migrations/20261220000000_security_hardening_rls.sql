-- Security Hardening Migration (2026-12-20)
-- Restricts overly permissive service policies strictly to service_role
-- and ensures any storage buckets remain private by default.

-- 1. payment_webhook_events: restrict inserts strictly to service_role
DROP POLICY IF EXISTS "Service can insert webhook events" ON public.payment_webhook_events;
CREATE POLICY "Service can insert webhook events"
  ON public.payment_webhook_events
  FOR INSERT
  TO service_role
  WITH CHECK (true);

-- 2. expectation_locks: restrict management strictly to service_role
DROP POLICY IF EXISTS "System can manage locks" ON public.expectation_locks;
CREATE POLICY "System can manage locks"
  ON public.expectation_locks
  FOR ALL
  TO service_role
  USING (true)
  WITH CHECK (true);

-- 3. Enforce private storage buckets if storage schema is present
DO $$
BEGIN
  IF EXISTS (
    SELECT 1 FROM information_schema.tables
    WHERE table_schema = 'storage' AND table_name = 'buckets'
  ) THEN
    UPDATE storage.buckets SET public = false WHERE public = true;
  END IF;
END
$$;
