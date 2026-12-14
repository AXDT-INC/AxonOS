import Privy from '@privy-io/js-sdk-core';

const byId = id => document.getElementById(id);
const status = byId('status');
const choices = byId('choices');
const axonLifeFlow = document.body.dataset.axonlifeFlow;
if (axonLifeFlow) document.querySelector('#entry h1').textContent = 'Sign in to AxonLife';
const loginOptions = { embedded: {
    ethereum: { createOnLogin: 'off' },
    solana: { createOnLogin: 'off' },
} };
const callback = new URL(location.href);
const provider = sessionStorage.getItem('axonos:provider');
const returning = callback.searchParams.has('privy_oauth_state');
const expectedFlow = sessionStorage.getItem('axonos:login-flow');
sessionStorage.removeItem('axonos:login-flow');
history.replaceState(null, '', '/account/sign-in');

// Persist only the SDK's pre-redirect state in this tab. Keep the provider's
// authenticated session in memory and give the browser only the gate cookie.
const flowKey = 'axonos:privy-flow';
const oauthKeys = ['privy:code_verifier', 'privy:state_code'];
const storage = new Map(returning ? JSON.parse(sessionStorage.getItem(flowKey) || '[]')
    .filter(([key]) => oauthKeys.includes(key)) : []);
sessionStorage.removeItem(flowKey);
sessionStorage.removeItem('axonos:provider');
const sdk = new Privy({
    appId: document.querySelector('meta[name="privy-app-id"]').content,
    sessions: { cookieWriteBehavior: 'never' },
    storage: {
        get: key => storage.get(key),
        put: (key, value) => { storage.set(key, value); },
        del: key => { storage.delete(key); },
        getKeys: () => [...storage.keys()],
    },
});

async function account(data) {
    const response = await fetch('/api/auth/account', {
        cache: 'no-store', credentials: 'same-origin',
        ...(data && { method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(data) }),
    });
    if (response.status === 401 && data?.action) {
        location.replace('/account/sign-in');
        throw new Error('Expired session');
    }
    if (!response.ok) throw new Error('Account request failed');
    return response.json();
}

let signer, address, session;
const hex = bytes => '0x' + [...bytes].map(b => b.toString(16).padStart(2, '0')).join('');

async function attachWallet() {
    const url = new URL(await sdk.embeddedWallet.getURLAsync());
    if (url.origin !== 'https://auth.privy.io') throw new Error();
    const frame = document.createElement('iframe');
    frame.hidden = true;
    frame.title = 'Secure account signing';
    window.addEventListener('message', event => {
        if (event.origin !== url.origin || event.source !== frame.contentWindow) return;
        let message = event.data;
        if (typeof message === 'string') {
            try { message = JSON.parse(message); } catch { return; }
        }
        if (message?.event?.startsWith('privy:')) sdk.embeddedWallet.onMessage(message);
    });
    sdk.setMessagePoster({
        postMessage: message => frame.contentWindow.postMessage(message, url.origin),
        reload: () => { frame.src = url.href; },
    });
    frame.src = url.href;
    document.body.append(frame);
}

async function exchange(result) {
    const wallets = result.user.linked_accounts.filter(a => a.type === 'wallet');
    if (wallets.length > 1) throw new Error();
    const wallet = wallets[0] || (await sdk.embeddedWallet.createEthereumWallet({ recoveryMethod: 'privy' })).wallet;
    const next = wallet.address.toLowerCase();
    if (wallet.wallet_client_type !== 'privy' || wallet.chain_type !== 'ethereum' ||
        wallet.connector_type !== 'embedded' || wallet.imported || wallet.wallet_index > 0 ||
        (session?.authenticated && session.wallet_address !== next)) throw new Error();
    const provider = await sdk.embeddedWallet.getProvider(wallet);
    const response = await fetch('/api/auth/challenge?wallet_address=' + encodeURIComponent(next),
        { cache: 'no-store' });
    if (!response.ok) throw new Error();
    const { challenge } = await response.json();
    const signature = await provider.request({ method: 'personal_sign',
        params: [hex(new TextEncoder().encode(challenge)), next] });
    const login = await account({ access_token: await sdk.getAccessToken(),
        identity_token: await sdk.getIdentityToken(), message: challenge, signature,
        ...(axonLifeFlow ? { axonlife_flow: axonLifeFlow } : {}) });
    if (axonLifeFlow) {
        if (login.axonlife !== true) throw new Error();
        location.replace('/oauth/authorize?resume=privy');
        return;
    }
    if (login.wallet_address !== next) throw new Error();
    signer = provider;
    address = next;
    await signedIn(await account());
}

