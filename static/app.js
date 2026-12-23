// =============================================================================
// Filament Tracker — Frontend JavaScript
// =============================================================================

const POLL_INTERVAL = 5000; // 5 seconds
const X1C_EXTERNAL_TRAY = 254;
const API_KEY = document.querySelector('meta[name="api-key"]')?.content || '';
// Include search spellings for manufacturers without a label image.
const BRAND_SEARCH_NAMES = new Map([
    ['SK本舗', ['SK-HONPO']],
    ['The Filament', ['The Filament (by Spectrum)']],
]);
const BRAND_LOGOS = new Map(BRAND_ARTWORK.map(brand => [labelKey(brand.name), brand]));
for (const brand of BRAND_ARTWORK) {
    for (const alias of brand.aliases || []) {
        const key = labelKey(alias);
        if (!BRAND_LOGOS.has(key)) BRAND_LOGOS.set(key, brand);
    }
}

let spoolsData = [];
let statusData = {};
let amsInfo = {};
let trayNow = -1;
let currentSort = 'last_seen';
let loadVersion = 0;
let polling = false;
let syncStatus = { state: 'waiting' };
let syncObservedAt = 0;
let sendingResync = false;
let awaitingAms = null;
let messageTimer;
let refreshUsageHistory = null;

// ---- Helpers ----

function escapeHtml(str) {
    if (str === null || str === undefined) return '';
    return String(str)
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function parseColor(hex) {
    const h = (hex || 'CCCCCCFF').replace('#', '');
    const r = parseInt(h.substring(0, 2), 16);
    const g = parseInt(h.substring(2, 4), 16);
    const b = parseInt(h.substring(4, 6), 16);
    const a = h.length >= 8 ? parseInt(h.substring(6, 8), 16) / 255 : 1;
    return { r, g, b, a };
}

function hexToRgb(hex) {
    const c = parseColor(hex);
    return `rgb(${c.r}, ${c.g}, ${c.b})`;
}

function hexToRgba(hex) {
    const c = parseColor(hex);
    return `rgba(${c.r}, ${c.g}, ${c.b}, ${c.a})`;
}

function utcDate(timestamp) {
    const iso = /(?:Z|[+-]\d\d:\d\d)$/i.test(timestamp) ? timestamp : timestamp + 'Z';
    return new Date(iso);
}

function timeAgo(isoStr) {
    if (!isoStr) return 'Unknown';
    const date = utcDate(isoStr);
    const now = new Date();
    const seconds = Math.floor((now - date) / 1000);
    if (seconds < 60) return 'Just now';
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return `${minutes}m ago`;
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return `${hours}h ago`;
    const days = Math.floor(hours / 24);
    return `${days}d ago`;
}

function spoolName(spool) {
    return spool.custom_name || spool.manual_material_type || spool.filament_name || spool.filament_profile_name ||
        spool.filament_profile_id || spool.material_type || 'Unknown';
}

function presetSummary(spool, includeMaterial, includeVendor = false) {
    const seen = new Set([spoolName(spool).toLowerCase()]);
    // Presets belong to the printer and can disagree with a manually identified roll.
    const fields = [!spool.manual_material_type && spool.filament_name,
        !spool.manual_material_type && (spool.filament_profile_name || spool.filament_profile_id),
        includeVendor && spoolBrand(spool), includeMaterial && spool.material_type];
    return fields.filter(value => {
        if (!value || seen.has(value.toLowerCase())) return false;
        seen.add(value.toLowerCase());
        return true;
    });
}

function manufacturer(vendor) {
    if (typeof vendor !== 'string') return '';
    const name = vendor.trim();
    return /^(generic|unknown|not reported|n\/a)$/i.test(name) ? '' : name;
}

function labelKey(value) {
    return value.toLowerCase().replace(/[™®]/g, '').replace(/[:/_\s-]+/g, ' ').trim();
}

function printerBrand(spool) {
    const vendor = manufacturer(spool.filament_profile_vendor);
    // A Fiberon preset identifies the product brand within Polymaker's catalogue.
    if (vendor.toLowerCase() === 'polymaker' && /^fiberon\b/i.test(spool.filament_profile_name || '')) return 'Fiberon';
    if (vendor) return vendor;
    for (const field of [spool.filament_name, spool.sub_brand, spool.filament_profile_name]) {
        if (typeof field !== 'string') continue;
        // Resolve the longest brand prefix first, e.g. "Prusa" versus "Prusa Research".
        let key = labelKey(field);
        if (/^(generic\b|carbon fib(?:er|re)\b)/.test(key)) continue;
        while (key) {
            const brand = BRAND_LOGOS.get(key);
            if (brand) return brand.name;
            key = key.substring(0, key.lastIndexOf(' '));
        }
    }
    return '';
}

function spoolBrand(spool) {
    return manufacturer(spool.manual_manufacturer) || printerBrand(spool);
}

function brandBadge(vendor) {
    const name = manufacturer(vendor);
    if (!name) return '';
    const text = escapeHtml(name);
    const logo = BRAND_LOGOS.get(labelKey(name));
    if (!logo) return `<span class="brand-badge brand-text" title="${text}">${text}</span>`;
    const image = `<img src="/static/brands/${escapeHtml(logo.file)}" alt="${logo.symbol ? '' : text}">`;
    const classes = 'brand-badge brand-logo' + (logo.dark ? ' brand-dark' : '') + (logo.symbol ? ' brand-symbol' : '');
    return `<span class="${classes}" title="${text}">${image}${logo.symbol ? text : ''}</span>`;
}

document.addEventListener('error', event => {
    const badge = event.target.closest?.('.brand-logo');
    if (!badge) return;
    badge.className = 'brand-badge brand-text';
    badge.textContent = badge.title;
}, true);

function mismatchedExternal(spool) {
    const live = statusData.external_spool;
    return spool.source === 'external' && live?.reported && live.inventory_matches === false &&
        spool.tray_uuid && live.inventory_tray_uuid === spool.tray_uuid;
}

function colorLabel(hex) {
    if (typeof hex !== 'string' || !/^(?:[0-9a-f]{6}|[0-9a-f]{8})$/i.test(hex)) return 'Color not reported';
    const code = hex.toUpperCase();
    return '#' + (code.length === 8 && code.endsWith('FF') ? code.slice(0, 6) : code);
}

function spoolInUse(spool) {
    if (!spool.is_active || mismatchedExternal(spool)) return false;
    if (spool.source === 'external') return trayNow === X1C_EXTERNAL_TRAY;
    return (spool.last_ams_unit || 0) * 4 + (spool.last_tray_slot || 0) === trayNow;
}

function spoolStatus(spool) {
    if (!spool.is_active) return 'Stored';
    if (mismatchedExternal(spool)) return 'Tracked on holder · Printer setting differs';
    if (spool.source === 'external' && spool.reported && !spool.tray_uuid) return 'Configured on printer';
    return spool.source === 'external' ? 'On external holder' : 'In AMS';
}

function iconFill(spool) {
    return spool.remain_percent ?? null;
}

function quantity(value, unit, missing = 'Not reported') {
    return Number.isFinite(value) ? `${value}${unit}` : missing;
}

function estimatedUsage(grams) {
    return grams > 0 && grams < 0.5 ? 'under 1 g' : quantity(Math.round(grams), ' g');
}

function weightSummary(spool) {
    const grams = quantity(spool.remaining_grams, 'g', 'Weight unknown');
    const capacity = quantity(spool.spool_weight, 'g', 'Capacity unknown');
    const percent = quantity(spool.remain_percent, '%', 'Remaining % unknown');
    return `${grams} / ${capacity} · ${percent}`;
}

function createSpoolIcon(remainPercent, size) {
    const el = document.createElement('div');
    el.className = 'spool-icon';
    el.style.setProperty('--ring-size', size + 'px');
    el.setAttribute('role', 'img');
    if (Number.isFinite(remainPercent)) {
        const percent = Math.max(0, Math.min(100, remainPercent));
        el.style.setProperty('--ring-fill', percent + '%');
        el.textContent = percent + '%';
        el.setAttribute('aria-label', percent + '% remaining');
    } else {
        el.classList.add('unmeasured');
        el.textContent = '?';
        el.setAttribute('aria-label', 'Remaining amount unknown');
    }
    return el;
}

// ---- Sorting ----

function sortSpools(spools, sortKey) {
    const sorted = [...spools];
    function compareAmount(a, b, field, direction) {
        if (a[field] == null) return b[field] == null ? 0 : 1;
        if (b[field] == null) return -1;
        return (a[field] - b[field]) * direction;
    }
    switch (sortKey) {
        case 'weight_asc':
            sorted.sort((a, b) => compareAmount(a, b, 'remaining_grams', 1));
            break;
        case 'weight_desc':
            sorted.sort((a, b) => compareAmount(a, b, 'remaining_grams', -1));
            break;
        case 'percent_asc':
            sorted.sort((a, b) => compareAmount(a, b, 'remain_percent', 1));
            break;
        case 'percent_desc':
            sorted.sort((a, b) => compareAmount(a, b, 'remain_percent', -1));
            break;
        case 'material':
            sorted.sort((a, b) => (a.material_type || '').localeCompare(b.material_type || ''));
            break;
        case 'name':
            sorted.sort((a, b) => spoolName(a).localeCompare(spoolName(b)));
            break;
        case 'last_seen':
        default:
            sorted.sort((a, b) => (b.last_seen || '').localeCompare(a.last_seen || ''));
            break;
    }
    return sorted;
}

// ---- API ----

async function fetchJSON(url, signal) {
    const res = await fetch(url, { signal, cache: 'no-store' });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.json();
}

async function loadAll() {
    const version = ++loadVersion;
    polling = true;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 10000);
    const signal = controller.signal;
    try {
        const [spools, status, alerts, settings] = await Promise.all([
            fetchJSON('/api/spools', signal),
            fetchJSON('/api/status', signal),
            fetchJSON('/api/alerts', signal),
            fetchJSON('/api/settings/alert_threshold', signal),
        ]);
        if (version !== loadVersion) return;
        spoolsData = spools;
        statusData = status;
        amsInfo = status.ams_info || {};
        setPrinterStatus(status.sync);
        renderAlertsPanel(alerts);

        // Sync threshold input (only if user isn't focused on it)
        const input = document.getElementById('threshold-input');
        if (input && document.activeElement !== input) {
            input.value = settings.alert_threshold_grams;
        }
    } catch (err) {
        if (version !== loadVersion) return;
        showTrackerOffline();
        console.error('Failed to load data:', err);
    } finally {
        clearTimeout(timer);
        if (version === loadVersion) polling = false;
    }
}

