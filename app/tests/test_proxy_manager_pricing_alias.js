'use strict';

// 模型定价页：表格展示「重命名」列，弹窗包含 model_alias 可选输入并随新增/编辑提交与回填。

const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');

const staticJs = (name) => fs.readFileSync(
    path.join(__dirname, '..', '..', 'static', 'js', name), 'utf8');

const context = { Date, isNaN, Math, String, Number, Map, Set, Array, Object };
vm.createContext(context);
vm.runInContext(staticJs('utils.js'), context, { filename: 'utils.js' });
vm.runInContext(staticJs('proxy_manager.js'), context, { filename: 'proxy_manager.js' });

function makeInput(initial = '') {
    return { value: initial };
}

const tbody = { innerHTML: '', querySelectorAll: () => [] };
const pageEl = { dataset: {}, innerHTML: '' };
const slotRows = { innerHTML: '' };
const lengthTierRows = { innerHTML: '' };
const submitBtn = { textContent: '添加' };
const form = {
    dataset: { editId: '' },
    model_pattern: makeInput(),
    model_alias: makeInput(),
    input_price: makeInput(),
    output_price: makeInput(),
    cache_read_price: makeInput(),
    currency: makeInput('CNY'),
    reset() {
        this.model_pattern.value = '';
        this.model_alias.value = '';
        this.input_price.value = '';
        this.output_price.value = '';
        this.cache_read_price.value = '';
        this.currency.value = 'CNY';
    },
    querySelector: (sel) => (sel === '[type=submit]' ? submitBtn : null),
};
const modal = {
    parentElement: null,
    style: { display: 'none' },
    setAttribute() {},
    querySelector: () => null,
};

context.document = {
    body: { classList: { add() {}, remove() {} }, appendChild() {} },
    querySelector: (sel) => {
        if (sel === '#pricingTable tbody') return tbody;
        if (sel === '#pricingForm') return form;
        return null;
    },
    querySelectorAll: () => [],
    getElementById: (id) => {
        if (id === 'page-settings-pricing') return pageEl;
        if (id === 'slotRows') return slotRows;
        if (id === 'lengthTierRows') return lengthTierRows;
        if (id === 'pricingModal') return modal;
        return null;
    },
};
context.window = { addEventListener: () => {} };
context.showToast = () => {};
context.ConfigSync = { markDirty: () => {} };
context.FormData = function MockFormData(target) {
    this._data = {
        model_pattern: target.model_pattern.value,
        model_alias: target.model_alias.value,
        input_price: target.input_price.value,
        output_price: target.output_price.value,
        cache_read_price: target.cache_read_price.value,
        currency: target.currency.value,
    };
};
const origFromEntries = Object.fromEntries;
context.Object = {
    ...Object,
    fromEntries(fd) {
        return fd && fd._data ? fd._data : origFromEntries(fd);
    },
};

const sampleRules = [
    {
        id: 1,
        model_pattern: 'Gemini 4 Neon*',
        model_alias: 'Gemini 4 Neon',
        input_price: 3.0,
        cache_read_price: 0.15,
        output_price: 15.0,
        currency: 'USD',
        slots: [],
        length_tiers: [],
    },
    {
        id: 2,
        model_pattern: '*',
        model_alias: null,
        input_price: 0.5,
        cache_read_price: 0.01,
        output_price: 1.0,
        currency: 'CNY',
        slots: [],
        length_tiers: [],
    },
];

let apiCalls = [];
context.proxyApi = async (url, options) => {
    apiCalls.push({ url, options });
    if (!options || !options.method || options.method === 'GET') return sampleRules;
    return { status: 'ok' };
};

async function main() {
    context.initPricingPage();
    await new Promise((resolve) => setImmediate(resolve));

    assert.ok(pageEl.innerHTML.includes('<th>模型匹配</th><th>重命名</th>'), pageEl.innerHTML);
    assert.ok(pageEl.innerHTML.includes('name="model_alias"'), pageEl.innerHTML);
    assert.ok(pageEl.innerHTML.includes('openAddPricingModal()'), pageEl.innerHTML);

    assert.ok(tbody.innerHTML.includes('<code>Gemini 4 Neon*</code>'), tbody.innerHTML);
    assert.ok(tbody.innerHTML.includes('<code>Gemini 4 Neon</code>'), tbody.innerHTML);
    assert.ok(tbody.innerHTML.includes('>—</span>'), tbody.innerHTML);

    context.editPricing(1);
    assert.strictEqual(form.dataset.editId, 1);
    assert.strictEqual(form.model_alias.value, 'Gemini 4 Neon');
    assert.strictEqual(submitBtn.textContent, '更新');

    // Editing and saving sends trimmed model_alias.
    form.model_alias.value = '  Gemini 4 Neon Canonical  ';
    apiCalls = [];
    await context.savePricing({ preventDefault() {}, target: form });
    const putCall = apiCalls.find((c) => c.options && c.options.method === 'PUT');
    assert.ok(putCall, apiCalls);
    assert.strictEqual(putCall.url, '/api/proxy/pricing/1');
    const updatedPayload = JSON.parse(putCall.options.body);
    assert.strictEqual(updatedPayload.model_alias, 'Gemini 4 Neon Canonical');

    // Clicking "+ 添加定价" after an edit clears editId and model_alias.
    context.editPricing(1);
    context.openAddPricingModal();
    assert.strictEqual(form.dataset.editId, '');
    assert.strictEqual(form.model_alias.value, '');
    assert.strictEqual(submitBtn.textContent, '添加');
}

main().catch((err) => {
    console.error(err);
    process.exit(1);
});
