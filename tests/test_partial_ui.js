// Run with node --test tests/test_partial_ui.js.
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const source = readFileSync(join(__dirname, '../static/app.js'), 'utf8');
const stopped = { job_id: 11, timestamp: '2026-12-22T12:00:00', terminal_state: 'FAILED',
    open: 0, job_name: 'Plate <1>', progress: 27, usage_kind: 'partial', estimated_grams: 7.295,
    estimate_debited: 1, can_adjust: true };
const reprint = { job_id: 12, timestamp: '2026-12-22T12:30:00', terminal_state: null, open: 1,
    job_name: stopped.job_name, progress: 4, can_confirm_roll: true };

function dashboard() {
    const posts = [];
    const buttons = [{ dataset: { index: '0' } }, { dataset: { index: '1' } }];
    const elements = {
        'usage-rows': { isConnected: true, querySelectorAll: () => buttons },
        'modal-overlay': { classList: { contains: () => true } },
    };
    const ui = vm.createContext({
        document: { getElementById: id => elements[id] ??= {}, addEventListener() {},
            querySelector: () => ({ content: 'example' }) },
        BRAND_ARTWORK: [],
        async fetch(url, options) {
            posts.push({ url, ...options, body: JSON.parse(options.body) });
            return { ok: true, json: () => ({ ok: true }) };
        },
    });
    vm.runInContext(source, ui);
    ui.drawUsageChart = ui.renderSpoolInfo = ui.loadAll = () => {};
    return { ui, elements, posts, buttons };
}

test('a partial estimate, a manual correction, and an undeducted legacy feed stay distinct', () => {
    const { ui } = dashboard();
    assert.match(ui.printUsageEvent(stopped), /Failed · 27%.*Partial estimate · 7.295 g/);
    assert.equal(ui.usageActionLabel(stopped), 'Edit usage');
    assert.match(ui.printUsageEvent({ ...stopped, terminal_state: 'CANCELLED', usage_kind: 'manual',
        estimated_grams: 0 }), /Canceled · 27%.*Corrected · 0 g/);
    const old = { open: 0, can_adjust: true, estimated_grams: null };
    assert.match(ui.printUsageEvent(old), /Feed used.*History only/);
    assert.equal(ui.usageActionLabel(old), 'Set usage');
    assert.equal(ui.usageActionLabel({ ...old, can_adjust: false }), '');
    assert.equal(ui.usageActionLabel({ ...old, open: 1 }), '');
    assert.match(ui.usagePreview(stopped, 8), /decrease by 0.705 g/);
    assert.match(ui.usagePreview(stopped, 0), /increase by 7.295 g/);
});

test('usage POST replaces the prior total and checks the original feed timestamp', async () => {
    const { ui, posts } = dashboard();
    await ui.postPrintUsage('roll', stopped, 0);
    const [change] = posts;
    assert.equal(change.url, '/api/spools/roll/print-usage/11');
    assert.equal(change.method, 'POST');
    assert.equal(change.headers['X-API-Key'], 'example');
    assert.equal(change.headers['Content-Type'], 'application/json');
    assert.deepEqual(change.body, { grams: 0, expected_grams: 7.295, timestamp: stopped.timestamp });
    await ui.postPrintUsage('roll', { ...stopped, estimated_grams: null }, 5.1);
    assert.equal(posts[1].body.expected_grams, null);
    ui.fetch = async () => ({ ok: false, status: 409, json: () => ({ error: 'Usage changed.' }) });
    await assert.rejects(ui.postPrintUsage('roll', stopped, 1), /Usage changed/);
});

test('a reprint with the same name requires explicit confirmation of its own roll', async () => {
    const { ui, elements, buttons, posts } = dashboard();
    const spool = { tray_uuid: 'roll', print_usage: [stopped, reprint] };
    ui.renderUsageHistory(spool);
    const table = elements['usage-rows'];
    assert.match(table.innerHTML, /In progress · 4%[\s\S]*Confirm same roll for print #12[\s\S]*Edit usage for print #11/);
    assert.ok(table.innerHTML.includes('Plate &lt;1&gt;'));
    ui.confirm = prompt => { assert.match(prompt, /Print #12.*\n\nOnly confirm if the same roll/); return false; };
    buttons[0].onclick();
    assert.equal(posts.length, 0);
    ui.confirm = () => true;
    ui.fetchJSON = async () => ({ ...spool, print_usage: [stopped,
        { ...reprint, can_confirm_roll: false, roll_confirmed: 1 }] });
    buttons[0].onclick();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(posts.length, 1);
    assert.equal(posts[0].url, '/api/spools/roll/print-usage/12/confirm-roll');
    assert.deepEqual(posts[0].body, { timestamp: reprint.timestamp });
    assert.match(table.innerHTML, /Roll confirmed/);
    assert.doesNotMatch(table.innerHTML, /Confirm same roll/);
});

test('a background estimate refresh never overwrites an edit started during the request', async () => {
    const { ui, elements } = dashboard();
    const spool = { tray_uuid: 'roll', print_usage: [stopped, reprint], estimated_used_grams: 7.295 };
    const changed = { ...spool, estimated_used_grams: 8.1, print_usage: [stopped,
        { ...reprint, open: 0, terminal_state: 'CANCELED', estimated_grams: .805, usage_kind: 'partial' }] };
    ui.renderUsageHistory(spool);
    const refresh = vm.runInContext('refreshUsageHistory', ui);
    let finish;
    ui.fetchJSON = () => new Promise(resolve => { finish = resolve; });
    const pending = refresh(changed);
    elements['modal-save-btn'].disabled = true;
    finish(changed);
    await pending;
    assert.match(elements['usage-rows'].innerHTML, /In progress/);
    elements['modal-save-btn'].disabled = false;
    ui.fetchJSON = async () => changed;
    await refresh(changed);
    assert.match(elements['usage-rows'].innerHTML, /Canceled · 4%/);
});