// ---- Render: Header ----

const SYNC_LABELS = {
    connected: 'Connected', waiting: 'Waiting', stale: 'Stale', reconnecting: 'Reconnecting',
    disconnected: 'Disconnected', test: 'Test mode', unavailable: 'Unavailable', offline: 'Tracker offline',
};

function syncMessage(text, duration = 0) {
    clearTimeout(messageTimer);
    const message = document.getElementById('sync-message');
    message.textContent = text;
    if (duration) messageTimer = setTimeout(() => { message.textContent = ''; }, duration);
}

function updateSyncControls() {
    const elapsed = Math.max(0, Math.floor((Date.now() - syncObservedAt) / 1000));
    const { retry_after, supported, pending } = syncStatus;

    if (awaitingAms?.deadline && Date.now() >= awaitingAms.deadline) {
        // Allow another attempt, but still acknowledge a late report on the next poll.
        awaitingAms.deadline = null;
        syncMessage('No new AMS report yet. Check the printer connection and try again.', 15000);
    }
    const cooldown = Math.max(0, (retry_after || 0) - elapsed);
    const button = document.getElementById('resync');
    const busy = sendingResync || !!awaitingAms?.deadline || (supported && pending);
    button.disabled = !supported || busy || cooldown > 0;
    button.setAttribute('aria-busy', String(!!busy));
    document.getElementById('resync-label').textContent = busy ? 'Resyncing…'
        : supported && cooldown ? 'Resync (' + cooldown + 's)' : 'Resync';
}

async function requestResync() {
    if (document.getElementById('resync').disabled) return;
    sendingResync = true;
    awaitingAms = null;
    updateSyncControls();
    syncMessage('Requesting a printer update…');
    ++loadVersion; // Ignore polls that started before the request.
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 10000);
    try {
        const response = await fetch('/api/resync', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-API-Key': API_KEY },
            body: '{}',
            signal: controller.signal,
        });
        const result = await response.json();
        if (response.ok && result.ok) {
            awaitingAms = { requestedAt: result.requested_at, deadline: Date.now() + 30000 };
            syncMessage(result.action === 'reconnecting'
                ? 'Reconnecting to the printer. Waiting for an AMS report…'
                : 'Update requested. Waiting for an AMS report…');
        } else {
            syncMessage(result.error || 'Unable to request a printer update.', 15000);
        }
        if (result.sync) setPrinterStatus(result.sync, false);
    } catch (err) {
        showTrackerOffline();
        syncMessage('Could not confirm the request. Check the Tracker connection.', 15000);
    } finally {
        clearTimeout(timer);
        sendingResync = false;
        updateSyncControls();
        await loadAll();
    }
}

function setPrinterStatus(sync, hasInventory = true) {
    // An embedded bridge may expose connection state without supporting resync.
    if (!sync || sync.state === 'unavailable') {
        const state = statusData.test_mode ? 'test' : statusData.connected ? 'connected' : 'disconnected';
        sync = { state, supported: false };
    }
    syncStatus = sync;
    syncObservedAt = Date.now();
    const live = sync.state === 'connected' || sync.state === 'test';
    // Only a poll includes both the new selection and the inventory.
    if (live && !hasInventory) return;
    if (awaitingAms && live && sync.last_ams_at && utcDate(sync.last_ams_at) > utcDate(awaitingAms.requestedAt)) {
        awaitingAms = null;
        syncMessage('New AMS report received.', 7000);
    }
    renderPrinterStatus(live);
}

function showTrackerOffline() {
    // Keep the last observation time, the saved inventory and any open edits.
    syncStatus = { ...syncStatus, state: 'offline', supported: false };
    renderPrinterStatus(false);
}

function renderPrinterStatus(live) {
    const status = statusData;
    trayNow = live && syncStatus.feed_confirmed !== false ? (status.tray_now ?? -1) : -1;
    document.getElementById('loaded-title').textContent = live ? 'Currently Loaded' : 'Last reported';
    document.getElementById('status-dot').className = 'status-dot ' + syncStatus.state;
    const label = document.getElementById('status-label');
    if (label.textContent !== SYNC_LABELS[syncStatus.state]) label.textContent = SYNC_LABELS[syncStatus.state];
    updateSyncControls();
    renderAMS(spoolsData);
    renderInventory(spoolsData);
    refreshOpenSpool(spoolsData);

    const printInfo = document.getElementById('print-info');
    const paused = status.gcode_state === 'PAUSE';
    if (live && (status.gcode_state === 'RUNNING' || paused)) {
        printInfo.style.display = 'flex';
        const name = typeof status.job_name === 'string' && status.job_name.trim();
        document.getElementById('print-job-name').textContent = paused
            ? (name ? 'Paused · ' + name : 'Paused') : name || 'Printing';
        const percent = Number(status.progress ?? NaN);
        const valid = percent >= 0 && percent <= 100;
        document.getElementById('print-percent').textContent = valid ? percent + '%' : '—';
        document.getElementById('print-bar-fill').style.width = valid ? percent + '%' : '0%';
    } else {
        printInfo.style.display = 'none';
    }

    // AMS environment (temp & humidity)
    const envContainer = document.getElementById('ams-env');
    const info = live ? amsInfo : {};
    const keys = Object.keys(info).sort();
    if (keys.length === 0) {
        envContainer.innerHTML = '';
        return;
    }
    const validHumidity = value => Number.isFinite(value) && value >= 0 && value <= 100;
    envContainer.innerHTML = keys.map(id => {
        const a = info[id];
        const ht = a.model_id === 4 || (a.model_id == null && a.tray_count === 1);
        const unitLabel = ht ? 'HT' : Number(id) + 1;
        const label = `<span class="ams-env-label">AMS ${escapeHtml(String(unitLabel))}</span>`;
        // Only the server can match a level to earlier readings from this AMS.
        const measured = validHumidity(a.humidity);
        const estimated = !measured && validHumidity(a.humidity_estimate);
        const hum = measured ? a.humidity + '%' : estimated ? '≈' + a.humidity_estimate + '%' : '—';
        const hint = estimated
            ? ' title="Estimated from the last reading on this AMS at the same humidity level and a similar temperature."'
            : '';
        const temp = Number.isFinite(a.temp) ? a.temp.toFixed(1) + '\u00B0C' : '--';
        const temperature = a.model_id === 1 ? '' : `<span class="ams-env-temp">${temp}</span>`;
        return `<div class="ams-env-item">${label}${temperature}<span class="ams-env-hum"${hint}>Humidity ${hum}</span></div>`;
    }).join('');
}

// ---- Render: AMS Active Spools ----

function externalOnHolder(spools) {
    const tracked = spools.find(s => s.source === 'external' && s.is_active);
    const live = statusData.external_spool;
    if (!live?.reported) return tracked || live;
    if (live.inventory_matches && tracked && tracked.tray_uuid === live.tray_uuid) {
        return mergePrinterSettings(tracked, live);
    }
    return { ...live, source: 'external', is_active: true };
}

function mergePrinterSettings(spool, live) {
    const result = { ...spool, calibration_profile_name: live.calibration_profile_name ?? null };
    result.reported_color_hex = live.color_hex ?? spool.reported_color_hex;
    result.color_hex = spool.manual_color_hex || result.reported_color_hex;
    result.reported_material_type = live.material_type ?? spool.reported_material_type;
    result.material_type = spool.manual_material_type || result.reported_material_type;
    for (const key of ['filament_name', 'sub_brand', 'filament_profile_id',
        'filament_profile_name', 'filament_profile_vendor', 'calibration_index',
        'nozzle_temp_min', 'nozzle_temp_max', 'bed_temp', 'diameter', 'drying_temp', 'drying_time']) {
        if (Object.hasOwn(live, key)) result[key] = live[key];
    }
    return result;
}

function withPrinterSettings(spool) {
    const live = statusData.external_spool;
    return spool.source === 'external' && live?.reported && live.inventory_matches && live.tray_uuid === spool.tray_uuid
        ? mergePrinterSettings(spool, live) : spool;
}

