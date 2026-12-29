/**
 * proxy_perf.js — Performance monitoring dashboard.
 *
 * Exports: initPerfPage(), destroyPerfPage()
 * Lazy-loaded by app.js when navigating to #/proxy/perf.
 */

let perfRefreshTimer = null;

// Chart instances for cleanup
let chartLatency = null;
let chartSpeed = null;
let chartRPM = null;
let chartUpstreamSuccess = null;
let chartModelLatency = null;
let chartModelSpeed = null;

function _perfTheme() {
    return typeof getChartTheme === 'function' ? getChartTheme() : {
        primary: '#C2573A',
        primarySoft: '#D47256',
        slate: '#457599',
        slateSoft: '#6190B3',
        success: '#4A826F',
        successSoft: '#659C89',
        warning: '#D4963B',
        warningSoft: '#E3AE5A',
        danger: '#BC413B',
        text: '#231f1d',
        textSecondary: '#5b544e',
        textTertiary: '#756c64',
        surfaceSolid: '#fffdfa',
        chartAxis: '#cfc6bc',
        chartGrid: '#eae4db',
    };
}

function _perfEmptyOption(text) {
    var theme = _perfTheme();
    return Object.assign({
        title: {
            text: text,
            left: 'center',
            top: 'center',
            textStyle: { color: theme.textTertiary, fontSize: 13.5, fontWeight: 500 },
        },
    }, typeof CHART_ANIM !== 'undefined' ? CHART_ANIM : {});
}

function _perfTooltip(extra) {
    if (typeof buildChartTooltip === 'function') return buildChartTooltip(extra);
    return extra || {};
}

function _perfAlpha(hex, alpha) {
    return typeof _hexWithAlpha === 'function' ? _hexWithAlpha(hex, alpha) : hex;
}

function perfEsc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function(ch) {
        return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[ch];
    });
}

// ── Page HTML Builder ──────────────────────────────────────────────────

function buildPerfPageHTML() {
    return `
        <div class="page-header">
            <div class="page-kicker">代理管理</div>
            <h1 class="page-title">代理性能监控</h1>
            <p class="page-subtitle">实时性能指标 · 每 15 秒自动刷新</p>
        </div>

        <!-- Stat Cards -->
        <div class="stats-grid">
            <div class="stat-card stat-card--highlight">
                <div class="stat-card__label"><span class="icon-dot"></span><span class="stat-card__label-text">当前并发</span></div>
                <div class="stat-card__value number-lg" id="perfConcurrent">--</div>
                <div class="stat-card__sub">处理中的请求数</div>
            </div>
            <div class="stat-card stat-card--neutral">
                <div class="stat-card__label"><span class="icon-dot"></span><span class="stat-card__label-text">请求速率</span></div>
                <div class="stat-card__value number-lg" id="perfRPM">--</div>
                <div class="stat-card__sub">最近 1 分钟 (RPM)</div>
            </div>
            <div class="stat-card stat-card--success">
                <div class="stat-card__label"><span class="icon-dot"></span><span class="stat-card__label-text">成功率</span></div>
                <div class="stat-card__value number-lg" id="perfSuccessRate">--</div>
                <div class="stat-card__sub">最近 15 分钟</div>
            </div>
            <div class="stat-card stat-card--warning">
                <div class="stat-card__label"><span class="icon-dot"></span><span class="stat-card__label-text">平均 TTFT</span></div>
                <div class="stat-card__value number-lg" id="perfAvgLatency">--</div>
                <div class="stat-card__sub">最近 15 分钟 (可观测流式成功请求)</div>
            </div>
        </div>

        <!-- Latency Distribution Chart -->
        <div class="section">
            <div class="chart-card">
                <div class="chart-card__title">请求 TTFT 分布 (P50/P95/P99)</div>
                <div class="chart-container chart-container--lg" id="chartLatency"></div>
            </div>
        </div>

        <!-- Speed Distribution Chart -->
        <div class="section">
            <div class="chart-card">
                <div class="chart-card__title">请求输出速度分布 (P50/P95/P99)</div>
                <div class="chart-container chart-container--lg" id="chartSpeed"></div>
            </div>
        </div>

        <!-- Requests Per Minute -->
        <div class="section">
            <div class="charts-grid charts-grid--2col">
                <div class="chart-card">
                    <div class="chart-card__title">每分钟请求数</div>
                    <div class="chart-container chart-container--lg" id="chartRPM"></div>
                </div>
                <div class="chart-card">
                    <div class="chart-card__title">各上游账户成功率 (最近 1h)</div>
                    <div class="chart-container chart-container--lg" id="chartUpstreamSuccess"></div>
                </div>
            </div>
        </div>

        <!-- Per-Model -->
        <div class="section">
            <div class="charts-grid charts-grid--2col">
                <div class="chart-card">
                    <div class="chart-card__title">各模型平均 TTFT</div>
                    <div class="chart-container chart-container--lg" id="chartModelLatency"></div>
                </div>
                <div class="chart-card">
                    <div class="chart-card__title">各模型平均输出速度</div>
                    <div class="chart-container chart-container--lg" id="chartModelSpeed"></div>
                </div>
            </div>
        </div>
    `;
}

