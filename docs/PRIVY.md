# Optional AxonOS account sign-in

Privy handles account sign-in. AxonOS associates the verified account with its workspace and credit balance. The existing wallet flow, guest access and direct payments continue to work without a Privy app.

## Account visibility

| `AXON_PRIVY_ENABLED` | `AXON_PRIVY_UI_ENABLED` | Behavior with valid HTTPS and Privy settings |
| --- | --- | --- |
| Off | Either | The gate hides account links, returns 404 for both account routes and rejects account sessions. |
| `true` | Unset or `false` | Only an active AxonLife OAuth request can open sign-in and submit a proof. Direct requests to `/account/sign-in` and `/api/auth/account` return 404. |
| `true` | `true` | Also allow public AxonOS registration and account management. The landing page and workspace wizard offer sign-in. Purchases require separate configuration. |

### AxonLife handoff

Start with the existing native client's OAuth authorization request, including the registered callback, scope, resource, state and S256 challenge. Select Google or email on the issuer page. A same-origin POST opens a five-minute sign-in window. The gate verifies the Privy tokens and embedded wallet challenge, rotates the single-use browser handle and returns to the issuer for pilot checks and explicit consent. The client redeems the one-time code with its verifier. The issuer derives the same subject as wallet sign-in for that address.

This flow uses a separate Secure, HttpOnly `__Host-axonlife-login` cookie. It never creates a workspace session, replaces a wallet cookie or shows a payment form, even when the AxonOS account UI is enabled. Public native client IDs do not prove that a request came from an official app installation. Pilot checks control token issuance. A verified account binding may already exist before that check. For invite-only registration, enable the [Privy allowlist](https://docs.privy.io/user-management/users/managing-users/allowlist) under Users → Access Control and allow only the intended testers. This setting applies to the entire Privy app.

Before activation, apply [session.sql](../axonvault/issuer/session.sql) as the existing gate database owner in staging. The issuer login needs only the existing lookup role. Keep the issuer behind the trusted gate and private TLS edge. Use the same exact HTTPS origin for `AXGT_PUBLIC_BASE_URL` and `AXON_VAULT_ORIGIN`. Deploy the matching issuer code and authorization template, gate proxy, both gate listeners, account page and rebuilt browser bundle together. The gate supplies the feature header to the issuer. Keep the existing pilot roster and identity keys. Check direct denial, consent, denial, expiry, wallet coexistence and code redemption with both native clients before rollout.

For the AxonLife pilot, Privy runs in the browser on the issuer's origin. Under **App settings → Domains and clients**, allow only `https://app.axonos.io`. Under **Advanced → Allowed OAuth redirect URLs**, set `https://app.axonos.io/account/sign-in`. Remove localhost entries after testing. AxonLife's native callback is registered with the AxonOS issuer and stays out of Privy's redirect list. No Stripe, onramp or native Privy SDK configuration is required.

Keep the same Privy app ID for returning users. A separate app has a different identity namespace and may create different wallets. In the default production pilot, the user's embedded wallet must be on the Vault roster. After a successful sign-in with an unlisted wallet, the browser shows a pilot-access page (HTTP 403). The user can retry with an approved account or return to AxonLife. Returning sends `error=access_denied` with the original OAuth state. In [public Vault enrollment](../axonvault/DEPLOYMENT.md), each verified user can enroll their own device and account, subject to capacity and consent. The same rules apply to an independently verified Web3 wallet.

Reconcile pending AxonOS purchases before turning the UI off. Turning the UI off blocks public account routes. Previously issued workspace sessions remain subject to the master switch and their normal expiry. Disabling Privy prevents new Privy handoffs and code exchange. Already issued short-lived OAuth access tokens retain their normal expiry.

## Buy compute credits

With `AXON_PRIVY_UI_ENABLED=true` and Stripe Checkout enabled, **My account → Buy compute credits** accepts a USD amount and shows an estimate using the same pricing and limits as the workspace wizard. The browser submits the amount with the signed-in gate session. Only verified Stripe webhooks can add card credits. Checkout returns to the existing workspace payment status screen. If interrupted, use **Check previous payment** in the same tab before starting another checkout.

Leave `AXON_PRIVY_ONRAMP` unset for this flow. No Privy funding configuration is needed. Stripe billing details and the email entered at Checkout never select the AxonOS account.

## Run the fixture

From the repository root, use `tmux new-session -s axon-privy-check 'sh tools/privy-fixture/run.sh'`. The script uses a unique Compose project and ignores ambient Compose environment files. It expects a locally cached, separate gate test image with the Python dependencies installed. The default is `axonos:gate-1eea482`. A different test tag can be selected with `AXON_FIXTURE_GATE_IMAGE`. The source under test is mounted read-only.

Only the Node bundle step needs npm registry access. PostgreSQL runs in memory. Chromium and the gate use an internal network without published ports. The fixture runs the real issuer under TLS with disposable keys, a restricted database role and the gate proxy. It uses both registered native client IDs in Chromium. It simulates Privy, the signing iframe, provider redirects, Stripe, MoonPay and Base RPC. It exercises the built Core SDK bundle, cryptographic signatures, both gate token readers, signed webhook replay, x402 verification and the real deposit ledger. The gate test image has no Docker socket or GPU. The fixture cannot establish real device callback handling, provider eligibility, recovery on a new device, real transaction finality or GPU availability.

## Configure a separate test application

Use a dedicated HTTPS staging origin that routes to the browser gate. Replace `https://stage.example.org` everywhere with its exact origin including a nondefault port if used.

1. In the [Privy dashboard](https://dashboard.privy.io/), create a new development app. Open [Configuration → App settings → Basics](https://docs.privy.io/basics/get-started/dashboard/create-new-app) and copy the public app ID to `AXON_PRIVY_APP_ID`. In App settings, copy the public verification key for this app. For `AXON_PRIVY_PUBLIC_KEY` use just the base64 body of the P-256 SPKI public key, joining its lines and omitting the PEM markers. No Privy app secret is used. This pin must be replaced on key rotation.
2. Open [Configuration → App settings → Domains](https://docs.privy.io/recipes/dashboard/allowed-domains). Under Allowed origins select Web & mobile web and add only `https://stage.example.org`. Save. In [App settings → Advanced](https://docs.privy.io/recipes/react/allowed-oauth-redirects), add the exact allowed OAuth redirect URL `https://stage.example.org/account/sign-in`. Save.
3. In [User management → Authentication](https://docs.privy.io/basics/get-started/dashboard/configure-login-methods), enable email one-time codes and Google. Leave Apple off until you configure its credentials. The sign-in page shows Apple only when the Privy SDK reports `apple_oauth: true`. For custom credentials, register `https://auth.privy.io/api/v1/oauth/callback` as the Google web client's redirect URI and Apple Services ID return URL. Register `auth.privy.io` as the Apple domain. Configure provider credentials only in Privy. AxonOS binds the Privy user ID and verified embedded address. It never links independent Web3 accounts by email.
4. In [User management → Authentication → Advanced](https://docs.privy.io/user-management/users/identity-tokens), turn on **Return user data in an identity token**. The browser must be able to retrieve both SDK tokens. Do not enable cookie-only provider token delivery. AxonOS uses its own secure HttpOnly gate cookie.
5. Use [user-controlled embedded wallets](https://docs.privy.io/controls/authorization-keys/owners/configuration/user/overview) with Privy-managed recovery. The Core client sets automatic wallet creation to off for Ethereum and Solana, explicitly creates the first Ethereum wallet after authentication and selects the existing wallet thereafter. No smart accounts or gas sponsorship settings are required. The fixture covers the embedded-wallet iframe mode. If the app exposes only a different wallet mode, requires extra interactive verification, or returns incompatible signed wallet claims, pause activation and validate that mode separately. Keep all required security policies in place.
6. On the isolated gate set `AXGT_PUBLIC_BASE_URL=https://stage.example.org`, `AXGT_AUTH_COOKIE_SECURE=true` and `AXON_PRIVY_ENABLED=true`. Preserve the real Host and use direct TLS or the gate's existing trusted HTTPS proxy configuration. Leave `AXON_PRIVY_ONRAMP` unset initially. Keep Stripe disabled. Confirm direct sign-in returns 404 and test the AxonLife handoff with disposable accounts.
7. Set `AXON_PRIVY_UI_ENABLED=true` on the isolated gate to test the full workspace flow. Check the same user on a fresh browser, separate users sharing an email, ID-token wallet metadata, unchanged balances, launch permission, workspace persistence and sign-out.

## Optional MoonPay testing

Skip this section for Stripe Checkout. The account page gives Stripe priority for new purchases and preserves recovery for an existing onramp order.

For hosted funding, open [Funding](https://docs.privy.io/financial-flows/deposits/configuration) and enable card onramps for the test app. Confirm MoonPay is available for the app, origin, funding currency and tester location. Set `AXON_PRIVY_ONRAMP=sandbox` on the isolated gate only. Check the hosted quote and status using MoonPay test data. A sandbox order cannot authorize a Base payment or issue credits in this flow. The SDK's legacy hosted MoonPay API must be validated independently of Privy's other onramp products.

[MoonPay lists India as unsupported](https://support.moonpay.com/en/articles/380968-moonpay-s-unsupported-countries). Its eligibility checks, KYC, exchange rate, fees, minimum order and asset availability apply. Privy's documented default provider routing varies by funding currency. The displayed USD value represents the target compute purchase. It does not guarantee that MoonPay can take a USD or INR card payment. Direct Stripe Checkout has a separate switch.

### Onramp settlement and recovery

The onramp requires the existing USDC deposit and x402 verification settings, a Base RPC supporting filtered event logs, chain 8453, [native Base USDC](https://developers.circle.com/stablecoins/usdc-contract-addresses), the existing revenue address and the USD Coin version 2 domain. The existing facilitator or self-settlement service handles gas. The only real-funds switch is `AXON_PRIVY_ONRAMP=production` for this route. Leave it off until an independently authorized low-value staging test with an eligible tester verifies actual funding, domain, signer, receipts, gas handling and credit issuance. Never substitute a different chain or a bridged asset.

Each new account binds a hash of the app ID and Privy DID to one signed embedded address. Existing wallet addresses continue to key the scheduler, workspace and balances. The first successful login adds `axgt_privy_accounts` in the existing gate database. Its single pending order per account holds a reference, amount, mode and settlement recovery fields. It stores no email, provider credentials or private keys.

After checkout, return to **My account → Check purchase**. Sign in again with the same method if prompted. Only discard quotes that were never paid. A provider completion is a prompt to check funds. A separate explicit confirmation signs one [EIP-3009](https://eips.ethereum.org/EIPS/eip-3009) authorization. Retries reuse the order nonce. After a lost HTTP response, the gate recovers the hash from the USDC authorization event and checks the existing wallet-bound, replay-protected deposit record. Check again after confirmations. If the amount, asset, provider state or RPC response is uncertain, retain the order for reconciliation and avoid a second checkout.

## Rollback

Reconcile pending purchases before disabling the route. Unset `AXON_PRIVY_ONRAMP` to stop funding. Unset `AXON_PRIVY_ENABLED` to disable account entry and reject its tokens on both listeners. Keep the binding table to preserve identity and recovery state. Existing Web3 tokens have separate current and grace statuses. The OAuth issuer and gate need matching releases. Package the issuer code and templates alongside the updated gate assets before replacing a patched deployment. Check for temporary Supervisor overrides on both gate listeners. Changes to a Compose environment file apply when the service is recreated and cannot override running processes.