function renderAMS(spools) {
    const container = document.getElementById('ams-container');
    container.replaceChildren();

    const units = new Map(Object.keys(amsInfo).map(id => [Number(id), new Map()]));
    for (const spool of spools) {
        if (!spool.is_active || spool.source === 'external') continue;
        const id = Number(spool.last_ams_unit ?? 0);
        if (!units.has(id)) units.set(id, new Map());
        if (spool.last_tray_slot != null) units.get(id).set(Number(spool.last_tray_slot), spool);
    }

    let bank;
    let htNumber = 0;
    const ids = [...units.keys()].sort((a, b) => a - b);
    const htCount = ids.filter(id => amsInfo[id]?.tray_count === 1).length;
    for (const id of ids) {
        const count = amsInfo[id]?.tray_count ?? 4;
        const single = count === 1;
        if (single) htNumber++;
        if (!bank || !single) bank = addLoadedBank(container);
        for (let slot = 0; slot < count; slot++) {
            const label = single ? (htCount > 1 ? `AMS-HT ${htNumber}` : 'AMS-HT') : `AMS ${id + 1}-${slot + 1}`;
            const spool = units.get(id).get(slot);
            bank.appendChild(createLoadedCard(label, single ? 'ams-ht' : 'ams', spool, id * 4 + slot === trayNow));
        }
    }

    const external = externalOnHolder(spools);
    const reported = external && (external.tray_uuid || external.material_type || external.color_hex ||
        external.filament_name || external.filament_profile_id || external.calibration_profile_name ||
        external.calibration_index != null);
    const holder = reported ? { ...external, source: 'external', is_active: true } : null;
    if (!bank) bank = addLoadedBank(container);
    bank.appendChild(createLoadedCard('External spool', 'external', holder, trayNow === X1C_EXTERNAL_TRAY));

    document.getElementById('change-external-spool').onclick = () => openRollChange({
        source: 'external', tray_uuid: statusData.external_spool?.inventory_tray_uuid || external?.tray_uuid || null,
    });
}

function addLoadedBank(container) {
    const bank = document.createElement('div');
    bank.className = 'loaded-bank';
    container.appendChild(bank);
    return bank;
}

function createLoadedCard(label, feed, spool, selected) {
    const external = feed === 'external';
    const canOpen = spool && (spool.tray_uuid || (external && spool.reported));
    const inUse = spool ? spoolInUse(spool) : selected;
    const card = document.createElement(canOpen ? 'button' : 'div');
    card.className = 'spool-card loaded-slot';
    card.classList.toggle('empty', !spool);
    card.classList.toggle('printing', inUse);
    if (canOpen) {
        card.type = 'button';
        card.onclick = spool.tray_uuid ? () => openDetail(spool.tray_uuid) : () => openExternalPrinterDetails(spool);
    } else {
        card.classList.add('untracked');
    }

    const heading = document.createElement('span');
    heading.className = 'loaded-location';
    const icon = document.createElement('img');
    icon.className = 'feed-icon';
    icon.src = `/static/feed-icons/${feed}.svg`;
    icon.alt = '';
    heading.append(icon, label);
    card.appendChild(heading);

    const name = document.createElement('span');
    name.className = 'loaded-name';
    if (spool) {
        card.insertAdjacentHTML('beforeend', brandBadge(spoolBrand(spool)));
        card.appendChild(createSpoolIcon(iconFill(spool), 46));
        name.textContent = spoolName(spool);
        name.title = name.textContent;

        const details = document.createElement('span');
        details.className = 'loaded-meta';
        const color = colorLabel(spool.color_hex);
        const summary = [...presetSummary(spool, true), color].join(' · ');
        if (color.startsWith('#')) {
            const swatch = document.createElement('span');
            swatch.className = 'loaded-swatch';
            swatch.style.backgroundColor = hexToRgba(spool.color_hex);
            details.appendChild(swatch);
        }
        const material = document.createElement('span');
        material.textContent = summary;
        material.title = summary;
        details.appendChild(material);
        card.appendChild(details);
    } else {
        name.textContent = inUse ? 'Material not reported' : external ? 'Not reported' : 'Empty';
    }
    card.appendChild(name);

    const status = document.createElement('span');
    status.className = 'loaded-status';
    if (Number.isFinite(spool?.remaining_grams)) {
        const weight = document.createElement('span');
        weight.className = 'loaded-weight';
        weight.textContent = quantity(spool.remaining_grams, ' g');
        status.appendChild(weight);
    }
    if (inUse) status.insertAdjacentHTML('beforeend', '<span class="in-use-tag">In Use</span>');
    if (spool?.is_low) status.insertAdjacentHTML('beforeend', '<span class="low-indicator">Low</span>');
    if (spool?.is_rfid === 0 && !external) status.insertAdjacentHTML('beforeend', '<span class="norfid-label">Non-RFID</span>');
    card.appendChild(status);
    return card;
}

// ---- Render: Inventory ----

function renderInventory(spools) {
    const grid = document.getElementById('inventory-grid');
    const focusedId = grid.contains(document.activeElement) ? document.activeElement.dataset.trayUuid : null;
    const rows = document.createDocumentFragment();
    if (!spools.length) {
        grid.innerHTML = '<p class="loading">No spools tracked yet</p>';
        return;
    }

    const heading = document.createElement('div');
    heading.className = 'inventory-row inventory-field-head';
    heading.setAttribute('aria-hidden', 'true');
    heading.innerHTML = '<span class="inventory-identity">Filament / color</span><span class="inventory-brand">Manufacturer</span>' +
        '<span class="inventory-amount">Remaining</span><span class="inventory-position">Location</span><span class="inventory-seen">Last seen</span>';
    rows.appendChild(heading);

    let focusTarget;
    for (const spool of sortSpools(spools.map(withPrinterSettings), currentSort)) {
        const row = document.createElement('button');
        row.type = 'button';
        row.className = 'inventory-row inventory-spool';
        row.dataset.trayUuid = spool.tray_uuid;
        row.onclick = () => openDetail(spool.tray_uuid);
        if (focusedId === spool.tray_uuid) focusTarget = row;

        const color = colorLabel(spool.color_hex);
        const name = spoolName(spool);
        const summary = presetSummary(spool, true);
        if (spool.is_rfid === 0 && spool.source !== 'external') summary.push('Non-RFID');
        const brand = brandBadge(spoolBrand(spool));
        const amsSlot = spool.is_active && spool.source !== 'external' &&
            Number.isInteger(spool.last_ams_unit) && Number.isInteger(spool.last_tray_slot);
        const location = amsSlot ? `AMS ${spool.last_ams_unit + 1}-${spool.last_tray_slot + 1}` : spoolStatus(spool);
        row.innerHTML = `
            <span class="inventory-identity">
                <span class="inventory-name">${escapeHtml(name)}</span>
                <span class="inventory-color"><span class="color-swatch" aria-hidden="true"></span>${escapeHtml([color, ...summary].join(' · '))}</span>
            </span>
            <span class="inventory-brand">${brand || '—'}</span>
            <span class="inventory-amount"><span>${quantity(spool.remaining_grams, ' g', '—')}</span></span>
            <span class="inventory-position"><span>${escapeHtml(location)}</span>
                ${spoolInUse(spool) ? '<span class="inventory-in-use">In use</span>' : ''}
                ${spool.is_low ? '<span class="inventory-low">Low stock</span>' : ''}
            </span>
            <span class="inventory-seen">${escapeHtml(timeAgo(spool.last_seen))}</span>`;
        const swatch = row.querySelector('.color-swatch');
        if (color.startsWith('#')) swatch.style.backgroundColor = color;
        else swatch.hidden = true;
        const amount = row.querySelector('.inventory-amount');
        amount.title = weightSummary(spool);
        amount.prepend(createSpoolIcon(iconFill(spool), 34));
        row.querySelector('.inventory-seen').title = timestampLabel(spool.last_seen);

        if (mismatchedExternal(spool)) {
            const live = statusData.external_spool;
            const current = document.createElement('span');
            current.className = 'inventory-printer-setting';
            current.textContent = ['Printer setting', spoolName(live), ...presetSummary(live, true), colorLabel(live.color_hex)].join(' · ');
            current.insertAdjacentHTML('beforeend', ' ' + brandBadge(printerBrand(live)));
            row.querySelector('.inventory-identity').appendChild(current);
        }
        rows.appendChild(row);
    }
    grid.replaceChildren(rows);
    if (focusTarget) focusTarget.focus({ preventScroll: true });
}

// ---- Render: Alerts Panel ----

function renderAlertsPanel(alerts) {
    const list = document.getElementById('alerts-list');
    document.getElementById('alert-count').textContent = String(alerts?.length || 0);

    if (!alerts || alerts.length === 0) {
        list.innerHTML = '<p class="alerts-empty">No low stock alerts</p>';
        return;
    }

    list.innerHTML = '';
    alerts.forEach(a => {
        const item = document.createElement('div');
        item.className = 'alert-card';

        const colorBar = document.createElement('div');
        colorBar.className = 'alert-color-bar';
        colorBar.style.background = hexToRgb(a.color || 'FFFFFFFF');
        item.appendChild(colorBar);

        const content = document.createElement('div');
        content.className = 'alert-card-content';

        const title = document.createElement('div');
        title.className = 'alert-card-title';
        title.textContent = `${a.material}`;
        content.appendChild(title);

        const detail = document.createElement('div');
        detail.className = 'alert-card-detail';
        detail.textContent = `${a.remaining_grams}g remaining`;
        content.appendChild(detail);

        const location = document.createElement('div');
        location.className = 'alert-card-location';
        location.textContent = a.source === 'external' ? 'External spool holder' : `AMS ${(a.ams_unit || 0) + 1}, Slot ${(a.tray_slot || 0) + 1}`;
        content.appendChild(location);

        item.appendChild(content);

        const dismissBtn = document.createElement('button');
        dismissBtn.className = 'alert-card-dismiss';
        dismissBtn.innerHTML = '&times;';
        dismissBtn.title = 'Dismiss alert';
        dismissBtn.onclick = (e) => {
            e.stopPropagation();
            dismissAlert(a.tray_uuid);
        };
        item.appendChild(dismissBtn);

        list.appendChild(item);
    });
}