// ── Chart Renderers ────────────────────────────────────────────────────

function renderLatencyChart(domId, data) {
    chartLatency = initChart(domId);
    if (!chartLatency) return;
    if (!data || !data.length) {
        chartLatency.setOption(_perfEmptyOption('暂无数据'));
        return;
    }
    var theme = _perfTheme();
    var labels = data.map(function(d) { return fmtLocalHHMM(d.bucket); }); // HH:MM 本地时间

    chartLatency.setOption(Object.assign({
        tooltip: _perfTooltip({
            trigger: 'axis',
            formatter: function(params) {
                var s = '<b>' + params[0].name + '</b><br/>';
                params.forEach(function(p) {
                    s += p.marker + ' ' + p.seriesName + ': <b>' + p.value + ' ms</b><br/>';
                });
                return s;
            }
        }),
        legend: {
            data: ['P50', 'P95', 'P99'],
            bottom: 0,
            textStyle: { fontSize: 12, color: theme.textSecondary }
        },
        grid: { left: 60, right: 24, top: 20, bottom: 52 },
        xAxis: {
            type: 'category',
            data: labels,
            axisLine: { lineStyle: { color: theme.chartAxis } },
            axisTick: { show: false },
            axisLabel: { rotate: 45, fontSize: 11, color: theme.textTertiary },
        },
        yAxis: {
            type: 'value',
            axisLabel: { fontSize: 11, color: theme.textTertiary },
            splitLine: { lineStyle: { color: theme.chartGrid, type: 'dashed' } },
        },
        series: [
            {
                name: 'P50', type: 'line',
                data: data.map(function(d) { return d.p50; }),
                smooth: true, symbol: 'none',
                itemStyle: { color: theme.slate || '#457599' },
                lineStyle: { color: theme.slate || '#457599', width: 2.2 },
            },
            {
                name: 'P95', type: 'line',
                data: data.map(function(d) { return d.p95; }),
                smooth: true, symbol: 'none',
                itemStyle: { color: theme.warning },
                lineStyle: { color: theme.warning, width: 2 },
            },
            {
                name: 'P99', type: 'line',
                data: data.map(function(d) { return d.p99; }),
                smooth: true, symbol: 'none',
                itemStyle: { color: theme.primary },
                lineStyle: { color: theme.primary, width: 1.75, type: 'dashed' },
            },
        ],
    }, typeof CHART_ANIM !== 'undefined' ? CHART_ANIM : {}));
}

