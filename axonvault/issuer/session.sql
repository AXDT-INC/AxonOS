-- Run as the owner of the AxonOS wallet session table, in the gate database.
-- Grant membership of axonvault_lookup to the dedicated issuer login separately.
BEGIN;
DO $role$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'axonvault_lookup') THEN
        CREATE ROLE axonvault_lookup NOLOGIN;
    END IF;
END $role$;
CREATE SCHEMA IF NOT EXISTS axonvault_identity;
REVOKE ALL ON SCHEMA axonvault_identity FROM PUBLIC;
CREATE OR REPLACE FUNCTION axonvault_identity.wallet_for_cookie(candidate text)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER STABLE
SET search_path = pg_catalog, pg_temp
AS $lookup$
BEGIN
    RETURN (SELECT lower(wallet_address) FROM public.axgt_auth_tokens
            WHERE token = candidate
              AND CASE status WHEN 'current' THEN expires_at WHEN 'grace' THEN grace_until END
                  > extract(epoch FROM statement_timestamp())
              AND lower(wallet_address) ~ '^0x[0-9a-f]{40}$'
              AND lower(wallet_address) NOT LIKE '0x6775657374%');
END $lookup$;
REVOKE ALL ON FUNCTION axonvault_identity.wallet_for_cookie(text) FROM PUBLIC;
GRANT USAGE ON SCHEMA axonvault_identity TO axonvault_lookup;
GRANT EXECUTE ON FUNCTION axonvault_identity.wallet_for_cookie(text) TO axonvault_lookup;
COMMIT;
