/**
 * charts.js — ECharts rendering layer.
 *
 * All chart creation and option configuration lives here.
 * Functions expect pre-fetched data — no HTTP calls.
 */

// ── Editorial mineral warm-paper chart palette & helpers ──
// Natural mineral pigments tuned for warm ivory paper (#fffdfa): solid without
// chalky haze, harmonized around Burnt Terracotta + Prussian Slate + Ochre.

var DEFAULT_CHART_THEME = {
    palette: [
        '#C2573A', // Burnt Terracotta
        '#457599', // Prussian Slate Blue
        '#D4963B', // Burnished Ochre
        '#4D8A76', // Mineral Pine Sage
        '#785D96', // Muted Plum Indigo
        '#B85A67', // Madder Rose
        '#4A8391', // Celadon Petrol
        '#7F944F', // Warm Moss
        '#C67A4B', // Spiced Sienna
        '#576E96', // Steel Indigo
    ],
    otherColor: '#C5B9AB',
    baseHue: 32,
    primary: '#C2573A',
    primarySoft: '#D47256',
    primaryStrong: '#9A3F28',
    primaryLight: '#f6e8e2',
    primaryRgb: '162, 77, 56',
    slate: '#457599',
    slateSoft: '#6190B3',
    bg: '#f4f1ec',
    surfaceSolid: '#fffdfa',
    surfaceSunken: '#eeebe5',
    text: '#231f1d',
    textSecondary: '#5b544e',
    textTertiary: '#756c64',
    border: 'rgba(59, 50, 44, 0.14)',
    success: '#4A826F',
    successSoft: '#659C89',
    warning: '#D4963B',
    warningSoft: '#E3AE5A',
    danger: '#BC413B',
    agent: '#785D96',
    chartAxis: '#cfc6bc',
    chartGrid: '#eae4db',
    chartFrameOuter: 'rgba(56, 42, 34, 0.24)',
    chartFrameInner: 'rgba(255, 253, 250, 0.56)',
    tooltipBg: 'rgba(255, 253, 250, 0.98)',
    shadowRgb: '61, 48, 39',
};

function getChartTheme() {
    return DEFAULT_CHART_THEME;
}

const chartColors = DEFAULT_CHART_THEME.palette.slice();

function _oklchToHex(L, C, H) {
    var hRad = ((H % 360) + 360) % 360 * Math.PI / 180;
    var a = C * Math.cos(hRad);
    var b = C * Math.sin(hRad);
    var l_ = L + 0.3963377774 * a + 0.2158037573 * b;
    var m_ = L - 0.1055613458 * a - 0.0638541728 * b;
    var s_ = L - 0.0894841775 * a - 1.2914855480 * b;
    var l = l_ * l_ * l_;
    var m = m_ * m_ * m_;
    var s = s_ * s_ * s_;
    var rLin = +4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s;
    var gLin = -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s;
    var bLin = -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s;
    var toSrgb = function (v) {
        var clamped = Math.max(0, Math.min(1, v));
        var encoded = clamped <= 0.0031308
            ? 12.92 * clamped
            : 1.055 * Math.pow(clamped, 1 / 2.4) - 0.055;
        return Math.round(encoded * 255).toString(16).padStart(2, '0');
    };
    return '#' + toSrgb(rLin) + toSrgb(gLin) + toSrgb(bLin);
}

/**
 * Return the deterministic model color for a zero-based rank.
 *
 * Ranks 0..9 draw from the hand-tuned 10-color luminous warm-paper palette so
 * adjacent stacked slices stay light, distinct, and harmonious. Higher ranks
 * advance by the golden angle in perceptually uniform OKLCH space so colors
 * never repeat and stay airy rather than dark or muddy.
 */
function generateChartColor(rank) {
    var value = Number(rank);
    if (!isFinite(value)) value = 0;
    value = Math.max(0, Math.floor(value));
    var theme = getChartTheme();
    var palette = theme.palette || DEFAULT_CHART_THEME.palette;
    if (value < palette.length) {
        return palette[value];
    }
    var overflow = value - palette.length;
    var goldenAngle = 137.50776405003785;
    var baseHue = theme.baseHue != null ? theme.baseHue : 32;
    var hue = (baseHue + (overflow + 1) * goldenAngle + 23) % 360;
    var lightnessSteps = [0.56, 0.52, 0.60, 0.54, 0.58];
    var chromaSteps = [0.105, 0.118, 0.098, 0.112];
    var L = lightnessSteps[overflow % lightnessSteps.length];
    var C = chromaSteps[Math.floor(overflow / lightnessSteps.length) % chromaSteps.length];
    return _oklchToHex(L, C, hue);
}

