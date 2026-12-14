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

-- The issuer can start a browser handoff and consume a completed one. Only
-- the gate (table owner) can attach a verified wallet. No workspace token.
CREATE TABLE IF NOT EXISTS axonvault_identity.privy_logins (
    handle bytea PRIMARY KEY, client text NOT NULL, challenge text NOT NULL,
    state text NOT NULL, expires timestamptz NOT NULL, wallet text
);
REVOKE ALL ON axonvault_identity.privy_logins FROM PUBLIC, axonvault_lookup;
CREATE INDEX IF NOT EXISTS privy_login_expiry ON axonvault_identity.privy_logins(expires);
CREATE OR REPLACE FUNCTION axonvault_identity.begin_privy(bytea,text,text,text)
RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DELETE FROM axonvault_identity.privy_logins WHERE expires <= statement_timestamp();
    INSERT INTO axonvault_identity.privy_logins(handle,client,challenge,state,expires)
    VALUES ($1,$2,$3,$4,statement_timestamp() + interval '5 minutes');
$$;
CREATE OR REPLACE FUNCTION axonvault_identity.take_privy(bytea)
RETURNS TABLE(wallet text,client text,challenge text,state text,deadline bigint)
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
    DELETE FROM axonvault_identity.privy_logins AS f
    WHERE f.handle=$1 AND f.expires>statement_timestamp()
      AND f.wallet ~ '^0x[0-9a-f]{40}$' AND f.wallet NOT LIKE '0x6775657374%'
    RETURNING f.wallet,f.client,f.challenge,f.state,floor(extract(epoch FROM f.expires))::bigint;
$$;
REVOKE ALL ON FUNCTION axonvault_identity.begin_privy(bytea,text,text,text),
    axonvault_identity.take_privy(bytea) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION axonvault_identity.begin_privy(bytea,text,text,text),
    axonvault_identity.take_privy(bytea) TO axonvault_lookup;
COMMIT;