async function dismissAlert(trayUuid) {
    try {
        await fetch(`/api/alerts/${trayUuid}`, { method: 'DELETE', headers: { 'X-API-Key': API_KEY } });
        loadAll();
    } catch (err) {
        console.error('Failed to dismiss alert:', err);
    }
}

async function saveThreshold() {
    const input = document.getElementById('threshold-input');
    const val = parseInt(input.value);
    if (isNaN(val) || val < 0) return;

    try {
        await fetch('/api/settings/alert_threshold', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-API-Key': API_KEY },
            body: JSON.stringify({ alert_threshold_grams: val }),
        });
        loadAll();
    } catch (err) {
        console.error('Failed to save threshold:', err);
    }
}

// ---- Modal / Detail View ----

function timestampLabel(timestamp) {
    if (!timestamp) return 'Unknown';
    return utcDate(timestamp).toLocaleString();
}

function rollLocation(spool) {
    if (spool.source === 'external') return 'External spool';
    const unit = spool.last_ams_unit, slot = spool.last_tray_slot;
    if (Number.isInteger(unit) && Number.isInteger(slot)) return `AMS ${unit + 1}-${slot + 1}`;
    return '';
}

function storedRollLabel(spool) {
    const amount = quantity(spool.remaining_grams, ' g', quantity(spool.remain_percent, '%', 'Weight unknown'));
    return [spoolName(spool), amount, ...presetSummary(spool, true, true), colorLabel(spool.color_hex),
        rollLocation(spool), timestampLabel(spool.last_seen), spool.tray_uuid.slice(-6)].filter(Boolean).join(' · ');
}

function openRollChange(spool) {
    const external = spool.source === 'external';
    const location = rollLocation(spool);
    if (!location) return;
    // Capture the mount shown when the dialog opened. Polling must never retarget a pending change.
    const currentId = spool.tray_uuid || spool.inventory_tray_uuid || null;
    const mount = external ? {} : { ams_unit: spool.last_ams_unit, tray_slot: spool.last_tray_slot };
    const route = external ? '/api/external-spool/replace' : '/api/ams-spool/replace';
    const overlay = document.getElementById('modal-overlay');
    const modal = document.getElementById('modal-content');
    refreshUsageHistory = null;
    modal.innerHTML = `
        <button type="button" class="modal-close" aria-label="Close">&times;</button>
        <div class="modal-header"><h3 class="modal-title">Change roll · ${location}</h3></div>
        <form>
            <div class="editable-field">
                <label for="roll-choice">Roll to track</label>
                <select id="roll-choice" aria-describedby="roll-preview"><option value="">New roll</option></select>
                <p id="roll-preview" aria-live="polite"></p>
                <span class="field-hint">Tracker starts a new roll when it detects a reload. To reuse a stored roll's remaining weight and history, select it before printing. This changes Tracker only.</span>
            </div>
            <div class="modal-actions">
                <button class="save-btn" type="submit">Register new roll</button>
                <span class="form-message" role="status"></span>
            </div>
        </form>`;
    const select = modal.querySelector('select');
    const stored = spoolsData.filter(s => !s.is_active && s.tray_uuid !== currentId);
    if (stored.length) {
        const group = document.createElement('optgroup');
        group.label = 'Previously tracked rolls';
        for (const spool of sortSpools(stored, 'last_seen')) {
            const option = document.createElement('option');
            option.value = spool.tray_uuid;
            option.textContent = storedRollLabel(spool);
            group.appendChild(option);
        }
        select.appendChild(group);
    }
    modal.querySelector('.modal-close').onclick = closeModal;
    const form = modal.querySelector('form');
    const button = form.querySelector('button');
    const message = form.querySelector('.form-message');
    const preview = form.querySelector('#roll-preview');
    select.onchange = () => {
        preview.textContent = select.value ? select.selectedOptions[0].textContent
            : 'Use New roll if Tracker missed a change. A new untagged roll starts at 1,000 g.';
        button.textContent = select.value ? 'Use selected roll' : 'Register new roll';
        message.textContent = '';
    };
    select.onchange();
    form.onsubmit = async (event) => {
        event.preventDefault();
        if (button.disabled) return;
        button.disabled = select.disabled = true;
        message.textContent = '';
        const payload = { ...mount, expected_tray_uuid: currentId };
        if (select.value) payload.tray_uuid = select.value;
        try {
            const response = await fetch(route, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-API-Key': API_KEY },
                body: JSON.stringify(payload),
            });
            const result = await response.json();
            if (response.status === 409) {
                message.textContent = result.error || 'The mounted roll changed. Reopen this dialog.';
                await loadAll();
                return;
            }
            if (!response.ok) throw new Error(result.error || `HTTP ${response.status}`);
            await loadAll();
            if (overlay.classList.contains('open') && modal.contains(form)) await openDetail(result.tray_uuid);
        } catch (err) {
            message.textContent = err.message;
            button.disabled = select.disabled = false;
        }
    };
    overlay.classList.add('open');
    select.focus();
}

async function openDetail(trayUuid) {
    const overlay = document.getElementById('modal-overlay');
    overlay.classList.add('open');

    const modal = document.getElementById('modal-content');
    modal.innerHTML = '<p class="loading">Loading...</p>';
    const loading = modal.firstElementChild;

    try {
        const spool = await fetchJSON(`/api/spools/${trayUuid}`);
        if (modal.contains(loading)) renderModal(spool);
    } catch (err) {
        if (modal.contains(loading)) loading.textContent = 'Failed to load spool details.';
    }
}

function closeModal() {
    refreshUsageHistory = null;
    document.getElementById('modal-overlay').classList.remove('open');
}

function openExternalPrinterDetails(spool) {
    const modal = document.getElementById('modal-content');
    modal.innerHTML = `<button type="button" class="modal-close" aria-label="Close">&times;</button>
        <button type="button" class="change-spool-btn" id="modal-change-roll">Change roll</button>
        <div id="modal-spool-info" data-live-external="true"></div>
        <p class="field-hint">These are the settings reported by the printer for its external holder.</p>`;
    modal.querySelector('.modal-close').onclick = closeModal;
    document.getElementById('modal-overlay').classList.add('open');
    renderSpoolInfo(spool);
}

function refreshOpenSpool(spools) {
    const panel = document.querySelector('#modal-overlay.open #modal-spool-info');
    if (!panel) return;
    if (panel.dataset.liveExternal) {
        const spool = externalOnHolder(spools);
        if (spool) renderSpoolInfo({ ...spool, source: 'external', is_active: true });
        else {
            panel.textContent = 'External spool not reported';
            document.getElementById('modal-change-roll').hidden = true;
        }
        return;
    }
    const spool = spools.find(s => s.tray_uuid === panel.dataset.trayUuid);
    if (spool) {
        renderSpoolInfo(withPrinterSettings(spool));
        refreshUsageHistory?.(spool);
    } else {
        panel.textContent = 'Spool no longer in inventory.';
        document.getElementById('modal-change-roll').hidden = true;
    }
}

function positiveQuantity(value, unit) {
    return value > 0 ? quantity(value, unit) : 'Not reported';
}

function nozzleRange(spool) {
    const min = spool.nozzle_temp_min, max = spool.nozzle_temp_max;
    if (min > 0 && max > 0) return `${min}–${max}°C`;
    if (min > 0) return `Min ${min}°C`;
    if (max > 0) return `Max ${max}°C`;
    return 'Not reported';
}

function profileDetails(spool) {
    const calibration = spool.calibration_index;
    let calibrationLabel = 'Not reported';
    if (calibration === -1) calibrationLabel = 'Default';
    if (Number.isInteger(calibration) && calibration >= 0) calibrationLabel = `Index ${calibration}`;
    return [
        ['Printer preset', spool.filament_profile_name || spool.filament_name || spool.filament_profile_id || 'Not reported'],
        ['Preset ID', spool.filament_profile_id || 'Not reported'],
        ['Manufacturer', spoolBrand(spool)],
        ['Flow dynamics calibration', spool.calibration_profile_name || calibrationLabel],
        ['Filament name', spool.filament_name || 'Not reported'],
        ['Sub-brand', spool.sub_brand || 'Not reported'],
    ];
}

function detailGrid(details) {
    return `<div class="detail-grid">${details.map(([label, value]) =>
        `<div class="detail-item"><div class="detail-label">${escapeHtml(label)}</div><div class="detail-value">${label === 'Manufacturer' ? brandBadge(value) || 'Not reported' : escapeHtml(value)}</div></div>`
    ).join('')}</div>`;
}