// ── Shared visual style (purely cosmetic — no data semantics) ──

function _vGrad(top, bottom) {
    return new echarts.graphic.LinearGradient(0, 0, 0, 1, [
        { offset: 0, color: top },
        { offset: 1, color: bottom }
    ]);
}

function _hexWithAlpha(hex, alpha) {
    var clean = String(hex || '').replace('#', '');
    if (clean.length !== 6) return hex;
    var r = parseInt(clean.slice(0, 2), 16);
    var g = parseInt(clean.slice(2, 4), 16);
    var b = parseInt(clean.slice(4, 6), 16);
    return 'rgba(' + r + ',' + g + ',' + b + ',' + alpha + ')';
}

var CHART_ANIM = {
    animationDuration: 480,
    animationEasing: 'cubicOut',
    animationDurationUpdate: 320,
    // Match the UI font instead of ECharts' default sans
    textStyle: {
        fontFamily: '-apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Roboto, "Helvetica Neue", Arial, "PingFang SC", "Microsoft YaHei", sans-serif'
    }
};

function buildChartTooltip(extra) {
    var theme = getChartTheme();
    return Object.assign({
        backgroundColor: theme.tooltipBg,
        borderColor: theme.border,
        borderWidth: 1,
        borderRadius: 12,
        padding: [10, 13],
        textStyle: { color: theme.text, fontSize: 13 },
        extraCssText: 'box-shadow: 0 7px 18px rgba(' + theme.shadowRgb + ',0.12), 0 24px 50px rgba(' + theme.shadowRgb + ',0.10);'
    }, extra || {});
}

function buildChartAxisStyle(extra) {
    var theme = getChartTheme();
    return Object.assign({
        axisLine: { lineStyle: { color: theme.chartAxis } },
        axisTick: { show: false },
        axisLabel: { color: theme.textTertiary, fontSize: 11 },
        splitLine: { lineStyle: { color: theme.chartGrid, type: 'dashed' } },
    }, extra || {});
}

var TOOLTIP_STYLE = buildChartTooltip();

// ── Chart lifecycle ──

/** Initialise (or re-initialise) an ECharts instance on a DOM element. */
function initChart(domId) {
    const dom = document.getElementById(domId);
    if (!dom) return null;
    const existing = echarts.getInstanceByDom(dom);
    if (existing) existing.dispose();
    // ECharts-GL installs a global painter lifecycle hook that expects the
    // canvas painter's `eachOtherLayer()` method.  It also runs for ordinary
    // charts, so an SVG chart would fail during dispose() after echarts-gl is
    // loaded.  Keep SVG when GL is unavailable, but use the compatible canvas
    // painter whenever the optional 3D extension is active.
    const renderer = typeof window !== 'undefined' &&
        window.__tokenBoardEchartsGLLoaded ? 'canvas' : 'svg';
    const chart = echarts.init(dom, null, { renderer: renderer });
    const ro = new ResizeObserver(function () { chart.resize(); });
    ro.observe(dom);
    // ECharts does not own external observers. Tie the observer to the chart's
    // lifecycle so 15-second dashboard refreshes do not accumulate callbacks
    // retaining disposed chart/DOM instances.
    const dispose = chart.dispose.bind(chart);
    chart.dispose = function () {
        ro.disconnect();
        dispose();
    };
    return chart;
}

// ── Time-series chart (bars + line) ──

/**
 * Render a dual-axis time-series chart with token bars and a request-count line.
 *
 * @param {string} chartId         - DOM id of the chart container
 * @param {string} loaderId        - DOM id of the loading placeholder
 * @param {string[]} labels        - X-axis labels (dates or month labels)
 * @param {number[]} outputTokens  - output token counts
 * @param {number[]} inputTokens   - input token counts
 * @param {number[]} requests      - request counts
 * @param {number[]} cost          - cost values (unused in rendering, kept for signature compat)
 * @param {object[]} rawData       - original record objects for tooltip detail
 * @param {number} xAxisLabelRotate - rotation angle for x-axis labels
 */
