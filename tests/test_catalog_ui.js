// Run with node --test tests/test_catalog_ui.js.
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const source = readFileSync(join(__dirname, '../static/app.js'), 'utf8');
const brands = [
    { name: 'Bambu Lab', file: 'marks/web/bambu-lab-web.png', aliases: ['Bambu Labs'] },
    { name: 'TINMORRY', file: 'marks/web/tinmorry-web.png' },
    { name: 'Carbon', file: 'marks/web/carbon-web.png' },
    { name: 'Overture', file: 'marks/web/overture-web.png', dark: true },
    { name: 'Kexcelled', file: 'marks/web/kexcelled-web.png', symbol: true },
    { name: 'Prusa', file: 'prusa.png' },
    { name: 'Prusa Research', file: 'research.png' },
];
const bases = ['ABS', 'PLA', 'PETG', 'TPU'];
const types = [...bases, 'PETG-CF', 'PLA Silk', 'PLA+'];
const variants = ['Silk', 'High Speed', 'CF', 'GF', '95A'];

function dashboard(spool = {}) {
    const patches = [];
    const elements = {};
    function get(id) {
        return elements[id] ??= {
            value: '', dataset: {}, focus() {}, replaceChildren() {},
            setCustomValidity(error) { this.error = error; }, reportValidity() { return !this.error; },
            addEventListener(type, handler) {
                const previous = this[type];
                this[type] = () => { previous?.(); handler(); };
            },
        };
    }
    const document = { querySelector() {}, getElementById: get,
        addEventListener(type, handler) { this[type] = handler; } };
    const ui = vm.createContext({
        document, BRAND_ARTWORK: brands, FILAMENT_MATERIALS: types, FILAMENT_BASES: bases, FILAMENT_VARIANTS: variants,
        Option: class { constructor(name, value) { this.value = value; } },
        async fetch(url, request) {
            patches.push({ url, method: request.method, payload: JSON.parse(request.body) });
            return { ok: true };
        },
    });
    vm.runInContext(source, ui);
    ui.loadAll = () => {};
    get('modal-overlay').classList = { contains: () => false };
    for (const [kind, id, names, value] of [
        ['brand', 'edit-manufacturer', brands.map(b => b.name), spool.manual_manufacturer],
        ['material', 'edit-material', types, spool.manual_material_type],
    ]) {
        const select = get(id);
        select.options = [{ value: '', dataset: { vendor: 'Bambu Lab', reported: spool.reported_material_type } }, { value: 'Other' }];
        select.querySelector = () => ({
            label: kind, replaceChildren(...options) { select.options.splice(2, Infinity, ...options); },
        });
        Object.defineProperty(select, 'selectedIndex', {
            get() { return this.options.findIndex(o => o.value === this.value); },
        });
        if (kind === 'brand') ui.setupCatalogEditor(kind, names, value);
        else ui.setupMaterialEditor(value);
    }
    get('edit-other-material').reportValidity = () => !!get('edit-other-material').value.trim();
    return { ui, get, patches };
}

test('material search preserves the selection, then saves only the chosen type and supports Automatic', async () => {
    const spool = { tray_uuid: 'abc', manual_material_type: 'ABS', manual_manufacturer: 'TINMORRY' };
    const { ui, get, patches } = dashboard(spool);
    const select = get('edit-material');
    const filter = get('material-filter');
    filter.value = 'petg cf';
    filter.input();
    assert.equal(get('material-match-count').textContent, '1 found');
    assert.deepEqual(select.options.map(o => o.value), ['', 'Other', 'ABS', 'PETG-CF']);
    assert.equal(select.value, 'ABS');
    await ui.saveSpool(spool);
    assert.equal(patches.length, 0);
    select.value = 'PETG-CF';
    select.change();
    assert.equal(filter.value, '');
    await ui.saveSpool(spool);
    assert.deepEqual(patches[0], { url: '/api/spools/abc', method: 'PATCH', payload: { manual_material_type: 'PETG-CF' } });
    select.value = '';
    select.change();
    await ui.saveSpool(spool);
    assert.deepEqual(patches[1].payload, { manual_material_type: null });
});

