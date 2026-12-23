// Run with node --test tests/test_roll_change_ui.js.
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const source = readFileSync(join(__dirname, '../static/app.js'), 'utf8');
const active = { tray_uuid: 'mounted', source: 'ams', last_ams_unit: 0, last_tray_slot: 1, is_active: 1 };
const external = { tray_uuid: 'holder', source: 'external', is_active: 1 };
const stored = { ...active, is_active: 0, tray_uuid: 'saved-112233', color_hex: 'FFFFFFFF',
    manual_manufacturer: 'TINMORRY', material_type: 'ABS', remaining_grams: 746, last_seen: '2026-12-23T12:00:00' };
const older = { ...stored, source: 'external', tray_uuid: 'older-445566', custom_name: 'White <A>',
    last_seen: '2026-12-22T12:00:00', remaining_grams: 0 };

function dashboard() {
    const posts = [], options = [], opened = [];
    const button = {}, preview = {}, message = {}, change = { dataset: {} }, close = {};
    const form = { querySelector: key => ({ button, '#roll-preview': preview, '.form-message': message })[key] };
    const select = { value: '', focus() {}, appendChild() {},
        get selectedOptions() { return options.filter(o => o.value === this.value); } };
    const modal = { contains: child => child === form,
        querySelector: key => ({ form, select, '.modal-close': close })[key] };
    const classes = new Set();
    const elements = {
        'modal-content': modal,
        'modal-overlay': { classList: { add: s => classes.add(s), remove: s => classes.delete(s), contains: s => classes.has(s) } },
        'modal-change-roll': change,
        'modal-spool-info': { querySelector: () => ({ appendChild() {} }) },
    };
    const ui = vm.createContext({
        BRAND_ARTWORK: [],
        document: {
            addEventListener() {}, getElementById: id => elements[id],
            querySelector: key => key.startsWith('meta') ? { content: 'key' } : null,
            createElement: () => ({ appendChild: option => options.push(option) }),
        },
        async fetch(url, req) {
            posts.push({ url, method: req.method, key: req.headers['X-API-Key'], data: JSON.parse(req.body) });
            return { ok: true, json: () => ({ tray_uuid: select.value || 'new' }) };
        },
    });
    vm.runInContext(source, ui);
    ui.createSpoolIcon = ui.loadAll = () => {};
    ui.openDetail = id => opened.push(id);
    vm.runInContext('spoolsData', ui).push(active, older, external, stored);
    const submit = () => form.onsubmit({ preventDefault() {} });
    return { ui, options, change, select, button, preview, message, modal, submit, opened, posts };
}

test('only mounted rolls offer a change, and registering a fresh AMS roll never sends a stored ID', async () => {
    const { ui, change, modal, button, posts, submit, opened } = dashboard();
    ui.renderSpoolInfo(stored);
    assert.equal(change.hidden, true);
    ui.renderSpoolInfo(active);
    assert.equal(change.hidden, false);
    change.onclick();
    assert.match(modal.innerHTML, /Change roll · AMS 1-2/);
    assert.match(modal.innerHTML, /<option value="">New roll<\/option>/);
    assert.equal(button.textContent, 'Register new roll');
    assert.equal(posts.length, 0);
    await Promise.all([submit(), submit()]);
    assert.deepEqual(posts, [{ url: '/api/ams-spool/replace', method: 'POST', key: 'key',
        data: { ams_unit: 0, tray_slot: 1, expected_tray_uuid: active.tray_uuid } }]);
    assert.deepEqual(opened, ['new']);
});

test('either location can explicitly reload a stored roll, keeping similar rolls distinguishable', async () => {
    for (const [destination, roll] of [[active, older], [external, stored]]) {
        const { ui, select, change, options, preview, button, posts, submit, opened } = dashboard();
        ui.renderSpoolInfo(destination);
        change.onclick();
        assert.deepEqual(options.map(o => o.value), [stored.tray_uuid, older.tray_uuid]);
        assert.match(options[0].textContent, /746 g.*TINMORRY.*#FFFFFF.*AMS 1-2.*112233/);
        assert.match(options[1].textContent, /White <A>.*0 g.*External spool.*445566/);
        select.value = roll.tray_uuid;
        select.onchange();
        assert.match(preview.textContent, new RegExp(roll.tray_uuid.slice(-6)));
        assert.equal(button.textContent, 'Use selected roll');
        assert.equal(posts.length, 0);
        await submit();
        const slot = destination === active ? { ams_unit: 0, tray_slot: 1 } : {};
        assert.deepEqual(posts, [{ url: '/api/' + destination.source + '-spool/replace', method: 'POST',
            key: 'key', data: { ...slot, expected_tray_uuid: destination.tray_uuid, tray_uuid: roll.tray_uuid } }]);
        assert.deepEqual(opened, [roll.tray_uuid]);
    }
});

test('a stale change does not retry against a newer roll or overwrite an open dialog', async () => {
    const { ui, submit, button, message, opened } = dashboard();
    const mount = { ...active };
    ui.openRollChange(mount);
    Object.assign(mount, { tray_uuid: 'other', last_tray_slot: 3 });
    ui.fetch = async (url, options) => {
        assert.deepEqual(JSON.parse(options.body), { expected_tray_uuid: 'mounted', ams_unit: 0, tray_slot: 1 });
        return { ok: false, status: 409, json: () => ({ error: 'The mounted roll changed.' }) };
    };
    await submit();
    assert.match(message.textContent, /mounted roll changed/);
    assert.equal(button.disabled, true);
    assert.deepEqual(opened, []);
});

test('an empty external holder can register a roll without reopening a dismissed dialog', async () => {
    const { ui, posts, submit, opened } = dashboard();
    ui.openRollChange({ source: 'external' });
    const saving = submit();
    ui.closeModal();
    await saving;
    assert.deepEqual(posts[0].data, { expected_tray_uuid: null });
    assert.deepEqual(opened, []);
});