function renderTimeSeriesChart(chartId, loaderId, labels, outputTokens, inputTokens,
                                requests, cost, rawData, xAxisLabelRotate) {
    var dom = document.getElementById(chartId);
    var loader = document.getElementById(loaderId);
    var chart = initChart(chartId);
    var theme = getChartTheme();
    var outputTop = theme.warningSoft || '#E3AE5A';
    var outputBottom = theme.warning || '#D4963B';
    var inputTop = theme.slateSoft || '#6190B3';
    var inputBottom = theme.slate || '#457599';
    var lineColor = theme.primary || '#C2573A';

    chart.setOption(Object.assign({
        tooltip: buildChartTooltip({
            trigger: 'axis',
            formatter: function (params) {
                var idx = params[0] && params[0].dataIndex;
                if (idx == null) return '';
                var d = rawData[idx];
                var total = d.total_tokens || 1;
                var pct = function (v) { return (v / total * 100).toFixed(1); };
                var html = '<b>' + (d.date || d.label) + '</b><br/>';
                html += '输出Token: <b>' + fmtNum(d.output_tokens) + '</b> (' + pct(d.output_tokens) + '%)<br/>';
                html += '输入缓存命中: <b>' + fmtNum(d.input_cache_hit_tokens) + '</b> (' + pct(d.input_cache_hit_tokens) + '%)<br/>';
                html += '输入缓存未命中: <b>' + fmtNum(d.input_cache_miss_tokens) + '</b> (' + pct(d.input_cache_miss_tokens) + '%)<br/>';
                html += '消费: <b>' + fmtCost(d.cost) + '</b><br/>';
                return html;
            }
        }),
        legend: {
            data: ['输出Token', '输入Token', '消费'],
            bottom: 0,
            textStyle: { fontSize: 12, color: theme.textSecondary }
        },
        grid: { left: 70, right: 70, top: 16, bottom: 40 },
        xAxis: {
            type: 'category',
            data: labels,
            axisLine: { lineStyle: { color: theme.chartAxis } },
            axisTick: { show: false },
            axisLabel: { show: false }
        },
        yAxis: [
            {
                type: 'value',
                axisLabel: {
                    color: theme.textTertiary,
                    fontSize: 11,
                    formatter: function (v) { return fmtNum(v); }
                },
                splitLine: { lineStyle: { color: theme.chartGrid, type: 'dashed' } }
            },
            {
                type: 'value',
                axisLabel: { color: theme.textTertiary, fontSize: 11, formatter: function (v) { return fmtCost(v); } },
                splitLine: { show: false }
            }
        ],
        series: [
            {
                name: '输出Token',
                type: 'bar',
                stack: 'tokens',
                yAxisIndex: 0,
                data: outputTokens,
                itemStyle: { color: _vGrad(outputTop, outputBottom) },
                barMaxWidth: 26
            },
            {
                name: '输入Token',
                type: 'bar',
                stack: 'tokens',
                yAxisIndex: 0,
                data: inputTokens,
                itemStyle: { color: _vGrad(inputTop, inputBottom), borderRadius: [5, 5, 0, 0] },
                barMaxWidth: 26
            },
            {
                name: '消费',
                type: 'line',
                yAxisIndex: 1,
                data: cost,
                lineStyle: { color: lineColor, width: 2.25 },
                itemStyle: { color: lineColor, borderColor: theme.surfaceSolid, borderWidth: 1.5 },
                areaStyle: { color: _vGrad(_hexWithAlpha(lineColor, 0.13), _hexWithAlpha(lineColor, 0)) },
                symbol: 'circle',
                symbolSize: 5
            }
        ]
    }, CHART_ANIM));

    if (loader) loader.style.display = 'none';
    dom.style.display = 'block';
}

// ── Pie / donut chart ──

/**
 * Render a donut pie chart.
 *
 * @param {string} domId     - DOM id of the chart container
 * @param {object[]} pieData - [{ name, value, api_equivalent_cost? }, ...]
 * @param {string[]} colors  - color array for slices
 */
function renderPieChart(domId, pieData, colors) {
    var chart = initChart(domId);
    if (!chart) return null;
    var theme = getChartTheme();
    var palette = colors || [];
    var coloredData = (pieData || []).map(function (item, index) {
        var color = item.color || palette[index] ||
            generateChartColor(item.rank == null ? index : item.rank);
        return Object.assign({}, item, {
            itemStyle: Object.assign({}, item.itemStyle || {}, { color: color }),
        });
    });
    chart.setOption(Object.assign({
        tooltip: buildChartTooltip({
            trigger: 'item',
            formatter: function (p) {
                var realTokens = p.data && p.data.real_tokens != null
                    ? p.data.real_tokens : p.value;
                var html = p.name + '<br/>Tokens: ' + fmtNum(realTokens) +
                    ' (' + p.percent + '%)';
                if (p.data && p.data.api_equivalent_cost != null) {
                    html += '<br/>API 等值消费: ' +
                        fmtCost(p.data.api_equivalent_cost);
                }
                return html;
            }
        }),
        legend: {
            orient: 'vertical',
            right: 10,
            top: 'center',
            icon: 'circle',
            itemWidth: 9,
            itemHeight: 9,
            textStyle: { fontSize: 12, color: theme.textSecondary }
        },
        series: [{
            type: 'pie',
            radius: ['48%', '76%'],
            center: ['35%', '50%'],
            avoidLabelOverlap: false,
            padAngle: 2,
            itemStyle: { borderRadius: 7, borderColor: theme.surfaceSolid, borderWidth: 2 },
            label: { show: false },
            emphasis: {
                scale: true,
                scaleSize: 5,
                label: { show: true, fontSize: 14, fontWeight: 'bold', color: theme.text }
            },
            data: coloredData,
        }]
    }, CHART_ANIM));
    return chart;
}