test('custom type stays editable and cannot be saved empty, while custom brand and color survive unchanged', async () => {
    const spool = { manual_material_type: 'Local blend', manual_manufacturer: 'Local vendor', manual_color_hex: 'AA1100' };
    const { ui, get, patches } = dashboard(spool);
    get('edit-color-hex').value = '#aa1100';
    assert.equal(get('edit-manufacturer').value, 'Other');
    assert.equal(get('edit-other-brand').value, 'Local vendor');
    assert.equal(get('edit-material').value, 'Other');
    const custom = get('edit-other-material');
    assert.equal(custom.hidden, false);
    assert.equal(custom.value, 'Local blend');
    custom.value = ' ';
    await ui.saveSpool(spool);
    assert.equal(patches.length, 0);
    custom.value = '  PETG custom  ';
    await ui.saveSpool(spool);
    assert.deepEqual(patches[0].payload, { manual_material_type: 'PETG custom' });
});

test('an optional variant uses the printer type, normalizes the suffix, and reopens without adding it twice', async () => {
    for (const [base, variant, expected] of [
        ['PLA', 'silk', 'PLA Silk'], ['TPU', '95A', 'TPU 95A'], ['PETG', 'GF', 'PETG-GF'],
        ['ABS', 'cf', 'ABS-CF'], ['PLA', 'High Speed', 'PLA High Speed'],
    ]) {
        const spool = { reported_material_type: base };
        const { ui, get, patches } = dashboard(spool);
        get('edit-material-variant').value = variant;
        get('edit-material-variant').input();
        assert.equal(get('material-preview').textContent, expected);
        await ui.saveSpool(spool);
        assert.deepEqual(patches[0].payload, { manual_material_type: expected });
        const saved = { ...spool, manual_material_type: expected };
        const again = dashboard(saved);
        assert.equal(again.get('edit-material').value, base);
        assert.equal(again.ui.updateMaterialPreview(), expected);
        assert.equal(again.ui.combineMaterial(expected, variant), expected);
        await again.ui.saveSpool(saved);
        assert.equal(again.patches.length, 0);
        again.get('edit-material').value = '';
        again.get('edit-material').change();
        assert.equal(again.get('edit-material-variant').value, '');
        await again.ui.saveSpool(saved);
        assert.deepEqual(again.patches[0].payload, { manual_material_type: null });
    }
});

test('a variant alone needs a reported or selected material and the combined length must fit', async () => {
    const { ui, get, patches } = dashboard();
    const variant = get('edit-material-variant');
    variant.value = 'Silk';
    await ui.saveSpool({});
    assert.match(variant.error, /Choose a filament type/);
    get('edit-material').value = 'PLA';
    variant.value = 'x'.repeat(80);
    await ui.saveSpool({});
    assert.match(variant.error, /80 characters/);
    assert.equal(patches.length, 0);
});

test('manual type is shown on cards while live settings retain the separate printer details', () => {
    const { ui } = dashboard();
    const live = { material_type: 'PLA', filament_profile_name: 'Generic PLA' };
    const roll = ui.mergePrinterSettings({ manual_material_type: 'PLA Silk' }, live);
    assert.equal(roll.reported_material_type, 'PLA');
    assert.equal(roll.material_type, 'PLA Silk');
    assert.equal(ui.spoolName(roll), 'PLA Silk');
    assert.equal(ui.profileDetails(roll)[0][1], 'Generic PLA');
    assert.deepEqual([...ui.presetSummary(roll, true)], []);
    roll.custom_name = 'Gold';
    assert.equal(ui.spoolName(roll), 'Gold');
    assert.deepEqual([...ui.presetSummary(roll, true)], ['PLA Silk']);
    assert.equal(ui.mergePrinterSettings({}, live).material_type, 'PLA');
});

