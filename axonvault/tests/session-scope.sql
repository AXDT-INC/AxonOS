-- Validate the lookup using the actual table created by the web gate. Discard
-- all fixtures in this connection, including the change of database role.
BEGIN;
INSERT INTO public.axgt_auth_tokens (token,wallet_address,issued_at,expires_at,status,grace_until)
SELECT 'fixture-' || label, address, now_s - 10, now_s + expires, status, now_s + grace
FROM (VALUES
    ('current', '0x' || repeat('1', 40), 'current', 60, 60),
    ('expired', '0x' || repeat('2', 40), 'current', -1, 60),
    ('grace', '0x' || repeat('3', 40), 'grace', -1, 60),
    ('stale', '0x' || repeat('4', 40), 'grace', 60, -1),
    ('guest', '0x6775657374' || repeat('0', 30), 'current', 60, 60)
) cases(label,address,status,expires,grace)
CROSS JOIN (SELECT extract(epoch FROM statement_timestamp()) AS now_s) t;
SET LOCAL ROLE vault_test;
DO $assert$
BEGIN
    IF has_table_privilege(current_user, 'public.axgt_auth_tokens', 'SELECT')
       OR axonvault_identity.wallet_for_cookie('fixture-current') IS DISTINCT FROM ('0x' || repeat('1',40))
       OR axonvault_identity.wallet_for_cookie('fixture-grace') IS DISTINCT FROM ('0x' || repeat('3',40))
       OR axonvault_identity.wallet_for_cookie('fixture-expired') IS NOT NULL
       OR axonvault_identity.wallet_for_cookie('fixture-stale') IS NOT NULL
       OR axonvault_identity.wallet_for_cookie('fixture-guest') IS NOT NULL
       OR axonvault_identity.wallet_for_cookie('fixture-missing') IS NOT NULL THEN
        RAISE EXCEPTION 'Unexpected wallet lookup authority or expiry behavior';
    END IF;
END $assert$;
ROLLBACK;
