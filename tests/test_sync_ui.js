// Run with node --test tests/test_sync_ui.js. No browser or printer required.
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const source = readFileSync(join(__dirname, '../static/app.js'), 'utf8');
const requested = '2026-12-22T11:23:45.000000Z';
const newer = '2026-12-22T11:23:46.000000Z';

function dashboard() {
    const elements = {};
    const byId = id => elements[id] ??= { style: {}, setAttribute() {} };
    const spool = { is_active: true, source: 'ams', last_ams_unit: 0, last_tray_slot: 1 };
    const sync = { state: 'connected', supported: true, age_seconds: 8, last_report_at: requested,
        last_ams_at: requested, retry_after: 0, pending: false };
    const status = { connected: true, tray_now: 1, sync, gcode_state: 'RUNNING', job_name: 'Plate',
        ams_info: { 0: { model_id: 1, humidity_index: 5 } } };
    const reply = { ok: true, action: 'requested', requested_at: requested, sync };
    const posts = [];
    let time = Date.parse(requested);
    const ui = vm.createContext({
        document: { getElementById: byId, addEventListener() {}, querySelector: () => ({ content: 'key' }) },
        BRAND_ARTWORK: [], AbortController, console: { error() {} }, setTimeout() {}, clearTimeout() {},
        Date: class extends Date { static now() { return time; } },
        async fetch(url, options) {
            if (url === '/api/resync') {
                posts.push(options);
                return { ok: reply.ok, json: () => reply };
            }
            return { ok: true, json: () => ({ '/api/status': status, '/api/spools': [spool] })[url] || {} };
        },
    });
    vm.runInContext(source, ui);
    // Keep the real header, network, and feed selection code.
    ui.renderInventory = spools => { ui.saved = spools; };
    ui.renderAMS = ui.refreshOpenSpool = ui.renderAlertsPanel = () => {};
    const tick = seconds => { time += seconds * 1000; ui.updateSyncControls(); };
    return { ui, byId, tick, sync, spool, reply, posts };
}

test('loss of telemetry hides In Use, humidity and progress while keeping inventory', async () => {
    const { ui, byId, sync, spool } = dashboard();
    await ui.loadAll();
    assert.equal(ui.spoolInUse(spool), true);
    assert.equal(byId('status-label').textContent, 'Connected');
    assert.doesNotMatch(readFileSync(join(__dirname, '../templates/index.html'), 'utf8'), /report-age/);
    assert.doesNotMatch(source, /report-age|Last printer report|Updated .* ago/);
    assert.ok(byId('ams-env').innerHTML);
    assert.equal(byId('print-info').style.display, 'flex');
    for (const state of ['stale', 'reconnecting', 'waiting', 'disconnected']) {
        sync.state = state;
        await ui.loadAll();
        assert.equal(byId('status-label').textContent.toLowerCase(), state);
        assert.equal(ui.spoolInUse(spool), false);
        assert.equal(byId('ams-env').innerHTML, '');
        assert.equal(byId('print-info').style.display, 'none');
        assert.deepEqual(ui.saved, [spool]);
    }
    sync.state = 'connected';
    sync.feed_confirmed = false;
    await ui.loadAll();
    assert.equal(ui.spoolInUse(spool), false);
});

test('an accepted request and a temperature update are insufficient until a new AMS report', async () => {
    const { ui, byId, sync, tick, posts } = dashboard();
    await ui.loadAll();
    await ui.requestResync();
    assert.equal(posts[0].method, 'POST');
    assert.equal(posts[0].headers['X-API-Key'], 'key');
    assert.equal(posts[0].headers['Content-Type'], 'application/json');
    assert.equal(posts[0].body, '{}');
    sync.last_report_at = newer;
    await ui.loadAll();
    assert.match(byId('sync-message').textContent, /Waiting/);
    await ui.requestResync();
    assert.equal(posts.length, 1);
    sync.last_ams_at = newer;
    sync.retry_after = 4;
    await ui.loadAll();
    assert.match(byId('sync-message').textContent, /AMS report received/);
    assert.equal(byId('resync').disabled, true);
    tick(4);
    assert.equal(byId('resync').disabled, false);
});

test('timeout, rate limit, and Tracker outage keep distinct states', async () => {
    const { ui, byId, sync, tick, reply, spool } = dashboard();
    await ui.loadAll();
    await ui.requestResync();
    tick(30);
    assert.match(byId('sync-message').textContent, /No new AMS report/);
    sync.last_ams_at = newer;
    await ui.loadAll();
    assert.match(byId('sync-message').textContent, /AMS report received/);
    reply.ok = false;
    reply.error = 'Please wait.';
    sync.retry_after = 10;
    await ui.requestResync();
    assert.equal(byId('sync-message').textContent, reply.error);
    assert.equal(byId('resync').disabled, true);
    ui.fetch = async () => { throw new Error('offline'); };
    await ui.loadAll();
    assert.equal(byId('status-label').textContent, 'Tracker offline');
    assert.equal(ui.spoolInUse(spool), false);
    assert.deepEqual(ui.saved, [spool]);
});
