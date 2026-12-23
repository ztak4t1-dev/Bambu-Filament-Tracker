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
    const buttons = [];
    const elements = {
        'usage-rows': {
            isConnected: true,
            querySelectorAll: () => buttons,
            set innerHTML(html) {
                this.html = html;
                buttons.length = 0;
                for (const [, index, confirm] of html.matchAll(/<button [^>]*?data-index="(\d+)"(?: data-confirm="(\w+)")?/g)) {
                    buttons.push({ dataset: { index, confirm } });
                }
            },
            get innerHTML() { return this.html; },
        },
        'modal-overlay': { classList: { contains: () => true } },
    };
    const ui = vm.createContext({
        document: { getElementById: id => elements[id] ??= { style: {}, setAttribute() {} }, addEventListener() {},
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

test('the live header keeps progress for a running print without a name', () => {
    const { ui, elements } = dashboard();
    ui.renderAMS = ui.renderInventory = ui.refreshOpenSpool = () => {};
    const status = vm.runInContext('statusData', ui);
    Object.assign(status, { gcode_state: 'RUNNING', job_name: '  ', progress: 19 });
    ui.setPrinterStatus({ state: 'connected' });
    assert.equal(elements['print-info'].style.display, 'flex');
    assert.equal(elements['print-job-name'].textContent, 'Printing');
    assert.equal(elements['print-percent'].textContent, '19%');
    assert.equal(elements['print-bar-fill'].style.width, '19%');
    Object.assign(status, { gcode_state: 'PAUSE', progress: 0 });
    ui.setPrinterStatus({ state: 'connected' });
    assert.equal(elements['print-info'].style.display, 'flex');
    assert.equal(elements['print-job-name'].textContent, 'Paused');
    assert.equal(elements['print-percent'].textContent, '0%');
    assert.equal(elements['print-bar-fill'].style.width, '0%');
    Object.assign(status, { job_name: 'Plate <1>', progress: 30 });
    ui.setPrinterStatus({ state: 'connected' });
    assert.equal(elements['print-job-name'].textContent, 'Paused · Plate <1>');
    assert.equal(elements['print-percent'].textContent, '30%');
    ui.setPrinterStatus({ state: 'stale' });
    assert.equal(elements['print-info'].style.display, 'none');
    status.gcode_state = 'FAILED';
    ui.setPrinterStatus({ state: 'connected' });
    assert.equal(elements['print-info'].style.display, 'none');
});

test('history explains unresolved cancellations without echoing unknown server text', () => {
    const { ui } = dashboard();
    const pending = { ...stopped, estimated_grams: null, estimate_debited: null };
    for (const [reason, expected] of [
        ['cloud', /Waiting for a matching cloud print/], ['progress', /No reliable progress/],
        ['multiple', /Multiple feeds/], ['gap', /Connection gap · roll unknown/],
    ]) {
        const label = ui.printUsageEvent({ ...pending, usage_pending: reason });
        assert.match(label, expected);
        assert.doesNotMatch(label, /History only/);
    }
    const unknown = ui.printUsageEvent({ ...pending, usage_pending: '<script>' });
    assert.match(unknown, /History only/);
    assert.doesNotMatch(unknown, /<script>/);
    assert.doesNotMatch(ui.printUsageEvent({ ...stopped, usage_pending: 'cloud' }), /Waiting/);
});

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

test('a stopped print with a connection gap allows both roll confirmation and a manual total', async () => {
    const { ui, elements, buttons, posts } = dashboard();
    const row = { ...stopped, usage_pending: 'gap', estimated_grams: null, estimate_debited: null,
        can_confirm_roll: true };
    const spool = { tray_uuid: 'roll', print_usage: [row] };
    ui.renderUsageHistory(spool);
    const table = elements['usage-rows'];
    assert.match(table.innerHTML, /Connection gap · check the roll/);
    assert.match(table.innerHTML, /Confirm same roll for print #11[\s\S]*Set usage for print #11/);
    assert.equal(buttons.length, 2);
    ui.confirm = prompt => { assert.match(prompt, /Only confirm if the same roll/); return true; };
    ui.fetchJSON = async () => ({ ...spool, print_usage: [
        { ...row, can_confirm_roll: false, roll_confirmed: 1, usage_pending: 'cloud' },
    ] });
    buttons[0].onclick();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(posts[0].url, '/api/spools/roll/print-usage/11/confirm-roll');
    assert.deepEqual(posts[0].body, { timestamp: row.timestamp });
    assert.match(elements['usage-feedback'].textContent, /Roll confirmed for print #11/);
    assert.match(table.innerHTML, /Waiting for a matching cloud print/);
    assert.doesNotMatch(table.innerHTML, /Confirm same roll/);
    await ui.postPrintUsage('roll', row, 9);
    assert.equal(posts[1].url, '/api/spools/roll/print-usage/11');
    assert.deepEqual(posts[1].body, { timestamp: row.timestamp, grams: 9, expected_grams: null });
});

test('same-roll estimates show their source without attributing the previous name to this print', () => {
    const { ui, elements, buttons } = dashboard();
    const row = { ...stopped, usage_kind: 'repeat', inferred_from_roll: true, progress: 19,
        plan_grams: 109.57, estimated_grams: 20.818, job_name: 'Previous plate' };
    ui.renderUsageHistory({ tray_uuid: 'roll', print_usage: [row] });
    const table = elements['usage-rows'];
    assert.match(table.innerHTML, /Failed · 19%.*Estimated from previous print · 20.818 g.*Plan · 109.57 g/);
    assert.match(table.innerHTML, /Same AMS slot and roll/);
    assert.match(table.innerHTML, /Name unavailable/);
    assert.doesNotMatch(table.innerHTML, /Previous plate|Use previous plan|History only/);
    assert.match(table.innerHTML, /Edit usage for print #11/);
    assert.equal(buttons.length, 1);
    ui.renderUsageHistory({ tray_uuid: 'roll', print_usage: [{ ...row, inferred_from_roll: false }] });
    assert.match(table.innerHTML, /Reprint estimate · 20.818 g/);
    assert.match(table.innerHTML, /Previous plate/);
    assert.doesNotMatch(table.innerHTML, /Same AMS slot and roll|Name unavailable/);
});

test('a suggested plan requires confirmation and submits the original plan identity', async () => {
    const { ui, elements, buttons, posts } = dashboard();
    const plan = { started_at: '2026-12-22T10:00:00Z', grams: 120, used_grams: 24, title: 'Previous <plate>' };
    const row = { ...stopped, job_name: null, usage_kind: null, progress: 20, estimated_grams: null,
        estimate_debited: null, repeat_plan: plan };
    const spool = { tray_uuid: 'roll', print_usage: [row] };
    const table = elements['usage-rows'];
    for (const fields of [{ open: 1 }, { can_adjust: false }, { estimated_grams: 0 },
        { repeat_plan: null }, { progress: 0 }]) {
        ui.renderUsageHistory({ ...spool, print_usage: [{ ...row, ...fields }] });
        assert.doesNotMatch(table.innerHTML, /Use previous plan/);
    }
    ui.renderUsageHistory(spool);
    assert.match(table.innerHTML, /Use previous plan for print #11[\s\S]*Set usage for print #11/);
    assert.doesNotMatch(table.innerHTML, /<plate>/);
    let dialog;
    ui.confirm = prompt => { dialog = prompt; return false; };
    buttons[0].onclick();
    assert.match(dialog, /Print #11.*Untitled/);
    assert.match(dialog, /Previous <plate>/);
    assert.match(dialog, /120 g × 20% = 24 g/);
    assert.match(dialog, /decrease by 24 g/);
    assert.equal(posts.length, 0);
    ui.confirm = () => true;
    ui.fetchJSON = async () => ({ ...spool, print_usage: [
        { ...row, usage_kind: 'repeat', plan_grams: 120, estimated_grams: 24, estimate_debited: 1 },
    ] });
    buttons[0].onclick();
    await new Promise(resolve => setImmediate(resolve));
    assert.equal(posts.length, 1);
    const [request] = posts;
    assert.equal(request.url, '/api/spools/roll/print-usage/11/confirm-plan');
    assert.equal(request.method, 'POST');
    assert.equal(request.headers['X-API-Key'], 'example');
    assert.deepEqual(request.body, { timestamp: row.timestamp, plan_started_at: plan.started_at, plan_grams: 120 });
    assert.match(table.innerHTML, /Reprint estimate · 24 g.*Plan · 120 g/);
    assert.match(table.innerHTML, /Edit usage for print #11/);
    assert.doesNotMatch(table.innerHTML, /Use previous plan/);
    assert.match(elements['usage-feedback'].textContent, /Saved 24 g for print #11/);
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