// ── WebGL 3D calendar ──────────────────────────────────────────────────────

function _calendarEscape(value) {
    if (typeof esc === 'function') return esc(String(value == null ? '' : value));
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (ch) {
        return ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[ch];
    });
}

function _calendarNumber(value) {
    var number = Number(value);
    return isFinite(number) ? number : 0;
}

function _calendarFormatNumber(value) {
    if (typeof fmtNum === 'function') return fmtNum(_calendarNumber(value));
    return _calendarNumber(value).toLocaleString('en-US');
}

/** API-equivalent cost for one token figure, rendered as " (¥1.23)". */
function _calendarCostSuffix(value) {
    var cost = _calendarNumber(value);
    if (typeof fmtCost === 'function') return ' (' + fmtCost(cost) + ')';
    return ' (¥' + cost.toFixed(2) + ')';
}

function _calendarDateParts(value) {
    var match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(String(value || ''));
    if (!match) return null;
    return { year: Number(match[1]), month: Number(match[2]), day: Number(match[3]) };
}

function _calendarDaysInMonth(year, month) {
    return new Date(year, month, 0).getDate();
}

function _calendarDayOfYear(parts) {
    return Math.floor(
        (Date.UTC(parts.year, parts.month - 1, parts.day) -
            Date.UTC(parts.year, 0, 1)) / 86400000
    );
}

function _calendarAxisTickLabel(labels, value, kind) {
    var number = Number(value);
    var lastIndex = labels.length - 1;
    if (lastIndex < 0) return '';

    var index;
    // The numeric 3D axes extend half a cell beyond the first and last
    // category. ECharts can place its end ticks at those half-integer bounds.
    if (Math.abs(number + 0.5) < 0.001 || Math.abs(number) < 0.001) {
        index = 0;
    } else if (Math.abs(number - (lastIndex + 0.5)) < 0.001 ||
        Math.abs(number - lastIndex) < 0.001) {
        index = lastIndex;
    } else {
        return '';
    }
    if (labels[index] == null) return '';

    var label = String(labels[index]);
    if (kind === 'week' && !/^第.*周$/.test(label)) label = '第' + label + '周';
    if (kind === 'weekday' && !/^周/.test(label)) label = '周' + label;
    return '{calendarAxisEndpoint|' + label + '}';
}

/**
 * Map each local calendar date to its 3D category coordinates.
 *
 * Both views use one column per week and seven weekday rows (Sunday first).
 * Month view has four to six columns; year view has 52 to 54. Keeping the
 * category order consistent makes the two views comparable while retaining
 * the 3D bar interaction.
 */
