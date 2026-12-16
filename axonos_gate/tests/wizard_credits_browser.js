/* Only the fixture's wallet, provider, ledger and session calls are simulated. */
'use strict';
const byId = id => document.getElementById(id);
const field = name => byId('axonos_wizard_' + name);
const visible = el => !!el.getClientRects().length;
const click = () => field('primary_btn').click();
const label = () => field('primary_btn').querySelector('span').textContent;
const tick = () => new Promise(resolve => setTimeout(resolve, 0));
const assert = (ok, reason) => { if (!ok) throw Error(reason); };
const wallet = '0x' + '1'.repeat(40);
window.verifiedWalletAddress = wallet;
window.verifiedWalletAuthToken = 'fixture';
const axonosConfig = {
    usdc_contract_address: wallet, axgt_contract_address: wallet, axgt_revenue_wallet: wallet,
    eth_deposits_enabled: true, usdc_deposits_enabled: true, axgt_direct_deposits_enabled: true,
    card_payments_enabled: true, card_min_amount_usd: 1, card_max_amount_usd: 100,
    card_credits_per_usd: 60, gpu_weighted_billing_enabled: true, persistent_storage_enabled: true,
    persistent_storage_gb_hour_cost_minutes: 0.05, persistent_storage_min_balance_limit_minutes: -1440
};
const noop = () => {};
const UI = { renderAxonosTemplates: noop, showStatus: noop, axonosSshKeyLooksValid: () => true };
const axonosApplyWizardGpuPinState = noop, axonosProfileLabel = x => x;
const axonosApplyWizardStorageSiblingLock = noop, sessionStatusForWallet = async () => {};
const axonosSetConnectionLoaderPhase = noop, tryConnectAfterClaim = noop;
const axonosGuestActive = () => !!window.axonosGuestSession, axonosDiscountMinEthStr = () => '0.0005';
const axonosLastUsdcDiscountQuote = null, AXONOS_VERIFY_USDC_ENDPOINT = '', AXONOS_VERIFY_DEPOSIT_ENDPOINT = '';
let axonosCardWizardFunded = false, axonosCardReturnRunning = false, axonosTestCreditBusy = false;
let loading = false, response, payments = [], claims = [], quotes = [], payment;
const showConnectionLoader = () => { loading = true; };
const hideConnectionLoader = () => { loading = false; };
const axonosUpdateActiveScreen = () => { field('container').style.display = 'block'; };
const axonosFetchWalletAccessStatus = async wallet => {
    const result = await response;
    if (result.ok) window.axonosSetStorageBilling(wallet, result.data);
    return result;
};
const axonosPromiseWithTimeout = promise => promise;
const claimSession = async options => { claims.push(options); return { granted: true }; };
const axonosStartCardCheckout = amount => payments.push(amount);
const resolveEthereumProvider = () => ({
    request: async tx => { payments.push(tx); return 'fixture-hash'; }
});
const axonosPollVerifyDeposit = (hash, endpoint, operation) => { payment = operation; };
axonosEnsureUsdcChain = async () => {};
axonosWizardScheduleQuote = (token, amount) => quotes.push([token, amount]);
function balance(credits, extra = {}) {
    return { ok: true, data: { remaining_minutes: credits, minimum_storage_gb: 10,
        verified: credits > 0, locked: credits <= 0, gpu_billing_enabled: true, storage_billing_exempt: false,
        error: credits > 0 ? undefined : 'No prepaid credit.', ...extra } };
}
function amount(value) {
    field('pay_amount').value = value;
    field('pay_amount').dispatchEvent(new Event('input'));
}
const token = name => document.querySelector('[data-token="' + name + '"]').click();

