// Workspace action for an authenticated GPU-credit operator.
(() => {
    'use strict';
    const button = document.getElementById('axonos_dashboard_grant_btn');
    const dialog = document.getElementById('axonos_grant_dialog');
    const form = document.getElementById('axonos_grant_form');
    const recipient = document.getElementById('axonos_grant_wallet');
    const hours = document.getElementById('axonos_grant_hours');
    const message = document.getElementById('axonos_grant_message');
    const submit = document.getElementById('axonos_grant_submit');
    let operator = '';
    let pending = null;
    let sending = null;

    function currentWallet() {
        return String(window.verifiedWalletAddress || '').toLowerCase();
    }

    function lockFields(locked) {
        recipient.readOnly = locked;
        hours.readOnly = locked;
    }

    function storageKey(wallet) {
        return 'axonos_pending_gpu_grant:' + wallet;
    }

    window.axonosSetGrantOperator = (wallet, status) => {
        const next = status?.can_grant_gpu_hours === true && wallet ? wallet.toLowerCase() : '';
        if (next !== operator) {
            if (dialog.open) dialog.close();
            form.reset();
            pending = null;
            sending = null;
        }
        operator = next;
        button.hidden = !operator || operator !== currentWallet();
    };

    button.addEventListener('click', () => {
        if (!operator || operator !== currentWallet() || sending) return;
        form.reset();
        message.textContent = '';
        try {
            if (!pending) pending = JSON.parse(sessionStorage.getItem(storageKey(operator)));
        } catch {
            // An existing in-memory request can still be retried in this tab.
        }
        lockFields(!!pending);
        if (pending) {
            recipient.value = pending.recipient_wallet;
            hours.value = pending.hours;
            message.textContent = 'Check the previous grant by retrying it with the same request ID.';
        }
        submit.textContent = pending ? 'Retry grant' : 'Confirm grant';
        submit.disabled = false;
        dialog.showModal();
    });

    document.getElementById('axonos_grant_close').addEventListener('click', () => dialog.close());

    form.addEventListener('submit', async event => {
        event.preventDefault();
        const wallet = operator;
        if (!wallet || wallet !== currentWallet() || !window.verifiedWalletAuthToken ||
                sending || submit.disabled || !form.reportValidity()) return;

        if (!pending) {
            const bytes = crypto.getRandomValues(new Uint8Array(16));
            const requestId = Array.from(bytes, b => b.toString(16).padStart(2, '0')).join('');
            pending = {wallet_address: wallet, recipient_wallet: recipient.value.toLowerCase(),
                hours: String(hours.valueAsNumber), request_id: requestId};
            try { sessionStorage.setItem(storageKey(wallet), JSON.stringify(pending)); } catch {}
        }
        const grant = pending;
        sending = grant;
        submit.disabled = true;
        lockFields(true);
        message.textContent = 'Submitting grant…';
        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 20000);
        try {
            const response = await fetch('/api/auth/grant-gpu-hours', {
                method: 'POST', credentials: 'same-origin', signal: controller.signal,
                headers: {'Content-Type': 'application/json', 'X-AXGT-Auth-Token': window.verifiedWalletAuthToken},
                body: JSON.stringify(grant)
            });
            const result = await response.json();
            if (wallet !== operator || wallet !== currentWallet() || grant !== pending) return;
            if (response.ok && result.ok) {
                pending = null;
                message.textContent = 'Granted ' + result.credited_minutes + ' credits. Recipient balance after grant: ' +
                    result.balance_after_minutes + ' credits.';
                submit.textContent = 'Granted';
                if (wallet === grant.recipient_wallet) window.axonosLoadDashboard?.();
            } else {
                if ([400, 403, 409].includes(response.status)) pending = null;
                if (response.status === 403) window.axonosSetGrantOperator(null, null);
                message.textContent = result.error || 'Could not confirm the grant. Retry to check it.';
                lockFields(!!pending);
                submit.textContent = pending ? 'Retry grant' : 'Confirm grant';
                submit.disabled = false;
            }
            if (!pending) {
                try { sessionStorage.removeItem(storageKey(wallet)); } catch {}
            }
        } catch {
            if (wallet === operator && grant === pending) {
                message.textContent = 'Grant status is unknown. Retry to confirm it.';
                submit.textContent = 'Retry grant';
                submit.disabled = false;
            }
        } finally {
            clearTimeout(timeout);
            if (sending === grant) sending = null;
        }
    });
})();
