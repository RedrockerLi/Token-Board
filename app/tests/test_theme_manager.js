'use strict';

// Warm-paper palette, OKLCH chart color extension, and styled confirm dialog tests:
// 1. CSS stays strictly single-theme light warm-paper terracotta (no extra data-theme blocks).
// 2. generateChartColor(0..25) produces valid unique #rrggbb colors with airy lightness.
// 3. showConfirm() resolves via the DOM modal when present and falls back cleanly otherwise.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const staticJs = (name) => fs.readFileSync(
    path.join(__dirname, '..', '..', 'static', 'js', name), 'utf8');
const css = fs.readFileSync(
    path.join(__dirname, '..', '..', 'static', 'css', 'dashboard.css'), 'utf8');

// ── 1. CSS stays single-theme warm-paper light ──────────────────────────

assert.ok(css.includes('color-scheme: light;'), 'dashboard.css must stay light-only');
assert.ok(!css.includes('color-scheme: dark'), 'dashboard.css must not enable dark mode');
for (const removed of ['slate', 'forest', 'indigo', 'amber']) {
    assert.ok(!css.includes(`html[data-theme="${removed}"]`), `Theme ${removed} must be removed`);
}
assert.ok(!css.includes('.theme-picker'), 'Theme picker styles must be removed');

// ── 2. generateChartColor() & getChartTheme() ───────────────────────────

const context = {
    console,
    Math,
    String,
    Number,
    Array,
    Object,
    Set,
    Promise,
    setTimeout,
    document: {
        readyState: 'complete',
        querySelectorAll: () => [],
        getElementById: () => null,
        addEventListener: () => {},
    },
    window: {
        addEventListener: () => {},
    },
};
vm.createContext(context);
vm.runInContext(staticJs('utils.js'), context, { filename: 'utils.js' });
vm.runInContext(staticJs('charts.js'), context, { filename: 'charts.js' });

const theme = context.getChartTheme();
assert.strictEqual(theme.palette.length, 10, 'Curated palette should contain 10 luminous colors');

const hexRe = /^#[0-9a-f]{6}$/i;
const seen = new Set();
for (let rank = 0; rank < 26; rank++) {
    const color = context.generateChartColor(rank);
    assert.ok(hexRe.test(color), `Invalid hex ${color} at rank ${rank}`);
    assert.ok(!seen.has(color), `Duplicate color ${color} at rank ${rank}`);
    seen.add(color);
}
assert.strictEqual(context.generateChartColor(0), theme.palette[0]);

// ── 3. showConfirm() headless fallback + DOM modal flow ─────────────────

async function testConfirm() {
    let receivedMsg = null;
    context.confirm = (msg) => { receivedMsg = msg; return false; };
    assert.strictEqual(await context.showConfirm('Delete item?', { danger: true }), false);
    assert.strictEqual(receivedMsg, 'Delete item?');

    context.confirm = () => true;
    assert.strictEqual(await context.showConfirm('Proceed?'), true);

    const makeBtn = () => {
        const listeners = {};
        return {
            textContent: '',
            className: '',
            focus() {},
            addEventListener(type, fn) { listeners[type] = fn; },
            removeEventListener(type, fn) { if (listeners[type] === fn) delete listeners[type]; },
            click() { if (listeners.click) listeners.click({ target: this }); },
        };
    };
    const modal = {
        style: { display: 'none' },
        attrs: {},
        listeners: {},
        setAttribute(k, v) { this.attrs[k] = v; },
        addEventListener(type, fn) { this.listeners[type] = fn; },
        removeEventListener(type, fn) { if (this.listeners[type] === fn) delete this.listeners[type]; },
    };
    const titleEl = { textContent: '' };
    const msgEl = { textContent: '' };
    const okBtn = makeBtn();
    const cancelBtn = makeBtn();
    const closeBtn = makeBtn();
    const byId = {
        confirmModal: modal,
        confirmModalTitle: titleEl,
        confirmModalMessage: msgEl,
        confirmModalOk: okBtn,
        confirmModalCancel: cancelBtn,
        confirmModalClose: closeBtn,
    };
    context.document.getElementById = (id) => byId[id] || null;
    context.document.removeEventListener = () => {};

    const okPromise = context.showConfirm('确认删除吗？', { danger: true });
    assert.strictEqual(titleEl.textContent, '确认删除');
    assert.strictEqual(msgEl.textContent, '确认删除吗？');
    assert.strictEqual(okBtn.className, 'btn btn--danger-solid');
    okBtn.click();
    assert.strictEqual(await okPromise, true);
    assert.strictEqual(modal.style.display, 'none');

    const cancelPromise = context.showConfirm('确认复制？', { title: '复制账户', confirmText: '复制' });
    assert.strictEqual(titleEl.textContent, '复制账户');
    assert.strictEqual(okBtn.className, 'btn btn--primary');
    cancelBtn.click();
    assert.strictEqual(await cancelPromise, false);

    console.log('chart palette and confirm modal ok');
}

testConfirm().catch((err) => {
    console.error(err);
    process.exit(1);
});