async function accountStatus() {
    const response = await fetch('/api/auth/wallet-status?wallet_address=' + address, { cache: 'no-store' });
    const data = await response.json();
    if (!response.ok || !data.account_sign_in || data.wallet_address !== address || !data.auth_token) throw new Error();
    return data;
}

const cardForm = byId('card-form');
const cardAmount = byId('card-amount');

function showCardCheckout(config) {
    const min = Number(config.card_min_amount_usd);
    const max = Number(config.card_max_amount_usd);
    const rate = Number(config.card_credits_per_usd);
    if (![min, max, rate].every(Number.isFinite) || min <= 0 || max < min || rate <= 0) return;
    cardAmount.value = Math.min(max, Math.max(min, 50)).toFixed(2);
    cardAmount.oninput = () => {
        const raw = cardAmount.value.trim();
        const valid = /^\d{1,6}(?:\.\d{1,2})?$/.test(raw) && Number(raw) >= min && Number(raw) <= max;
        const hint = 'Enter $' + min + ' to $' + max + ' with up to two decimal places.';
        cardAmount.setCustomValidity(valid ? '' : hint);
        byId('card-estimate').textContent = valid
            ? 'About ' + (Number(raw) * rate).toLocaleString('en-US', { maximumFractionDigits: 2 }) + ' compute credits'
            : hint;
    };
    cardAmount.oninput();
    cardForm.hidden = false;
    // The workspace already reconciles card returns against the signed-in account.
    try {
        const previous = JSON.parse(sessionStorage.getItem('axonos_card_checkout'));
        if (previous?.wallet === address && /^[a-f0-9-]{36}$/.test(previous.paymentId)) {
            byId('card-status').href = '/vnc.html?card_payment=check&payment_id=' + previous.paymentId;
            byId('card-status').hidden = false;
        }
    } catch { /* Checkout also works without saved tab state. */ }
}

cardForm.onsubmit = event => {
    event.preventDefault();
    if (cardForm.hidden || cardForm.querySelector('button').disabled) return;
    cardAmount.oninput();
    if (!cardForm.reportValidity()) return;
    const amount = Number(cardAmount.value).toFixed(2);
    run(async () => {
        cardAmount.readOnly = true;
        status.textContent = 'Opening secure checkout…';
        const { auth_token } = await accountStatus();
        const response = await fetch('/api/payments/stripe/checkout', {
            method: 'POST', credentials: 'same-origin', redirect: 'error', signal: AbortSignal.timeout?.(30000),
            headers: { 'Content-Type': 'application/json', 'X-AXGT-Auth-Token': auth_token },
            body: JSON.stringify({ amount_usd: amount }),
        });
        const { checkout_url, payment_id } = await response.json();
        if (!response.ok || !payment_id) throw new Error();
        const checkout = new URL(checkout_url);
        if (checkout.origin !== 'https://checkout.stripe.com' || checkout.username || checkout.password) throw new Error();
        const current = await account();
        if (!current.authenticated || current.wallet_address !== address) throw new Error();
        try {
            sessionStorage.setItem('axonos_card_checkout', JSON.stringify({
                wallet: address, fromWizard: false, paymentId: payment_id, amount,
            }));
        } catch { /* The server supplies the payment ID on return. */ }
        location.assign(checkout.href);
        cardForm.hidden = true;
    }).finally(() => { cardAmount.readOnly = false; });
};

window.addEventListener('pageshow', event => { if (event.persisted) location.reload(); });

async function signedIn(current) {
    if (!current.authenticated || (address && current.wallet_address !== address)) throw new Error();
    session = current;
    address = current.wallet_address;
    const [data, config] = await Promise.all([
        accountStatus(),
        fetch('/api/config', { cache: 'no-store', signal: AbortSignal.timeout?.(10000) })
            .then(r => r.ok ? r.json() : null).catch(() => null),
    ]);
    localStorage.setItem('axonos_last_wallet', address);
    choices.hidden = true;
    byId('logout').hidden = byId('workspace').hidden = false;
    byId('back').hidden = true;
    byId('balance').textContent = Number(data.remaining_minutes || 0).toFixed(2) + ' credits available';
    status.textContent = '';
    const { pending, funding } = session;
    cardForm.hidden = byId('funding').hidden = byId('reauth').hidden = true;
    if (!pending) {
        if (config?.card_payments_enabled === true) return showCardCheckout(config);
        if (config?.card_payments_enabled !== false || !funding) return;
    }
    byId('funding').hidden = false;
    byId('purchase').hidden = !!pending || !signer;
    byId('resume').hidden = !pending;
    byId('confirm').hidden = true;
    byId('reauth').hidden = !!signer || !funding || !!pending;
    if (funding) {
        byId('amount').min = funding.minimum / 1e6;
        byId('pricing').textContent = (funding.mode === 'sandbox' ? 'Sandbox test only. ' : '') +
            funding.minutes + ' base credits per US dollar. Provider fees are extra.';
    }
    if (pending) {
        byId('order').textContent = 'Pending purchase for $' + pending.units / 1e6 + '.';
        byId('cancel').hidden = !!pending.block;
        byId('checkout').hidden = true;
    }
}