function buildCalendar3DLayout(days, mode, calendarOptions) {
    var options = calendarOptions || {};
    var source = Array.isArray(days) ? days : [];
    var first = source.length ? _calendarDateParts(source[0].date) : null;
    var year = Number(options.year || (first && first.year));
    var month = Number(options.month || (first && first.month));
    var viewMode = mode === 'year' ? 'year' : 'month';
    var weekdays = ['日', '一', '二', '三', '四', '五', '六'];
    var dateCoordinates = {};
    var xLabels;
    var zLabels;
    var weekCount;

    if (viewMode === 'month') {
        if (!year || !month) {
            return { mode: viewMode, year: year, month: month, dates: [],
                xLabels: [], zLabels: weekdays, coordinates: dateCoordinates };
        }
        var firstWeekday = new Date(year, month - 1, 1).getDay();
        var daysInMonth = _calendarDaysInMonth(year, month);
        weekCount = Math.ceil((firstWeekday + daysInMonth) / 7);
        xLabels = Array.from({ length: weekCount }, function (_, index) {
            return '第' + (index + 1) + '周';
        });
        zLabels = weekdays.slice();
        source.forEach(function (day) {
            var parts = _calendarDateParts(day.date);
            if (!parts || parts.year !== year || parts.month !== month) return;
            var weekday = new Date(parts.year, parts.month - 1, parts.day).getDay();
            var week = Math.floor((firstWeekday + parts.day - 1) / 7);
            dateCoordinates[day.date] = { x: week, y: weekday };
        });
    } else {
        if (!year) {
            return { mode: viewMode, year: year, month: month, dates: [],
                xLabels: [], zLabels: weekdays, coordinates: dateCoordinates };
        }
        var lastDayOfYear = new Date(year, 11, 31);
        var lastDayOfYearParts = {
            year: year, month: 12, day: lastDayOfYear.getDate()
        };
        // Align week columns with the Sunday-first weekday rows. The partial
        // first and last weeks belong to the selected year; a leap year that
        // begins on Saturday therefore needs 54 columns to keep every date
        // in its actual Sunday-to-Saturday week.
        var firstWeekday = new Date(year, 0, 1).getDay();
        weekCount = Math.ceil((firstWeekday + _calendarDayOfYear(lastDayOfYearParts) + 1) / 7);
        xLabels = Array.from({ length: weekCount }, function (_, index) {
            return String(index + 1);
        });
        zLabels = weekdays.slice();
        source.forEach(function (day) {
            var parts = _calendarDateParts(day.date);
            if (!parts || parts.year !== year) return;
            var weekday = new Date(parts.year, parts.month - 1, parts.day).getDay();
            var week = Math.floor((firstWeekday + _calendarDayOfYear(parts)) / 7);
            dateCoordinates[day.date] = { x: week, y: weekday };
        });
    }

    return {
        mode: viewMode,
        year: year,
        month: month,
        dates: source.map(function (day) { return day.date; }),
        xLabels: xLabels,
        zLabels: zLabels,
        coordinates: dateCoordinates,
        weekCount: weekCount,
    };
}

function _calendarHasWebGL() {
    if (typeof window !== 'undefined' && window.__tokenBoardEchartsGLFailed) return false;
    if (typeof document === 'undefined' || !document.createElement) return false;
    try {
        var canvas = document.createElement('canvas');
        return !!(canvas.getContext && (
            canvas.getContext('webgl') || canvas.getContext('experimental-webgl') ||
            canvas.getContext('webgl2')
        ));
    } catch (_) {
        return false;
    }
}

function _setCalendarCompatibility(domId, loaderId, compatibilityId, message) {
    var dom = document.getElementById(domId);
    var loader = loaderId && document.getElementById(loaderId);
    var compatibility = compatibilityId && document.getElementById(compatibilityId);
    if (dom) dom.style.display = 'none';
    if (loader) loader.style.display = 'none';
    if (compatibility) {
        compatibility.textContent = message;
        compatibility.style.display = 'flex';
    }
}

function _calendarResizeBinding(chart, dom) {
    if (typeof ResizeObserver !== 'undefined') {
        var observer = new ResizeObserver(function () { chart.resize(); });
        observer.observe(dom);
        return function () { observer.disconnect(); };
    }
    var resize = function () { chart.resize(); };
    window.addEventListener('resize', resize);
    return function () { window.removeEventListener('resize', resize); };
}

function _initCalendarChart(domId) {
    var dom = document.getElementById(domId);
    if (!dom || typeof echarts === 'undefined' || typeof echarts.init !== 'function') return null;
    var existing = typeof echarts.getInstanceByDom === 'function'
        ? echarts.getInstanceByDom(dom) : null;
    if (existing) existing.dispose();
    var chart = echarts.init(dom, null, { renderer: 'canvas' });
    var unbindResize = _calendarResizeBinding(chart, dom);
    var dispose = chart.dispose.bind(chart);
    chart.dispose = function () {
        unbindResize();
        dispose();
    };
    return chart;
}

function _calendarEntryModelNames(entry) {
    if (entry && Array.isArray(entry.models) && entry.models.length) {
        return entry.models;
    }
    return entry && entry.name ? [entry.name] : [];
}

function _calendarModelTokens(day, entry) {
    var byModel = day && day.by_model || {};
    return _calendarEntryModelNames(entry).reduce(function (sum, modelName) {
        var model = byModel[modelName];
        return sum + _calendarNumber(model && model.total_tokens);
    }, 0);
}

function _calendarTooltip(day, modelEntries) {
    var html = '<b>' + _calendarEscape(day.date) + '</b><br/>' +
        '总 Token: <b>' + _calendarFormatNumber(day.total_tokens) + '</b>' +
        _calendarCostSuffix(day.api_equivalent_cost) + '<br/>' +
        '请求数: <b>' + _calendarFormatNumber(day.requests) + '</b>';
    var rows = [];
    (modelEntries || []).forEach(function (entry) {
        var byModel = day && day.by_model || {};
        _calendarEntryModelNames(entry).forEach(function (modelName) {
            var model = byModel[modelName];
            var tokens = _calendarNumber(model && model.total_tokens);
            if (tokens <= 0) return;
            rows.push('<span style="color:' + entry.color + '">●</span> ' +
                _calendarEscape(modelName) + ': <b>' + _calendarFormatNumber(tokens) + '</b>' +
                _calendarCostSuffix(model && model.api_equivalent_cost));
        });
    });
    if (rows.length) html += '<br/>' + rows.join('<br/>');
    return html;
}