function renderSpoolInfo(spool) {
    const panel = document.getElementById('modal-spool-info');
    const external = spool.source === 'external';
    const used = spool.estimated_used_grams ?? spool.external_estimated_grams;
    const location = external ? 'External spool holder' : `AMS ${(spool.last_ams_unit || 0) + 1}, Slot ${(spool.last_tray_slot || 0) + 1}`;
    const live = mismatchedExternal(spool) ? statusData.external_spool : null;
    const change = document.getElementById('modal-change-roll');
    change.hidden = !spool.is_active || !rollLocation(spool);
    change.onclick = () => {
        if (change.hidden || document.getElementById('modal-save-btn')?.disabled) return;
        if (change.dataset.edited && !confirm('Discard unsaved edits and choose another roll?')) return;
        openRollChange(spool);
    };
    const details = [
        ['Remaining', weightSummary(spool)],
        ...(used > 0
            ? [['Usage since last adjustment', estimatedUsage(used)]]
            : []),
        ['Status', spoolStatus(spool) + (spoolInUse(spool) ? ' · In Use' : '')],
        ...profileDetails(spool),
        ['Nozzle Temp', nozzleRange(spool)],
        ['Bed Temp', positiveQuantity(spool.bed_temp, '°C')],
        ['Diameter', positiveQuantity(spool.diameter, 'mm')],
        ['Drying Temp', positiveQuantity(spool.drying_temp, '°C')],
        ['Drying Time', positiveQuantity(spool.drying_time, 'h')],
        [spool.is_active ? 'Location' : 'Last location', location],
        ['First Seen', timestampLabel(spool.first_seen)],
        ['Last Seen', timestampLabel(spool.last_seen)],
    ];

    panel.innerHTML = `
        <div class="modal-header">
            <div id="modal-spool-icon"></div>
            <div>
                <div class="modal-title">${escapeHtml(spoolName(spool))}</div>
                <div class="modal-subtitle">${escapeHtml(spool.material_type || 'Material not reported')} &middot; ${colorLabel(spool.color_hex)}${!external && spool.is_rfid === 0 ? ' <span class="status-badge norfid">Non-RFID</span>' : ''}</div>
            </div>
        </div>

        ${live ? `<h3 class="ams-unit-label">External holder · Printer settings</h3>
            ${detailGrid([['Material', live.material_type || 'Not reported'], ['Color', colorLabel(live.color_hex)], ...profileDetails(live)])}
            <h3 class="ams-unit-label">Tracked roll</h3>` : ''}
        ${detailGrid(details)}`;
    panel.querySelector('#modal-spool-icon').appendChild(createSpoolIcon(spool.remain_percent, 64));
    const autoBrand = document.querySelector('#edit-manufacturer option[value=""]');
    if (autoBrand) {
        const automatic = printerBrand(spool);
        autoBrand.textContent = automatic ? `Automatic (${automatic})` : 'Automatic (unknown)';
        autoBrand.dataset.vendor = automatic;
        updateBrandPreview();
    }
    const autoMaterial = document.querySelector('#edit-material option[value=""]');
    if (autoMaterial) {
        autoMaterial.dataset.reported = spool.reported_material_type || '';
        autoMaterial.textContent = `Automatic (${spool.reported_material_type || 'unknown'})`;
        document.getElementById('printer-material').textContent = spool.reported_material_type || 'Not reported';
        updateMaterialPreview();
    }
    const hex = document.getElementById('edit-color-hex');
    if (hex) {
        const reported = colorLabel(spool.reported_color_hex);
        document.getElementById('printer-color').textContent = reported;
        hex.placeholder = reported.startsWith('#') ? reported.slice(0, 7) : 'Automatic';
        if (!hex.value) document.getElementById('edit-color').value = reported.startsWith('#') ? reported.slice(0, 7) : '#cccccc';
    }
    const capacity = document.getElementById('edit-capacity');
    if (capacity) {
        capacity.placeholder = quantity(spool.reported_spool_weight, 'g', 'Unknown');
        document.getElementById('printer-capacity').textContent = quantity(spool.reported_spool_weight, 'g');
        document.getElementById('edit-percent').placeholder = quantity(spool.reported_remain_percent, '%', 'Unknown');
        document.getElementById('printer-remaining').textContent = quantity(spool.reported_remain_percent, '%');
    }
}

function updateBrandPreview() {
    const select = document.getElementById('edit-manufacturer');
    const preview = document.getElementById('brand-preview');
    const name = select.value === 'Other' ? document.getElementById('edit-other-brand').value.trim()
        : select.value || select.options[0].dataset.vendor || '';
    if (preview.dataset.vendor === name) return;
    preview.dataset.vendor = name;
    preview.innerHTML = brandBadge(name);
}

function catalogKey(value) {
    return value.toLowerCase().normalize('NFD').replace(/[^\p{L}\p{N}+]/gu, '');
}

function setupCatalogEditor(kind, names, current) {
    const select = document.getElementById(kind === 'brand' ? 'edit-manufacturer' : 'edit-material');
    const filter = document.getElementById(kind + '-filter');
    const other = document.getElementById('edit-other-' + kind);
    const count = document.getElementById(kind + '-match-count');
    const group = select.querySelector('optgroup');
    const label = group.label;
    const options = names.map(name => {
        const aliases = kind === 'brand' && (BRAND_LOGOS.get(labelKey(name))?.aliases || BRAND_SEARCH_NAMES.get(name));
        return { name, keys: [name, ...(aliases || [])].map(catalogKey) };
    });
    function filterOptions() {
        const query = catalogKey(filter.value);
        const selected = select.value;
        const matches = options.filter(item => item.keys.some(key => key.includes(query)));
        const choices = matches.map(item => new Option(item.name, item.name));
        // Filtering should never change the saved selection on its own.
        if (selected && selected !== 'Other' && !matches.some(item => item.name === selected)) {
            choices.unshift(new Option(selected, selected));
        }
        group.replaceChildren(...choices);
        group.label = query ? `Matches (${matches.length})` : label;
        select.value = selected;
        count.textContent = query ? (matches.length ? matches.length + ' found' : 'No match · Choose Other') : '';
    }
    filterOptions();
    select.value = current || '';
    if (select.selectedIndex === -1) {
        select.value = 'Other';
        other.value = current;
    }
    if (kind === 'material' && current === 'Other') other.value = current;
    other.hidden = select.value !== 'Other';
    filter.addEventListener('input', filterOptions);
    if (kind === 'brand') other.addEventListener('input', updateBrandPreview);
    select.addEventListener('change', () => {
        other.hidden = select.value !== 'Other';
        if (filter.value) {
            filter.value = '';
            filterOptions();
        }
        if (kind === 'brand') updateBrandPreview();
        if (!other.hidden) other.focus();
    });
}

function combineMaterial(base, variant) {
    if (!base || !variant) return base;
    const code = /^(CF|GF|ESD|FR|HF)\d*$/i.test(variant);
    const suffix = code ? variant.toUpperCase()
        : FILAMENT_VARIANTS.find(name => name.toLowerCase() === variant.toLowerCase()) || variant;
    const key = labelKey(base);
    const detail = labelKey(suffix);
    if (key === detail || key.endsWith(' ' + detail) || (suffix === '+' && key.endsWith('+'))) return base;
    const separator = /^[-+]/.test(suffix) ? '' : code ? '-' : ' ';
    return base + separator + suffix;
}

function updateMaterialPreview() {
    const select = document.getElementById('edit-material');
    const variant = document.getElementById('edit-material-variant');
    const base = select.value === 'Other' ? document.getElementById('edit-other-material').value.trim()
        : select.value || select.options[0].dataset.reported;
    const suffix = variant.value.trim();
    const material = combineMaterial(base, suffix);
    variant.setCustomValidity(suffix && !base ? 'Choose a filament type first.'
        : material?.length > 80 ? 'Keep the full filament type within 80 characters.' : '');
    document.getElementById('material-preview').textContent = suffix && material ? material : '';
    return select.value || suffix ? material : null;
}

function setupMaterialEditor(current) {
    const variant = document.getElementById('edit-material-variant');
    document.getElementById('material-variants').replaceChildren(...FILAMENT_VARIANTS.map(name => new Option(name, name)));
    // Split only combinations that round-trip exactly. A custom name may contain spaces or dashes.
    if (current && !FILAMENT_BASES.includes(current)) {
        for (const base of FILAMENT_BASES) {
            if (!current.startsWith(base)) continue;
            const suffix = current.slice(base.length).replace(/^[ -]/, '');
            if (!FILAMENT_VARIANTS.includes(suffix) || combineMaterial(base, suffix) !== current) continue;
            current = base;
            variant.value = suffix;
            break;
        }
    }
    setupCatalogEditor('material', FILAMENT_MATERIALS, current);
    document.getElementById('edit-material').addEventListener('change', () => {
        variant.value = '';
        updateMaterialPreview();
    });
    variant.addEventListener('input', updateMaterialPreview);
    document.getElementById('edit-other-material').addEventListener('input', updateMaterialPreview);
}

