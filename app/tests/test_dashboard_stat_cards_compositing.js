'use strict';

// Regression test for dashboard stat-card compositing stability:
// 1. .stat-card and .chart-card must not create per-card backdrop-filter GPU layers.
// 2. .page-container entrance animation must not retain a permanent transform (backwards, not both/forwards).
// 3. installStatsGridLayout() must ignore unrelated DOM mutations and skip redundant --stats-columns writes.

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const cssPath = path.join(__dirname, '..', '..', 'static', 'css', 'dashboard.css');
const utilsPath = path.join(__dirname, '..', '..', 'static', 'js', 'utils.js');
const css = fs.readFileSync(cssPath, 'utf8');
const utilsJs = fs.readFileSync(utilsPath, 'utf8');

function extractTopLevelRuleBody(source, selector) {
    // Strip block comments first so selectors/braces in comments do not confuse parsing.
    const stripped = source.replace(/\/\*[\s\S]*?\*\//g, '');
    let depth = 0;
    let i = 0;
    while (i < stripped.length) {
        const ch = stripped[i];
        if (ch === '{') {
            if (depth === 0) {
                const headerStart = Math.max(
                    stripped.lastIndexOf('}', i - 1),
                    stripped.lastIndexOf(';', i - 1)
                ) + 1;
                const header = stripped.slice(headerStart, i).trim();
                const selectors = header.split(',').map((s) => s.trim());
                let end = i + 1;
                let innerDepth = 1;
                while (end < stripped.length && innerDepth > 0) {
                    if (stripped[end] === '{') innerDepth++;
                    else if (stripped[end] === '}') innerDepth--;
                    end++;
                }
                if (selectors.includes(selector)) {
                    return stripped.slice(i + 1, end - 1);
                }
                i = end;
                continue;
            }
            depth++;
        } else if (ch === '}') {
            depth = Math.max(0, depth - 1);
        }
        i++;
    }
    return null;
}

// ── 1. CSS assertions ──

const statCardBody = extractTopLevelRuleBody(css, '.stat-card');
assert.ok(statCardBody !== null, 'Top-level .stat-card rule must exist');
assert.ok(!/backdrop-filter\s*:/i.test(statCardBody),
    '.stat-card must not declare backdrop-filter or -webkit-backdrop-filter');

const chartCardBody = extractTopLevelRuleBody(css, '.chart-card');
assert.ok(chartCardBody !== null, 'Top-level .chart-card rule must exist');
assert.ok(!/backdrop-filter\s*:/i.test(chartCardBody),
    '.chart-card must not declare backdrop-filter or -webkit-backdrop-filter');

const pageContainerBody = extractTopLevelRuleBody(css, '.page-container');
assert.ok(pageContainerBody !== null, 'Top-level .page-container rule must exist');
const animationMatch = pageContainerBody.match(/animation\s*:\s*([^;]+);/i);
assert.ok(animationMatch, '.page-container must declare an animation');
const animationValue = animationMatch[1];
assert.ok(/\bbackwards\b/.test(animationValue),
    '.page-container animation must use backwards fill mode: ' + animationValue);
assert.ok(!/\bboth\b|\bforwards\b/.test(animationValue),
    '.page-container animation must not retain transform via both/forwards: ' + animationValue);

// ── 2. JS installStatsGridLayout() assertions ──

function makeClassList(initial) {
    const set = new Set(initial || []);
    return {
        contains: (name) => set.has(name),
        add: (name) => set.add(name),
        remove: (name) => set.delete(name),
    };
}

function makeStyle(counters) {
    const map = new Map();
    return {
        getPropertyValue(name) {
            return map.has(name) ? map.get(name) : '';
        },
        setProperty(name, value) {
            counters.setPropertyCalls.push({ name, value });
            map.set(name, String(value));
        },
    };
}

function makeElement(tag, classes, options) {
    const opts = options || {};
    return {
        nodeType: 1,
        tagName: tag.toUpperCase(),
        classList: makeClassList(classes),
        children: opts.children || [],
        clientWidth: opts.clientWidth != null ? opts.clientWidth : 0,
        style: opts.style || makeStyle(opts.counters || { setPropertyCalls: [] }),
        querySelector: opts.querySelector || (() => null),
    };
}

const counters = {
    setPropertyCalls: [],
    getComputedStyleCalls: 0,
    rafCallbacks: [],
    resizeCallbacks: [],
    windowListeners: {},
    mutationObservers: [],
};

const makeCards = (count) => Array.from({ length: count }, () => makeElement('div', ['stat-card']));
const grid = makeElement('div', ['stats-grid'], {
    children: makeCards(6),
    clientWidth: 700,
    counters,
});
const grids = [grid];

function MockResizeObserver(cb) {
    counters.resizeCallbacks.push(cb);
    this.observe = () => {};
    this.disconnect = () => {};
}

function MockMutationObserver(cb) {
    const entry = { cb, targets: [] };
    counters.mutationObservers.push(entry);
    this.observe = (target) => { entry.targets.push(target); };
    this.disconnect = () => {};
}

const documentMock = {
    readyState: 'loading',
    body: makeElement('body', []),
    querySelectorAll(selector) {
        if (selector === '.stats-grid') return grids;
        return [];
    },
    addEventListener() {},
};

const windowMock = {
    addEventListener(type, cb) {
        if (!counters.windowListeners[type]) counters.windowListeners[type] = [];
        counters.windowListeners[type].push(cb);
    },
};

const context = {
    console,
    Math,
    String,
    Number,
    Array,
    WeakSet,
    document: documentMock,
    window: windowMock,
    ResizeObserver: MockResizeObserver,
    MutationObserver: MockMutationObserver,
    requestAnimationFrame(cb) {
        counters.rafCallbacks.push(cb);
    },
    getComputedStyle() {
        counters.getComputedStyleCalls++;
        return {
            columnGap: '14px',
            getPropertyValue(name) {
                return name === '--stats-card-min-width' ? '180px' : '';
            },
        };
    },
};

function flushRaf() {
    while (counters.rafCallbacks.length) {
        const cb = counters.rafCallbacks.shift();
        cb();
    }
}

vm.createContext(context);
vm.runInContext(utilsJs, context, { filename: 'utils.js' });

// Initial layout: width 700, gap 14, min 180 -> max 3 cols, 6 % 3 === 0 -> '3'
assert.strictEqual(grid.style.getPropertyValue('--stats-columns'), '3');
assert.strictEqual(counters.setPropertyCalls.length, 1, 'Initial layout writes --stats-columns once');

// Same-width resize must not rewrite --stats-columns
counters.resizeCallbacks[0]();
flushRaf();
assert.strictEqual(counters.setPropertyCalls.length, 1, 'Same-width ResizeObserver must not rewrite --stats-columns');

(counters.windowListeners.resize || []).forEach((cb) => cb());
flushRaf();
assert.strictEqual(counters.setPropertyCalls.length, 1, 'Same-width window resize must not rewrite --stats-columns');

// Find the MutationObserver watching document.body for stats grids
const statsMutationObserver = counters.mutationObservers.find((o) => o.targets.includes(documentMock.body));
assert.ok(statsMutationObserver, 'installStatsGridLayout must observe document.body');

// Unrelated tooltip DOM mutations must not schedule rAF or call getComputedStyle/setProperty
const gcsBefore = counters.getComputedStyleCalls;
const tooltipContainer = makeElement('div', ['echarts-tooltip']);
const tooltipSpan = makeElement('span', []);
statsMutationObserver.cb([
    { target: makeElement('div', ['calendar-chart-container']), addedNodes: [tooltipContainer], removedNodes: [] },
    { target: tooltipContainer, addedNodes: [tooltipSpan], removedNodes: [tooltipSpan] },
]);
assert.strictEqual(counters.rafCallbacks.length, 0, 'Unrelated mutations must not schedule rAF');
assert.strictEqual(counters.getComputedStyleCalls, gcsBefore, 'Unrelated mutations must not call getComputedStyle');
assert.strictEqual(counters.setPropertyCalls.length, 1, 'Unrelated mutations must not rewrite --stats-columns');

// Mutation adding a wrapper that contains a .stats-grid MUST schedule recalculation
const wrapperWithGrid = makeElement('div', ['page-container'], {
    querySelector: (sel) => (sel === '.stats-grid' ? grid : null),
});
statsMutationObserver.cb([
    { target: documentMock.body, addedNodes: [wrapperWithGrid], removedNodes: [] },
]);
assert.strictEqual(counters.rafCallbacks.length, 1, 'Adding a node containing .stats-grid must schedule rAF');
flushRaf();
assert.strictEqual(counters.getComputedStyleCalls, gcsBefore + 1, 'Relevant mutation triggers layout check');
assert.strictEqual(counters.setPropertyCalls.length, 1, 'Unchanged column count still skips setProperty');

// Mutation adding a .stat-card inside .stats-grid (or directly adding a .stat-card) MUST schedule recalculation
statsMutationObserver.cb([
    { target: grid, addedNodes: [makeElement('div', ['stat-card'])], removedNodes: [] },
]);
assert.strictEqual(counters.rafCallbacks.length, 1, 'Adding a .stat-card to .stats-grid must schedule rAF');
flushRaf();

// Mutation adding a new .stats-grid node directly MUST schedule recalculation and compute columns
const newGrid = makeElement('div', ['stats-grid'], {
    children: makeCards(4),
    clientWidth: 1000,
    counters,
});
grids.push(newGrid);
statsMutationObserver.cb([
    { target: documentMock.body, addedNodes: [newGrid], removedNodes: [] },
]);
assert.strictEqual(counters.rafCallbacks.length, 1, 'Adding a .stats-grid must schedule rAF');
flushRaf();
assert.strictEqual(newGrid.style.getPropertyValue('--stats-columns'), '4');

// Resizing the original grid wide enough for 6 columns MUST update --stats-columns to '6'
grid.clientWidth = 1200;
counters.resizeCallbacks[0]();
flushRaf();
assert.strictEqual(grid.style.getPropertyValue('--stats-columns'), '6');
assert.strictEqual(counters.setPropertyCalls[counters.setPropertyCalls.length - 1].value, '6');

console.log('dashboard stat cards compositing ok');
