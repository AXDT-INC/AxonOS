"""Exercise the real wizard DOM and handlers with offline wallets in Chromium."""

import os
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[2]


def fixture():
    source = (ROOT / "novnc-theme/vnc.html").read_text(encoding="utf-8")

    def between(start, end):
        pos = source.index(start)
        return source[pos:source.index(end, pos)]

    wizard = between('<template id="axonos_retention_template"', '<!-- Footer banner')
    dashboard = between('<div class="axonos-dashboard-stats-grid">', '<div class="axonos-dashboard-section-label">YOUR SESSIONS')
    styles = (ROOT / 'novnc-theme/axonos-theme.css').read_text(encoding='utf-8')
    handlers = '\n'.join([
        between('function axonosPaymentIdentityIsCurrent(', 'function axonosSetIntelligenceAccess('),
        between('function axonosGpuCountForProfile(', '/** Prepaid minutes'),
        between('var axonosPaymentOperationGeneration =', 'var AXONOS_VERIFY_DEPOSIT_ENDPOINT'),
        between('function axonosErc20TransferData(', 'function runVerifyDeposit('),
        between('function axonosCardAmountUsd(', 'function axonosUpdateCardCalculator('),
        between('function axonosPayRailAvailability(', 'function axonosSelectPayRail('),
        between('let axonosCurrentWizardStep =', 'let axonosTelemetryInterval'),
        between('function axonosSyncTopbar(', '// Handler when wallet is verified'),
        between('var axonosWizardEventsWired =', '// Stepper click binding'),
        between('const dashTopupBtn =', '// Telemetry Sidebar Collapse Toggle'),
    ])
    controls = ''.join(
        f'<input id="axonos_pay_{rail}_amount"><button id="axonos_pay_{rail}_btn"></button>'
        for rail in ('usdc', 'eth', 'axgt')
    )
    checks = Path(__file__).with_name('wizard_credits_browser.js').read_text(encoding='utf-8')
    return f"""<!doctype html><meta charset="utf-8">
        <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'">
        <style>{styles}</style><body style="background:#080910">
        <output id="result">pending</output>{wizard}
        <div id="axonos_dashboard_container">{dashboard}</div>
        <div hidden>{controls}<span id="axonos_topbar_credits_val"></span><input type="checkbox" id="axonos_ssh_toggle">
        </div>
        <script>{handlers}</script><script>{checks}</script></body>"""


@unittest.skipUnless(os.getenv('AXONOS_RUN_BROWSER_TESTS') == '1', 'browser checks not enabled')
class WizardCreditsBrowserTests(unittest.TestCase):
    def test_credit_review(self):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=['--no-sandbox'])
            page = browser.new_page()
            page.route('http://axonos.test/', lambda route: route.fulfill(
                body=fixture(), content_type='text/html'))
            page.goto('http://axonos.test/')
            page.wait_for_function("document.querySelector('#result').textContent !== 'pending'")
            self.assertEqual(page.locator('#result').inner_text(), 'passed')


if __name__ == '__main__':
    unittest.main()