async function checkRetention() {
    const dashboard = byId('axonos_dashboard_retention');
    const wizard = field('retention');
    for (const panel of [dashboard, wizard]) {
        assert(visible(panel) && panel.textContent.includes('below −1,440 credits') &&
            panel.textContent.includes('once all sessions have ended'), 'missing deletion threshold');
        assert(panel.querySelector('summary').textContent.includes('120 days (2,880 hours)'), '10 GB example');
        assert(panel.textContent.includes('1 day (24 hours) of compute'), 'credit comparison');
    }
    const entry = wizard.querySelector('input');
    wizard.querySelector('summary').click();
    function changeUsed(value) {
        entry.value = value;
        entry.dispatchEvent(new Event('input'));
        return wizard.querySelector('details').textContent;
    }
    assert(changeUsed('100').includes('12 days (288 hours)') &&
        wizard.querySelector('[data-estimate]').textContent.includes('5 credits per hour'), 'used storage estimate');
    assert(field('storage_slider').value === '100' && changeUsed('0').includes('cannot reach'), 'zero usage');
    for (const invalid of ['', '-1', '501']) {
        assert(changeUsed(invalid).includes('Enter a storage amount'), 'invalid usage ' + invalid);
    }
    assert(changeUsed('5').includes('240 days') && field('storage_slider').value === '100', 'capacity changed');
    let cfg = { persistent_storage_enabled: true, persistent_storage_gb_hour_cost_minutes: 0.1,
        persistent_storage_min_balance_limit_minutes: -720 };
    const originalFetch = window.fetch;
    let fetched;
    window.fetch = async (url, options) => {
        fetched = [url, options.cache];
        return { ok: true, json: async () => cfg };
    };
    await axonosRefreshStorageConfig();
    assert(fetched?.join(' ') === '/api/config no-store', 'live policy refresh');
    assert(dashboard.textContent.includes('below −720 credits') && dashboard.textContent.includes('30 days (720 hours)'),
        'dashboard did not follow changed configuration');
    assert(wizard.textContent.includes('60 days (1,440 hours)') && wizard.textContent.includes('12 hours of compute'),
        'wizard lost example or ignored changed configuration');
    assert(entry.value === '5' && wizard.querySelector('details').open, 'refresh reset controls');
    window.fetch = async () => { throw new Error('simulated outage'); };
    await axonosRefreshStorageConfig();
    window.fetch = originalFetch;
    assert(dashboard.textContent.includes('below −720 credits'), 'failed refresh reset policy');
    window.axonosSetStorageBilling(wallet, balance(-360).data);
    assert(dashboard.textContent.includes('15 days (360 hours) from −360 credits'), 'existing debt');
    window.axonosSetStorageBilling(wallet, balance(-720).data);
    assert(dashboard.textContent.includes('Top up now') && !visible(dashboard.querySelector('details')), 'at threshold');
    window.axonosSetStorageBilling(wallet, balance(3.09).data);
    for (const invalid of [null, NaN, 0, 42]) {
        axonosApplyStorageConfig({ ...cfg, persistent_storage_min_balance_limit_minutes: invalid });
        assert(dashboard.textContent.includes('currently unavailable') &&
            !visible(wizard.querySelector('details')), 'invented threshold');
    }
    window.axonosGuestSession = {};
    axonosRenderRetention();
    assert(!visible(dashboard) && !visible(wizard), 'guest warning');
    window.axonosGuestSession = null;
    axonosApplyStorageConfig({ ...cfg, persistent_storage_gb_hour_cost_minutes: 0.05,
        persistent_storage_min_balance_limit_minutes: -1440 });
    wizard.querySelector('details').open = false;
}