function renderSpeedChart(domId, data) {
    chartSpeed = initChart(domId);
    if (!chartSpeed) return;
    if (!data || !data.length) {
        chartSpeed.setOption(_perfEmptyOption('暂无数据'));
        return;
    }
    var theme = _perfTheme();
    var labels = data.map(function(d) { return fmtLocalHHMM(d.bucket); }); // HH:MM 本地时间

    chartSpeed.setOption(Object.assign({
        tooltip: _perfTooltip({
            trigger: 'axis',
            formatter: function(params) {
                var s = '<b>' + params[0].name + '</b><br/>';
                params.forEach(function(p) {
                    s += p.marker + ' ' + p.seriesName + ': <b>' + p.value + ' tokens/s</b><br/>';
                });
                return s;
            }
        }),
        legend: {
            data: ['P50', 'P95', 'P99'],
            bottom: 0,
            textStyle: { fontSize: 12, color: theme.textSecondary }
        },
        grid: { left: 60, right: 24, top: 28, bottom: 52 },
        xAxis: {
            type: 'category',
            data: labels,
            axisLine: { lineStyle: { color: theme.chartAxis } },
            axisTick: { show: false },
            axisLabel: { rotate: 45, fontSize: 11, color: theme.textTertiary },
        },
        yAxis: {
            type: 'value',
            name: 'tokens/s',
            nameTextStyle: { color: theme.textTertiary, fontSize: 11 },
            axisLabel: { fontSize: 11, color: theme.textTertiary },
            splitLine: { lineStyle: { color: theme.chartGrid, type: 'dashed' } },
        },
        series: [
            {
                name: 'P50', type: 'line',
                data: data.map(function(d) { return d.p50; }),
                smooth: true, symbol: 'none',
                itemStyle: { color: theme.slate || '#457599' },
                lineStyle: { color: theme.slate || '#457599', width: 2.2 },
            },
            {
                name: 'P95', type: 'line',
                data: data.map(function(d) { return d.p95; }),
                smooth: true, symbol: 'none',
                itemStyle: { color: theme.warning },
                lineStyle: { color: theme.warning, width: 2 },
            },
            {
                name: 'P99', type: 'line',
                data: data.map(function(d) { return d.p99; }),
                smooth: true, symbol: 'none',
                itemStyle: { color: theme.primary },
                lineStyle: { color: theme.primary, width: 1.75, type: 'dashed' },
            },
        ],
    }, typeof CHART_ANIM !== 'undefined' ? CHART_ANIM : {}));
}

/** Date(UTC) → "YYYY-MM-DDTHH:MM:00Z"（与后端 bucket 格式一致） */
function fmtUtcMinuteIso(d) {
    return d.getUTCFullYear() + '-' + String(d.getUTCMonth() + 1).padStart(2, '0')
         + '-' + String(d.getUTCDate()).padStart(2, '0')
         + 'T' + String(d.getUTCHours()).padStart(2, '0')
         + ':' + String(d.getUTCMinutes()).padStart(2, '0') + ':00Z';
}

/** ISO bucket "YYYY-MM-DDTHH:MM:00Z" → 毫秒时间戳 */
function parseUtcMinuteMs(s) {
    return new Date(String(s)).getTime();
}

/**
 * 把后端稀疏的按分钟数据补全为连续 *minutes* 个 1 分钟桶，
 * 结束于当前 UTC 分钟（被 fmtLocalHHMM 显示为本地时间的「现在」），
 * 缺的分钟用 0 请求数填充。
 */
function buildThroughputSeries(data, minutes) {
    var now = new Date();
    now.setUTCSeconds(0, 0);
    var end = now.getTime();
    data.forEach(function(d) {
        var t = parseUtcMinuteMs(d.bucket);
        if (!isNaN(t) && t > end) end = t;   // 防时钟偏差丢数据
    });
    var map = {};
    data.forEach(function(d) { map[d.bucket] = d.requests; });
    var out = [];
    for (var i = minutes - 1; i >= 0; i--) {
        var key = fmtUtcMinuteIso(new Date(end - i * 60000));
        out.push({ bucket: key, requests: map[key] || 0 });
    }
    return out;
}