test('brand preview handles aliases, selection, unknown text, and image failure', () => {
    const { ui, get } = dashboard();
    const select = get('edit-manufacturer');
    const preview = get('brand-preview');
    ui.updateBrandPreview();
    assert.match(preview.innerHTML, /bambu-lab-web\.png/);
    get('brand-filter').value = 'bambu labs';
    get('brand-filter').input();
    assert.equal(get('brand-match-count').textContent, '1 found');
    assert.match(ui.brandBadge('Bambu-Labs'), /bambu-lab-web\.png/);
    select.value = 'Other';
    select.change();
    get('edit-other-brand').value = '<not an image>';
    get('edit-other-brand').input();
    assert.match(preview.innerHTML, /&lt;not an image&gt;/);
    select.value = 'TINMORRY';
    select.change();
    assert.match(preview.innerHTML, /marks\/web\/tinmorry-web\.png/);
    assert.doesNotMatch(preview.innerHTML, /brand-dark/);
    assert.match(ui.brandBadge('Overture'), /brand-dark/);
    const broken = { title: 'TINMORRY' };
    ui.document.error({ target: { closest: () => broken } });
    assert.equal(broken.textContent, 'TINMORRY');
});

test('wordmarks keep the full logo area while symbols reserve space for a readable name', () => {
    const { ui } = dashboard();
    const wordmark = ui.brandBadge('Bambu Labs');
    assert.match(wordmark, /bambu-lab-web\.png" alt="Bambu Labs"/);
    assert.doesNotMatch(wordmark, /brand-symbol/);
    const symbol = ui.brandBadge('Kexcelled');
    assert.match(symbol, /brand-symbol/);
    assert.match(symbol, /kexcelled-web\.png" alt="">Kexcelled<\/span>/);
});

test('brand inference prefers an explicit vendor and the longest match and ignores generic presets', () => {
    const { ui } = dashboard();
    assert.equal(ui.spoolBrand({ filament_name: 'Prusa Research PETG' }), 'Prusa Research');
    assert.equal(ui.spoolBrand({ filament_name: 'Carbon Fiber PLA' }), '');
    assert.equal(ui.spoolBrand({ filament_name: 'Generic ABS' }), '');
    assert.equal(ui.spoolBrand({ filament_profile_vendor: 'Vendor', filament_name: 'TINMORRY ABS' }), 'Vendor');
    assert.equal(ui.spoolBrand({ manual_manufacturer: 'My vendor', filament_profile_vendor: 'Vendor' }), 'My vendor');
});

test('the bundled catalogs use web logos and preserve both filament fields', () => {
    const context = vm.createContext({});
    const catalogs = ['brand-catalog.js', 'material-catalog.js']
        .map(path => readFileSync(join(__dirname, '../static', path), 'utf8')).join('\n');
    const data = vm.runInContext(catalogs +
        '\n({ brands: BRAND_ARTWORK, bases: FILAMENT_BASES, types: FILAMENT_MATERIALS, variants: FILAMENT_VARIANTS })', context);
    assert.ok(data.brands.every(b => /^(marks\/web\/)?[a-z0-9-]+\.png$/.test(b.file)));
    assert.ok(data.brands.find(b => b.name === 'Overture').dark);
    assert.ok(!data.brands.find(b => b.name === 'TINMORRY').dark);
    assert.equal(data.brands.find(b => b.name === 'Bambu Lab').file, 'marks/web/bambu-lab-web.png');
    for (const list of [data.types, data.variants]) {
        assert.equal(new Set(list.map(s => s.toLowerCase())).size, list.length);
        assert.ok(!list.includes('Other'));
    }
    assert.ok(data.bases.every(base => data.types.includes(base)));
    assert.ok(['ABS', 'PETG-GF', 'PLA Silk', 'TPU 95A'].every(value => data.types.includes(value)));
    assert.ok(['CF', 'GF', 'Silk', '95A'].every(value => data.variants.includes(value)));
});