var CALENDAR_FRAME_STYLE = {
    // The requested 85%–90% range is represented by its midpoint so the
    // calendar keeps one deterministic size in both month and year views.
    barSizeRatio: 0.88,
    outerColor: 'rgba(56, 42, 34, 0.24)',
    outerWidth: 0.78,
    innerColor: 'rgba(255, 253, 250, 0.56)',
    innerWidth: 0.55,
};

function _calendarFrameLoop(x, y, halfWidth, halfDepth, height) {
    var points = [
        [x - halfWidth, y - halfDepth, height],
        [x + halfWidth, y - halfDepth, height],
        [x + halfWidth, y + halfDepth, height],
        [x - halfWidth, y + halfDepth, height],
    ];
    points.push(points[0].slice());
    return points;
}

function _calendarCubeOutline(x, y, halfWidth, halfDepth, height) {
    var bottom = _calendarFrameLoop(x, y, halfWidth, halfDepth, 0);
    var top = _calendarFrameLoop(x, y, halfWidth, halfDepth, height);

    // One polyline draws both face perimeters and all four vertical edges.
    // Repeated perimeter points are intentional: they let line3D move from
    // one edge to the next without introducing diagonal connector lines.
    return [
        top[0], top[1], top[2], top[3], top[4],
        bottom[0], bottom[1], bottom[2], bottom[3], bottom[4],
        bottom[1], top[1], top[2], bottom[2],
        bottom[3], top[3], top[4], bottom[0],
    ];
}

function _buildCalendarFrameSeries(days, entries, layout, barSize, gridWidth, gridDepth, theme) {
    var xCategorySize = gridWidth / Math.max(layout.xLabels.length, 1);
    var yCategorySize = gridDepth / Math.max(layout.zLabels.length, 1);
    var outerColor = (theme && theme.chartFrameOuter) || CALENDAR_FRAME_STYLE.outerColor;
    var innerColor = (theme && theme.chartFrameInner) || CALENDAR_FRAME_STYLE.innerColor;
    // barSize is expressed in grid coordinates while line3D data uses the
    // category index, so convert the frame's half-size back to data units.
    var halfWidth = barSize[0] / xCategorySize / 2;
    var halfDepth = barSize[1] / yCategorySize / 2;
    var series = [];

    (days || []).forEach(function (day) {
        var coordinate = layout.coordinates[day.date];
        if (!coordinate) return;

        var boundaries = [];
        var total = 0;
        (entries || []).forEach(function (entry) {
            var tokens = _calendarModelTokens(day, entry);
            if (tokens <= 0) return;
            total += tokens;
            boundaries.push(total);
        });
        if (total <= 0) return;

        series.push({
            type: 'line3D',
            data: _calendarCubeOutline(
                coordinate.x, coordinate.y, halfWidth, halfDepth, total),
            lineStyle: {
                color: outerColor,
                width: CALENDAR_FRAME_STYLE.outerWidth,
                opacity: 1,
            },
            silent: true,
            label: { show: false },
            tooltip: { show: false },
        });

        // The top of the last segment is already part of the outer contour;
        // only the intermediate stack heights receive the lighter boundary.
        // Keep all of a day's internal loops in one polyline. The short
        // corner-to-corner connectors are vertical and stay on the outer
        // edge, avoiding thousands of one-line series in year view.
        var innerData = [];
        boundaries.slice(0, -1).forEach(function (height, index) {
            var loop = _calendarFrameLoop(
                coordinate.x, coordinate.y, halfWidth, halfDepth, height);
            if (index > 0) innerData.push(loop[0].slice());
            innerData = innerData.concat(loop);
        });
        if (innerData.length) {
            series.push({
                type: 'line3D',
                data: innerData,
                lineStyle: {
                    color: innerColor,
                    width: CALENDAR_FRAME_STYLE.innerWidth,
                    opacity: 1,
                },
                silent: true,
                label: { show: false },
                tooltip: { show: false },
            });
        }
    });

    return series;
}

/**
 * Render the interactive stacked WebGL calendar.
 *
 * `days` must contain the original API model names in `by_model`. Dashboard
 * orchestration supplies all token-using models, including gray entries that
 * were filtered out of the model pie.
 */