function update(action, details = {}) {
    return account({ action, wallet: address, order: session.pending?.order, ...details });
}

byId('purchase').onsubmit = event => {
    event.preventDefault();
    run(async () => {
        const units = Math.round(Number(byId('amount').value) * 1e6);
        const useSandbox = session.funding.mode === 'sandbox';
        const { signedUrl, externalTransactionId } = await sdk.funding.moonpay.sign({
            address, useSandbox, config: { currencyCode: 'USDC_BASE', quoteCurrencyAmount: units / 1e6,
                paymentMethod: 'credit_debit_card' },
        });
        const url = new URL(signedUrl);
        if (url.origin !== (useSandbox ? 'https://buy-sandbox.moonpay.com' : 'https://buy.moonpay.com')) throw new Error();
        // Reserve before showing the hosted checkout. A racing tab cannot open a second order.
        await signedIn(await update('start', { order: externalTransactionId, units }));
        byId('checkout').href = url.href;
        byId('checkout').hidden = false;
    });
};
byId('checkout').onclick = () => { byId('checkout').hidden = true; };
byId('cancel').onclick = () => run(async () => {
    if (confirm('Discard only if you have not paid or submitted your card. This cannot cancel a payment with MoonPay.')) {
        await signedIn(await update('cancel'));
    } else status.textContent = '';
});

function paymentData(pending) {
    const fields = pairs => pairs.split(' ').map(pair => {
        const [name, type] = pair.split(':');
        return { name, type };
    });
    return {
        domain: { name: 'USD Coin', version: '2', chainId: 8453,
            verifyingContract: '0x833589fcd6edb6e08f4c7c32d4f71b54bda02913' },
        primaryType: 'TransferWithAuthorization',
        types: {
            EIP712Domain: fields('name:string version:string chainId:uint256 verifyingContract:address'),
            TransferWithAuthorization: fields('from:address to:address value:uint256 validAfter:uint256 validBefore:uint256 nonce:bytes32'),
        },
        message: { from: address, to: pending.recipient, value: String(pending.units),
            validAfter: '0', validBefore: String(pending.validBefore), nonce: pending.nonce },
    };
}

async function checkPurchase() {
    const pending = session.pending;
    if (!pending.block) {
        const payment = await sdk.funding.moonpay.getTransactionStatus({
            transactionId: pending.order, useSandbox: pending.mode === 'sandbox',
        });
        if (payment?.status !== 'completed') {
            status.textContent = 'No completed payment yet. Check this order again before starting another.';
            return;
        }
        if (pending.mode === 'sandbox') {
            await signedIn(await update('cancel'));
            status.textContent = 'Sandbox funding completed. No money moved or credits issued.';
            return;
        }
        byId('cancel').hidden = true;
        if (payment.currency?.code?.toLowerCase() !== 'usdc_base' ||
            !(Number(payment.quoteCurrencyAmount) * 1e6 >= pending.units)) {
            status.textContent = 'The amount or asset differs from your quote. Contact support before paying again.';
            return;
        }
    }
    const current = await update('prepare');
    const order = current.pending;
    session = current;
    byId('confirm').hidden = byId('cancel').hidden = true;
    if (order.tx) {
        const complete = await update('finish');
        if (complete.pending) {
            await fetch('/api/auth/verify-usdc-deposit', {
                method: 'POST', headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ wallet_address: address, tx_hash: order.tx }),
            });
        }
        const result = complete.pending ? await update('finish') : complete;
        await signedIn(result);
        status.textContent = result.pending ? 'Waiting for confirmation. Check again shortly.' : 'Credits added.';
    } else if (!order.validBefore || order.validBefore <= Date.now() / 1000 + 5) {
        status.textContent = 'Waiting for funds or confirmation. Check again shortly.';
    } else if (!signer) {
        byId('reauth').hidden = false;
        status.textContent = 'Sign in again with the same account to continue. No new card payment is needed.';
    } else {
        byId('confirm').textContent = 'Apply $' + order.units / 1e6 + ' to compute';
        byId('confirm').hidden = false;
        status.textContent = 'Confirm to use your existing funds. Your card will not be charged again.';
    }
}
byId('check').onclick = () => run(checkPurchase);
byId('confirm').onclick = () => run(async () => {
    byId('confirm').hidden = true;
    const previous = session.pending;
    const { pending, funding } = await update('prepare');
    if (pending.tx) return checkPurchase();
    if (pending.mode !== 'production' || pending.nonce !== previous.nonce || pending.units !== previous.units ||
        pending.recipient !== funding.payTo || !(pending.validBefore > Date.now() / 1000)) throw new Error();
    const typed = paymentData(pending);
    const signature = await signer.request({ method: 'eth_signTypedData_v4',
        params: [address, JSON.stringify(typed)] });
    const payment = { x402Version: 2, accepted: { scheme: 'exact', network: 'eip155:8453' },
        payload: { authorization: typed.message, signature } };
    await fetch('/api/x402/settle', { method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-PAYMENT': btoa(JSON.stringify(payment)) },
        body: JSON.stringify({ wallet_address: address }),
    });
    await checkPurchase();
});