function renderRPMChart(domId, data, minutes) {
    chartRPM = initChart(domId);
    if (!chartRPM) return;
    var theme = _perfTheme();
    // Fill the full minute window — minutes without requests show 0.
    data = buildThroughputSeries(data || [], minutes || 60);
    var labels = data.map(function(d) { return fmtLocalHHMM(d.bucket); });
    var vals = data.map(function(d) { return d.requests; });

    chartRPM.setOption(Object.assign({
        tooltip: _perfTooltip({ trigger: 'axis' }),
        grid: { left: 50, right: 20, top: 20, bottom: 44 },
        xAxis: {
            type: 'category',
            data: labels,
            axisLine: { lineStyle: { color: theme.chartAxis } },
            axisTick: { show: false },
            axisLabel: { rotate: 45, fontSize: 11, color: theme.textTertiary },
        },
        yAxis: {
            type: 'value',
            axisLabel: { fontSize: 11, color: theme.textTertiary },
            splitLine: { lineStyle: { color: theme.chartGrid, type: 'dashed' } },
            minInterval: 1,
        },
        series: [{
            name: '请求数', type: 'line', data: vals,
            smooth: true, symbol: 'circle', symbolSize: 4,
            lineStyle: { color: theme.slate || '#457599', width: 2 },
            itemStyle: { color: theme.slate || '#457599', borderColor: theme.surfaceSolid, borderWidth: 1.5 },
            areaStyle: {
                color: typeof _vGrad === 'function'
                    ? _vGrad(_perfAlpha(theme.slate || '#457599', 0.16), _perfAlpha(theme.slate || '#457599', 0))
                    : _perfAlpha(theme.slate || '#457599', 0.10),
            },
        }],
    }, typeof CHART_ANIM !== 'undefined' ? CHART_ANIM : {}));
}

function renderUpstreamSuccessRateChart(domId, data) {
    chartUpstreamSuccess = initChart(domId);
    if (!chartUpstreamSuccess) return;
    if (!data || !data.length) {
        chartUpstreamSuccess.setOption(_perfEmptyOption('暂无数据'));
        return;
    }
    var theme = _perfTheme();
    // Success rate per real upstream over the last hour — semantic health colors.
    var names = data.map(function(d) { return d.account_name; });
    var bars = data.map(function(d) {
        var rate = Number(d.success_rate);
        var color = rate >= 99 ? theme.success : (rate >= 95 ? theme.warning : theme.danger);
        return {
            value: rate,
            itemStyle: {
                color: typeof _vGrad === 'function' ? _vGrad(_perfAlpha(color, 0.82), color) : color,
                borderRadius: [5, 5, 0, 0],
            },
        };
    });

    chartUpstreamSuccess.setOption(Object.assign({
        tooltip: _perfTooltip({
            trigger: 'item',
            formatter: function(params) {
                var d = data[params.dataIndex];
                return '<b>' + perfEsc(d.account_name) + '</b><br/>成功率: <b>' + d.success_rate + '%</b><br/>'
                    + '总请求: ' + d.total + ' | 失败: ' + d.errors;
            }
        }),
        grid: { left: 50, right: 24, top: 30, bottom: 48 },
        xAxis: {
            type: 'category',
            data: names,
            axisLine: { lineStyle: { color: theme.chartAxis } },
            axisTick: { show: false },
            axisLabel: { rotate: 30, fontSize: 11, color: theme.textTertiary },
        },
        yAxis: {
            type: 'value',
            min: 0,
            max: 100,
            axisLabel: { fontSize: 11, color: theme.textTertiary, formatter: '{value}%' },
            splitLine: { lineStyle: { color: theme.chartGrid, type: 'dashed' } },
        },
        series: [{
            name: '成功率', type: 'bar',
            data: bars,
            barMaxWidth: 28,
            label: {
                show: true, position: 'top', fontSize: 11, color: theme.textSecondary,
                formatter: function(p) { return p.value + '%'; },
            },
        }],
    }, typeof CHART_ANIM !== 'undefined' ? CHART_ANIM : {}));
}