function renderCalendar3D(domId, days, modelEntries, calendarOptions) {
    var options = calendarOptions || {};
    var loaderId = options.loaderId || 'loadingCalendar3D';
    var compatibilityId = options.compatibilityId || 'calendarCompatibility';
    var dom = document.getElementById(domId);
    if (!dom) return null;

    if (typeof echarts === 'undefined' || typeof echarts.init !== 'function' ||
        !_calendarHasWebGL()) {
        _setCalendarCompatibility(domId, loaderId, compatibilityId,
            '当前浏览器无法使用 WebGL 3D 日历图，请启用硬件加速或更换浏览器。');
        return null;
    }

    var normalizedDays = (Array.isArray(days) ? days : []).slice().sort(function (a, b) {
        return String(a.date).localeCompare(String(b.date));
    });
    var entries = (Array.isArray(modelEntries) ? modelEntries : []).map(function (entry, index) {
        return Object.assign({}, entry, {
            color: entry.color || generateChartColor(entry.rank == null ? index : entry.rank),
        });
    });
    var theme = getChartTheme();
    var layout = buildCalendar3DLayout(normalizedDays, options.mode, options);
    var xAxisKind = 'week';
    var yAxisKind = 'weekday';
    var axisEndpointStyle = {
        color: theme.textSecondary,
        fontSize: 9,
        fontWeight: 'normal',
    };
    var dayByDate = {};
    normalizedDays.forEach(function (day) { dayByDate[day.date] = day; });
    var activeEntries = entries.filter(function (entry) {
        return normalizedDays.some(function (day) { return _calendarModelTokens(day, entry) > 0; });
    });
    // Stack Other at the base of each 3D column so primary models own the
    // visible top faces, while keeping legend and tooltip ranked models-first.
    var stackEntries = activeEntries.filter(function (entry) {
        return entry.name === 'Other' || entry.visible === false;
    }).concat(activeEntries.filter(function (entry) {
        return !(entry.name === 'Other' || entry.visible === false);
    }));
    // Keep the horizontal footprint of each view, then derive its depth from
    // the number of calendar rows. This gives every calendar cell the same
    // width and depth, so both the month and year views have square bar bases
    // instead of stretching the bars along one calendar axis.
    var gridWidth = options.mode === 'year' ? 270 : 150;
    var xCategoryCount = Math.max(layout.xLabels.length, 1);
    var yCategoryCount = Math.max(layout.zLabels.length, 1);
    var calendarCellSize = gridWidth / xCategoryCount;
    var gridDepth = calendarCellSize * yCategoryCount;
    // bar3D's barSize is expressed in grid coordinates, not as a fraction of
    // a category band. Keep the bars within the cell so the frame has room to
    // read around each column.
    var barSize = [
        calendarCellSize * CALENDAR_FRAME_STYLE.barSizeRatio,
        calendarCellSize * CALENDAR_FRAME_STYLE.barSizeRatio,
    ];
    var chart;

    function buildSeries() {
        return stackEntries.map(function (entry) {
            var data = [];
            normalizedDays.forEach(function (day) {
                var coordinate = layout.coordinates[day.date];
                var tokens = _calendarModelTokens(day, entry);
                if (!coordinate) return;
                data.push({
                    // bar3D stacks along its third (z) dimension.  The two
                    // calendar categories therefore occupy x/y and Token is
                    // the vertical z value. Keep every model's dates aligned;
                    // sparse data would make stack offsets depend on array
                    // position instead of the calendar cell.
                    value: [coordinate.x, coordinate.y, tokens],
                    date: day.date,
                    model: entry.name,
                    silent: tokens <= 0,
                    itemStyle: {
                        color: entry.color,
                        opacity: tokens > 0 ? 1 : 0,
                    },
                });
            });
            return {
                name: entry.name,
                type: 'bar3D',
                stack: 'daily-token-total',
                // Subtle matte lambert shading gives top/side faces gentle
                // depth without specular glare or dark shadows.
                shading: 'lambert',
                data: data,
                // Fill the complete x/y category cell so adjacent calendar
                // bars touch instead of leaving a visible grid gap.
                barSize: barSize,
                label: { show: false },
                emphasis: { itemStyle: { opacity: 1 } },
            };
        });
    }

    try {
        // The calendar container is hidden while loading. Make it measurable
        // before WebGL initialisation; otherwise ECharts-GL can keep a tiny
        // fallback viewport in the top-left after the container is revealed.
        dom.style.display = 'block';
        chart = _initCalendarChart(domId);
        if (!chart) throw new Error('ECharts 初始化失败');
        chart.setOption({
            animation: true,
            animationDuration: 420,
            animationDurationUpdate: 260,
            animationEasing: 'cubicOut',
            textStyle: CHART_ANIM.textStyle,
            tooltip: buildChartTooltip({
                trigger: 'item',
                formatter: function (params) {
                    var date = params && params.data && params.data.date;
                    return date && dayByDate[date]
                        ? _calendarTooltip(dayByDate[date], activeEntries) : '';
                },
            }),
            legend: {
                type: 'scroll',
                bottom: 0,
                left: 8,
                right: 8,
                data: activeEntries.map(function (entry) {
                    return { name: entry.name, itemStyle: { color: entry.color } };
                }),
                icon: 'roundRect',
                itemWidth: 12,
                itemHeight: 8,
                textStyle: { fontSize: 12, color: theme.textSecondary },
                formatter: function (name) { return String(name); },
            },
            grid3D: {
                boxWidth: gridWidth,
                boxDepth: gridDepth,
                boxHeight: 78,
                environment: theme.surfaceSolid,
                light: {
                    main: {
                        intensity: 0.45,
                        shadow: false,
                        alpha: 50,
                        beta: 30,
                    },
                    ambient: {
                        intensity: 0.78,
                    },
                },
                axisLine: { lineStyle: { color: theme.chartAxis } },
                axisPointer: { show: false },
                // Keep the calendar floor clean; the side/back grid planes
                // should not read like a visible usage scale.
                splitLine: { show: false },
                viewControl: {
                    projection: 'perspective',
                    autoRotate: false,
                    distance: options.mode === 'year' ? 260 : 220,
                    alpha: 25,
                    beta: 35,
                    rotateSensitivity: 1,
                    zoomSensitivity: 1,
                    panSensitivity: 0.4,
                },
            },
            xAxis3D: {
                // Use numeric axes so the line3D frames can sit on the
                // fractional edges of each category cell. The formatter
                // preserves the original calendar labels.
                type: 'value',
                name: '周',
                nameLocation: 'middle',
                nameGap: 28,
                min: -0.5,
                max: Math.max(layout.xLabels.length - 1, 0) + 0.5,
                interval: 1,
                axisLabel: {
                    color: theme.textTertiary,
                    fontSize: options.mode === 'year' ? 9 : 11,
                    margin: 10,
                    showMinLabel: true,
                    showMaxLabel: true,
                    rich: { calendarAxisEndpoint: axisEndpointStyle },
                    formatter: function (value) {
                        return _calendarAxisTickLabel(layout.xLabels, value, xAxisKind);
                    },
                },
                nameTextStyle: { color: theme.textSecondary, fontSize: 11 },
            },
            yAxis3D: {
                type: 'value',
                name: '星期',
                nameLocation: 'middle',
                nameGap: 28,
                min: -0.5,
                max: Math.max(layout.zLabels.length - 1, 0) + 0.5,
                interval: 1,
                axisLabel: {
                    color: theme.textTertiary,
                    fontSize: 10,
                    margin: 10,
                    showMinLabel: true,
                    showMaxLabel: true,
                    rich: { calendarAxisEndpoint: axisEndpointStyle },
                    formatter: function (value) {
                        return _calendarAxisTickLabel(layout.zLabels, value, yAxisKind);
                    },
                },
                nameTextStyle: { color: theme.textSecondary, fontSize: 11 },
            },
            zAxis3D: {
                // Keep the value axis in the coordinate system so bar heights
                // still map to Token values; hide only its visual elements.
                type: 'value',
                name: '',
                min: 0,
                // bar3D needs the z-axis line geometry to establish its
                // height scale. Keep that geometry alive but make it fully
                // transparent so no usage axis is visible.
                axisLine: {
                    show: true,
                    lineStyle: { color: 'rgba(0,0,0,0)', opacity: 0 },
                },
                axisTick: { show: false },
                axisLabel: { show: false },
                splitLine: { show: false },
                axisPointer: { show: false },
            },
            series: buildSeries().concat(_buildCalendarFrameSeries(
                normalizedDays, stackEntries, layout, barSize, gridWidth, gridDepth, theme)),
        });
        chart.resize();

        chart.__tokenBoardCalendar = {
            layout: layout,
            days: normalizedDays,
            entries: activeEntries,
        };

        var loader = document.getElementById(loaderId);
        var compatibility = document.getElementById(compatibilityId);
        if (loader) loader.style.display = 'none';
        if (compatibility) compatibility.style.display = 'none';
        return chart;
    } catch (error) {
        console.error('Failed to render 3D calendar:', error);
        if (chart) chart.dispose();
        _setCalendarCompatibility(domId, loaderId, compatibilityId,
            '3D 日历图加载失败，请检查浏览器 WebGL 支持或网络连接。');
        return null;
    }
}
