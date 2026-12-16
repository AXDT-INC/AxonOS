-- Keep the accepted consent audience and all existing conversion IDs intact.
-- Only the worker holds the key used for the wallet hashes. An empty policy
-- is the pre-upgrade state, never permission to forget an active exclusion.
BEGIN;
\ir 010_x_capi_v7_postflight.sql
ALTER TABLE x_capi_config_guard
    ADD COLUMN wallet_revision BIGINT NOT NULL DEFAULT 0,
    ADD COLUMN wallet_exclusion_scope CHAR(64),
    ADD COLUMN excluded_wallet_hashes TEXT[] NOT NULL DEFAULT '{}',
    ADD CONSTRAINT x_capi_wallet_policy_check CHECK (
        (wallet_revision = 0 AND wallet_exclusion_scope IS NULL
         AND cardinality(excluded_wallet_hashes) = 0)
        OR
        (wallet_revision > 0 AND wallet_exclusion_scope IS NOT NULL
         AND wallet_exclusion_scope ~ '^[0-9a-f]{64}$'
         AND cardinality(excluded_wallet_hashes) <= 4096
         AND array_position(excluded_wallet_hashes, NULL) IS NULL)
    );
UPDATE x_capi_schema_meta SET schema_version=8 WHERE singleton;
\ir 011_x_capi_v8_postflight.sql
COMMIT;