byId('reauth').onclick = () => {
    byId('workspace').hidden = true;
    choices.hidden = false;
    byId('reset').click();
};

async function run(action) {
    const buttons = document.querySelectorAll('button');
    buttons.forEach(button => { button.disabled = true; });
    status.textContent = 'Please wait…';
    try {
        await action();
    } catch {
        status.textContent = byId('workspace').hidden
            ? 'Sign-in failed. Check your details and try again.'
            : 'Request interrupted. Reload and check your account before making another payment.';
    } finally {
        buttons.forEach(button => { button.disabled = false; });
    }
}

function providerEnabled(method) {
    return method === 'google' || (method === 'apple' && sdk.app.getConfig()?.apple_oauth === true);
}

function setupProviders() {
    for (const button of document.querySelectorAll('[data-provider]')) {
        const method = button.dataset.provider;
        button.hidden = !providerEnabled(method);
        if (button.hidden) continue;
        button.onclick = () => run(async () => {
            const { url } = await sdk.auth.oauth.generateURL(method, location.origin + '/account/sign-in');
            sessionStorage.setItem(flowKey, JSON.stringify([...storage].filter(([key]) => oauthKeys.includes(key))));
            sessionStorage.setItem('axonos:provider', method);
            sessionStorage.setItem('axonos:login-flow', axonLifeFlow);
            location.assign(url);
        });
    }
}

let email;
byId('email-form').onsubmit = event => {
    event.preventDefault();
    run(async () => {
        email = byId('email').value.trim();
        await sdk.auth.email.sendCode(email);
        byId('entry').hidden = true;
        byId('code-form').hidden = false;
        status.textContent = '';
        byId('code').focus();
    });
};
byId('reset').onclick = () => {
    byId('entry').hidden = false;
    byId('code-form').hidden = true;
    byId('code').value = '';
    status.textContent = '';
    byId('email').focus();
};
byId('code-form').onsubmit = event => {
    event.preventDefault();
    run(async () => {
        const code = byId('code').value.trim();
        byId('code').value = '';
        await exchange(await sdk.auth.email.loginWithCode(email, code, 'login-or-sign-up', loginOptions));
    });
};
byId('logout').onclick = () => run(async () => {
    await account({ action: 'logout', wallet: address });
    storage.clear();
    localStorage.removeItem('axonos_last_wallet');
    location.replace('/vnc.html');
});

run(async () => {
    if (returning && expectedFlow !== axonLifeFlow) throw new Error('Sign-in flow changed');
    session = await account();
    await sdk.initialize();
    setupProviders();
    await attachWallet();
    if (!returning && session.authenticated) return signedIn(session);
    choices.hidden = false;
    status.textContent = '';
    if (returning) {
        const code = callback.searchParams.get('privy_oauth_code');
        const state = callback.searchParams.get('privy_oauth_state');
        if (!code || !state || !providerEnabled(provider)) throw new Error('Invalid callback');
        await exchange(await sdk.auth.oauth.loginWithCode(code, state, provider, undefined, 'login-or-sign-up', loginOptions));
    }
});