function renderModelLatencyChart(domId, models) {
    chartModelLatency = initChart(domId);
    if (!chartModelLatency) return;
    if (!models || !models.length) {
        chartModelLatency.setOption(_perfEmptyOption('暂无数据'));
        return;
    }
    // Sort by observed TTFT descending.
    models = models.filter(function(m) { return m.avg_ttft_ms != null; });
    if (!models.length) {
        chartModelLatency.setOption(_perfEmptyOption('暂无可观测流式 TTFT 数据'));
        return;
    }
    var theme = _perfTheme();
    models.sort(function(a, b) { return b.avg_ttft_ms - a.avg_ttft_ms; });
    var names = models.map(function(m) { return m.model; });
    var latencies = models.map(function(m) { return m.avg_ttft_ms; });

    chartModelLatency.setOption(Object.assign({
        tooltip: _perfTooltip({
            trigger: 'axis',
            axisPointer: { type: 'shadow' },
            formatter: function(params) {
                var m = models[params[0].dataIndex];
                return '<b>' + perfEsc(m.model) + '</b><br/>' + params[0].marker + ' TTFT: <b>'
                    + params[0].value + ' ms</b><br/>样本数: ' + m.ttft_samples;
            }
        }),
        grid: { left: 55, right: 20, top: 18, bottom: 64 },
        xAxis: {
            type: 'category',
            data: names,
            axisLine: { lineStyle: { color: theme.chartAxis } },
            axisTick: { show: false },
            axisLabel: { rotate: 30, fontSize: 11, color: theme.textTertiary },
        },
        yAxis: {
            type: 'value',
            axisLabel: { fontSize: 11, color: theme.textTertiary },
            splitLine: { lineStyle: { color: theme.chartGrid, type: 'dashed' } },
        },
        series: [{
            name: 'TTFT', type: 'bar',
            data: latencies,
            itemStyle: {
                color: typeof _vGrad === 'function' ? _vGrad(_perfAlpha(theme.primary, 0.82), theme.primary) : theme.primary,
                borderRadius: [5, 5, 0, 0],
            },
            barMaxWidth: 28,
        }],
    }, typeof CHART_ANIM !== 'undefined' ? CHART_ANIM : {}));
}

function renderModelSpeedChart(domId, models) {
    chartModelSpeed = initChart(domId);
    if (!chartModelSpeed) return;
    models = (models || []).filter(function(m) { return m.avg_output_tps != null; });
    if (!models.length) {
        chartModelSpeed.setOption(_perfEmptyOption('暂无可观测流式速度数据'));
        return;
    }
    var theme = _perfTheme();
    var speedColor = theme.slate || '#457599';
    var speedTop = theme.slateSoft || '#6190B3';
    models.sort(function(a, b) { return b.avg_output_tps - a.avg_output_tps; });
    chartModelSpeed.setOption(Object.assign({
        tooltip: _perfTooltip({
            trigger: 'axis', axisPointer: { type: 'shadow' },
            formatter: function(params) {
                var m = models[params[0].dataIndex];
                return '<b>' + perfEsc(m.model) + '</b><br/>' + params[0].marker + ' 输出速度: <b>'
                    + params[0].value.toFixed(2) + ' tokens/s</b><br/>样本数: ' + m.speed_samples;
            }
        }),
        grid: { left: 58, right: 20, top: 28, bottom: 64 },
        xAxis: {
            type: 'category',
            data: models.map(function(m) { return m.model; }),
            axisLine: { lineStyle: { color: theme.chartAxis } },
            axisTick: { show: false },
            axisLabel: { rotate: 30, fontSize: 11, color: theme.textTertiary },
        },
        yAxis: {
            type: 'value',
            name: 'tokens/s',
            nameTextStyle: { color: theme.textTertiary, fontSize: 11 },
            axisLabel: { fontSize: 11, color: theme.textTertiary },
            splitLine: { lineStyle: { color: theme.chartGrid, type: 'dashed' } },
        },
        series: [{
            name: '输出速度', type: 'bar', barMaxWidth: 28,
            data: models.map(function(m) { return m.avg_output_tps; }),
            itemStyle: {
                color: typeof _vGrad === 'function' ? _vGrad(speedTop, speedColor) : speedColor,
                borderRadius: [5, 5, 0, 0],
            },
        }],
    }, typeof CHART_ANIM !== 'undefined' ? CHART_ANIM : {}));
}