async function checkWizard() {
    response = balance(10);
    axonosStartWizard();
    click();
    click();
    assert(field('primary_btn').disabled && !visible(field('payment')), 'loading exposed a purchase');
    await tick();
    assert(label() === 'Launch GPU Desktop' && field('available').textContent === '10 credits', 'grant');
    assert(!visible(field('pay_amount')) && !quotes.length && visible(field('topup_toggle')), 'funded view');
    assert(visible(field('runtime_details')) && field('credit_note').textContent.includes('No top-up needed'), 'funded launch');
    assert(field('runtime').textContent === 'About 10 minutes', 'first launch estimate');
    response = balance(3.09, { minimum_storage_gb: 100 });
    axonosGoToWizardStep(3);
    await tick();
    assert(field('runtime').textContent === 'About 3 minutes' &&
        field('compute_rate').textContent === '1 credit per minute', 'returning wallet');
    const storage = field('storage_note');
    assert(visible(storage) && storage.textContent.includes('excludes storage') &&
        field('retention').textContent.includes('0.05 credits per GB used per hour') &&
        field('retention').textContent.includes('between sessions') &&
        storage.textContent.includes('Unused space is free'), 'used storage billed separately from runtime estimate');
    await checkRetention();
    amount('');
    click();
    click();
    await tick();
    assert(claims.length === 1 && claims[0].newSession && !payments.length, 'empty input or double click');
    byId('axonos_ssh_toggle').checked = true;
    response = balance(6.25, { compute_billing_rate: 2, active_session_count: 1 });
    axonosGoToWizardStep(3);
    await tick();
    assert(label().includes('SSH') && field('runtime').textContent === 'About 2 minutes' &&
        field('compute_rate').textContent === '3 credits per minute' &&
        field('rate_label').textContent.includes('all sessions'), 'combined rate');
    response = { ok: false, unavailable: true };
    click();
    await tick();
    assert(!loading && label() === 'Retry balance check' && !visible(field('payment')), 'failed launch');
    assert(!visible(field('runtime_details')), 'failed check retained an estimate');
    response = { ok: false, status: 401 };
    click();
    await tick();
    assert(field('credit_note').textContent.includes('Sign in'), 'expired authentication');
    response = balance(0, { reason: 'Ledger unavailable.', locked: undefined });
    click();
    await tick();
    assert(!visible(field('payment')) && !payments.length, 'ledger failure looked like zero');
    response = balance(10);
    click();
    await tick();
    assert(claims.length === 1 && label().includes('SSH'), 'retry auto-launched');
    response = balance(0);
    click();
    await tick();
    assert(visible(field('pay_amount')) && !payments.length && label().includes('Pay'), 'balance fell');
    for (const invalid of ['', '-1', '0', '1e2', '5abc', '1.0000001']) {
        amount(invalid);
        click();
        await tick();
        assert(!payments.length && !visible(field('crypto_banner')), 'accepted invalid ' + invalid);
    }
    amount('5');
    response = balance(7);
    click();
    await tick();
    assert(!payments.length && claims.length === 1 && !visible(field('payment')), 'balance rose');
    field('topup_toggle').click();
    assert(visible(field('payment')) && label().includes('Top up'), 'voluntary purchase');
    assert(!visible(field('runtime_details')), 'top-up retained a launch estimate');
    token('eth');
    assert(field('pay_amount').value === '', 'USDC carried into ETH');
    token('usdc');
    click();
    await tick();
    assert(payments.length === 1 && payment.topUpOnly, 'optional USDC did not reach provider');
    response = balance(307);
    axonosDepositVerifiedSuccess(response.data, wallet, payment);
    await tick();
    assert(claims.length === 1 && !visible(field('payment')), 'top-up launched a new session');
    click();
    await tick();
    assert(claims.length === 2 && !payments[1], 'mixed balance launch');
    axonosSelectedGpuProfile = 'large';
    response = balance(3.99);
    axonosGoToWizardStep(3);
    await tick();
    assert(field('credit_note').textContent.includes('4 credits'), 'weighted minimum');
    assert(byId('axonos_topbar_credits_val').textContent === '3.99', 'rounded up to launch threshold');
    response = balance(4);
    click();
    await tick();
    assert(!visible(field('payment')) && payments.length === 1, 'exact minimum');
    assert(field('runtime').textContent === 'About 1 minute', 'singular minute');
    axonosConfig.persistent_storage_gb_hour_cost_minutes = 0;
    axonosGoToWizardStep(3);
    await tick();
    assert(field('retention').textContent.includes('free at the current rate') &&
        !visible(field('retention').querySelector('details')), 'free storage');
    axonosConfig.persistent_storage_gb_hour_cost_minutes = 0.12;
    axonosGoToWizardStep(3);
    await tick();
    assert(field('retention').textContent.includes('0.12 credits'), 'configured storage price');
    axonosConfig.persistent_storage_enabled = false;
    axonosGoToWizardStep(3);
    await tick();
    assert(!visible(storage) && !visible(field('retention')) && !visible(byId('axonos_dashboard_retention')),
        'temporary session showed a storage charge');
    axonosConfig.persistent_storage_enabled = true;
    response = balance(0.25, { gpu_billing_enabled: false, storage_billing_exempt: true });
    axonosGoToWizardStep(3);
    await tick();
    assert(!visible(field('payment')) && !field('credit_note').textContent.includes('storage'), 'flat billing');
    assert(field('runtime').textContent === 'Less than a minute' && !visible(storage) &&
        field('retention').innerText.includes('exempt') && !field('retention').innerText.includes('0.12') &&
        !byId('axonos_dashboard_retention').innerText.includes('below'), 'storage exemption');
    window.axonosPausedResume = { sessionId: 77 };
    click();
    await tick();
    assert(claims.length === 3 && !claims[2].newSession, 'retained session');
    window.axonosPausedResume = null;
    window.axonosAccountAddress = wallet;
    response = balance(0);
    axonosStartWizard();
    axonosGoToWizardStep(3);
    await tick();
    assert(visible(byId('axonos_account_buy')) && !visible(field('pay_amount')), 'account purchases');
    window.axonosAccountAddress = null;
    byId('axonos_dashboard_topup_btn').click();
    await tick();
    assert(label().includes('Top up'), 'dashboard intent');
    token('card');
    amount('5.999');
    click();
    await tick();
    assert(payments.length === 1, 'invalid card payment');
    amount('25');
    click();
    await tick();
    assert(payments[1] === '25', 'valid card checkout');
    response = balance(0);
    axonosGoToWizardStep(3);
    await tick();
    token('usdc');
    click();
    await tick();
    assert(payments.length === 3 && !payment.topUpOnly, 'normal payer');
    setPayDepositButtonsBusy(false);
    for (const [rail, value] of [['eth', '0.005'], ['axgt', '100']]) {
        token(rail);
        amount(value);
        const before = payments.length;
        click();
        await tick();
        assert(payments.length === before + 1 && !payment.topUpOnly, rail + ' payment');
        setPayDepositButtonsBusy(false);
    }
    token('usdc');
    click();
    amount('20');
    await tick();
    assert(payments.length === 5 && !loading, 'amount changed during preflight');
    let finish;
    response = new Promise(resolve => { finish = resolve; });
    axonosGoToWizardStep(3);
    window.axonosTestCreditEligible = true;
    response = balance(20);
    axonosGoToWizardStep(3);
    finish(balance(0));
    await tick();
    assert(visible(field('test_credit_panel')) && !visible(field('payment')), 'stale step or test credit');
    response = balance(20, { minimum_storage_gb: 200 });
    click();
    await tick();
    assert(axonosCurrentWizardStep === 2 && claims.length === 3, 'storage floor');
    axonosGoToWizardStep(3);
    await tick();
    click();
    window.verifiedWalletAddress = '0x' + '2'.repeat(40);
    await tick();
    assert(!loading && claims.length === 3 && payments.length === 5, 'wallet change');
}
checkWizard().then(() => { byId('result').textContent = 'passed'; })
    .catch(error => { byId('result').textContent = error.stack || error.message; });