function setupColorEditor(spool) {
    const picker = document.getElementById('edit-color');
    const hex = document.getElementById('edit-color-hex');
    const reset = document.getElementById('use-printer-color');
    if (spool.manual_color_hex) hex.value = '#' + spool.manual_color_hex;
    function syncPicker() {
        const value = hex.value || hex.placeholder;
        if (/^#?[0-9a-f]{6}$/i.test(value)) picker.value = '#' + value.slice(-6);
        else if (!hex.value) picker.value = '#cccccc';
        reset.disabled = !hex.value;
    }
    picker.addEventListener('input', () => {
        hex.value = picker.value.toUpperCase();
        reset.disabled = false;
    });
    hex.addEventListener('input', syncPicker);
    reset.addEventListener('click', () => {
        hex.value = '';
        syncPicker();
    });
    syncPicker();
}

function renderModal(spool) {
    const modal = document.getElementById('modal-content');
    const external = spool.source === 'external';
    const untagged = spool.is_rfid === 0;
    const events = external ? (spool.events || []) : [];
    modal.innerHTML = `
        <button class="modal-close" aria-label="Close" id="modal-close-btn">&times;</button>
        <button type="button" class="change-spool-btn" id="modal-change-roll" hidden>Change roll</button>
        <div id="modal-spool-info" data-tray-uuid="${escapeHtml(spool.tray_uuid)}"></div>

        <div class="editable-field">
            <label for="edit-name">Custom Name</label>
            <input type="text" id="edit-name" value="${escapeHtml(spool.custom_name || '')}" placeholder="Give this spool a name...">
        </div>
        <div class="editable-field">
            <div class="brand-heading">
                <label for="edit-manufacturer">Spool brand</label>
                <span id="brand-preview" aria-hidden="true"></span>
            </div>
            <div class="brand-controls">
                <input type="search" id="brand-filter" aria-label="Filter brands" placeholder="Filter brands" autocomplete="off">
                <select id="edit-manufacturer">
                    <option value="">Automatic</option>
                    <option value="Other">Other</option>
                    <optgroup label="Brands"></optgroup>
                </select>
            </div>
            <span class="field-hint" id="brand-match-count" role="status"></span>
            <input type="text" id="edit-other-brand" aria-label="Other brand name" maxlength="80" placeholder="Brand name (optional)" hidden>
        </div>
        <div class="editable-field">
            <label for="edit-material">Filament type</label>
            <div class="brand-controls">
                <input type="search" id="material-filter" aria-label="Filter filament types" placeholder="Filter types" autocomplete="off">
                <select id="edit-material">
                    <option value="">Automatic</option>
                    <option value="Other">Other</option>
                    <optgroup label="Filament types"></optgroup>
                </select>
            </div>
            <span class="field-hint" id="material-match-count" role="status"></span>
            <input type="text" id="edit-other-material" aria-label="Other filament type" maxlength="80"
                   placeholder="Enter filament type" required pattern=".*\\S.*" hidden>
            <div class="variant-controls">
                <label for="edit-material-variant">Variant (optional)</label>
                <input type="text" id="edit-material-variant" list="material-variants" maxlength="80"
                       placeholder="Silk, CF, High Speed…" autocomplete="off">
                <datalist id="material-variants"></datalist>
            </div>
            <span class="field-hint" id="material-preview" role="status"></span>
            <span class="field-hint">Printer material · <span id="printer-material"></span>. Changes apply in Tracker only.</span>
        </div>
        <div class="editable-field">
            <label for="edit-color-hex">Filament color</label>
            <div class="color-controls">
                <input type="color" id="edit-color" aria-label="Pick filament color">
                <input type="text" id="edit-color-hex" pattern="#?[a-fA-F0-9]{6}" title="Enter a color like #FF8800" autocomplete="off" spellcheck="false">
                <button type="button" id="use-printer-color">Use printer color</button>
            </div>
            <span class="field-hint">Printer color: <span id="printer-color"></span>. Changes apply in Tracker only.</span>
        </div>
        <div class="editable-field">
            <label for="edit-capacity">Full filament weight (g)</label>
            <input type="number" id="edit-capacity" min="1" step="1" value="${escapeHtml(spool.manual_spool_weight ?? '')}">
            <span class="field-hint">Printer capacity: <span id="printer-capacity"></span>.
                ${spool.is_rfid === 0 ? 'New untagged rolls start at 1,000 g and 100%. For a smaller roll, enter its full filament weight here.' : 'Leave blank to use the printer value.'}</span>
        </div>
        ${untagged ? `<div class="editable-field">
            <label for="edit-grams">Weighed remaining filament (g)</label>
            <input type="number" id="edit-grams" min="0" step="1" placeholder="Unknown" value="${escapeHtml(spool.manual_remaining_grams ?? '')}">
            <span class="field-hint">Enter the filament weight without the empty spool. Future prints count down from this weight. Clear it to use a percentage.</span>
        </div>` : ''}
        <div class="editable-field">
            <label for="edit-percent">${external || untagged ? 'Remaining filament at last adjustment (%)' : 'Remaining filament (%)'}</label>
            <input type="number" id="edit-percent" min="0" max="100" step="1" value="${escapeHtml(spool.manual_remain_percent ?? '')}">
            <span class="field-hint">Printer remaining: <span id="printer-remaining"></span>.
                ${external || untagged ? 'With a known full weight, the current percentage can serve as a starting point for print estimates.' : 'Leave blank to follow the printer.'}</span>
        </div>
        <div class="editable-field">
            <label for="edit-offset">Weight Offset (grams)</label>
            <input type="number" id="edit-offset" value="${escapeHtml(spool.weight_offset ?? 0)}" step="1" placeholder="0">
            <span class="field-hint">Added to the calculated remaining weight.</span>
        </div>
        <div class="editable-field">
            <label for="edit-notes">Notes</label>
            <textarea id="edit-notes" placeholder="Add notes...">${escapeHtml(spool.notes || '')}</textarea>
        </div>
        <div class="modal-actions">
            <button class="save-btn" id="modal-save-btn">Save Changes</button>
            <button class="delete-btn" id="modal-delete-btn">Delete Spool</button>
            <span class="form-message" id="spool-edit-message" role="status"></span>
        </div>

        <section class="chart-section">
            <h3>Usage History</h3>
            <div class="chart-container" id="usage-chart"></div>
            <div id="usage-feedback" role="status" aria-atomic="true"></div>
            <div class="history-scroll">
                <table class="usage-table" aria-label="Usage history">
                    <thead><tr><th>Date and time</th><th>Event</th><th>Remaining</th><th>Print job</th></tr></thead>
                    <tbody id="usage-rows"></tbody>
                </table>
            </div>
            <div id="history-paging" class="history-paging" hidden>
                <button type="button" id="history-previous">Newer</button>
                <span id="history-page"></span>
                <button type="button" id="history-next">Older</button>
            </div>
        </section>
        ${external ? `<div class="chart-section">
            <h3>Mount history</h3>
            ${events.length ? `<ul class="mount-events">${events.map(event => `<li><span>${event.event_type === 'mounted' ? 'Mounted' : 'Removed'}</span> <time>${escapeHtml(timestampLabel(event.timestamp))}</time></li>`).join('')}</ul>`
                : '<p class="no-usage-note">No mounts recorded yet.</p>'}
        </div>` : ''}
    `;

    // Attach event listeners (inline onclick is blocked by CSP)
    document.getElementById('modal-close-btn').addEventListener('click', closeModal);
    document.getElementById('modal-save-btn').addEventListener('click', () => saveSpool(spool));
    const changeRoll = document.getElementById('modal-change-roll');
    const markEdited = () => { changeRoll.dataset.edited = 'true'; };
    document.getElementById('use-printer-color').addEventListener('click', markEdited);
    for (const field of modal.querySelectorAll('.editable-field :is(input:not([type="search"]), select, textarea)')) {
        field.addEventListener('input', markEdited);
    }
    if (external || untagged) {
        const percent = document.getElementById('edit-percent');
        percent.addEventListener('input', () => { percent.dataset.edited = 'true'; });
        if (untagged) {
            const grams = document.getElementById('edit-grams');
            const offset = document.getElementById('edit-offset');
            const updateWeightInputs = () => {
                percent.disabled = offset.disabled = grams.value !== '';
            };
            updateWeightInputs();
            grams.addEventListener('input', () => {
                grams.dataset.edited = 'true';
                updateWeightInputs();
            });
        }
    }
    document.getElementById('modal-delete-btn').addEventListener('click', () => deleteSpool(spool.tray_uuid));

    const brands = Array.from(document.getElementById('brand-options').content.children, option => option.value);
    setupCatalogEditor('brand', brands, spool.manual_manufacturer);
    setupMaterialEditor(spool.manual_material_type);
    setupColorEditor(spool);
    renderSpoolInfo(withPrinterSettings(spool));
    renderUsageHistory(spool);
}

async function deleteSpool(trayUuid) {
    if (!confirm('Are you sure you want to delete this spool? This will remove all its history.')) return;
    const message = document.getElementById('spool-edit-message');
    try {
        const res = await fetch(`/api/spools/${trayUuid}`, { method: 'DELETE', headers: { 'X-API-Key': API_KEY } });
        if (!res.ok) throw new Error((await res.json()).error || `HTTP ${res.status}`);
        closeModal();
        loadAll();
    } catch (err) {
        message.textContent = err.message;
    }
}

async function saveSpool(spool) {
    const trayUuid = spool.tray_uuid;
    const message = document.getElementById('spool-edit-message');
    const saveButton = document.getElementById('modal-save-btn');
    if (saveButton.disabled) return;
    const payload = {};
    const name = document.getElementById('edit-name').value;
    const brand = document.getElementById('edit-manufacturer').value;
    const selectedBrand = brand === 'Other' ? document.getElementById('edit-other-brand').value.trim() || 'Other' : brand || null;
    if (document.getElementById('edit-material').value === 'Other'
        && !document.getElementById('edit-other-material').reportValidity()) return;
    const material = updateMaterialPreview();
    if (!document.getElementById('edit-material-variant').reportValidity()) return;
    const hex = document.getElementById('edit-color-hex');
    if (!hex.reportValidity()) return;
    const color = hex.value.replace(/^#/, '').toUpperCase() || null;
    const notes = document.getElementById('edit-notes').value;
    if (name !== (spool.custom_name || '')) payload.custom_name = name;
    if (selectedBrand !== (spool.manual_manufacturer ?? null)) payload.manual_manufacturer = selectedBrand;
    if (material !== (spool.manual_material_type ?? null)) payload.manual_material_type = material;
    if (color !== (spool.manual_color_hex ?? null)) payload.manual_color_hex = color;
    if (notes !== (spool.notes || '')) payload.notes = notes;
    for (const [id, key, previous, empty] of [
        ['edit-capacity', 'spool_weight', spool.manual_spool_weight ?? null, null],
        ['edit-grams', 'remaining_grams', spool.manual_remaining_grams ?? null, null],
        ['edit-percent', 'remain_percent', spool.manual_remain_percent ?? null, null],
        ['edit-offset', 'weight_offset', spool.weight_offset ?? 0, 0],
    ]) {
        const field = document.getElementById(id);
        if (!field || field.disabled) continue;
        if (!field.reportValidity()) return;
        const value = field.value === '' ? empty : Number(field.value);
        if (value !== previous || field.dataset.edited === 'true') payload[key] = value;
    }
    if (!Object.keys(payload).length) {
        message.textContent = 'No changes';
        return;
    }

    saveButton.disabled = true;
    message.textContent = '';
    try {
        const res = await fetch(`/api/spools/${trayUuid}`, {
            method: 'PATCH',
            headers: { 'Content-Type': 'application/json', 'X-API-Key': API_KEY },
            body: JSON.stringify(payload),
        });
        if (!res.ok) throw new Error((await res.json()).error || `HTTP ${res.status}`);
        message.textContent = 'Saved';
        await loadAll();
        if (detailOpen()) {
            const updated = await fetchJSON(`/api/spools/${trayUuid}`);
            if (detailOpen()) {
                renderModal(updated);
                document.getElementById('spool-edit-message').textContent = 'Saved';
            }
        }
    } catch (err) {
        message.textContent = err.message;
    } finally {
        saveButton.disabled = false;
    }

    function detailOpen() {
        return document.getElementById('modal-overlay').classList.contains('open')
            && document.getElementById('modal-save-btn') === saveButton;
    }
}

function usageJobName(row, fallback) {
    // The printer supplied no title for this attempt.
    if (row.usage_kind === 'repeat' && row.inferred_from_roll) return 'Name unavailable';
    return row.job_name || fallback;
}

function printUsageEvent(row) {
    const terminal = { FAILED: 'Failed', CANCELED: 'Canceled', CANCELLED: 'Canceled', FINISH: 'Finished' };
    const state = row.open ? 'In progress' : terminal[row.terminal_state] ||
        (['partial', 'repeat'].includes(row.usage_kind) ? 'Interrupted' : 'Feed used');
    const progress = row.terminal_state !== 'FINISH' && Number.isFinite(row.progress) ? ' · ' + row.progress + '%' : '';
    const lines = [state + progress];
    if (Number.isFinite(row.estimated_grams)) {
        const inferred = row.usage_kind === 'repeat' && row.inferred_from_roll;
        const kind = inferred ? 'Estimated from previous print'
            : row.usage_kind === 'repeat' ? 'Reprint estimate'
            : row.usage_kind === 'manual' ? 'Corrected'
            : row.usage_kind === 'partial' ? 'Partial estimate' : 'Print estimate';
        lines.push(kind + ' · ' + row.estimated_grams + ' g');
        if (row.usage_kind === 'repeat' && Number.isFinite(row.plan_grams)) {
            lines.push('Plan · ' + row.plan_grams + ' g');
        }
        if (inferred) lines.push('Same AMS slot and roll');
    }
    if (!row.open && !row.estimate_debited) {
        const pending = {
            cloud: 'Waiting for a matching cloud print',
            gap: row.can_confirm_roll ? 'Connection gap · check the roll' : 'Connection gap · roll unknown',
            multiple: 'Multiple feeds · usage per roll unknown',
            progress: 'No reliable progress reading',
        };
        if (row.repeat_plan) {
            lines.push('Possible reprint · ' + row.repeat_plan.grams + ' g plan');
            lines.push(row.repeat_plan.title + ' · ' + row.repeat_plan.used_grams + ' g if confirmed');
        } else {
            lines.push(Object.hasOwn(pending, row.usage_pending) ? pending[row.usage_pending] : 'History only');
        }
    }
    if (row.roll_confirmed && !row.can_confirm_roll && !row.estimate_debited) lines.push('Roll confirmed');
    return lines.map(text => '<span>' + escapeHtml(text) + '</span>').join('');
}

function usageActionLabel(row) {
    if (row.open || !row.can_adjust) return '';
    return Number.isFinite(row.estimated_grams) ? 'Edit usage' : 'Set usage';
}

function usagePreview(row, grams) {
    const previous = row.estimate_debited ? row.estimated_grams : 0;
    const difference = Math.round((grams - previous) * 1000) / 1000;
    if (!difference) return 'Remaining weight will stay the same.';
    return 'Remaining weight will ' + (difference > 0 ? 'decrease' : 'increase') + ' by ' + Math.abs(difference) + ' g.';
}

async function postPrintUsage(trayUuid, row, grams, confirmation = row.open ? 'roll' : '') {
    const payload = { timestamp: row.timestamp };
    let path = `/api/spools/${encodeURIComponent(trayUuid)}/print-usage/${row.job_id}`;
    if (confirmation === 'plan') {
        path += '/confirm-plan';
        payload.plan_started_at = row.repeat_plan.started_at;
        payload.plan_grams = row.repeat_plan.grams;
    } else if (confirmation === 'roll') {
        path += '/confirm-roll';
    } else {
        payload.grams = grams;
        payload.expected_grams = row.estimated_grams ?? null;
    }
    const res = await fetch(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-API-Key': API_KEY },
        body: JSON.stringify(payload),
    });
    const result = await res.json();
    if (!res.ok || !result.ok) throw new Error(result.error || `HTTP ${res.status}`);
}

function renderUsageHistory(spool, focusJob = null, currentPage = 0) {
    const readings = spool.history || [];
    const rows = [
        ...readings,
        // Keep repeated prints and corrections at their original feed timestamps.
        ...(spool.print_usage || []).map(r => ({ ...r, print: true })),
    ].sort((a, b) => b.timestamp.localeCompare(a.timestamp));
    drawUsageChart(readings);

    const pageSize = 20;
    const lastPage = Math.max(0, Math.ceil(rows.length / pageSize) - 1);
    let page = Math.min(currentPage, lastPage);
    if (focusJob !== null) page = Math.max(0, Math.floor(rows.findIndex(row => row.job_id === focusJob) / pageSize));
    const body = document.getElementById('usage-rows');
    const feedback = document.getElementById('usage-feedback');
    const save = document.getElementById('modal-save-btn');
    const remove = document.getElementById('modal-delete-btn');
    const previous = document.getElementById('history-previous');
    const next = document.getElementById('history-next');
    const stillOpen = () => body.isConnected && document.getElementById('modal-overlay').classList.contains('open');
    // A job can finish and receive its estimate while this dialog is open.
    // An unconfirmed plan can arrive without changing the balance.
    const waiting = rows.some(row => row.usage_pending === 'cloud');
    const revision = s => JSON.stringify([s.estimated_used_grams, s.remaining_grams, s.baseline_at, s.is_active,
        statusData.gcode_state, statusData.progress, trayNow, syncStatus.state,
        waiting ? Math.floor(Date.now() / 30000) : null]);
    const openedAt = revision(spool);
    let loading = false;
    refreshUsageHistory = async function reload(current) {
        if (loading || save.disabled || syncStatus.state === 'offline' || revision(current) === openedAt) return;
        loading = true;
        try {
            const updated = await fetchJSON('/api/spools/' + encodeURIComponent(spool.tray_uuid));
            if (stillOpen() && refreshUsageHistory === reload && !save.disabled) renderUsageHistory(updated, null, page);
        } catch (err) {
            console.error('Could not refresh print usage:', err);
        } finally {
            loading = false;
        }
    };
    previous.onclick = () => { if (page > 0) { page--; showPage(); } };
    next.onclick = () => { if (page < lastPage) { page++; showPage(); } };
    document.getElementById('history-paging').hidden = lastPage === 0;
    function showPage() {
        const visible = rows.slice(page * pageSize, (page + 1) * pageSize);
        body.innerHTML = visible.length ? visible.map((r, index) => {
            const action = usageActionLabel(r);
            const offerPlan = !r.open && r.can_adjust && r.estimated_grams == null && r.repeat_plan?.started_at
                && Number.isFinite(r.repeat_plan.grams) && Number.isFinite(r.repeat_plan.used_grams)
                && Number.isFinite(r.progress) && r.progress > 0 && r.progress < 100;
            const job = r.job_id != null ? '#' + r.job_id : '';
            const amount = [quantity(r.remaining_grams, ' g', ''), quantity(r.remain_percent, '%', '')].filter(Boolean);
            return `<tr><td>${escapeHtml(timestampLabel(r.timestamp))}</td>
                <td>${r.print ? printUsageEvent(r) : 'Reading'}
                    ${r.can_confirm_roll ? `<button type="button" data-index="${index}" data-confirm="roll" aria-label="Confirm same roll for print ${escapeHtml(job)}">Confirm same roll</button>` : ''}
                    ${offerPlan ? `<button type="button" data-index="${index}" data-confirm="plan" aria-label="Use previous plan for print ${escapeHtml(job)}">Use previous plan</button>` : ''}
                    ${action ? `<button type="button" data-index="${index}" aria-label="${action} for print ${escapeHtml(job)}">${action}</button>` : ''}
                </td>
                <td class="${amount.length ? 'usage-remaining' : 'usage-unknown'}">${amount.join('<br>') || '—'}</td>
                <td>${job ? `<span>${escapeHtml(job)}</span>` : ''}${escapeHtml(usageJobName(r, '—'))}</td></tr>`;
        }).join('') : '<tr><td colspan="4">No usage recorded yet.</td></tr>';
        for (const button of body.querySelectorAll('button')) {
            const row = visible[button.dataset.index];
            button.onclick = () => {
                if (save.disabled) return;
                feedback.textContent = '';
                if (button.dataset.confirm) submit(row, button);
                else edit(row, button);
            };
        }
        document.getElementById('history-page').textContent = `${page + 1} / ${lastPage + 1}`;
        lock(false);
    }

    function lock(locked) {
        previous.disabled = locked || page === 0;
        next.disabled = locked || page === lastPage;
        save.disabled = remove.disabled = locked;
        for (const button of body.querySelectorAll('button[data-index]')) button.disabled = locked;
    }

    function edit(row, button) {
        lock(true);
        const editor = document.createElement('tr');
        editor.innerHTML = `<td colspan="4"><form class="usage-editor">
            <label for="usage-grams">Total used from this roll for print #${escapeHtml(row.job_id)} (g)</label>
            <div><input id="usage-grams" type="number" inputmode="decimal" required min="0" max="100000"
                        step="0.001" aria-describedby="usage-hint usage-preview">
                <button type="submit">Save usage</button><button type="button">Cancel</button></div>
            <span id="usage-hint">This total replaces any previous usage for this print.</span>
            <span id="usage-preview" role="status"></span>
            <span class="usage-result" role="status"></span>
        </form></td>`;
        button.closest('tr').after(editor);
        const form = editor.querySelector('form');
        const input = form.querySelector('input');
        const cancel = form.querySelector('button[type=button]');
        input.value = row.estimated_grams ?? '';
        input.oninput = () => {
            const latest = spoolsData.find(s => s.tray_uuid === spool.tray_uuid) || spool;
            const prior = row.estimate_debited ? row.estimated_grams : 0;
            if (Number.isFinite(latest.remaining_grams)) {
                input.max = Math.min(100000, (Math.round(prior * 1000) + latest.remaining_grams * 1000) / 1000);
            }
            form.querySelector('#usage-preview').textContent = input.validity.valid ? usagePreview(row, input.valueAsNumber) : '';
            form.querySelector('.usage-result').textContent = '';
        };
        input.oninput();
        cancel.onclick = () => {
            editor.remove();
            lock(false);
            button.focus();
        };
        form.onkeydown = event => {
            if (event.key === 'Escape') { event.stopPropagation(); cancel.click(); }
        };
        form.onsubmit = event => {
            event.preventDefault();
            if (!input.disabled && form.reportValidity()) submit(row, button, form);
        };
        input.focus();
        input.select();
    }

    async function submit(row, button, form) {
        const confirmation = button.dataset.confirm;
        const plan = confirmation === 'plan' ? row.repeat_plan : null;
        const grams = plan ? plan.used_grams : form?.querySelector('input').valueAsNumber;
        let prompt;
        if (plan) {
            prompt = `Was this a reprint of “${plan.title || 'Untitled'}” (${timestampLabel(plan.started_at)})?\n`
                + `Previous plan · ${plan.grams} g × ${row.progress}% = ${grams} g estimated.\n`
                + usagePreview(row, grams);
        } else if (confirmation === 'roll') {
            prompt = 'Only confirm if the same roll stayed in this slot throughout the connection gap. This allows the print estimate to count toward remaining weight.';
        } else {
            prompt = `Set total usage from this roll to ${grams} g? ${usagePreview(row, grams)}`;
        }
        if (!confirm(`Print #${row.job_id} · ${usageJobName(row, 'Untitled')} · ${timestampLabel(row.timestamp)}\n\n${prompt}`)) return;
        const message = form ? form.querySelector('.usage-result') : feedback;
        lock(true);
        if (form) for (const field of form.elements) field.disabled = true;
        message.textContent = 'Saving…';
        let saved = false;
        try {
            await postPrintUsage(spool.tray_uuid, row, grams, confirmation);
            saved = true;
            await loadAll();
            if (!stillOpen()) return;
            const updated = await fetchJSON('/api/spools/' + encodeURIComponent(spool.tray_uuid));
            if (!stillOpen()) return;
            // Rebuild only the history and read-only details. Keep any pending spool edits.
            renderSpoolInfo(withPrinterSettings(updated));
            renderUsageHistory(updated, row.job_id);
            feedback.textContent = confirmation === 'roll' ? 'Roll confirmed for print #' + row.job_id + '.'
                : `Saved ${grams} g for print #${row.job_id}.`;
        } catch (err) {
            if (!stillOpen()) return;
            if (saved) {
                form?.closest('tr').remove();
                lock(false);
                button.disabled = true;
                feedback.textContent = 'Saved. Reopen the spool to reload its history.';
            } else {
                message.textContent = err.message;
                if (form) for (const field of form.elements) field.disabled = false;
                else lock(false);
            }
        }
    }
    showPage();
}

function drawUsageChart(readings) {
    const container = document.getElementById('usage-chart');
    const useGrams = readings.some(r => Number.isFinite(r.remaining_grams) && !Number.isFinite(r.remain_percent));
    const field = useGrams ? 'remaining_grams' : 'remain_percent';
    const unit = useGrams ? ' g' : '%';
    const samples = readings
        .filter(r => Number.isFinite(r[field]))
        .map(r => ({ time: utcDate(r.timestamp).getTime(), value: r[field] }))
        .filter(s => Number.isFinite(s.time))
        .sort((a, b) => a.time - b.time);
    if (!samples.length) {
        container.textContent = 'No remaining-filament readings yet.';
        return;
    }

    const first = samples[0].time, last = samples[samples.length - 1].time;
    const left = useGrams ? 57 : 42, right = 414, top = 12, bottom = 130;
    const tickStep = useGrams ? Math.max(1, Math.ceil(samples.reduce((max, s) => Math.max(max, s.value), 0) / 4)) : 25;
    const points = samples.map(s => ({
        x: first === last ? (left + right) / 2 : left + (s.time - first) / (last - first) * (right - left),
        y: bottom - s.value / (4 * tickStep) * (bottom - top),
    }));
    const tickLabel = time => new Date(time).toLocaleString(undefined, {
        month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
    });
    const ticks = [0, 1, 2, 3, 4].map(i => {
        const y = bottom - i / 4 * (bottom - top);
        return `<line x1="${left}" y1="${y}" x2="${right}" y2="${y}"/>
                <text x="${left - 5}" y="${y + 4}" text-anchor="end">${i * tickStep}${unit}</text>`;
    }).join('');
    const dates = first === last ? `<text x="${(left + right) / 2}" y="154" text-anchor="middle">${escapeHtml(tickLabel(first))}</text>`
        : `<text x="${left}" y="154">${escapeHtml(tickLabel(first))}</text><text x="${right}" y="154" text-anchor="end">${escapeHtml(tickLabel(last))}</text>`;
    const markers = points.map((p, i) => `<circle cx="${p.x}" cy="${p.y}" r="3"><title>${escapeHtml(new Date(samples[i].time).toLocaleString())} · ${samples[i].value}${unit}</title></circle>`).join('');
    container.innerHTML = `<svg viewBox="0 0 426 164" role="img" aria-label="Remaining filament ${useGrams ? 'weight' : 'percentage'} over time">
        ${ticks}${dates}
        <polyline points="${points.map(p => `${p.x},${p.y}`).join(' ')}"/>${markers}
    </svg>`;
}

// ---- Init ----

document.addEventListener('DOMContentLoaded', () => {
    loadAll();
    setInterval(() => { if (!sendingResync && !polling) loadAll(); }, POLL_INTERVAL);
    setInterval(updateSyncControls, 1000);
    document.getElementById('resync').addEventListener('click', requestResync);

    // Sort control
    document.getElementById('sort-select').addEventListener('change', (e) => {
        currentSort = e.target.value;
        renderInventory(spoolsData);
    });

    // Threshold save
    document.getElementById('threshold-save').addEventListener('click', saveThreshold);
    document.getElementById('threshold-input').addEventListener('keydown', (e) => {
        if (e.key === 'Enter') saveThreshold();
    });

    // Close modal on overlay click
    document.getElementById('modal-overlay').addEventListener('click', (e) => {
        if (e.target === e.currentTarget) closeModal();
    });

    // Close modal on Escape key
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') closeModal();
    });
});