// ── Data Loading ───────────────────────────────────────────────────────

async function loadAllPerfData() {
    try {
        var results = await Promise.all([
            fetchPerfSummary(15),
            fetchPerfLatency(60),
            fetchPerfSpeed(60),
            fetchPerfThroughput(60),
            fetchPerfModels(60),
            fetchPerfRealtime(),
            fetchPerfUpstreamSuccessRate(60),
        ]);
        var summary = results[0];
        var latency = results[1];
        var speed = results[2];
        var throughput = results[3];
        var models = results[4];
        var realtime = results[5];
        var upstreamSuccess = results[6];

        // Update stat cards
        var elConcurrent = document.getElementById('perfConcurrent');
        var elRPM = document.getElementById('perfRPM');
        var elSuccess = document.getElementById('perfSuccessRate');
        var elLatency = document.getElementById('perfAvgLatency');

        if (elConcurrent) {
            elConcurrent.textContent = realtime.latest_concurrent == null
                ? '--' : realtime.latest_concurrent;
        }
        if (elRPM) elRPM.textContent = realtime.rpm;
        if (elSuccess) {
            // 15 分钟窗口内没有任何代理请求时保持占位符，避免把空窗口读成 0% 失败。
            elSuccess.textContent = summary.total_requests
                ? summary.success_rate + '%' : '--';
        }
        if (elLatency) {
            // 窗口内没有可观测的流式成功请求时保持占位符：0 ms 不是真实的
            // 首字延迟（非流式行写入 0）。
            elLatency.textContent = summary.avg_ttft_ms > 0
                ? summary.avg_ttft_ms + ' ms' : '--';
        }

        // Render charts
        renderLatencyChart('chartLatency', latency);
        renderSpeedChart('chartSpeed', speed);
        renderRPMChart('chartRPM', throughput, 60);
        renderUpstreamSuccessRateChart('chartUpstreamSuccess', upstreamSuccess);
        renderModelLatencyChart('chartModelLatency', models);
        renderModelSpeedChart('chartModelSpeed', models);
    } catch (err) {
        console.error('Failed to load perf data:', err);
    }
}

// ── Init / Destroy (Exports) ───────────────────────────────────────────

function initPerfPage() {
    var el = document.getElementById('page-proxy-perf');
    if (!el || el.dataset.initialized) return;
    el.dataset.initialized = '1';

    el.innerHTML = buildPerfPageHTML();

    loadAllPerfData();

    // Auto-refresh every 15 seconds
    if (perfRefreshTimer) clearInterval(perfRefreshTimer);
    perfRefreshTimer = setInterval(loadAllPerfData, 15000);
}

function destroyPerfPage() {
    if (perfRefreshTimer) {
        clearInterval(perfRefreshTimer);
        perfRefreshTimer = null;
    }
    // Dispose chart instances to avoid memory leaks
    [chartLatency, chartSpeed, chartRPM, chartUpstreamSuccess, chartModelLatency, chartModelSpeed].forEach(function(c) {
        if (!c) return;
        try {
            c.dispose();
        } catch (error) {
            // Page teardown must not reject the router queue because a third-
            // party chart extension has a cleanup incompatibility. The chart
            // DOM is removed below and the failure is retained for diagnosis.
            console.warn('Failed to dispose performance chart:', error);
        }
    });
    chartLatency = chartSpeed = chartRPM = chartUpstreamSuccess = chartModelLatency = chartModelSpeed = null;

    // Clean up DOM
    var el = document.getElementById('page-proxy-perf');
    if (el) {
        el.innerHTML = '';
        delete el.dataset.initialized;
    }
}
