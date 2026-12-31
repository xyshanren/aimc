/**
 * AIMC Dashboard 前端逻辑
 * 使用 htmx 进行局部刷新，Chart.js 绘制用量图表
 * P1-7 (2026-08-14): 加 dashboard auth (跟 api_key 分开)
 */

// ============================================================
// P1-7: dashboard 鉴权 (跟 api_key 分开)
// ============================================================

const DASHBOARD_TOKEN_KEY = 'aimc_dashboard_token';

// fetch wrapper: 自动加 Authorization header (如果 localStorage 里有 token)
async function authFetch(url, opts = {}) {
    const token = localStorage.getItem(DASHBOARD_TOKEN_KEY);
    if (token) {
        opts.headers = opts.headers || {};
        opts.headers['Authorization'] = 'Bearer ' + token;
    }
    const resp = await fetch(url, opts);
    // 401 = token 失效/缺失, 跳 login
    if (resp.status === 401 && !url.includes('/dashboard/login') && !url.includes('/dashboard/api/auth/')) {
        localStorage.removeItem(DASHBOARD_TOKEN_KEY);
        location.href = '/dashboard/login?next=' + encodeURIComponent(location.pathname);
    }
    return resp;
}

// 启动时检查鉴权状态 (auth_enabled 时缺 token 跳 login)
(async function checkAuthOnLoad() {
    try {
        const resp = await fetch('/dashboard/api/auth/status');
        const data = await resp.json();
        if (data.auth_enabled) {
            // 鉴权启用: 检查 localStorage 是否有 token
            const token = localStorage.getItem(DASHBOARD_TOKEN_KEY);
            if (!token) {
                location.href = '/dashboard/login?next=' + encodeURIComponent(location.pathname);
                return;
            }
            // 验证 token 有效性
            const verifyResp = await authFetch('/dashboard/api/auth/status');
            if (!verifyResp.ok) {
                localStorage.removeItem(DASHBOARD_TOKEN_KEY);
                location.href = '/dashboard/login?next=' + encodeURIComponent(location.pathname);
            }
        }
        // auth_enabled=false: legacy, 啥也不做
    } catch (e) {
        console.warn('Dashboard auth check failed (non-fatal):', e);
    }
})();

// HTML 转义，防止 XSS
function esc(str) {
    if (!str) return '';
    const div = document.createElement('div');
    div.textContent = String(str);
    return div.innerHTML;
}

// Phase 3a (2026-09-05): htmx 移除 — 原 htmx:configRequest/responseError/afterSwap 三块删除,
// 轮询改由页面调度器驱动 (PAGE_ROUTES, 见文件末尾), JSON 卡走 loadJsonCard + 各 renderXxx。

function renderChannels(container) {
    try {
        const data = JSON.parse(container.textContent);
        if (!Array.isArray(data) || data.length === 0) {
            container.innerHTML = '<p class="loading">暂无渠道数据</p>';
            return;
        }
        let html = '<table><thead><tr><th>渠道</th><th>厂商</th><th>状态</th><th>账号</th><th>优先级</th><th>思考剥离</th><th>思考注入</th><th>drop_params</th><th>操作</th></tr></thead><tbody>';
        data.forEach(ch => {
            const statusClass = `status-${esc(ch.status)}`;
            const dp = ch.drop_params ? esc(ch.drop_params) : '<span class="text-muted">—</span>';
            // V6.x: disable_thinking_pass_through — 1=请求侧剥离 thinking 字段 (默认开)
            const thinkingOn = ch.disable_thinking_pass_through !== 0 && ch.disable_thinking_pass_through !== false;
            const thinkingCell = `<button class="btn-tiny ${thinkingOn ? '' : 'btn-ghost'}" onclick="toggleChannelThinking(${esc(ch.id)}, ${thinkingOn ? 0 : 1})">${thinkingOn ? '开' : '关'}</button>`;
            // Phase B: disable_thinking_inject — 1=proxy 注入 enable_thinking:false (默认关)
            const injectOn = ch.disable_thinking_inject === 1 || ch.disable_thinking_inject === true;
            const injectCell = `<button class="btn-tiny ${injectOn ? '' : 'btn-ghost'}" onclick="toggleChannelThinkingInject(${esc(ch.id)}, ${injectOn ? 0 : 1})">${injectOn ? '开' : '关'}</button>`;
            html += `<tr data-channel-id="${esc(ch.id)}">
                <td>${esc(ch.name)}</td>
                <td>${esc(ch.provider)}</td>
                <td class="${statusClass}">${esc(ch.status)}</td>
                <td>${esc(ch.active_accounts)}/${esc(ch.accounts)}</td>
                <td>${esc(ch.priority)}</td>
                <td>${thinkingCell}</td>
                <td>${injectCell}</td>
                <td class="mono" style="font-size:11px;">${dp}</td>
                <td><button class="btn-tiny" onclick="editChannelDropParams(${esc(ch.id)}, ${JSON.stringify(ch.drop_params || '').replace(/"/g, '&quot;')})">编辑</button></td>
            </tr>`;
        });
        html += '</tbody></table>';
        html += '<div class="text-muted" style="margin-top:var(--space-xs);font-size:11px;">思考剥离: 关=透传客户端 thinking 参数给上游; 思考注入 (Phase B): 开=代理主动注入 enable_thinking:false 压制模型原生思考 (客户端显式传参不覆盖); drop_params: 逗号分隔的需剥离参数 (如 reasoning_effort,max_tokens); 留空=全透传; messages/model/stream 永远保留</div>';
        container.innerHTML = html;
    } catch (e) {
        // 非 JSON 响应，保持原样
    }
}

// V6.x: 思考参数剥离开关 (disable_thinking_pass_through 0/1 切换)
async function toggleChannelThinking(channelId, newVal) {
    try {
        const resp = await authFetch(`/dashboard/api/channels/${channelId}`, {
            method: 'PUT',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({disable_thinking_pass_through: newVal}),
        });
        const result = await resp.json();
        if (result.ok) {
            // 刷新渠道列表
            const list = document.getElementById('channels-list');
            if (list) {
                authFetch('/dashboard/api/channels').then(r => r.text()).then(t => {
                    list.textContent = t;
                    renderChannels(list);
                });
            }
        } else {
            alert('保存失败: ' + (result.detail || JSON.stringify(result)));
        }
    } catch (e) {
        alert('保存失败: ' + e.message);
    }
}

// Phase B (2026-09-11): 思考注入开关 (disable_thinking_inject 0/1 切换)
async function toggleChannelThinkingInject(channelId, newVal) {
    try {
        const resp = await authFetch(`/dashboard/api/channels/${channelId}`, {
            method: 'PUT',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({disable_thinking_inject: newVal}),
        });
        const result = await resp.json();
        if (result.ok) {
            // 刷新渠道列表
            const list = document.getElementById('channels-list');
            if (list) {
                authFetch('/dashboard/api/channels').then(r => r.text()).then(t => {
                    list.textContent = t;
                    renderChannels(list);
                });
            }
        } else {
            alert('保存失败: ' + (result.detail || JSON.stringify(result)));
        }
    } catch (e) {
        alert('保存失败: ' + e.message);
    }
}

async function editChannelDropParams(channelId, currentVal) {
    const newVal = prompt('drop_params (逗号分隔, 留空=全透传)\n例如: reasoning_effort,max_tokens', currentVal || '');
    if (newVal === null) return; // 用户取消
    try {
        const resp = await authFetch(`/dashboard/api/channels/${channelId}`, {
            method: 'PUT',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({drop_params: newVal.trim()}),
        });
        const result = await resp.json();
        if (result.ok) {
            // 刷新渠道列表
            const list = document.getElementById('channels-list');
            if (list) {
                authFetch('/dashboard/api/channels').then(r => r.text()).then(t => {
                    list.textContent = t;
                    renderChannels(list);
                });
            }
        } else {
            alert('保存失败: ' + (result.detail || JSON.stringify(result)));
        }
    } catch (e) {
        alert('保存失败: ' + e.message);
    }
}

// 相对时间: ISO/datetime 字符串 → "x 分钟/小时/天 前"
function _relTime(iso) {
    if (!iso) return '';
    const t = new Date(iso.includes('T') ? iso : iso.replace(' ', 'T'));
    if (Number.isNaN(t.getTime())) return '';
    const diffMin = Math.round((Date.now() - t.getTime()) / 60000);
    if (diffMin < 1) return '刚刚';
    if (diffMin < 60) return diffMin + ' 分钟前';
    const h = Math.floor(diffMin / 60);
    if (h < 24) return h + ' 小时前';
    const d = Math.floor(h / 24);
    if (d < 30) return d + ' 天前';
    return Math.floor(d / 30) + ' 个月前';
}

function renderPromotions(container) {
    try {
        const data = JSON.parse(container.textContent);
        if (!Array.isArray(data) || data.length === 0) {
            container.innerHTML = '<p class="loading">暂无优惠情报</p>';
            return;
        }
        // 限高滚动: 最多 50 条卡片 (~90px/条) 会把页面顶得很长; 条数标注防"下面还有"的错觉
        let html = '<div class="text-muted" style="margin-bottom:var(--space-xs);font-size:11px;">共 ' + esc(data.length) + ' 条优惠 (按采集时间倒序, 滚动查看)</div>';
        html += '<div class="scroll-y-420">';
        data.forEach(p => {
            const rel = _relTime(p.created_at);
            html += `<div class="promo-item">
                <span class="provider">${esc(p.provider)}</span>
                <span class="discount">${esc(p.discount_desc)}</span>
                <div class="title">${esc(p.title)}</div>
                <div class="meta">采集: ${esc(rel) || '未知'} | 截止: ${esc(p.end_date) || '未知'} | 置信度: ${esc((p.confidence || 0).toFixed(2))}</div>
                ${p.url ? `<a class="promo-link" href="${esc(p.url)}" target="_blank" rel="noopener">查看原文 ↗</a>` : ''}
            </div>`;
        });
        html += '</div>';
        container.innerHTML = html;
    } catch (e) {
        // 非 JSON 响应
    }
}

function renderPrices(container) {
    try {
        const data = JSON.parse(container.textContent);
        if (!Array.isArray(data) || data.length === 0) {
            container.innerHTML = '<p class="loading">暂无价格数据</p>';
            return;
        }
        // 长表限高滚动 (不做翻页: 对比场景翻页打断视线), 行数标注防"下面还有"的错觉
        let html = '<div class="text-muted" style="margin-bottom:var(--space-xs);font-size:11px;">共 ' + esc(data.length) + ' 条价格记录 (滚动查看)'
            + ' <button class="btn-tiny" onclick="addPriceRow()">＋ 新增价行</button></div>';
        html += '<div class="scroll-y-420 scroll-table"><table><thead><tr><th>模型</th><th>渠道</th><th>类型</th><th>时段</th><th>输入价</th><th>输出价</th><th>缓存价</th><th></th></tr></thead><tbody>';
        data.forEach(p => {
            const rowData = JSON.stringify({id: p.id, model: p.model, ch: p.channel_name, pt: p.price_type, tr: p.time_range, ip: p.input_price, op: p.output_price, cp: p.cached_input_price ?? null})
                .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
            html += `<tr>
                <td>${esc(p.model)}</td>
                <td>${esc(p.channel_name)}</td>
                <td>${esc(p.price_type)}</td>
                <td>${esc(p.time_range)}</td>
                <td class="price-low">${esc(p.input_price ?? '-')}</td>
                <td>${esc(p.output_price ?? '-')}</td>
                <td>${esc(p.cached_input_price ?? '-')}</td>
                <td><button class="btn-tiny" onclick='editPriceRow(${rowData})'>编辑</button>
                    <button class="btn-tiny" onclick='deletePriceRow(${p.id}, ${esc(JSON.stringify(p.model))})'>删</button></td>
            </tr>`;
        });
        html += '</tbody></table></div>';
        container.innerHTML = html;
    } catch (e) {
        // 非 JSON 响应
    }
}

// === 价格表行内编辑 (2026-10-25): 补价/退役清理此前只能生产库 SQL ===
function _priceModalOpen(title, fieldsHtml, onSave) {
    let m = document.getElementById('price-edit-modal');
    if (m) m.remove();
    m = document.createElement('div');
    m.id = 'price-edit-modal';
    m.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.45);z-index:300;display:flex;align-items:center;justify-content:center;';
    m.innerHTML = `<div style="background:var(--bg-card,#fff);border-radius:8px;padding:16px 18px;min-width:340px;max-width:92vw;box-shadow:0 8px 30px rgba(0,0,0,.25);font-size:13px;">
        <div style="font-weight:600;margin-bottom:10px;">${esc(title)}</div>
        <div style="display:grid;grid-template-columns:auto 1fr;gap:6px 10px;align-items:center;">
            ${fieldsHtml}
        </div>
        <div style="margin-top:12px;text-align:right;">
            <button class="btn-tiny" onclick="this.closest('#price-edit-modal').remove()">取消</button>
            <button class="btn-tiny" id="price-edit-save" style="margin-left:6px;">保存</button>
        </div>
    </div>`;
    document.body.appendChild(m);
    m.addEventListener('click', e => { if (e.target === m) m.remove(); });
    m.querySelector('#price-edit-save').addEventListener('click', () => {
        const get = id => (document.getElementById(id) || {}).value;
        if (onSave(get)) m.remove();
    });
}

function _priceFieldRow(label, id, val, ph) {
    return `<label style="justify-self:end;color:var(--text-secondary);">${label}</label>
        <input id="${id}" value="${val === null || val === undefined ? '' : String(val)}" placeholder="${ph || ''}"
               style="padding:3px 6px;border:1px solid var(--border,#ccc);border-radius:4px;background:var(--bg-main,#fff);color:inherit;">`;
}

async function _priceSaved() {
    // 价格表 + 待补价卡同刷 (补价后待补价卡应收敛); 路由缓存后端已精准刷新
    await Promise.all([loadPricesCard(), loadUnpricedCard()]);
}

function editPriceRow(d) {
    const fieldsHtml =
        _priceFieldRow('模型*', 'pe-model', d.model) +
        _priceFieldRow('类型', 'pe-pt', d.pt, 'normal/peak/offpeak/free') +
        _priceFieldRow('时段', 'pe-tr', d.tr, '全天 / 00:00-02:00 / 工作日09:00-12:00') +
        _priceFieldRow('输入价', 'pe-ip', d.ip, '元/百万tokens, 留空=未定价') +
        _priceFieldRow('输出价', 'pe-op', d.op, '') +
        _priceFieldRow('缓存价', 'pe-cp', d.cp, '无则留空') +
        `<div style="grid-column:1/-1;color:var(--text-muted);font-size:11px;margin-top:4px;">
            补分时段价须先消灭同模型的全天行 (全天行恒被取价命中, 时段行永不生效);
            改法 = 把原全天行的时段改成如 00:00-02:00。留空价格 = 未定价。</div>`;
    _priceModalOpen('编辑价行 #' + d.id + ' · ' + d.ch, fieldsHtml, async get => {
        const body = {
            model: get('pe-model').trim(), price_type: get('pe-pt').trim(),
            time_range: get('pe-tr').trim(),
            input_price: get('pe-ip'), output_price: get('pe-op'), cached_input_price: get('pe-cp'),
        };
        if (!body.model) { alert('模型名不能为空'); return false; }
        if (!body.price_type) delete body.price_type;
        if (!body.time_range) delete body.time_range;
        const resp = await authFetch(`/dashboard/api/prices/${d.id}`, {
            method: 'PUT', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(body),
        });
        const result = await resp.json().catch(() => ({}));
        if (!result.ok) { alert('保存失败: ' + (result.detail || resp.status)); return false; }
        await _priceSaved();
        return true;
    });
}

async function addPriceRow() {
    let channels = [];
    try {
        const resp = await authFetch('/dashboard/api/channels');
        const data = await resp.json();
        channels = Array.isArray(data) ? data : [];
    } catch (e) { /* 渠道列表拉不到时手填 id */ }
    const opts = channels.map(c => `<option value="${c.id}">${esc(c.name)}</option>`).join('');
    const fieldsHtml =
        `<label style="justify-self:end;color:var(--text-secondary);">渠道*</label>
         ${opts ? `<select id="np-ch" style="padding:3px 6px;border:1px solid var(--border,#ccc);border-radius:4px;background:var(--bg-main,#fff);color:inherit;">${opts}</select>`
                : '<input id="np-ch" placeholder="channel_id 数字">'}` +
        _priceFieldRow('模型*', 'np-model', '', '如 Qwen/Qwen4-32B 或规范名') +
        _priceFieldRow('类型', 'np-pt', 'normal', 'normal/peak/offpeak/free') +
        _priceFieldRow('时段', 'np-tr', '全天', '全天 / 00:00-02:00 / …') +
        _priceFieldRow('输入价', 'np-ip', '', '元/百万tokens') +
        _priceFieldRow('输出价', 'np-op', '', '') +
        _priceFieldRow('缓存价', 'np-cp', '', '无则留空');
    _priceModalOpen('新增价格行', fieldsHtml, async get => {
        const body = {
            channel_id: parseInt(get('np-ch'), 10), model: get('np-model').trim(),
            price_type: get('np-pt').trim() || 'normal', time_range: get('np-tr').trim() || '全天',
            input_price: get('np-ip'), output_price: get('np-op'), cached_input_price: get('np-cp'),
        };
        if (!body.channel_id || !body.model) { alert('渠道与模型必填'); return false; }
        const resp = await authFetch('/dashboard/api/prices', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify(body),
        });
        const result = await resp.json().catch(() => ({}));
        if (!result.ok) { alert('新增失败: ' + (result.detail || resp.status)); return false; }
        await _priceSaved();
        return true;
    });
}

async function deletePriceRow(id, model) {
    if (!confirm(`删除价行 #${id} (${model})?\n退役模型清理用; 删错可用「新增价行」补回。`)) return;
    const resp = await authFetch(`/dashboard/api/prices/${id}`, {method: 'DELETE'});
    const result = await resp.json().catch(() => ({}));
    if (!result.ok) { alert('删除失败: ' + (result.detail || resp.status)); return; }
    await _priceSaved();
}

// === P0-UI v5: model_registry + model_group 渲染 ===
function renderRegistryModels(container) {
    try {
        const data = JSON.parse(container.textContent);
        // 供组管理卡的加成员下拉复用
        window._aimcRegistryModels = (data && data.models) || [];
        // 两个 registry 接口并发加载, groups 端点更快 → 组卡先渲染时下拉是空的;
        // models 后到时用已缓存的 groups 数据重填一次 (两个接口谁先到都能填上)
        if (window._aimcRegistryGroups) {
            populateMemberDropdowns(window._aimcRegistryGroups);
        }
        if (!data || !data.models || data.models.length === 0) {
            container.innerHTML = '<div class="empty">暂无 model registry 数据 — 配置渠道后会自动生成, 或点下方「初始化默认模型组」</div>';
            return;
        }
        let html = '<div class="text-muted" style="margin-bottom:var(--space-sm);font-size:12px;">共 ' + esc(data.count) + ' 个 model</div>';
        html += '<div class="scroll-y-320">';
        html += '<table style="font-size:12px;"><thead><tr><th>Model</th><th>Family</th><th class="mono">Tier</th><th class="mono">Ctx</th><th>Capabilities</th><th class="mono">Status</th></tr></thead><tbody>';
        for (const m of data.models) {
            let caps = m.capabilities || [];
            if (!Array.isArray(caps)) { try { caps = JSON.parse(caps); } catch (e) { caps = []; } }
            const tier = m.tier || '?';
            html += '<tr>';
            html += '<td><code class="text-mono" style="font-size:11px;">' + esc(m.model_id) + '</code></td>';
            html += '<td style="font-size:11px;">' + esc(m.family || '') + '</td>';
            html += '<td class="mono" style="font-weight:600;">' + esc(tier) + '</td>';
            html += '<td class="mono">' + (m.context_length ? Math.round(m.context_length / 1000) + 'k' : '?') + '</td>';
            html += '<td style="font-size:10px;color:var(--text-muted);">' + caps.slice(0, 3).map(esc).join(', ') + (caps.length > 3 ? '...' : '') + '</td>';
            html += '<td class="mono" style="font-size:11px;">' + esc(m.status || 'active') + '</td>';
            html += '</tr>';
        }
        html += '</tbody></table>';
        html += '</div>';
        container.innerHTML = html;
    } catch (e) {
        console.error('renderRegistryModels failed:', e);
        container.innerHTML = '<div class="empty">渲染失败: ' + esc(e.message) + '</div>';
    }
}


// === P0-UI v5 (2026-08-16): renderRegistryGroups + renderRegistryModels 优化 ===

// 替换 renderRegistryGroups: 用表格而不是 list, 每个 group 独立卡片
// V6.17 (2026-10-14): + 空态种子按钮 + 成员加/移 UI + 新建组表单
function renderRegistryGroups(container) {
    try {
        const data = JSON.parse(container.textContent);
        // 缓存组数据: models 接口后到时用它重填加成员下拉 (见 renderRegistryModels)
        window._aimcRegistryGroups = (data && data.groups) || [];
        if (!data || !data.groups || data.groups.length === 0) {
            container.innerHTML = '<div class="empty">暂无 model group — <button class="btn btn-sm" onclick="seedDefaultGroups(this)">初始化默认模型组</button>'
                + '<div class="text-muted" style="font-size:11px;margin-top:6px;">按渠道目录 tier 自动入组 (幂等, 只补缺失不动已有); 也可在下方手动新建</div></div>';
            return;
        }

        // 顶部 summary
        let html = '<div class="kpi-grid" style="grid-template-columns: repeat(3, 1fr); margin-bottom: var(--space-md);">';
        html += '<div class="kpi"><div class="kpi-value" style="font-size:18px;">' + esc(data.group_count) + '</div><div class="kpi-label">Groups</div></div>';
        html += '<div class="kpi"><div class="kpi-value" style="font-size:18px;">' + esc(data.member_count) + '</div><div class="kpi-label">Members</div></div>';
        const tiers = [...new Set(data.groups.map(g => g.tier).filter(Boolean))];
        html += '<div class="kpi"><div class="kpi-value" style="font-size:18px;">' + esc(tiers.length) + '</div><div class="kpi-label">Tiers</div></div>';
        html += '</div>';

        // 每个 group 一个折叠卡片
        for (const g of data.groups) {
            let caps = g.capabilities || [];
            if (!Array.isArray(caps)) { try { caps = JSON.parse(caps); } catch (e) { caps = []; } }
            const tier = g.tier || '*';
            const fallback = g.fallback_group || '(无降级)';
            const ctxMin = g.min_context || 0;
            const strat = g.strategy || 'cheapest';

            html += '<div class="group-card">';
            // header: group_id + tier + summary
            html += '<div class="flex gap-md" style="align-items:center;flex-wrap:wrap;">';
            html += '<strong class="text-mono" style="font-size:14px;">' + esc(g.group_id) + '</strong>';
            html += '<span class="tier">' + esc(tier) + '</span>';
            html += '<span class="text-muted" style="font-size:11px;">' + esc(strat) + '</span>';
            if (fallback !== '(无降级)') html += '<span class="text-muted" style="font-size:11px;">fallback=' + esc(fallback) + '</span>';
            if (ctxMin) html += '<span class="text-muted" style="font-size:11px;">ctx&gt;=' + esc(ctxMin) + '</span>';
            if (caps.length) html += '<span class="text-muted" style="font-size:11px;">caps: ' + caps.map(esc).join(', ') + '</span>';
            html += '</div>';

            // members 表格 + 行内加/移 + 行内改 priority (V6.17d)
            if (g.members && g.members.length > 0) {
                html += '<table style="margin-top:var(--space-sm);"><thead><tr><th>Model</th><th class="mono">Priority</th><th>操作</th></tr></thead><tbody>';
                for (const m of g.members) {
                    html += '<tr><td><code class="text-mono">' + esc(m.model_id) + '</code></td>'
                        + '<td class="mono"><input type="number" class="gm-priority" data-group="' + esc(g.group_id) + '" data-model="' + esc(m.model_id)
                        + '" value="' + esc(m.priority) + '" step="5" min="0" style="width:70px;padding:3px 6px;border:1px solid var(--border,#333);border-radius:4px;background:var(--bg-secondary,transparent);color:inherit;font-size:12px;"></td>'
                        + '<td style="white-space:nowrap;">'
                        + '<button class="btn-sm" onclick="saveGroupMemberPriority(\'' + esc(g.group_id) + '\', this)">保存</button> '
                        + '<button class="btn-sm btn-danger" onclick="removeGroupMember(\'' + esc(g.group_id) + '\', \'' + esc(m.model_id) + '\', this)">移出</button>'
                        + '</td></tr>';
                }
                html += '</tbody></table>';
            } else {
                html += '<div class="text-muted" style="font-size:11px;margin-top:var(--space-sm);">无 member</div>';
            }
            // 行内加成员 (下拉 = 服务端算好的候选: 按组定义 tier/caps/min_ctx/require_vision + 策展 tier 白名单)
            html += '<div style="display:flex;gap:6px;margin-top:6px;align-items:center;flex-wrap:wrap;">'
                + '<select class="ob-add-member" data-group="' + esc(g.group_id) + '" style="flex:1;min-width:200px;padding:5px 8px;border:1px solid var(--border,#333);border-radius:6px;background:var(--bg-secondary,transparent);color:inherit;font-size:12px;"><option value="">+ 加成员 (选候选模型)…</option></select>'
                + '<input type="number" class="ob-add-priority" data-group="' + esc(g.group_id) + '" value="' + esc(g.suggested_priority || 100) + '" step="5" min="0" title="位次 (越小越优先)" style="width:80px;padding:5px 8px;border:1px solid var(--border,#333);border-radius:6px;background:var(--bg-secondary,transparent);color:inherit;font-size:12px;">'
                + '<button class="btn btn-sm" onclick="addGroupMember(\'' + esc(g.group_id) + '\', this)">加入</button>'
                + '</div>';
            html += '</div>';
        }
        // 底部: 新建组表单 + 填充各组的加成员下拉
        html += '<details style="margin-top:var(--space-sm);"><summary class="btn btn-sm" style="font-size:12px;">+ 新建组</summary>'
            + '<div style="display:flex;gap:6px;margin-top:8px;flex-wrap:wrap;align-items:center;">'
            + '<input id="new-group-id" placeholder="组ID (tier:xxx / scene:xxx)" style="flex:1;min-width:180px;padding:6px 8px;border:1px solid var(--border,#333);border-radius:6px;background:var(--bg-secondary,transparent);color:inherit;font-size:12px;">'
            + '<input id="new-group-dname" placeholder="展示名 (可选)" style="width:150px;padding:6px 8px;border:1px solid var(--border,#333);border-radius:6px;background:var(--bg-secondary,transparent);color:inherit;font-size:12px;">'
            + '<select id="new-group-fallback" style="width:170px;padding:6px 8px;border:1px solid var(--border,#333);border-radius:6px;background:var(--bg-secondary,transparent);color:inherit;font-size:12px;"><option value="">fallback (可选)</option>'
            + data.groups.map(g => '<option value="' + esc(g.group_id) + '">' + esc(g.group_id) + '</option>').join('')
            + '</select>'
            + '<label style="font-size:12px;display:flex;align-items:center;gap:4px;"><input type="checkbox" id="new-group-vision"> 视觉组</label>'
            + '<button class="btn btn-sm" onclick="createModelGroup()">创建</button>'
            + '</div></details>';
        container.innerHTML = html;
        populateMemberDropdowns(data.groups);
    } catch (e) {
        console.error('renderRegistryGroups failed:', e);
        container.innerHTML = '<div class="empty">渲染失败: ' + esc(e.message) + '</div>';
    }
}

// 组成员下拉填充 (V6.17d): 候选由服务端按组定义算好 (g.candidates) ——
// 与路由层同源 (gateway/group_rules.group_runtime_accepts):
//   tier 精确匹配 / capabilities 子集 / min_context / require_vision(视觉组只收多模态)
//   + 策展 tier 白名单 (旗舰/主力=[T0,T1] 均衡=[T2] 轻量=[T3,T4]
//     视觉=[T0,T1] 轻量视觉=[T2,T3,T4]; 未登记的自定义组不限档)
// 前端不再硬编码规则 —— 组定义改了这里自动跟着改, 也不会选到"路由会跳过"的死成员。
function populateMemberDropdowns(groups) {
    document.querySelectorAll('.ob-add-member').forEach(sel => {
        const gid = sel.dataset.group;
        const g = (groups || []).find(x => x.group_id === gid) || {};
        const cands = g.candidates || [];
        sel.innerHTML = '<option value="">+ 加成员 (选候选模型)…</option>'
            + cands
                .map(m => '<option value="' + esc(m.model_id) + '" data-priority="'
                    + esc(m.suggested_priority != null ? m.suggested_priority : (g.suggested_priority || 100)) + '">'
                    + esc(m.model_id) + ' (' + esc(m.tier || '?')
                    + (m.modality && m.modality !== 'text' ? '/' + esc(m.modality) : '')
                    + (m.capabilities && m.capabilities.length ? '/' + esc(m.capabilities.join(',')) : '') + ')</option>')
                .join('');
        // 选模型时把 priority 输入框预填成该模型的建议值 (同族旧行继承 > 队尾追加)
        sel.onchange = () => {
            const opt = sel.selectedOptions && sel.selectedOptions[0];
            const pri = document.querySelector('.ob-add-priority[data-group="' + gid + '"]');
            if (opt && opt.value && pri && opt.dataset && opt.dataset.priority) pri.value = opt.dataset.priority;
        };
    });
}

async function _groupMutation(refresh) {
    // 变更后: 刷新路由缓存 (立即生效) + 重拉卡片
    try { await authFetch('/dashboard/api/cache/refresh', { method: 'POST' }); } catch (e) { /* 60s 自动刷新兜底 */ }
    if (refresh) refresh();
}

async function seedDefaultGroups(btn) {
    if (btn) btn.disabled = true;
    try {
        const resp = await authFetch('/dashboard/api/onboarding/seed-groups', { method: 'POST' });
        const data = await resp.json().catch(() => ({}));
        if (resp.ok && data.ok) {
            alert('✓ 初始化完成: registry +' + (data.registry_created || 0) + ' 行, 组成员 +' + (data.members_created || 0) + ' 个');
            await _groupMutation(() => loadRegistryModelsCard());
            loadRegistryGroupsCard();
        } else { alert('失败: ' + (data.detail || resp.status)); if (btn) btn.disabled = false; }
    } catch (e) { alert('请求失败: ' + e.message); if (btn) btn.disabled = false; }
}

async function addGroupMember(gid, btn) {
    const sel = document.querySelector('.ob-add-member[data-group="' + gid + '"]');
    const modelId = sel ? sel.value : '';
    if (!modelId) { alert('先在下拉里选一个模型'); return; }
    const priInput = document.querySelector('.ob-add-priority[data-group="' + gid + '"]');
    const priority = priInput && priInput.value !== '' ? parseInt(priInput.value, 10) : undefined;
    if (btn) btn.disabled = true;
    try {
        const payload = { model_id: modelId };
        if (priority !== undefined && !isNaN(priority)) payload.priority = priority;
        const resp = await authFetch('/dashboard/api/onboarding/groups/' + encodeURIComponent(gid) + '/members', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        const data = await resp.json().catch(() => ({}));
        if (resp.ok && data.ok) {
            await _groupMutation(() => loadRegistryGroupsCard());
        } else { alert('加入失败: ' + (data.detail || resp.status)); if (btn) btn.disabled = false; }
    } catch (e) { alert('请求失败: ' + e.message); if (btn) btn.disabled = false; }
}

async function saveGroupMemberPriority(gid, btn) {
    // 行内改位次 (V6.17d): priority 越小越优先
    const row = btn && btn.closest ? btn.closest('tr') : null;
    const input = row ? row.querySelector('.gm-priority') : null;
    if (!input) return;
    const modelId = input.dataset.model;
    const priority = parseInt(input.value, 10);
    if (isNaN(priority)) { alert('priority 须为整数'); return; }
    if (btn) btn.disabled = true;
    try {
        const resp = await authFetch('/dashboard/api/onboarding/groups/' + encodeURIComponent(gid) + '/members/' + encodeURIComponent(modelId), {
            method: 'PATCH', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ priority: priority })
        });
        const data = await resp.json().catch(() => ({}));
        if (resp.ok && data.ok) {
            await _groupMutation(() => loadRegistryGroupsCard());
        } else { alert('保存失败: ' + (data.detail || resp.status)); if (btn) btn.disabled = false; }
    } catch (e) { alert('请求失败: ' + e.message); if (btn) btn.disabled = false; }
}

async function removeGroupMember(gid, mid, btn) {
    if (!confirm('把 ' + mid + ' 移出 ' + gid + '?\n(软删除, 可随时重新加入)')) return;
    if (btn) btn.disabled = true;
    try {
        const resp = await authFetch('/dashboard/api/onboarding/groups/' + encodeURIComponent(gid) + '/members/' + encodeURIComponent(mid), { method: 'DELETE' });
        const data = await resp.json().catch(() => ({}));
        if (resp.ok && data.ok) {
            await _groupMutation(() => loadRegistryGroupsCard());
        } else { alert('移出失败: ' + (data.detail || resp.status)); if (btn) btn.disabled = false; }
    } catch (e) { alert('请求失败: ' + e.message); if (btn) btn.disabled = false; }
}

async function createModelGroup() {
    const gid = (document.getElementById('new-group-id')?.value || '').trim();
    if (!gid) { alert('组ID 必填 (tier:xxx / scene:xxx)'); return; }
    const body = { group_id: gid };
    const dname = document.getElementById('new-group-dname')?.value.trim();
    const fb = document.getElementById('new-group-fallback')?.value;
    if (dname) body.display_name = dname;
    if (fb) body.fallback_group = fb;
    if (document.getElementById('new-group-vision')?.checked) body.require_vision = true;
    try {
        const resp = await authFetch('/dashboard/api/onboarding/groups', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body)
        });
        const data = await resp.json().catch(() => ({}));
        if (resp.ok && data.ok) {
            await _groupMutation(() => loadRegistryGroupsCard());
        } else { alert('创建失败: ' + (data.detail || resp.status)); }
    } catch (e) { alert('请求失败: ' + e.message); }
}




// Phase 3.A: Group 路由命中率渲染 (Dashboard 唯一路径)
function renderGroupRouting(container) {
    try {
        const data = JSON.parse(container.textContent);

        // 1) 顶部 summary 填充
        const summary = data.summary || {};
        const grTotal = document.getElementById('gr-total');
        const grPct = document.getElementById('gr-grouped-pct');
        const grExact = document.getElementById('gr-exact');
        if (grTotal) grTotal.textContent = summary.total_requests ?? 0;
        if (grPct) grPct.textContent = summary.group_routed_pct ?? 0;
        if (grExact) grExact.textContent = summary.exact_model_requests ?? 0;

        const groups = data.groups || [];
        const unmatched = data.unmatched || {};

        if (groups.length === 0 && unmatched.request_count === 0) {
            container.innerHTML = '<p class="loading">近 ' + fmtDays() + ' 天无组路由请求 · 所有请求都是精确模型名</p>';
            return;
        }

        let html = '';

        // 2) 每个 group 一个卡片
        for (const g of groups) {
            const dist = g.model_distribution || [];
            const channels = g.channels_used || [];
            html += `<div class="gr-group-card">
                <h4><code>${esc(g.group_id)}</code>
                    <span class="meta">${esc(g.request_count)} 次 · 估 ${fmtCNY(g.total_cost ?? 0)}</span>
                </h4>`;
            if (dist.length === 0) {
                html += '<p class="meta">无命中明细</p>';
            } else {
                html += '<table><thead><tr><th>实际 model</th><th>次数</th><th>占比</th><th>分布</th></tr></thead><tbody>';
                for (const m of dist) {
                    const pct = m.percentage || 0;
                    const modelName = m.model || "(未知)";
                html += `<tr>
                        <td><code class="${m.model ? 'text-mono' : 'text-muted'}" style="font-size:11px;">${esc(modelName)}</code></td>
                        <td>${esc(m.count)}</td>
                        <td>${esc(pct.toFixed(1))}%</td>
                        <td><div class="bar-track"><div class="bar-fill" style="width:${esc(pct)}%"></div></div></td>
                    </tr>`;
                }
                html += '</tbody></table>';
            }
            if (channels.length > 0) {
                html += `<p class="meta">渠道: ${channels.map(c => `<span class="chip">${esc(c)}</span>`).join(' ')}</p>`;
            }
            html += '</div>';
        }

        // 3) unmatched (精确路由)
        if (unmatched.request_count > 0) {
            const top = unmatched.top_models || [];
            html += `<div class="gr-group-card unmatched">
                <h4>精确模型路由 <span class="meta">${esc(unmatched.request_count)} 次 (group_id 为 NULL)</span></h4>`;
            if (top.length > 0) {
                html += '<table><thead><tr><th>model</th><th>次数</th></tr></thead><tbody>';
                for (const m of top) {
                    const mName = m.model || "(未知)";
                    html += `<tr><td><code class="${m.model ? 'text-mono' : 'text-muted'}" style="font-size:11px;">${esc(mName)}</code></td><td>${esc(m.count)}</td></tr>`;
                }
                html += '</tbody></table>';
            }
            html += '</div>';
        }

        container.innerHTML = html;
    } catch (e) {
        console.error('renderGroupRouting failed:', e);
        container.innerHTML = '<p class="loading">渲染失败: ' + esc(e.message) + '</p>';
    }
}

// 指标统一 Phase 2 (2026-09-05): 组路由从纯 htmx 改为 JS loader
// - 请求带 ?days=fmtDays()，跟随全局时间范围（24h/7d/30d），原来固定后端默认 7 天
// - applyTimeRange 切换范围时会重拉；渲染仍复用 renderGroupRouting (JSON→HTML)
async function loadGroupRouting() {
    const container = document.getElementById("group-routing-list");
    if (!container) return;
    try {
        const resp = await authFetch(`/dashboard/api/stats/group_routing?days=${fmtDays()}`);
        if (!resp.ok) return;
        container.textContent = await resp.text();
        renderGroupRouting(container);
    } catch (e) { console.warn("group routing failed:", e); }
}

// Phase 4 E1: 待确认能力变更队列
const PR_FIELD_LABELS = {
    'create': '新模型入库',
    'metadata': '元信息变更',
    'tier': '档位调整',
    'status': '状态变更',
    'display_name': '显示名变更',
    'context_length': '上下文长度',
    'modality': '多模态变更',
};

// 批准后实际会做什么 (与 db/crud.py:approve_capability_change 的 apply 分支一一对应).
// 只有 tier / create / status 有落库动作, 其余 field 仅结案归档 — 弹窗必须如实说明,
// 否则用户会以为"批准 = 元信息已生效".
const PR_APPLY_NOTES = {
    'tier': 'tier 会写入 ModelRegistry, 并从旧 tier: 组迁移到新组',
    'create': '仅当已有可用渠道价行时才翻为 active; 无价行则保持 inactive',
    'status': '会把模型标记为 deprecated 并出组',
    'display_name': '不会改 ModelRegistry, 仅结案归档 (显示名需在模型管理手动改)',
    'context_length': '不会改 ModelRegistry, 仅结案归档 (上下文长度需手动改)',
    'modality': '不会改 ModelRegistry, 仅结案归档 (模态需手动改)',
    'metadata': '不会改 ModelRegistry, 仅结案归档 (元信息不自动应用)',
};

async function approvePendingReview(logId, fieldChanged, btn) {
    const fieldLabel = PR_FIELD_LABELS[fieldChanged] || fieldChanged || '能力变更';
    const applyNote = PR_APPLY_NOTES[fieldChanged] || '仅结案归档, 不会改动 ModelRegistry';
    if (!confirm(`确定批准 log #${logId} (${fieldLabel}) ?\n\n${applyNote}`)) return;
    try {
        const resp = await authFetch(`/dashboard/api/pending-review/${logId}/approve`, { method: 'POST' });
        const data = await resp.json();
        if (resp.ok) {
            const card = btn.closest('.pr-card');
            // V4.8.6: create 批准后, 如果仍无可用渠道, 提示用户
            if (data.field_changed === 'create' && data.channel_activated === false) {
                alert(`已批准, 但该模型仍无可用渠道 (status=inactive).\n请先在渠道管理中为该模型配置价格, 下次扫描会自动激活.`);
            }
            if (card) card.remove();
            const summary = document.getElementById('pr-summary');
            if (summary) {
                const n = Math.max(0, parseInt(summary.textContent.replace(/\D/g, '') || '0', 10) - 1);
                summary.textContent = `${n} 条待确认`;
            }
        } else {
            alert('批准失败: ' + (data.detail || resp.statusText));
        }
    } catch (e) {
        alert('网络错误: ' + e.message);
    }
}

async function rejectPendingReview(logId, btn) {
    if (!confirm(`确定拒绝 log #${logId} ? 不会修改 ModelRegistry`)) return;
    try {
        const resp = await authFetch(`/dashboard/api/pending-review/${logId}/reject`, { method: 'POST' });
        const data = await resp.json();
        if (resp.ok) {
            const card = btn.closest('.pr-card');
            if (card) card.remove();
            const summary = document.getElementById('pr-summary');
            if (summary) {
                const n = Math.max(0, parseInt(summary.textContent.replace(/\D/g, '') || '0', 10) - 1);
                summary.textContent = `${n} 条待确认`;
            }
        } else {
            alert('拒绝失败: ' + (data.detail || resp.statusText));
        }
    } catch (e) {
        alert('网络错误: ' + e.message);
    }
}

function renderPendingReview(container) {
    try {
        const data = JSON.parse(container.textContent);
        const items = data.items || [];
        if (items.length === 0) {
            container.innerHTML = '<p class="loading">✓ 当前无待确认能力变更</p>';
            return;
        }
        const FIELD_LABELS = PR_FIELD_LABELS;
        let html = `<p class="meta">共 <strong id="pr-summary">${esc(data.count)} 条待确认</strong>，按时间倒序</p>`;
        for (const item of items) {
            const conf = item.confidence || 0;
            const confLabel = item.confidence_level || 'low';
            const confClass = `conf-${confLabel}`;
            const created = item.created_at ? new Date(item.created_at).toLocaleString('zh-CN') : '?';
            // V4.8.6: 渠道来源标签 (provider)
            const providerTag = item.provider
                ? `<span class="pr-provider" title="采集来源渠道">📡 ${esc(item.provider)}</span>`
                : '';
            // new_value 可能是 JSON 串 (field_changed=create/metadata), 格式化展示
            let newVal = item.new_value ?? '(空)';
            let oldVal = item.old_value ?? '(空)';
            // V4.8.6: 解析 new_value JSON, 检测 channel_available 标记
            let channelWarn = '';
            // 2026-11-04 (O1): 启发式解析命中现网模型时, 标明"≈ 已匹配 X"
            let resolvedChip = '';
            try {
                if (typeof newVal === 'string' && newVal.startsWith('{')) {
                    const obj = JSON.parse(newVal);
                    if (obj.channel_available === false) {
                        channelWarn = '<span class="pr-warn" title="当前无 active 渠道为该模型配过价格">⚠️ 无可用渠道</span>';
                    }
                    if (obj.resolved_model_id) {
                        const how = obj.resolved_by ? ` (${obj.resolved_by})` : '';
                        resolvedChip = `<span class="pr-resolved" title="模型名解析${esc(how)}: 批准后本次解析会记为别名, 后续扫描自动命中">≈ 已匹配 ${esc(obj.resolved_model_id)}</span>`;
                    }
                    const parts = [];
                    for (const [k, v] of Object.entries(obj)) {
                        const vs = Array.isArray(v) ? v.join(', ') : String(v);
                        parts.push(`<span class="pr-kv"><span class="pr-k">${esc(k)}</span>: <span class="pr-v">${esc(vs)}</span></span>`);
                    }
                    newVal = parts.join(' ');
                }
                if (typeof oldVal === 'string' && oldVal.startsWith('{')) {
                    const obj = JSON.parse(oldVal);
                    const parts = [];
                    for (const [k, v] of Object.entries(obj)) {
                        const vs = Array.isArray(v) ? v.join(', ') : String(v);
                        parts.push(`${esc(k)}: ${esc(vs)}`);
                    }
                    oldVal = parts.join(' ');
                }
            } catch (_) { /* not JSON, show raw */ }
            html += `<div class="pr-card">
                <div class="pr-row">
                    <code class="pr-model">${esc(item.model_id)}</code>
                    ${item.display_name ? `<span class="pr-display-name">${esc(item.display_name)}</span>` : ''}
                    ${providerTag}
                    ${resolvedChip}
                    ${channelWarn}
                    <span class="pr-field" title="${esc(item.field_changed)}">${esc(FIELD_LABELS[item.field_changed] || item.field_changed)}</span>
                    <span class="pr-old">${oldVal}</span>
                    <span class="pr-arrow">→</span>
                    <span class="pr-new">${newVal}</span>
                    <span class="pr-conf ${confClass}">${esc(conf.toFixed(2))} · ${esc(confLabel)}</span>
                    <span class="pr-time">${esc(created)}</span>
                </div>
                <div class="pr-actions">
                    <button class="btn-approve" onclick="approvePendingReview(${item.id}, '${esc(item.field_changed)}', this)">批准</button>
                    <button class="btn-reject" onclick="rejectPendingReview(${item.id}, this)">拒绝</button>
                </div>
            </div>`;
        }
        container.innerHTML = html;
    } catch (e) {
        console.error('renderPendingReview failed:', e);
        container.innerHTML = '<p class="loading">渲染失败: ' + esc(e.message) + '</p>';
    }
}

// ==== 2026-11-04 (P3): 待确认价行建议 ====
async function approvePriceSuggestion(id, btn) {
    if (!confirm(`批准价行建议 #${id} ?\n\n会写入 price_snapshots 并立即刷该渠道路由缓存`)) return;
    try {
        const resp = await authFetch(`/dashboard/api/price-suggestions/${id}/approve`, { method: 'POST' });
        const data = await resp.json();
        if (!resp.ok) { alert('批准失败: ' + (data.detail || resp.statusText)); return; }
        const card = btn.closest('.pr-card');
        if (card) card.remove();
        const summary = document.getElementById('ps-summary');
        if (summary) {
            const n = Math.max(0, parseInt(summary.textContent.replace(/\D/g, '') || '0', 10) - 1);
            summary.textContent = `${n} 条待确认`;
        }
    } catch (e) { alert('网络错误: ' + e.message); }
}

async function rejectPriceSuggestion(id, btn) {
    if (!confirm(`拒绝价行建议 #${id} ? 不会修改任何价行`)) return;
    try {
        const resp = await authFetch(`/dashboard/api/price-suggestions/${id}/reject`, { method: 'POST' });
        const data = await resp.json();
        if (!resp.ok) { alert('拒绝失败: ' + (data.detail || resp.statusText)); return; }
        const card = btn.closest('.pr-card');
        if (card) card.remove();
        const summary = document.getElementById('ps-summary');
        if (summary) {
            const n = Math.max(0, parseInt(summary.textContent.replace(/\D/g, '') || '0', 10) - 1);
            summary.textContent = `${n} 条待确认`;
        }
    } catch (e) { alert('网络错误: ' + e.message); }
}

function renderPriceSuggestions(container) {
    try {
        const data = JSON.parse(container.textContent);
        const items = data.items || [];
        if (items.length === 0) {
            container.innerHTML = '<p class="loading">✓ 当前无待确认价行建议</p>';
            return;
        }
        const fmtP = (v) => (v === null || v === undefined) ? '—' : String(v);
        let html = `<p class="meta">共 <strong id="ps-summary">${esc(data.count)} 条待确认</strong>，批准后才写入价格表</p>`;
        for (const item of items) {
            const created = item.created_at ? new Date(item.created_at).toLocaleString('zh-CN') : '?';
            const rawTag = item.raw_model_id
                ? `<span class="pr-provider" title="上游线名 (proxy 发这个)">↑ ${esc(item.raw_model_id)}</span>`
                : '';
            const verTag = item.price_type && item.price_type !== 'normal'
                ? `<span class="pr-warn">${esc(item.price_type)}</span>` : '';
            const timeTag = item.time_range && item.time_range !== '全天'
                ? `<span class="pr-provider">${esc(item.time_range)}</span>` : '';
            html += `<div class="pr-card">
                <div class="pr-row">
                    <span class="pr-provider">${esc(item.channel_name || ('ch#' + item.channel_id))}</span>
                    <code class="pr-model">${esc(item.model)}</code>
                    ${rawTag}${verTag}${timeTag}
                    <span class="pr-field">价格</span>
                    <span class="pr-old">${fmtP(item.old_input_price)} / ${fmtP(item.old_output_price)}</span>
                    <span class="pr-arrow">→</span>
                    <span class="pr-new">${fmtP(item.input_price)} / ${fmtP(item.output_price)}</span>
                    <span class="pr-time">${esc(created)}</span>
                </div>
                <div class="pr-actions">
                    <button class="btn-approve" onclick="approvePriceSuggestion(${item.id}, this)">批准</button>
                    <button class="btn-reject" onclick="rejectPriceSuggestion(${item.id}, this)">拒绝</button>
                </div>
            </div>`;
        }
        container.innerHTML = html;
    } catch (e) {
        console.error('renderPriceSuggestions failed:', e);
        container.innerHTML = '<p class="loading">渲染失败: ' + esc(e.message) + '</p>';
    }
}

// ==== 2026-11-04 (P4): 发现但不可路由 — 三态分级 v2 ====
// 口径 (每模型一个桶):
//   A 缺价行·在活跃组  — canonical/raw 都没有 ∧ 在任一活跃组成员里 → 真要处理
//                       (组路由候选只认规范名精确价行, 这个模型组路由永远选不到)
//   B 缺价行·不在组    — 多为退役/虚标旧模型, 建议清理 registry 而不是补价
//   C 仅 raw 键价行    — deepseek-ai/DeepSeek-R1 这类 raw 行: 直接请求走 fuzzy
//                       可路由, 但组路由进不了候选 → 动作=补规范名键 (非"没价")
//   canonical 命中     → 不列
// 页面侧用三个既有端点合成, 不新增后端查询。
// raw 命中判定用"末段相等" (deepseek-ai/DeepSeek-R1 → deepseek-r1): 比服务端
// fuzzy (前缀剥离/共同子串) 保守, 只会把 fuzzy 可路由的误标成缺价, 不会漏报。
// 非聊天类关键词与 gateway/group_rules.NON_CHAT_KW 同源 (展示层过滤)。
const NON_CHAT_KW_JS = [
    'embed', 'rerank', 'asr', 'speech', 'voice', 'tts', 'ocr', 'image',
    'video', 'i2v', 't2v', 'caption', 'kolors', 'lora', 'diffusion',
    'gsr', 'flux', '/wan', 'decision',
];
function isChatModelId(modelId) {
    const low = (modelId || '').toLowerCase();
    return !NON_CHAT_KW_JS.some(k => low.includes(k));
}

function _priceKeyTails(prices) {
    // canonical 键全集 + raw 键尾段全集 (小写)
    const canonical = new Set();
    const rawTails = new Set();
    for (const p of prices || []) {
        for (const key of [p.model, p.raw_model_id]) {
            if (!key) continue;
            const low = key.toLowerCase();
            canonical.add(low);
            rawTails.add(low.split('/').pop());
        }
    }
    return { canonical, rawTails };
}

async function loadUnroutableModels() {
    const container = document.getElementById('unroutable-list');
    if (!container) return;
    try {
        const [regResp, priceResp, groupResp] = await Promise.all([
            authFetch('/dashboard/api/registry/models'),
            authFetch('/dashboard/api/prices'),
            authFetch('/dashboard/api/registry/groups'),
        ]);
        if (!regResp.ok || !priceResp.ok || !groupResp.ok) {
            throw new Error('HTTP ' + regResp.status + '/' + priceResp.status + '/' + groupResp.status);
        }
        const reg = await regResp.json();
        const prices = await priceResp.json();
        const groupsData = await groupResp.json();

        const { canonical, rawTails } = _priceKeyTails(prices);
        const memberSet = new Set();
        for (const g of (groupsData.groups || [])) {
            for (const m of (g.members || [])) memberSet.add(m.model_id);
        }

        const buckets = { a_in_group: [], b_other: [], c_raw_only: [] };
        let nonChat = 0;
        for (const m of (reg.models || [])) {
            if (m.status === 'deprecated') continue;
            if (!isChatModelId(m.model_id)) { nonChat++; continue; }
            const low = m.model_id.toLowerCase();
            if (canonical.has(low)) continue;
            if (rawTails.has(low)) { buckets.c_raw_only.push(m); continue; }
            (memberSet.has(m.model_id) ? buckets.a_in_group : buckets.b_other).push(m);
        }

        const renderTable = (models, hintFn) => {
            let h = '<table class="data-table" style="width:100%;font-size:12px;"><thead><tr>'
                + '<th>model_id</th><th>tier</th><th>状态</th><th>在组</th><th>建议</th>'
                + '</tr></thead><tbody>';
            for (const m of models) {
                h += '<tr>'
                    + '<td><code>' + esc(m.model_id) + '</code></td>'
                    + '<td>' + esc(m.tier || '—') + '</td>'
                    + '<td>' + esc(m.status) + '</td>'
                    + '<td>' + (memberSet.has(m.model_id) ? '✓' : '—') + '</td>'
                    + '<td class="text-muted">' + esc(hintFn(m)) + '</td>'
                    + '</tr>';
            }
            return h + '</tbody></table>';
        };

        const aHint = (m) => m.status === 'active'
            ? '真·缺价行: 组路由选不到它 — 确认渠道供应后配规范名价行'
            : '真·缺价行: 先确认渠道真供应, 再配价行 (无渠道保持 inactive)';
        const bHint = () => '多为退役/虚标旧模型: 不建议盲目补价, 建议清理 registry 或忽略';
        const cHint = (m) => '仅 raw 键价行 (fuzzy 可路由): 补规范名键后才能进组路由候选';

        let html = `<p class="meta">缺价行 <strong>${buckets.a_in_group.length + buckets.b_other.length}</strong>`
            + ` (在活跃组 <strong class="text-danger">${buckets.a_in_group.length}</strong>)`
            + ` · 仅 raw 键 ${buckets.c_raw_only.length}`
            + (nonChat ? ` · 另有 ${nonChat} 个非聊天类(向量/重排/生图等)未列` : '')
            + '</p>';

        if (buckets.a_in_group.length) {
            html += '<div style="font-weight:600;font-size:12px;margin:6px 0 2px;">'
                + `A · 缺价行且在活跃组 (${buckets.a_in_group.length}) — 优先处理</div>`;
            html += renderTable(buckets.a_in_group, aHint);
        }
        const details = (open, title, body) => '<details' + (open ? ' open' : '') + ' style="margin-top:8px;">'
            + '<summary style="cursor:pointer;font-size:12px;font-weight:600;">' + title + '</summary>'
            + '<div style="margin-top:4px;">' + body + '</div></details>';

        html += details(false,
            `B · 缺价行但不在任何组 (${buckets.b_other.length}) — 多为旧模型, 默认折叠`,
            buckets.b_other.length ? renderTable(buckets.b_other, bHint) : '<p class="meta">无</p>');
        html += details(false,
            `C · 仅 raw 键价行 — fuzzy 可路由但进不了组路由候选 (${buckets.c_raw_only.length})`,
            buckets.c_raw_only.length ? renderTable(buckets.c_raw_only, cHint) : '<p class="meta">无</p>');

        if (!buckets.a_in_group.length && !buckets.b_other.length && !buckets.c_raw_only.length) {
            html = '<p class="loading">✓ registry 内聊天模型都有 canonical 价行</p>';
        }
        container.innerHTML = html;
    } catch (e) {
        container.innerHTML = '<p class="error">加载失败: ' + esc(e.message) + '</p>';
    }
}

// V4.8.4: 低置信度优惠审查队列
function renderPromotionReview(container) {
    try {
        const data = JSON.parse(container.textContent);
        const items = data.items || [];
        if (items.length === 0) {
            container.innerHTML = '<p class="loading">✓ 当前无待审低置信度优惠</p>';
            return;
        }
        let html = `<p class="meta">共 <strong>${esc(data.count)} 条待审</strong>，按时间倒序</p>`;
        for (const item of items) {
            const conf = item.confidence || 0;
            const confLabel = item.confidence_level || 'low';
            const created = item.created_at ? new Date(item.created_at).toLocaleString('zh-CN') : '?';
            html += `<div class="pr-card">
                <div class="pr-row">
                    <code class="pr-model">${esc(item.provider)}</code>
                    <span class="pr-display-name">${esc(item.title || '(无标题)')}</span>
                    <span class="pr-conf conf-${esc(confLabel)}">${esc(conf.toFixed(2))} · ${esc(confLabel)}</span>
                    <span class="pr-time">${esc(created)}</span>
                </div>
                ${item.summary ? `<div class="pr-summary">${esc(item.summary)}</div>` : ''}
                ${item.url ? `<div class="pr-summary"><a href="${esc(item.url)}" target="_blank">${esc(item.url)}</a></div>` : ''}
                <div class="pr-actions">
                    <button class="btn-approve" onclick="approvePromotionReview(${esc(item.id)}, this)">批准入库</button>
                    <button class="btn-reject" onclick="rejectPromotionReview(${esc(item.id)}, this)">拒绝</button>
                </div>
            </div>`;
        }
        container.innerHTML = html;
    } catch (e) {
        console.error('renderPromotionReview failed:', e);
        container.innerHTML = '<p class="loading">渲染失败: ' + esc(e.message) + '</p>';
    }
}

async function approvePromotionReview(reviewId, btn) {
    if (!confirm(`确定批准 #${reviewId} 入库? 将写入 Promotion 表`)) return;
    try {
        const resp = await authFetch(`/dashboard/api/promotion-reviews/${reviewId}/approve`, { method: 'POST' });
        const data = await resp.json();
        if (resp.ok) {
            const card = btn.closest('.pr-card');
            if (card) card.remove();
        } else {
            alert('批准失败: ' + (data.detail || resp.statusText));
        }
    } catch (e) {
        alert('网络错误: ' + e.message);
    }
}

async function rejectPromotionReview(reviewId, btn) {
    if (!confirm(`确定拒绝 #${reviewId}? 不入库, 记录保留`)) return;
    try {
        const resp = await authFetch(`/dashboard/api/promotion-reviews/${reviewId}/reject`, { method: 'POST' });
        const data = await resp.json();
        if (resp.ok) {
            const card = btn.closest('.pr-card');
            if (card) card.remove();
        } else {
            alert('拒绝失败: ' + (data.detail || resp.statusText));
        }
    } catch (e) {
        alert('网络错误: ' + e.message);
    }
}

// Phase 4 E3: 跨源分歧
async function resolveCrossSource(discrepancyId, btn, ignored) {
    const action = ignored ? '忽略' : '拍板';
    if (!confirm(`确定${action} discrepancy #${discrepancyId} ?`)) return;
    let resolvedValue = '';
    if (!ignored) {
        resolvedValue = prompt('请输入最终值 (capabilities 请用 JSON 数组)', 'T3');
        if (resolvedValue === null) return;
    } else {
        resolvedValue = '(ignored)';
    }
    const note = prompt('备注 (可空)', '');
    try {
        const resp = await authFetch(`/dashboard/api/cross-source/discrepancies/${discrepancyId}/resolve`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                resolved_value: resolvedValue,
                resolved_note: note || null,
                ignored: ignored,
            }),
        });
        const data = await resp.json();
        if (resp.ok) {
            const card = btn.closest('.cs-card');
            if (card) card.remove();
            const summary = document.getElementById('cs-summary');
            if (summary) {
                const n = Math.max(0, parseInt(summary.textContent.replace(/\D/g, '') || '0', 10) - 1);
                summary.textContent = `${n} 条待处理`;
            }
        } else {
            alert('操作失败: ' + (data.detail || resp.statusText));
        }
    } catch (e) {
        alert('网络错误: ' + e.message);
    }
}

async function runCrossSourceDetection(btn) {
    btn.disabled = true;
    const result = document.getElementById('detection-result');
    result.textContent = '检测中...';
    try {
        const resp = await authFetch('/dashboard/api/cross-source/run-detection', { method: 'POST' });
        const data = await resp.json();
        if (resp.ok) {
            result.textContent = `本次: ${data.total_models} 个 model · ${data.with_discrepancy} 个分歧 · ${data.recorded} 条入库`;
        } else {
            result.textContent = '失败: ' + (data.detail || resp.statusText);
        }
    } catch (e) {
        result.textContent = '网络错误: ' + e.message;
    } finally {
        btn.disabled = false;
    }
}

function renderCrossSource(container) {
    try {
        const data = JSON.parse(container.textContent);
        const items = data.items || [];
        if (items.length === 0) {
            container.innerHTML = '<p class="loading">✓ 当前无跨源分歧</p>';
            return;
        }
        let html = `<p class="meta">共 <strong id="cs-summary">${esc(data.count)} 条待处理</strong>，按分歧程度排序</p>`;
        for (const item of items) {
            const score = item.discrepancy_score || 0;
            const scoreLabel = score >= 0.9 ? '高' : score >= 0.6 ? '中' : '低';
            const scoreClass = score >= 0.9 ? 'conf-high' : score >= 0.6 ? 'conf-medium' : 'conf-low';
            const sources = item.sources || [];
            // 按 value 分组显示
            const byValue = {};
            for (const s of sources) {
                const v = String(s.value ?? '(空)');
                if (!byValue[v]) byValue[v] = [];
                byValue[v].push(s);
            }
            let sourcesHtml = '';
            for (const [v, entries] of Object.entries(byValue)) {
                const chips = entries.map(e =>
                    `<span class="chip">${esc(e.source)}<span class="conf-mini">${e.confidence != null ? '·' + esc(e.confidence.toFixed(2)) : ''}</span></span>`
                ).join(' ');
                sourcesHtml += `<div class="cs-value-row"><code>${esc(v)}</code>${chips}</div>`;
            }
            html += `<div class="cs-card">
                <div class="cs-row">
                    <code class="cs-model">${esc(item.model_id)}</code>
                    <span class="cs-field">${esc(item.field_changed)}</span>
                    <span class="pr-conf ${scoreClass}">分歧 ${esc(score.toFixed(2))} · ${esc(scoreLabel)}</span>
                </div>
                <div class="cs-sources">${sourcesHtml}</div>
                <div class="pr-actions">
                    <button class="btn-approve" onclick="resolveCrossSource(${item.id}, this, false)">拍板</button>
                    <button class="btn-reject" onclick="resolveCrossSource(${item.id}, this, true)">忽略</button>
                </div>
            </div>`;
        }
        container.innerHTML = html;
    } catch (e) {
        console.error('renderCrossSource failed:', e);
        container.innerHTML = '<p class="loading">渲染失败: ' + esc(e.message) + '</p>';
    }
}

// 阶段1/2 (2026-08-14) 死代码已移除: loadDataFreshness / loadCacheStats / 旧版 loadSuggestions
// 指向不存在的 df-* / cache-* / sg-* IDs, 现役实现为 loadJobsHealth (含新鲜度) /
// loadCacheStatsList / loadSuggestionsList (见下方)。
// 方案A (2026-08-14): 模型分组建议 — 批准/拒绝/一键应用动作保留, 列表由 loadSuggestionsList 渲染
// 2026-12-09: 三处修复 — ① fetch 异常原先静默吞掉 (如服务重启窗口内点按钮会"没反应",
// 看起来像批准了其实没发出去) → 显式 alert; ② 动作后同步刷顶栏 badge (原先等 30s 轮询);
// ③ alert 说明两步流程: 批准只改状态, 「一键应用已批准」才真正改库
async function approveSuggestion(type, id) {
    const isPrice = (type === 'price');
    const tip = isPrice
        ? '批准此价行建议? 批准后立即写价行并刷新路由缓存'
        : `批准此建议? (来源=${type}, id=${id})\n批准后下次 "一键应用" 会真正改 db`;
    if (!confirm(tip)) return;
    try {
        const resp = await authFetch(`/dashboard/api/suggestions/unified/${type}/${id}/approve`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({reviewed_by: 'dashboard_user'}),
        });
        if (resp.ok) {
            const d = await resp.json().catch(() => ({}));
            if (isPrice) {
                alert('已批准并生效 (价行已写)' + (d.cache_refreshed === false ? ' — 路由缓存刷新失败, 请手动刷新' : ''));
            } else {
                alert('已批准 (待应用) — 点「一键应用已批准」后才会真正改库');
            }
            loadSuggestionsList();
            refreshBadges();
        } else {
            alert('失败: ' + resp.statusText);
        }
    } catch (e) {
        alert('批准失败 (请求未发出/网络异常, 建议未变): ' + e);
    }
}

async function rejectSuggestion(type, id) {
    if (!confirm(`拒绝此建议? (来源=${type}, id=${id})`)) return;
    try {
        const resp = await authFetch(`/dashboard/api/suggestions/unified/${type}/${id}/reject`, {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({reviewed_by: 'dashboard_user'}),
        });
        if (resp.ok) {
            alert('已拒绝');
            loadSuggestionsList();
            refreshBadges();
        } else {
            alert('失败: ' + resp.statusText);
        }
    } catch (e) {
        alert('拒绝失败 (请求未发出/网络异常, 建议未变): ' + e);
    }
}

async function applyAllSuggestions() {
    if (!confirm('一键应用所有已批准建议?\n\n此操作会直接改 db (tier / group_member), 不可逆\n\n建议先 review 列表再 apply')) return;
    try {
        const resp = await authFetch('/dashboard/api/suggestions/apply-all', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({min_confidence: 0.0, reviewed_by: 'dashboard_user'}),
        });
        if (!resp.ok) { alert('失败: ' + resp.statusText); return; }
        const data = await resp.json();
        const errors = data.errors || [];
        const skipped = (data.skipped || []).map(x => String(x).replace(/^(model|group) \d+: /, ''));
        const lines = [`model: ${data.applied_model}`, `group: ${data.applied_group}`];
        if (skipped.length) {
            // SKIP = 后端什么都没改 (组已不存在/已非活跃成员), 建议保持"已批准"待人工处理
            lines.push(`未应用 (保持已批准): ${skipped.length}`, ...skipped.map(x => '  - ' + x));
        }
        lines.push(`errors: ${errors.length}`, ...errors.map(x => '  - ' + x));
        if (!data.applied_model && !data.applied_group && !skipped.length && !errors.length) {
            lines.push('', '没有"已批准"的建议 — 列表里的都是待审(pending), 需先逐条点「批准」');
        }
        alert('应用完成:\n' + lines.join('\n'));
        loadSuggestionsList();
        refreshBadges();
    } catch (e) {
        alert('应用失败 (请求未发出/网络异常, 库未改): ' + e);
    }
}

// 建议的"变更"一行: current → suggested; 入组/移出组只显示目标组
function _suggestionChangeText(s) {
    if (s.change_type === 'remove_from_group') return '移出 ' + (s.suggested_value || s.current_value || '—');
    if (s.change_type === 'add_to_group') return '加入 ' + (s.suggested_value || '—');
    const cur = s.current_value || '—';
    const nxt = s.suggested_value || '—';
    return cur === nxt ? nxt : cur + ' → ' + nxt;
}

// ============================================================
// V4.5: 周报查看页 (与 dashboard/static/index.html #weekly-report-section 配套)
// ============================================================

async function loadReportsList() {
    // 加载 reports/ 下所有周报元信息, 填充 select options + meta
    const sel = document.getElementById('report-select');
    const meta = document.getElementById('report-meta');
    if (!sel || !meta) return;
    try {
        const resp = await authFetch('/dashboard/api/reports');
        const data = await resp.json();

        // 清空, 重建 options (保留 "最新" 默认项)
        sel.innerHTML = '<option value="latest">最新</option>';
        (data.reports || []).forEach(r => {
            const opt = document.createElement('option');
            opt.value = r.date;
            opt.textContent = r.date;
            sel.appendChild(opt);
        });

        if (data.latest && data.latest.modified_at) {
            const m = new Date(data.latest.modified_at * 1000);
            meta.textContent = `最新报告生成于 ${m.toLocaleString('zh-CN')} · 共 ${data.count} 期`;
        } else {
            meta.textContent = `未生成过周报 — 请先跑 python scripts/generate_weekly_report.py`;
        }
    } catch (e) {
        meta.textContent = `加载周报列表失败: ${e.message}`;
    }
}

function renderReportHTML(content, html) {
    // V4.8.6: 服务端返回 <pre class='report-md'> 包裹的原始 markdown,
    // 剥离包裹后统一走 marked.parse (loadWeeklyReport / loadWeeklyReportLatest 共用)
    let md = html;
    if (html.includes("<pre class='report-md'>")) {
        const doc = new DOMParser().parseFromString(html, 'text/html');
        md = (doc.querySelector('pre.report-md') || {}).textContent || html;
    }
    if (typeof marked !== 'undefined' && md &&
        (md.includes('# ') || md.includes('## ') || md.includes('### ') || md.includes('**'))) {
        content.innerHTML = marked.parse(md);
    } else {
        content.innerHTML = md ? `<pre class="report-md">${esc(md)}</pre>` : '<p class="error">报告内容为空</p>';
    }
}

function loadWeeklyReport(value) {
    // select 切换时调 — value="latest" 拿 latest, 否则拿指定日期
    const url = value === 'latest' || !value
        ? '/dashboard/api/reports/latest'
        : '/dashboard/api/reports/' + value;
    const content = document.getElementById('weekly-report-content');
    if (!content) return;
    content.innerHTML = '<p class="loading">加载中...</p>';
    authFetch(url)
        .then(r => {
            if (!r.ok) throw new Error(`HTTP ${r.status}`);
            return r.text();
        })
        .then(html => {
            renderReportHTML(content, html);
        })
        .catch(e => {
            content.innerHTML = `<p class="error">加载周报失败: ${esc(e.message)}</p>`;
        });
}

// (loadReportsList 由情报页调度器拉起, 不再挂全局 DOMContentLoaded — Phase 3a)

// ============================================================
// V4.6: Dashboard 账号管理 (列表 / 加 / 启停 / 轮换 / 过期扫描)
// 与 dashboard/routes.py /api/accounts/* 配套
// ============================================================

async function loadActiveChannels() {
    // 填充加账号表单的 provider select — 两段式:
    // 已有渠道 (原行为) + 渠道目录未建渠道 (标"新渠道", 提交走 onboarding 一条龙)
    const sel = document.getElementById('acct-provider');
    if (!sel) return;
    try {
        const resp = await authFetch('/dashboard/api/channels/active');
        const data = await resp.json();
        const existing = new Set((data.channels || []).map(ch => ch.provider));
        window._aimcExistingProviders = existing;  // submitNewAccount 分流用
        sel.innerHTML = '<option value="">-- 选择 provider --</option>';
        (data.channels || []).forEach(ch => {
            const opt = document.createElement('option');
            opt.value = ch.provider;
            opt.textContent = `${ch.provider} (${ch.name})`;
            sel.appendChild(opt);
        });
        // 渠道目录补全 (channels_catalog 元数据随 onboarding status 下发)
        try {
            const obResp = await authFetch('/dashboard/api/onboarding/status');
            if (obResp.ok) {
                const ob = await obResp.json();
                let added = 0;
                (ob.catalog || []).forEach(ch => {
                    if (existing.has(ch.key)) return;
                    const opt = document.createElement('option');
                    opt.value = ch.key;
                    opt.textContent = `${ch.key} — 新渠道 (保存时自动建渠道+价格行)`;
                    sel.appendChild(opt);
                    added++;
                });
                if (!added) {
                    const og = document.createElement('optgroup');
                    og.label = '(目录渠道已全部创建)';
                    sel.appendChild(og);
                }
            }
        } catch (e) { /* 目录拉取失败不影响原有下拉 */ }
    } catch (e) {
        sel.innerHTML = `<option value="">加载失败: ${esc(e.message)}</option>`;
    }
}

async function loadAccounts() {
    const container = document.getElementById('accounts-list');
    const meta = document.getElementById('accounts-meta');
    if (meta) meta.textContent = '加载中...';
    try {
        const resp = await authFetch('/dashboard/api/accounts');
        const data = await resp.json();
        renderAccounts(data);
        if (meta) {
            const items = data.accounts || [];
            const active = items.filter(a => a.status === 'active').length;
            const byProvider = {};
            for (const a of items) {
                byProvider[a.provider] = (byProvider[a.provider] || 0) + 1;
            }
            const providerSummary = Object.entries(byProvider)
                .sort((a, b) => b[1] - a[1])
                .map(([p, n]) => p + '=' + n)
                .join(', ');
            meta.textContent = '共 ' + data.count + ' 个账号 · ' + active + ' 个 active · ' + providerSummary;
        }
    } catch (e) {
        if (meta) meta.textContent = '加载失败: ' + e.message;
        if (container) container.innerHTML = '<p class="error">加载失败: ' + e.message + '</p>';
    }
}

function renderAccounts(data) {
    const container = document.getElementById('accounts-list');
    if (!container) return;
    const items = data.accounts || [];
    if (items.length === 0) {
        container.innerHTML = '<p class="loading">当前无账号 — 点上方 "+ 加新账号" 添加</p>';
        return;
    }
    // 限额预警 (原独立卡, 2026-09-05 并入): 非 active 或配额>=80% 计入"需关注"
    const QUOTA_WARN_PCT = 80;
    const needsAttention = (a) => (a.status && a.status !== 'active') || (a.quota_pct != null && a.quota_pct >= QUOTA_WARN_PCT);
    const byProvider = {};
    for (const a of items) {
        byProvider[a.provider] = (byProvider[a.provider] || 0) + 1;
    }
    const multiProvider = Object.entries(byProvider).filter((kv) => kv[1] > 1);
    let explanation = '';
    if (multiProvider.length > 0) {
        explanation = '<div class="info-banner"><strong>💡 多账号说明:</strong> ';
        explanation += multiProvider.map(function(kv){return kv[0] + ' 有 <strong>' + kv[1] + '</strong> 个账号'}).join('，');
        explanation += ' 用于分散频限 + 故障转移。<br>';
        explanation += '重复的 <code>test_01</code> 是手动测试用的多账号，可在操作列禁用不需要的。</div>';
    }
    const warnedCount = items.filter(needsAttention).length;
    if (warnedCount > 0) {
        explanation += '<div class="mt-sm" style="font-size:12px;color:var(--color-warning);">⚠️ ' + warnedCount + ' 个账号需关注 (非 active 或配额 ≥' + QUOTA_WARN_PCT + '%，已置顶)</div>';
    }
    // 非 active 置顶 (expired/error 最前), 其余保持 id 序
    const sev = (s) => (s === 'expired' || s === 'error' ? 0 : s === 'exhausted' ? 1 : s && s !== 'active' ? 2 : 3);
    const sorted = items.slice().sort((x, y) => sev(x.status) - sev(y.status));
    let html = explanation + '<div class="scroll-y-300"><table><thead><tr><th>ID</th><th>账号名</th><th>状态</th><th>已用/总额</th><th>过期</th><th>Key</th><th>备注</th><th>操作</th></tr></thead><tbody>';
    for (const a of sorted) {
        const quota = a.quota_total
            ? a.quota_used.toLocaleString() + ' / ' + a.quota_total.toLocaleString() + ' (' + (a.quota_pct || 0) + '%)'
            : '-';
        const quotaHot = a.quota_pct != null && a.quota_pct >= QUOTA_WARN_PCT;
        const expires = a.expires_at ? a.expires_at.slice(0, 10) : '-';
        const notes = a.notes || '';
        const status = a.status;
        const actions = [];
        if (status !== "active") {
            actions.push('<button class="btn-sm btn-enable" data-action="enable" data-id="' + a.id + '">启用</button>');
        } else {
            actions.push('<button class="btn-sm btn-disable" data-action="disable" data-id="' + a.id + '">禁用</button>');
        }
        actions.push('<button class="btn-sm btn-rotate" data-action="rotate" data-id="' + a.id + '">轮换</button>');
        html += '<tr>'
            + '<td>' + a.id + '</td>'
            + '<td><code>' + a.provider + '/' + esc(a.account_name) + '</code></td>'
            + '<td class="status-' + status + '">' + status + '</td>'
            + '<td' + (quotaHot ? ' style="color:var(--color-warning);font-weight:600;"' : '') + '>' + quota + '</td>'
            + '<td>' + expires + '</td>'
            + '<td><code class="key-display">' + esc(a.key_display) + '</code></td>'
            + '<td class="notes">' + esc(notes) + '</td>'
            + '<td class="row-actions">' + actions.join(' ') + '</td>'
            + '</tr>';
    }
    html += '</tbody></table>';
    container.innerHTML = html;
}



async function toggleAccount(accountId, newStatus, btn) {
    if (!confirm(`确定将账号 #${accountId} 切换为 ${newStatus}?`)) return;
    btn.disabled = true;
    try {
        const resp = await authFetch(`/dashboard/api/accounts/${accountId}/${newStatus === 'active' ? 'enable' : 'disable'}`, {
            method: 'POST',
        });
        const data = await resp.json();
        if (resp.ok) {
            await loadAccounts();
        } else {
            alert('操作失败: ' + (data.detail || resp.statusText));
            btn.disabled = false;
        }
    } catch (e) {
        alert('网络错误: ' + e.message);
        btn.disabled = false;
    }
}

async function rotateAccountKey(accountId, btn) {
    const newKey = prompt(`为账号 #${accountId} 输入新 API Key\n(明文仅本次提交到后端, 加密入库)`);
    if (!newKey) return;
    btn.disabled = true;
    try {
        const resp = await authFetch(`/dashboard/api/accounts/${accountId}/rotate`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ api_key: newKey }),
        });
        const data = await resp.json();
        if (resp.ok) {
            await loadAccounts();
        } else {
            alert('轮换失败: ' + (data.detail || resp.statusText));
            btn.disabled = false;
        }
    } catch (e) {
        alert('网络错误: ' + e.message);
        btn.disabled = false;
    }
}

async function submitNewAccount() {
    const provider = document.getElementById('acct-provider').value;
    const name = document.getElementById('acct-name').value.trim();
    const apiKey = document.getElementById('acct-api-key').value;
    const quotaTotalRaw = document.getElementById('acct-quota-total').value;
    const expiresAt = document.getElementById('acct-expires-at').value;
    const notes = document.getElementById('acct-notes').value.trim();
    const feedback = document.getElementById('acct-add-feedback');

    if (!provider) { feedback.textContent = '❌ 请选择 provider'; feedback.className = 'feedback error'; return; }
    if (!name) { feedback.textContent = '❌ 请输入账号名'; feedback.className = 'feedback error'; return; }
    if (!apiKey) { feedback.textContent = '❌ 请输入 API Key'; feedback.className = 'feedback error'; return; }

    const payload = { provider, name, api_key: apiKey };
    if (quotaTotalRaw) payload.quota_total = parseInt(quotaTotalRaw, 10);
    if (expiresAt) payload.expires_at = expiresAt;
    if (notes) payload.notes = notes;

    // 分流: 渠道不存在 → onboarding 端点 (建渠道+价格行+配额+账号+模型组种子);
    // 已存在 → 原 /api/accounts
    const isNewChannel = !(window._aimcExistingProviders || new Set()).has(provider);
    const submitUrl = isNewChannel
        ? '/dashboard/api/onboarding/channels/' + encodeURIComponent(provider)
        : '/dashboard/api/accounts';

    feedback.textContent = isNewChannel ? '提交中... (新渠道: 自动建渠道+价格行+默认模型组)' : '提交中...';
    feedback.className = 'feedback';
    try {
        const resp = await authFetch(submitUrl, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        });
        const data = await resp.json();
        if (resp.ok) {
            const acctName = (data.account && data.account.account_name) || data.account || name;
            const seedNote = data.seed ? ` · 模型组种子: registry+${data.seed.registry_created} 成员+${data.seed.members_created}` : '';
            feedback.textContent = `✅ 创建成功 (${acctName})${seedNote}`;
            feedback.className = 'feedback success';
            // 清空表单
            document.getElementById('acct-name').value = '';
            document.getElementById('acct-api-key').value = '';
            document.getElementById('acct-quota-total').value = '';
            document.getElementById('acct-expires-at').value = '';
            document.getElementById('acct-notes').value = '';
            await loadAccounts();
        } else {
            feedback.textContent = '❌ ' + (data.detail || resp.statusText);
            feedback.className = 'feedback error';
        }
    } catch (e) {
        feedback.textContent = '❌ 网络错误: ' + e.message;
        feedback.className = 'feedback error';
    }
}

async function triggerExpireCheck() {
    if (!confirm('扫描并标记所有 expires_at < now 的账号为 expired?')) return;
    try {
        const resp = await authFetch('/dashboard/api/accounts/expire-check', { method: 'POST' });
        const data = await resp.json();
        if (resp.ok) {
            alert(`扫描完成 — ${data.expired_count} 个账号标记为 expired`);
            await loadAccounts();
        } else {
            alert('扫描失败: ' + (data.detail || resp.statusText));
        }
    } catch (e) {
        alert('网络错误: ' + e.message);
    }
}

// (htmx accounts-list afterSwap 已随 htmx 移除 — loadAccounts 自带渲染, Phase 3a)

// 页面加载时拉 active channels 填表单


// 阶段P0-UI (2026-08-16): dashboard redesign JS
// - loadOverviewKPIs: 顶部 4 KPI 卡片 + status bar
// - filterChannels/filterRegistry: 搜索过滤
// - 调度任务健康卡已合并数据新鲜度 (loadJobsHealth, 2026-11-04)
// - keydown listener: r / a / / / ? 快捷键

async function loadOverviewKPIs() {
    try {
        const [cacheResp, usageResp] = await Promise.all([
            authFetch(`/dashboard/api/cache/stats?days=${fmtDays()}`),
            authFetch(`/dashboard/api/usage/summary?days=${fmtDays()}`),
        ]);
        const cache = cacheResp.ok ? await cacheResp.json() : {by_channel: [], hit_rate_pct: 0, saved_cost_cny: 0};
        const usage = usageResp.ok ? await usageResp.json() : [];
        const totalInput = (usage || []).reduce((s, r) => s + (r.total_input_tokens || 0), 0);
        const totalReq = (usage || []).reduce((s, r) => s + (r.request_count || 0), 0);
        const set = (id, v) => { const e = document.getElementById(id); if (e) e.textContent = v; };
        set("kpi-tokens", fmtTokens(totalInput));
        set("kpi-requests", fmtNum(totalReq));
        set("kpi-cache-rate", fmtPct(cache.hit_rate_pct, totalInput > 0));
        set("kpi-saved", fmtCNY(cache.saved_cost_cny));
        // 指标统一 (2026-09-05): 状态栏不再展示业务金额/比率 — Cache 三指标只在 KPI 卡出现,
        // 避免与 Cache 节省明细/成本审计同屏双入口歧义; 状态栏文案由 syncRangeLabels 维护
    } catch (e) { console.warn("Overview KPIs failed:", e); }
}

function filterChannels() {
    const input = document.getElementById("search-channels");
    const q = input ? input.value : "";
    // 只过滤 tbody: thead 行不含查询词, 一并过滤会把表头藏掉; 价格表同卡, 搜索一并覆盖
    document.querySelectorAll("#channels-list tbody tr, #prices-list tbody tr").forEach(tr => {
        tr.style.display = (!q || tr.textContent.toLowerCase().includes(q.toLowerCase())) ? "" : "none";
    });
}

function filterRegistry() {
    const input = document.getElementById("search-registry");
    const q = input ? input.value : "";
    document.querySelectorAll("#registry-models-list tr").forEach(tr => {
        tr.style.display = (!q || tr.textContent.toLowerCase().includes(q.toLowerCase())) ? "" : "none";
    });
}

document.addEventListener("keydown", (e) => {
    const tag = e.target.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
    if (e.target.isContentEditable) return;
    if (e.ctrlKey || e.metaKey) return;
    if (e.key === "r") { e.preventDefault(); location.reload(); }
    else if (e.key === "a") { e.preventDefault(); if (typeof applyAllSuggestions === "function") applyAllSuggestions(); }
    else if (e.key === "/") { e.preventDefault(); const s = document.getElementById("search-channels"); if (s) s.focus(); }
    else if (e.key === "?") { e.preventDefault(); const el = document.getElementById("shortcut-hint"); if (el) el.style.opacity = (el.style.opacity === "1" ? "0.3" : "1"); }
});

// Phase 3a: 唯一启动入口 — 时间范围还原 → 页面调度器 → 顶栏 badge 常驻轮询
// (原 8 处 DOMContentLoaded + 3 处 setInterval 全部收编进 PAGE_ROUTES 调度器, 见文件末尾)
document.addEventListener("DOMContentLoaded", () => {
    initTimeRange();
    initNav();
    refreshBadges();
    setInterval(refreshBadges, 30000);
});

// === 阶段P0-UI v2 (2026-08-16): 修复旧函数死引用 + 接管 htmx 自动渲染 ===

// (a) 删除旧的 DOMContentLoaded hooks - 它们指向不存在 IDs 的元素
//   - loadDataFreshness (line 507) -> df-total/df-healthy 不存在
//   - loadSuggestions (line 636) -> sg-pending/sg-approved/sg-applied 不存在
//   - loadCacheStats (line 542) -> cache-saved/cache-tokens/cache-hit-pct 不存在; cache-by-channel / cache-by-model 也不存在
//   - loadUsageChart (line 587) -> usage-chart canvas 不存在
// 替代: 我们直接 fetch + 渲染到新 IDs (kpi-* / cache-by-channel / usage-list / suggestions-list / group-routing-list / channels-list)

// (b) 新 loadUsageChart 替代 (渲染 usage-list 表格 + 每日请求柱图)
let _usageBarChart = null;

// V6.3 F7 图-表联动: 双向 hover 高亮 — 图 hover 高亮表行, 表行 hover 高亮图元素。
// chart.setActiveElements 为 Chart.js 4.4.0 内置, 纯前端 class 切换, 无新请求。
function _chartTableLink(chart, tableEl) {
    if (!chart || !tableEl) return;
    const rows = tableEl.querySelectorAll('tbody tr');
    const highlightRow = (idx) => {
        rows.forEach((r, i) => r.classList.toggle('hl', i === idx));
    };
    chart.options.onHover = (evt, elements) => {
        const idx = elements.length ? elements[0].index : -1;
        highlightRow(idx);
        // 离开图表区域时清除表高亮 (elements 为空即未命中任何数据元素)
        if (idx === -1) chart.setActiveElements([]);
    };
    rows.forEach((row, i) => {
        row.addEventListener('mouseenter', () => {
            if (i >= chart.data.labels.length) return;
            chart.setActiveElements([{ datasetIndex: 0, index: i }]);
            chart.tooltip.setActiveElements([{ datasetIndex: 0, index: i }], {
                x: (row.getBoundingClientRect().left || 0),
                y: (row.getBoundingClientRect().top || 0),
            });
            chart.update('none');
        });
        row.addEventListener('mouseleave', () => {
            chart.setActiveElements([]);
            chart.tooltip.setActiveElements([], { x: 0, y: 0 });
            chart.update('none');
        });
    });
}

async function loadUsageChart() {
    try {
        const resp = await authFetch(`/dashboard/api/usage/summary?days=${fmtDays()}`);
        if (!resp.ok) return;
        const data = await resp.json();
        const list = document.getElementById("usage-list");
        if (!list) return;
        if (!data || data.length === 0) {
            list.innerHTML = '<div class="empty">暂无用量数据</div>';
            if (_usageBarChart) { _usageBarChart.destroy(); _usageBarChart = null; }
            return;
        }
        // 每日请求柱图 (Phase 3 数据表现形式: 时间序列用柱, 明细用表)
        const barCanvas = document.getElementById("usage-bar-chart");
        if (barCanvas) {
            if (_usageBarChart) _usageBarChart.destroy();
            _usageBarChart = new Chart(barCanvas, {
                type: 'bar',
                data: {
                    labels: data.map(d => fmtDays() === 1 ? (d.date || '').slice(11, 16) : (d.date || '').slice(5)),
                    datasets: [{
                        label: '请求数',
                        data: data.map(d => d.request_count || 0),
                        backgroundColor: _cssColor('--color-info', 0.7),
                        borderRadius: 3,
                    }]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    plugins: { legend: { display: false } },
                    scales: {
                        x: { ticks: { color: _cssVar('--text-muted') }, grid: { display: false } },
                        y: { ticks: { color: _cssVar('--text-muted') }, grid: { color: _cssVar('--border-muted') }, beginAtZero: true }
                    }
                }
            });
        }
        // V6.x: 思考列 = reasoning_tokens 合计 (NULL 行不参与 SUM, 0=上游未返回)
        // 桶列名随分桶粒度切换 (24h 档为小时桶), 表格滚动避免 24+ 行撑长卡片
        const bucketTh = fmtDays() === 1 ? '时间' : '日期';
        let html = '<div class="scroll-y-300"><table><thead><tr><th>' + bucketTh + '</th><th>请求数</th><th class="mono">Input</th><th class="mono">Output</th><th class="mono">思考</th><th class="mono">平均延迟</th></tr></thead><tbody>';
        for (const r of data) {
            html += `<tr><td>${esc(r.date || '—')}</td><td>${r.request_count || 0}</td><td class="mono">${fmtTokens(r.total_input_tokens || 0)}</td><td class="mono">${fmtTokens(r.total_output_tokens || 0)}</td><td class="mono">${r.total_reasoning_tokens ? fmtTokens(r.total_reasoning_tokens) : '—'}</td><td class="mono">${r.avg_latency_ms ? fmtLatency(r.avg_latency_ms) : '—'}</td></tr>`;
        }
        html += '</tbody></table></div>';
        list.innerHTML = html;
        // V6.3 F7: 柱图↔日表双向 hover 联动
        _chartTableLink(_usageBarChart, list);
    } catch (e) { console.warn("usage chart failed:", e); }
}

// (c) 新 loadCacheStatsList 渲染 cache-by-channel 表格 (替代 htmx 自动渲染) + 节省分布环图
let _cacheDonutChart = null;

// 图表多系列调色板 (语义色 + 辅助灰, 循环取用)
const _CHART_PALETTE = ['--chart-1', '--chart-2', '--chart-3', '--chart-4', '--chart-5', '--chart-6'];

function _paletteColor(i, alpha) {
    return _cssColor(_CHART_PALETTE[i % _CHART_PALETTE.length], alpha);
}

async function loadCacheStatsList() {
    try {
        const resp = await authFetch(`/dashboard/api/cache/stats?days=${fmtDays()}`);
        if (!resp.ok) return;
        const data = await resp.json();
        const container = document.getElementById("cache-by-channel");
        if (!container) return;
        // 节省分布环图 (Phase 3 数据表现形式: 构成占比用环图)
        // 收益全 0 时 Chart.js 不画任何弧段, 只剩悬空图例 — 改渲染空态 (空态文案区分无流量/全在无缓存价渠道)
        const donutCanvas = document.getElementById("cache-donut-chart");
        const donutEmpty = document.getElementById("cache-donut-empty");
        const byChannel = data.by_channel || [];
        const donutValues = byChannel.map(c => Math.round((c.saved_cost_cny || 0) * 100) / 100);
        const showDonut = donutCanvas && byChannel.length > 0 && donutValues.some(v => v > 0);
        if (donutEmpty) {
            donutEmpty.textContent = byChannel.length > 0
                ? '本期命中 token 均在无缓存价渠道 (免费/按次计费)，无可折算 Cache 收益'
                : '暂无 Cache 收益数据';
            donutEmpty.style.display = showDonut ? 'none' : '';
        }
        const donutBox = donutCanvas ? donutCanvas.closest('.chart-box') : null;
        if (donutBox) donutBox.style.display = showDonut ? '' : 'none';
        if (showDonut) {
            if (_cacheDonutChart) _cacheDonutChart.destroy();
            _cacheDonutChart = new Chart(donutCanvas, {
                type: 'doughnut',
                data: {
                    labels: byChannel.map(c => c.channel_name || '—'),
                    datasets: [{
                        data: donutValues,
                        backgroundColor: byChannel.map((c, i) => _paletteColor(i, 0.75)),
                        borderWidth: 0,
                    }]
                },
                options: {
                    responsive: true,
                    maintainAspectRatio: false,
                    plugins: {
                        legend: { position: 'right', labels: { color: _cssVar('--text-secondary') } },
                        tooltip: { callbacks: { label: (ctx) => `${ctx.label}: ${fmtCNY(ctx.parsed)}` } }
                    }
                }
            });
        } else if (_cacheDonutChart) {
            _cacheDonutChart.destroy();
            _cacheDonutChart = null;
        }
        // V6.13: 卡内 KPI (此前只有明细表, 总量被概览页消费) + 口径声明
        // 注意: ID 与概览页 KPI (kpi-cache-rate/kpi-saved) 刻意区分, 避免跨页 getElementById 撞车
        const setTxt = (id, v) => { const e = document.getElementById(id); if (e) e.textContent = v; };
        setTxt('kpi-cache-hit', (data.hit_rate_pct || 0) + '%');
        setTxt('kpi-cache-money', fmtCNY(data.saved_cost_cny));
        setTxt('kpi-cache-priced', (data.priced_pct || 0) + '%');
        const basisEl = document.getElementById('cache-basis');
        if (basisEl) {
            const pricedTok = data.priced_cached_tokens || 0;
            const totalCached = data.total_cached_tokens || 0;
            const uncovered = Math.max(totalCached - pricedTok, 0);
            basisEl.textContent = '口径: 命中 token × (输入价 − 缓存价), 逐「渠道×模型」取该渠道自身价; '
                + '与「标价节省」(免费/优惠渠道的标价差) 口径不同。'
                + (uncovered > 0
                    ? ' 本期 ' + fmtTokens(uncovered) + ' 命中 token 所在渠道无缓存价(免费/按次计费渠道本无缓存折扣), 不计收益。'
                    : '');
        }

        let html = '';
        // 按渠道
        if (data.by_channel && data.by_channel.length > 0) {
            html += '<h3 style="font-size:11px;color:var(--text-muted);text-transform:uppercase;margin-bottom:8px;">按渠道</h3>';
            html += '<table><thead><tr><th>渠道</th><th class="mono">Input</th><th class="mono">Cached</th><th class="mono"' + mdTitle('cacheHit') + '>Cache 命中率</th><th class="mono"' + mdTitle('cacheSaved') + '>Cache 收益</th><th class="mono" title="有可用缓存价的命中 token 占比 — 低表示该渠道命中 token 无法折价">可算价</th></tr></thead><tbody>';
            for (const c of data.by_channel) {
                html += '<tr>';
                html += `<td>${esc(c.channel_name || '—')}</td>`;
                html += `<td class="mono">${fmtTokens(c.input_tokens || 0)}</td>`;
                html += `<td class="mono">${fmtTokens(c.cached_tokens || 0)}</td>`;
                html += `<td class="mono">${fmtPct(c.hit_rate_pct, (c.input_tokens || 0) > 0)}</td>`;
                html += `<td class="mono">${fmtCNY(c.saved_cost_cny)}</td>`;
                html += `<td class="mono${(c.priced_pct || 0) === 0 ? ' text-muted' : ''}">${(c.priced_pct || 0) === 0 ? '无价' : c.priced_pct + '%'}</td>`;
                html += '</tr>';
            }
            html += '</tbody></table>';
        }
        // TOP 10 model
        if (data.by_model && data.by_model.length > 0) {
            html += '<h3 style="font-size:11px;color:var(--text-muted);text-transform:uppercase;margin:16px 0 8px;">TOP 10 Model</h3>';
            html += '<div class="scroll-y-260"><table><thead><tr><th>Model</th><th class="mono">Input</th><th class="mono">Cached</th><th class="mono"' + mdTitle('cacheHit') + '>Cache 命中率</th><th class="mono"' + mdTitle('cacheSaved') + '>Cache 收益</th><th class="mono" title="有可用缓存价的命中 token 占比">可算价</th></tr></thead><tbody>';
            for (const m of data.by_model.slice(0, 10)) {
                html += '<tr>';
                html += `<td><code class="text-mono">${esc(m.model || '—')}</code></td>`;
                html += `<td class="mono">${fmtTokens(m.input_tokens || 0)}</td>`;
                html += `<td class="mono">${fmtTokens(m.cached_tokens || 0)}</td>`;
                html += `<td class="mono">${fmtPct(m.hit_rate_pct, (m.input_tokens || 0) > 0)}</td>`;
                html += `<td class="mono">${fmtCNY(m.saved_cost_cny)}</td>`;
                html += `<td class="mono${(m.priced_pct || 0) === 0 ? ' text-muted' : ''}">${(m.priced_pct || 0) === 0 ? '无价' : m.priced_pct + '%'}</td>`;
                html += '</tr>';
            }
            html += '</tbody></table>';
        }
        if (!html) html = '<div class="empty">暂无 Cache 数据</div>';
        container.innerHTML = html;
        // V6.3 F7: 环图↔渠道表双向 hover 联动 (表 = container 第一个 table)
        const chTable = container.querySelector('table');
        if (chTable) _chartTableLink(_cacheDonutChart, chTable);
    } catch (e) { console.warn("cache stats list failed:", e); }
}

// (d) 新 loadSuggestionsList 渲染 suggestions-list (替代 htmx + 死 ID)
// 2026-12-09: 每行补"变更 + 原因" (原先只显示 suggested_value — remove_from_group
// 的组名在 current_value 里, 卡片上完全看不出要移出哪个组); 并提示已批准待应用条数
// 2026-12-31: 多源统合 — 读 /dashboard/api/suggestions/unified (model/group/price 三源合一)
async function loadSuggestionsList() {
    try {
        const [pendResp, apprResp] = await Promise.all([
            authFetch("/dashboard/api/suggestions/unified?status=pending"),
            authFetch("/dashboard/api/suggestions/unified?status=approved"),
        ]);
        if (!pendResp.ok) return;
        const data = await pendResp.json();
        const list = document.getElementById("suggestions-list");
        const countEl = document.getElementById("sg-count");
        const items = data.items || [];
        const total = items.length;
        if (countEl) countEl.textContent = total;
        if (!list) return;
        let approved = 0;
        if (apprResp.ok) {
            // 已批准的不在 pending 列表里 (不可见) — 给一行提示, 否则看不出"一键应用"有没有对象
            const ad = await apprResp.json();
            approved = (ad.items || []).length;
        }
        let html = '';
        if (approved > 0) {
            html += '<div class="text-muted" style="padding:6px 0;font-size:12px;">'
                 + '另有 <b>' + approved + '</b> 条已批准待应用 → 点「一键应用已批准」生效</div>';
        }
        if (total === 0) {
            html += '<div class="text-success" style="padding:8px 0;font-size:12px;">✓ 没有待审建议</div>';
            list.innerHTML = html;
            return;
        }
        const srcLabel = { model: '模型', group: '分组', price: '价行' };
        for (const s of items) {
            const conf = (s.confidence == null ? 0 : s.confidence);
            const tag = (srcLabel[s.source] || s.source) + (s.origin ? ' · ' + s.origin : '');
            html += '<div style="padding:8px 0;border-bottom:1px solid var(--border-muted);">';
            html += '<div class="flex gap-sm"><span class="text-muted" style="font-size:10px;border:1px solid var(--border-muted);border-radius:3px;padding:0 4px;">' + esc(tag) + '</span>';
            html += '<span class="text-mono" style="font-size:12px;">' + esc(s.title || '—') + '</span>';
            html += '<span class="text-muted" style="font-size:11px;">' + esc(s.change_type || '—') + '</span></div>';
            html += '<div class="text-mono" style="font-size:11px;color:var(--color-warning);">' + esc((s.source === 'model') ? _suggestionChangeText(s) : (s.detail || '—')) + '</div>';
            if (s.reason) html += '<div class="text-muted" style="font-size:11px;">' + esc(s.reason) + '</div>';
            html += '<div class="confidence-bar mt-sm"><div class="confidence-fill ' + (conf >= 0.7 ? 'confidence-fill-high' : (conf >= 0.4 ? 'confidence-fill-mid' : 'confidence-fill-low')) + '" style="width:' + (conf * 100) + '%;"></div></div>';
            html += '<div class="flex gap-sm mt-sm">';
            html += '<button class="btn btn-success btn-sm" onclick="approveSuggestion(\'' + esc(s.source) + '\', ' + s.id + ')">批准</button>';
            html += '<button class="btn btn-danger btn-sm" onclick="rejectSuggestion(\'' + esc(s.source) + '\', ' + s.id + ')">拒绝</button>';
            html += '</div>';
            html += '</div>';
        }
        list.innerHTML = html;
    } catch (e) { console.warn("suggestions list failed:", e); }
}

// (e) htmx 接管: 当 htmx 拿回 JSON 时, 让它直接渲染 (避免我们重复实现 renderer)
// 简单方案: 给 htmx 默认 resp.target 注入 JSON→HTML 转换
// 由于 htmx 不会自动转 JSON, 我们的 loadCacheStatsList / loadUsageChart 主动接管这些 IDs

// (启动钩子与 60s 全局轮询已由 PAGE_ROUTES 页面调度器接管 — Phase 3a, 见文件末尾)


// (限额预警已并入账号管理卡 (2026-09-05): 需关注计数 + 非active置顶 + 配额>=80% 标黄,
//  见 renderAccounts; 原 loadQuotaWarning 删除, 同源 /api/accounts 不再每分钟重复拉取)
// === P0-UI v5: 周报 markdown 渲染 ===
// (原 htmx:afterSwap 拦截已随 htmx 移除; markdown 渲染并入 loadWeeklyReportLatest — Phase 3a)

async function loadWeeklyReportLatest() {
    const content = document.getElementById('weekly-report-content');
    if (!content) return;
    try {
        const resp = await authFetch('/dashboard/api/reports/latest');
        if (!resp.ok) return;
        const md = await resp.text();
        // V4.8.6 fix: 默认首载路径此前未剥离 <pre class='report-md'> 包裹,
        // marked.parse 收到整段 HTML 后 pre 块原样透出 → markdown 不渲染
        renderReportHTML(content, md);
    } catch (e) {
        console.warn('weekly report latest failed:', e);
    }
}// === P0-UI v6: 账号管理 - data-action click 委托 (避免 onclick 嵌套引号) ===


// ============================================================
// V4.8 (2026-08-19): 按人用量 + Key 管理
// ============================================================

function fmtNum(n) {
    if (n === null || n === undefined) return '-';
    return Number(n).toLocaleString();
}

// P1-2: 全看板统一货币格式
// - null/undefined/NaN → '-'；0 → ¥0.00（原各处不一致: '-' / ¥0.0000）
// - |n|<0.01 → <¥0.01，避免 toFixed(2) 把微小节省错显成 ¥0.00
function fmtCNY(n) {
    if (n === null || n === undefined || Number.isNaN(Number(n))) return '-';
    const v = Number(n);
    if (v < 0) return '-' + fmtCNY(-v);
    if (v === 0) return '¥0.00';
    if (v < 0.01) return '<¥0.01';
    return '¥' + v.toFixed(2);
}

// ============================================================
// 指标体系统一 (docs/dashboard-metrics-plan.md §2.2, 2026-09-05)
// - 所有 fmt 函数集中于此, 渲染代码禁止手拼 ¥ / % / toFixed
// - METRIC_DEFS 是指标字典: 显示名 + 口径一句话, 表头 tooltip 从这里取
// ============================================================

// 比率: 1 位小数; valid=false (分母为 0/无数据) 显 — 而非 0.0%
function fmtPct(v, valid) {
    if (valid === false || v === null || v === undefined || Number.isNaN(Number(v))) return '—';
    return Number(v).toFixed(1) + '%';
}

// Token: 大数 K/M 缩写 (LLM 领域惯用阶梯), 小数原值; 表格需要精确值时仍可用 fmtNum
function fmtTokens(n) {
    if (n === null || n === undefined || Number.isNaN(Number(n))) return '-';
    const v = Number(n);
    const neg = v < 0 ? '-' : '';
    const a = Math.abs(v);
    if (a >= 1e6) return neg + (a / 1e6).toFixed(1) + 'M';
    if (a >= 1e3) return neg + (a / 1e3).toFixed(1) + 'K';
    return String(v);
}

// 延迟: <1s 显 ms, ≥1s 显 s
function fmtLatency(ms) {
    if (ms === null || ms === undefined || Number.isNaN(Number(ms))) return '—';
    const v = Number(ms);
    if (v >= 1000) return (v / 1000).toFixed(1) + ' s';
    return v.toFixed(0) + ' ms';
}

// 指标字典: key → { label 显示名, desc 口径一句话 (表头 title tooltip) }
const METRIC_DEFS = {
    tokens:       { label: 'Token',       desc: '模型输入+输出 token 总量' },
    requests:     { label: '请求数',      desc: '计入统计的请求次数' },
    cacheHit:     { label: 'Cache 命中率', desc: 'cached_tokens / input_tokens，按当前统计窗口聚合' },
    cacheSaved:   { label: 'Cache 收益',  desc: '缓存命中相对未命中省下的钱 = 命中 token × (输入价 − 缓存价), 逐「渠道×模型」取该渠道自身价; 无缓存价的渠道 (免费/按次计费) 不计收益; 与成本审计的「标价节省」口径不同' },
    cachePriced:  { label: '可算价覆盖',  desc: '有可用缓存价的命中 token 占比 — 低表示大部分命中 token 落在无缓存价的渠道, 收益数字偏保守' },
    paid:         { label: '实付',        desc: '实际计费成本 (cost_yuan)' },
    listPrice:    { label: '官方标价',    desc: '按厂商公开标价估算的成本 (list_cost_yuan)' },
    listSaved:    { label: '标价节省',    desc: '官方标价 − 实付，只统计标价已知的请求；与 Cache 节省口径不同' },
    coverage:     { label: '标价覆盖率',  desc: '标价已知请求 / 总请求，覆盖率低时标价节省偏保守' },
    routeSuccess: { label: '路由成功率',  desc: '按分组路由的匹配情况 (Agent 视角)，非 Cache 命中率' },
    latency:      { label: '平均延迟',    desc: '请求端到端耗时的日均值' },
    // V6.10 性能统计卡 (用量页)
    p50Latency:   { label: 'P50 延迟',    desc: '近窗口内成功请求延迟的中位数 (nearest-rank, 秒)' },
    p95Latency:   { label: 'P95 延迟',    desc: '近窗口内成功请求延迟的 95 分位 (nearest-rank, 秒)' },
    effTokPerS:   { label: '有效 tok/s',  desc: 'Σ输出token / Σ总耗时(秒); 含 prefill 时长, 大上下文请求会被稀释, 需结合平均输入对比' },
    ttft:         { label: 'TTFT',        desc: '首 token 到达延迟均值 (V6.10 新采集列, 部署初期覆盖 0 显示 —); NULL=非流式/错误流' },
    cacheReadPct: { label: '缓存命中',    desc: '缓存读取 tokens / 总输入 tokens (按成功请求聚合)' },
    // V6.12 用户与 Key 用量卡 (用量页)
    share:        { label: '占比',        desc: '该用户/Key 的 Token 量占全池总 Token 的百分比' },
    shareOfUser:  { label: '占比 (用户内)', desc: '该 Key 的 Token 量占所属用户总 Token 的百分比' },
};

// 生成 <th> 的 title tooltip 属性
function mdTitle(key) {
    const def = METRIC_DEFS[key];
    return def ? ` title="${esc(def.desc)}"` : '';
}

// 卡片/全局级口径 (2026-09-13): METRIC_DEFS 覆盖不了的时间窗口与整卡语义。
// 指标口径速查卡 (运维页) 由 METRIC_DEFS + CARD_DEFS 同源渲染 — 改这里即可,
// 表头 tooltip 与速查卡永远一致, 无第二份手工清单可漂移。
const CARD_DEFS = [
    { label: '统计窗口 (全局 24h/7d/30d)', desc: '滚动窗口 now − N×24h, 非自然日; 图表 24h 档按小时、7d/30d 档按日分桶, 缺桶补零' },
    { label: '用量统计', desc: 'usage/summary 按时间桶聚合; 旧"最近 N 个有数据的自然日"口径已废弃' },
    { label: 'Top 模型 (概览)', desc: '按请求数排序取前 5; 成本审计页保持按标价排序' },
    { label: '成本审计', desc: '按当前 tab (模型/分组/用户) 聚合, 按标价降序; 覆盖率低时标价节省偏保守' },
    { label: '今日摘要', desc: '近 24 小时请求数 + 账号/积压异常速览 (滚动窗口)' },
    { label: '路由成功率', desc: '按分组路由匹配情况 (Agent 视角), 与 Cache 命中率无关' },
    { label: '24h 瞬时冷却记录', desc: 'badge 观察到的瞬时冷却流水, 时间为本地时间; 冷却 15~60s 自愈属正常' },
];

// 指标口径速查卡 (运维页, once 渲染 — 口径是静态内容)
function renderMetricDefs() {
    const el = document.getElementById('metric-defs-list');
    if (!el) return;
    let html = '';
    for (const [key, def] of Object.entries(METRIC_DEFS)) {
        html += '<div style="display:flex;gap:8px;padding:3px 0;font-size:12px;">'
            + '<span class="text-mono" style="min-width:110px;color:var(--text-secondary);">' + esc(def.label) + '</span>'
            + '<span style="color:var(--text-muted);">' + esc(def.desc) + '</span></div>';
    }
    html += '<div style="border-top:1px solid var(--border-muted);margin:8px 0 4px;"></div>';
    for (const def of CARD_DEFS) {
        html += '<div style="display:flex;gap:8px;padding:3px 0;font-size:12px;">'
            + '<span class="text-mono" style="min-width:110px;color:var(--text-secondary);">' + esc(def.label) + '</span>'
            + '<span style="color:var(--text-muted);">' + esc(def.desc) + '</span></div>';
    }
    el.innerHTML = html;
}

// ============================================================
// P1-1: 全局时间范围（24h / 7d / 30d）
// - 持久化：localStorage + URL ?range= 双向（URL 优先，便于分享/刷新还原）
// - 所有 ?days=N 的 API 调用统一走 fmtDays()
// ============================================================

let _timeRange = "7"; // "1" | "7" | "30"

function rangeLabel(r) {
    return { "1": "近 24 小时", "7": "近 7 天", "30": "近 30 天" }[r] || "近 7 天";
}

// 卡片标题副标签与当前时间范围保持同步（index.html 各 card-title-sub）
function syncRangeLabels() {
    const lbl = rangeLabel(_timeRange);
    const short = { "1": "24 小时", "7": "7 天", "30": "30 天" }[_timeRange] || "7 天";
    const map = [
        ["overview-range-label", short],
        ["cost-range-label", "标价 vs 实付 · " + lbl],
        ["cache-range-label", lbl],
        ["group-routing-range-label", "Agent 视角 · " + lbl],
        ["requests-range-label", lbl],
        ["trend-range-label", lbl],
        ["top-range-label", lbl + " · 按请求数"],
        ["usage-bucket-label", _timeRange === "1" ? "近 24 小时 · 按小时分桶" : lbl + " · 按日分桶"],
        ["group-overview-label", lbl],
        ["perf-range-label", "成功请求 · " + lbl], // V6.10 性能统计卡跟随全局 range
        ["user-usage-range-label", lbl + " · 按用户聚合"], // V6.12 用户与 Key 用量卡
        ["user-trend-range-label", _trendMetricLabel()], // V6.12 用户趋势卡 (metric 随切换)
    ];
    for (const [id, text] of map) {
        const el = document.getElementById(id);
        if (el) el.textContent = text;
    }
}

function applyTimeRange(r, fromUrl, skipRefresh) {
    if (!["1", "7", "30"].includes(r)) return;
    _timeRange = r;
    try { localStorage.setItem("aimc_time_range", r); } catch (e) { /* ignore */ }
    if (!fromUrl) {
        try {
            const url = new URL(location.href);
            url.searchParams.set("range", r);
            history.replaceState(null, "", url.toString());
        } catch (e) { /* ignore */ }
    }
    const btns = document.querySelectorAll(".range-btn");
    btns.forEach((b) => b.classList.toggle("active", b.dataset.range === r));
    syncRangeLabels();
    if (skipRefresh) return; // 初始化时由常规 DOMContentLoaded 加载，避免重复请求
    // 重新拉当前页所有随时间范围变化的数据
    if (_currentPage) showPage(_currentPage);
}

function initTimeRange() {
    // URL 优先 → localStorage → 默认 7 天
    const urlRange = new URLSearchParams(location.search).get("range");
    let stored = null;
    try { stored = localStorage.getItem("aimc_time_range"); } catch (e) { /* ignore */ }
    const r = urlRange && ["1", "7", "30"].includes(urlRange) ? urlRange : stored;
    // skipRefresh=true: 本次只还原状态，数据由紧随其后的常规 DOMContentLoaded 加载拉取
    if (r) applyTimeRange(r, !urlRange, true);
    syncRangeLabels(); // 无存储范围时也要初始化状态栏/副标签（默认 7 天）
    document.querySelectorAll(".range-btn").forEach((b) => {
        b.classList.toggle("active", b.dataset.range === _timeRange);
        b.addEventListener("click", () => applyTimeRange(b.dataset.range, false));
    });
}

function fmtDays() {
    return Number(_timeRange) || 7;
}

// (V6.1+: 原右栏"按人用量"卡已并入成本审计"按用户" tab — renderCostTable user 分支)

function toggleKeyDetail(row) {
    const detail = row.nextElementSibling;
    if (detail && detail.classList.contains('key-detail-row')) {
        const icon = row.querySelector('.expand-icon');
        if (detail.style.display === 'none') {
            detail.style.display = '';
            if (icon) icon.textContent = '▾';
        } else {
            detail.style.display = 'none';
            if (icon) icon.textContent = '▸';
        }
    }
}

async function loadUserKeys() {
    const container = document.getElementById('user-keys-list');
    const meta = document.getElementById('keys-meta');
    if (!container) return;
    try {
        const resp = await authFetch('/dashboard/api/keys');
        if (!resp.ok) {
            container.innerHTML = '<p class="error">加载失败: HTTP ' + resp.status + '</p>';
            return;
        }
        const data = await resp.json();
        const users = data.users || [];
        if (meta) meta.textContent = users.length + ' 个用户';
        if (users.length === 0) {
            container.innerHTML = '<p class="empty">无用户 — 点上方「+ 新建 Key」创建第一把</p>';
            return;
        }
        let html = '';
        for (const u of users) {
            const daily = u.daily_token_limit !== null ? fmtNum(u.daily_token_limit) : '不限';
            const monthly = u.monthly_token_limit !== null ? fmtNum(u.monthly_token_limit) : '不限';
            html += '<div class="user-key-block mt-sm">'
                + '<div class="user-key-header">'
                + '<strong>' + esc(u.username) + '</strong>'
                + (u.display_name ? ' (' + esc(u.display_name) + ')' : '')
                + ' <span class="chip status-' + u.status + '">' + u.status + '</span>'
                + ' <span class="chip">' + u.role + '</span>'
                + ' <span class="meta">日限:' + daily + ' 月限:' + monthly + '</span>'
                + '</div>';
            if (u.keys.length === 0) {
                html += '<p class="empty text-muted" style="font-size:12px;padding:4px 0;">无 Key</p>';
            } else {
                html += '<table><thead><tr>'
                    + '<th>前缀</th><th>Admin</th><th>状态</th><th>标签</th><th>最后使用</th><th>创建</th><th>操作</th>'
                    + '</tr></thead><tbody>';
                for (const k of u.keys) {
                    const lastUsed = k.last_used_at ? k.last_used_at.slice(0, 16).replace('T', ' ') : '-';
                    const created = k.created_at ? k.created_at.slice(0, 10) : '-';
                    const admin = k.is_admin ? '是' : '否';
                    let actions;
                    if (k.status === 'active') {
                        actions = '<button class="btn-sm btn-danger" data-action="revoke" data-id="' + k.id + '">吊销</button>';
                    } else {
                        actions = '<span class="text-muted">已吊销</span>';
                    }
                    html += '<tr>'
                        + '<td><code>' + esc(k.key_prefix) + '…</code></td>'
                        + '<td>' + admin + '</td>'
                        + '<td class="status-' + k.status + '">' + k.status + '</td>'
                        + '<td>' + esc(k.label || '-') + '</td>'
                        + '<td class="text-muted">' + lastUsed + '</td>'
                        + '<td class="text-muted">' + created + '</td>'
                        + '<td>' + actions + '</td>'
                        + '</tr>';
                }
                html += '</tbody></table>';
            }
            html += '</div>';
        }
        container.innerHTML = html;
    } catch (e) {
        container.innerHTML = '<p class="error">加载失败: ' + esc(e.message) + '</p>';
    }
}

// 新建 Key (V6.17: 看板自给自足, 后端 POST /api/keys 既有端点)
async function createUserKey() {
    const username = (document.getElementById('new-key-username')?.value || '').trim();
    if (!username) { alert('username 必填'); return; }
    const body = { username };
    const label = document.getElementById('new-key-label')?.value.trim();
    const dname = document.getElementById('new-key-dname')?.value.trim();
    const daily = document.getElementById('new-key-daily')?.value;
    const monthly = document.getElementById('new-key-monthly')?.value;
    if (label) body.label = label;
    if (dname) body.display_name = dname;
    if (document.getElementById('new-key-admin')?.checked) body.admin = true;
    if (daily) body.daily_limit = parseInt(daily, 10);
    if (monthly) body.monthly_limit = parseInt(monthly, 10);
    try {
        const resp = await authFetch('/dashboard/api/keys', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body)
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) { alert('创建失败: ' + (data.detail || resp.status)); return; }
        // 明文只显示一次 — 用可复制弹层而非 alert
        const overlay = document.createElement('div');
        overlay.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.6);z-index:9999;display:flex;align-items:center;justify-content:center;';
        overlay.innerHTML = '<div style="background:var(--bg-primary,#161b22);color:inherit;border:1px solid var(--border,#333);border-radius:10px;padding:24px;max-width:560px;width:90%;">'
            + '<h3 style="margin:0 0 8px;">✓ Key 已创建 (' + esc(data.key_prefix || '') + '…)</h3>'
            + '<p style="font-size:12px;color:var(--text-secondary);margin:0 0 8px;">明文只显示这一次, 立即复制保存:</p>'
            + '<textarea readonly style="width:100%;height:72px;font-family:monospace;font-size:13px;background:var(--bg-secondary,#0d1117);color:var(--text-primary,#e6edf3);border:1px solid var(--border,#333);border-radius:6px;padding:8px;">' + esc(data.key_plain || '') + '</textarea>'
            + '<div style="display:flex;gap:8px;margin-top:10px;justify-content:flex-end;">'
            + '<button class="btn btn-sm" onclick="navigator.clipboard.writeText(this.parentElement.previousElementSibling.value).then(()=>this.textContent=\'已复制\')">复制</button>'
            + '<button class="btn btn-sm" onclick="this.closest(\'div[style*=fixed]\').remove()">我已保存, 关闭</button></div></div>';
        document.body.appendChild(overlay);
        await loadUserKeys();
    } catch (e) { alert('创建请求失败: ' + e.message); }
}

async function revokeKey(keyId, btn) {    if (!confirm('确定吊销 Key #' + keyId + '?\n吊销后该 Key 立即失效, 不可恢复 (需重新生成)。')) return;
    if (btn) btn.disabled = true;
    try {
        const resp = await authFetch('/dashboard/api/keys/' + keyId + '/revoke', { method: 'POST' });
        if (resp.ok) {
            await loadUserKeys();
        } else {
            const data = await resp.json().catch(() => ({}));
            alert('吊销失败: ' + (data.detail || resp.status));
            if (btn) btn.disabled = false;
        }
    } catch (e) {
        alert('吊销失败: ' + e.message);
        if (btn) btn.disabled = false;
    }
}

// === P0-UI v6: 账号管理 - data-action click 委托 (避免 onclick 嵌套引号) ===

document.addEventListener('click', (e) => {
    const btn = e.target.closest('button[data-action]');
    if (!btn) return;
    const action = btn.dataset.action;
    const id = parseInt(btn.dataset.id, 10);
    const provider = btn.dataset.provider;
    if (action === 'enable') {
        toggleAccount(id, 'active', btn);
    } else if (action === 'disable') {
        toggleAccount(id, 'disabled', btn);
    } else if (action === 'rotate') {
        rotateAccountKey(id, btn);
    } else if (action === 'revoke') {
        revokeKey(id, btn);
    } else if (action === 'src-run-now') {
        runSourceNow(provider, btn);
    } else if (action === 'src-toggle') {
        toggleSource(provider, btn);
    }
});

// === V4.8.3: 采集源管理 ===

async function loadSources() {
    const container = document.getElementById('sources-list');
    const meta = document.getElementById('sources-meta');
    if (container) container.innerHTML = '<p class="loading">加载中…</p>';
    try {
        const resp = await authFetch('/dashboard/api/sources');
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        const data = await resp.json();
        // 2026-11-04: 表体是 300px 滚动区, 代码停用源按字母序沉底 (volcengine 就是最后一个)
        // → meta 里点名, 否则用户会以为"这个源不存在"
        const codeDisabledCount = (data.sources || []).filter(s => s.code_disabled).length;
        if (meta) {
            meta.textContent = `共 ${data.count} 个源`
                + (codeDisabledCount ? ` (含 ${codeDisabledCount} 个已代码停用)` : '');
        }

        if (!data.sources || data.sources.length === 0) {
            container.innerHTML = '<p class="text-muted">无采集源</p>';
            return;
        }

        // 按 provider 分组
        const groups = {};
        for (const s of data.sources) {
            if (!groups[s.provider]) groups[s.provider] = [];
            groups[s.provider].push(s);
        }

        let html = '<table class="data-table" style="width:100%;font-size:12px;"><thead><tr>'
            + '<th>Provider</th><th>类型</th><th>间隔</th><th>状态</th>'
            + '<th>最后检查</th><th>错误</th><th>无变化</th><th>操作</th>'
            + '</tr></thead><tbody>';
        for (const s of data.sources) {
            const intervalMin = Math.round(s.poll_interval / 60);
            const intervalStr = intervalMin >= 60
                ? (intervalMin / 60).toFixed(intervalMin % 60 === 0 ? 0 : 1) + 'h'
                : intervalMin + 'm';
            // 2026-11-04: 代码级停用 (enabled=False) 与 DB toggle 是两套闸门 —
            // 代码停用的源不可被开关/手动采集唤醒, 必须显性标注, 否则会误判成
            // "点一下启用就能恢复" (实际永远不会采集)
            const codeDisabled = !!s.code_disabled;
            const statusClass = codeDisabled
                ? 'status-disabled'
                : (s.enabled
                    ? (s.status === 'error' ? 'status-error' : 'status-active')
                    : 'status-disabled');
            const statusText = codeDisabled
                ? '已下线(代码)'
                : (s.enabled ? s.status : 'disabled');
            const lastCheck = s.last_check_at
                ? s.last_check_at.slice(5, 16).replace('T', ' ')
                : '-';
            const noChangeBadge = s.consecutive_no_change >= 4
                ? `<span class="badge badge-warn">${s.consecutive_no_change}</span>`
                : s.consecutive_no_change;
            const apiBadge = s.api_endpoint_configured
                ? '<span class="text-muted" title="API 结构化抽取">API</span>'
                : '<span class="text-muted" title="HTML 抓取">HTML</span>';
            const codeDisabledNote = '<span class="text-muted" title="源已在代码中停用 (enabled=False): 需改 intelligence/sources 下的源定义才能恢复">停用 · 代码</span>';
            const toggleBtn = codeDisabled
                ? codeDisabledNote
                : (s.enabled
                    ? `<button class="btn-sm btn-disable" data-action="src-toggle" data-provider="${esc(s.provider)}">禁用</button>`
                    : `<button class="btn-sm btn-enable" data-action="src-toggle" data-provider="${esc(s.provider)}">启用</button>`);
            const runBtn = codeDisabled
                ? ''
                : `<button class="btn-sm" data-action="src-run-now" data-provider="${esc(s.provider)}">采集</button>`;
            html += '<tr>'
                + '<td><code>' + esc(s.provider) + '</code></td>'
                + '<td>' + esc(s.source_type) + ' ' + apiBadge + '</td>'
                + '<td>' + intervalStr + '</td>'
                + '<td class="' + statusClass + '">' + esc(statusText) + '</td>'
                + '<td class="text-muted">' + lastCheck + '</td>'
                + '<td>' + (s.error_count || 0) + '</td>'
                + '<td>' + noChangeBadge + '</td>'
                + '<td>' + runBtn + ' ' + toggleBtn + '</td>'
                + '</tr>';
        }
        html += '</tbody></table>';
        container.innerHTML = html;
    } catch (e) {
        if (container) container.innerHTML = '<p class="error">加载失败: ' + esc(e.message) + '</p>';
    }
}

async function runSourceNow(provider, btn) {
    if (btn) btn.disabled = true;
    try {
        const resp = await authFetch(
            '/dashboard/api/sources/run-now?provider=' + encodeURIComponent(provider),
            { method: 'POST' }
        );
        const data = await resp.json().catch(() => ({}));
        if (resp.ok) {
            if (btn) {
                btn.textContent = '已触发';
                // sources 卡已是 once 语义, 触发后 2s 手动重拉展示采集状态 (采集为异步, last_run 可能仍滞后)
                setTimeout(() => { btn.textContent = '采集'; btn.disabled = false; loadSources(); }, 2000);
            }
        } else {
            alert('触发失败: ' + (data.detail || resp.status));
            if (btn) btn.disabled = false;
        }
    } catch (e) {
        alert('触发失败: ' + e.message);
        if (btn) btn.disabled = false;
    }
}

async function toggleSource(provider, btn) {
    if (btn) btn.disabled = true;
    try {
        const resp = await authFetch(
            '/dashboard/api/sources/' + encodeURIComponent(provider) + '/toggle',
            { method: 'POST' }
        );
        const data = await resp.json().catch(() => ({}));
        if (resp.ok) {
            await loadSources();
        } else {
            alert('操作失败: ' + (data.detail || resp.status));
            if (btn) btn.disabled = false;
        }
    } catch (e) {
        alert('操作失败: ' + e.message);
        if (btn) btn.disabled = false;
    }
}

// === V4.9 (2026-08-25): 待处理 tab ===

async function loadPendingSummary() {
    const container = document.getElementById('pending-list');
    const meta = document.getElementById('pending-meta');
    const badge = document.getElementById('pending-total');
    if (!container) return;
    try {
        const resp = await authFetch('/dashboard/api/pending-summary');
        if (!resp.ok) {
            container.innerHTML = '<p class="error">加载失败: HTTP ' + resp.status + '</p>';
            return;
        }
        const data = await resp.json();
        const total = data.total || 0;
        if (badge) badge.textContent = total;
        if (meta) meta.textContent = total > 0 ? '共 ' + total + ' 项待处理' : '全部正常';
        const items = data.items || [];
        if (total === 0) {
            container.innerHTML = '<div class="text-success" style="padding:8px 0;font-size:12px;">✓ 当前无待处理项</div>';
            return;
        }
        let html = '<div class="flex-col gap-sm">';
        for (const item of items) {
            if (item.count === 0) continue;
            const color = item.severity === 'danger' ? 'var(--color-danger)'
                        : item.severity === 'warning' ? 'var(--color-warning)'
                        : 'var(--text-muted)';
            html += '<div class="pr-card">';
            html += '<div class="pr-row">';
            html += '<span class="status-dot-small" style="background:' + color + ';"></span>';
            html += '<strong>' + esc(item.label) + '</strong>';
            html += '<span class="badge badge-danger" style="margin-left:auto;">' + item.count + '</span>';
            html += '</div>';
            if (item.examples && item.examples.length > 0) {
                for (const ex of item.examples) {
                    const aid = ex.account_id;
                    const ch = ex.channel || '?';
                    const msg = ex.error_msg || '';
                    html += '<div style="font-size:11px;margin-top:6px;color:var(--text-secondary);">';
                    html += '· #' + aid + ' ' + esc(ch) + ': ' + esc(msg);
                    html += '</div>';
                    // V6.17: cooldown_degraded / quota_bucket 也给确认恢复入口 — 到期自愈外允许手动提前放行
                    const showActions = item.category && (item.category.startsWith('needs_human') || item.category === 'cooldown_degraded' || item.category === 'quota_bucket');
                    if (showActions) {
                        html += '<div class="pending-actions">';
                        html += '<button class="btn btn-sm btn-enable" onclick="ackRecover(' + aid + ', this)">确认恢复</button>';
                        if (item.category.startsWith('needs_human')) {
                            html += '<button class="btn btn-sm btn-disable" onclick="manualDisable(' + aid + ', this)">禁用</button>';
                        }
                        html += '</div>';
                    }
                }
            }
            html += '</div>';
        }
        html += '</div>';
        container.innerHTML = html;
    } catch (e) {
        container.innerHTML = '<p class="error">加载失败: ' + esc(e.message) + '</p>';
    }
}

// V6.3.1: 24h 瞬时冷却事件历史 (抓 badge 竞态的"现场")
async function loadCooldownEvents() {
    const container = document.getElementById('cooldown-events-list');
    const badge = document.getElementById('cooldown-events-count');
    if (!container) return;
    try {
        const resp = await authFetch('/dashboard/api/cooldown-events?hours=24&limit=100');
        if (!resp.ok) {
            container.innerHTML = '<p class="error">加载失败: HTTP ' + resp.status + '</p>';
            return;
        }
        const data = await resp.json();
        const events = data.events || [];
        if (badge) badge.textContent = events.length;
        if (events.length === 0) {
            container.innerHTML = '<div class="text-success" style="padding:8px 0;font-size:12px;">✓ 24h 内无瞬时冷却记录</div>';
            return;
        }
        const ERROR_LABELS = {
            rate_limited: '429 限流', upstream_5xx: '上游 5xx',
            network_transient: '网络抖动', unknown: '未知错误',
        };
        let html = '';
        for (const ev of events) {
            const ch = ev.channel_name || ('#' + ev.account_id);
            const acct = ev.account_name ? ' · ' + ev.account_name : '';
            const etype = ERROR_LABELS[ev.error_type] || ev.error_type || '?';
            const remain = ev.remaining_seconds != null ? Math.round(ev.remaining_seconds) + 's' : '?';
            const msg = ev.error_msg || '';
            html += '<div class="pr-card">';
            html += '<div class="pr-row">';
            html += '<span class="status-dot-small" style="background:var(--color-warning);"></span>';
            html += '<strong>' + esc(ch) + esc(acct) + '</strong>';
            html += '<span style="margin-left:auto;font-size:11px;color:var(--text-muted);">' + esc((ev.created_at || '').replace('T', ' ').slice(0, 19)) + '</span>';
            html += '</div>';
            html += '<div style="font-size:11px;margin-top:6px;color:var(--text-secondary);">';
            html += esc(etype) + ' · 观察时剩余冷却 ' + esc(remain);
            if (msg) html += ' — ' + esc(msg.length > 120 ? msg.slice(0, 120) + '…' : msg);
            html += '</div>';
            html += '</div>';
        }
        container.innerHTML = html;
    } catch (e) {
        container.innerHTML = '<p class="error">加载失败: ' + esc(e.message) + '</p>';
    }
}

// 调度任务健康卡 (2026-11-04 晚合并原「数据新鲜度」卡):
// 同一张 job_health 表的双视图 (数据面 last_success 分级 / 执行面 last_run+失败现场)
// 属冗余 → 一次请求渲染 摘要环图 + 全量任务表。
async function loadJobsHealth() {
    const container = document.getElementById('jobs-health-list');
    const badge = document.getElementById('jobs-health-count');
    if (!container) return;
    try {
        const resp = await authFetch('/dashboard/api/jobs/health');
        if (!resp.ok) {
            container.innerHTML = '<p class="error">加载失败: HTTP ' + resp.status + '</p>';
            return;
        }
        const data = await resp.json();
        const jobs = data.jobs || [];
        if (badge) badge.textContent = jobs.length;

        // --- 摘要环图 (原数据新鲜度卡) ---
        const total = jobs.length;
        const healthy = jobs.filter(j => j.health === 'healthy').length;
        const warning = jobs.filter(j => j.health === 'warning').length;
        const stale = jobs.filter(j => j.health === 'stale');
        const unknown = jobs.filter(j => j.health === 'unknown').length;
        const donut = document.getElementById('freshness-donut');
        if (donut && total > 0) {
            const hDeg = (healthy / total) * 360;
            const wDeg = (warning / total) * 360;
            donut.style.setProperty('--healthy-deg', hDeg + 'deg');
            donut.style.setProperty('--warning-deg', wDeg + 'deg');
        }
        const set = (id, v) => { const e = document.getElementById(id); if (e) e.textContent = v; };
        set('freshness-pct', total ? Math.round(healthy / total * 100) + '%' : '--%');
        set('freshness-total', total ? (healthy + ' / ' + total + ' 健康') : '0 / 0 健康');
        const summary = document.getElementById('jobs-health-summary');
        if (summary) {
            const parts = [];
            if (healthy) parts.push('<span class="text-success">健康 ' + healthy + '</span>');
            if (warning) parts.push('<span style="color:var(--color-warning);">注意 ' + warning + '</span>');
            if (stale.length) parts.push('<span class="text-danger">过期 ' + stale.length + '</span>');
            if (unknown) parts.push('<span class="text-muted">从未成功 ' + unknown + '</span>');
            summary.innerHTML = parts.length ? parts.join(' · ') : '—';
        }

        // --- 全量任务表 (优先级: 失败中 > 过期 > 注意 > 从未成功 > 健康) ---
        // V6.23l (2026-12-06): 摘要有「注意 N / 过期 N」但列表此前只按 last_error
        // 分绿红点 — warning/stale 任务最后一次执行成功时显示绿点, 根本找不到。
        // 改为: 圆点按后端 health 三态着色 + 任务名挂徽标, 排序按严重度下沉。
        const _sev = (j) => {
            if (j.last_error_at && (!j.last_success_at || j.last_error_at > j.last_success_at)) return 0; // 失败中
            if (j.health === 'stale') return 1;      // 过期 (数据久未产出)
            if (j.health === 'warning') return 2;    // 注意
            if (j.health === 'unknown') return 3;    // 从未成功
            return 4;                                // 健康
        };
        const _dotColor = (j) => {
            if (j.last_error_at && (!j.last_success_at || j.last_error_at > j.last_success_at)) return 'var(--color-danger)';
            if (j.health === 'stale') return 'var(--color-danger)';
            if (j.health === 'warning') return 'var(--color-warning)';
            if (j.health === 'unknown') return 'var(--text-muted)';
            return 'var(--color-success)';
        };
        const _healthTag = (j) => {
            if (j.health === 'stale') return '<span class="badge badge-danger" style="margin-left:6px;font-size:10px;">过期</span>';
            if (j.health === 'warning') return '<span class="badge badge-warn" style="margin-left:6px;font-size:10px;">注意</span>';
            if (j.health === 'unknown') return '<span class="badge" style="margin-left:6px;font-size:10px;">从未成功</span>';
            return '';
        };
        const sorted = jobs.slice().sort((a, b) =>
            (_sev(a) - _sev(b)) || (b.last_run_at || '').localeCompare(a.last_run_at || ''));
        let html = '';
        for (const j of sorted) {
            const failing = j.last_error_at && (!j.last_success_at || j.last_error_at > j.last_success_at);
            const dot = '<span class="status-dot-small" style="background:' + _dotColor(j) + ';"></span>';
            // 调度体真实耗时 (now - scheduled_run_time, 含排队) 正常 ms~分钟级;
            // >1h 只可能是轴2 修复前 recorder 的 epoch 垃圾 (1.79e12ms), 显示 '—'
            const dur = j.last_duration_ms != null && j.last_duration_ms <= 3600000
                ? (j.last_duration_ms >= 1000 ? (j.last_duration_ms / 1000).toFixed(1) + 's' : j.last_duration_ms + 'ms')
                : '—';
            const successAgo = j.last_success_ago || '从未成功';
            html += '<div class="pr-card">';
            html += '<div class="pr-row">';
            html += dot;
            html += '<strong>' + esc(j.job_id) + '</strong>' + _healthTag(j);
            html += '<span style="margin-left:auto;font-size:11px;color:var(--text-muted);">' + esc((j.last_run_at || '').replace('T', ' ').slice(0, 19)) + '</span>';
            html += '</div>';
            html += '<div style="font-size:11px;margin-top:4px;color:var(--text-secondary);">';
            html += '成功 ' + j.total_successes + ' / 失败 ' + j.total_failures
                + ' · 耗时 ' + dur
                + ' · <span title="最近一次成功产出距今 (数据新鲜度口径)">产出 ' + esc(successAgo) + '</span>';
            if (failing && j.last_error_msg) {
                html += '<div style="color:var(--color-danger);margin-top:2px;">'
                    + esc(j.last_error_msg.length > 160 ? j.last_error_msg.slice(0, 160) + '…' : j.last_error_msg)
                    + '</div>';
            }
            html += '</div>';
            html += '</div>';
        }
        container.innerHTML = html;
    } catch (e) {
        container.innerHTML = '<p class="error">加载失败: ' + esc(e.message) + '</p>';
    }
}

async function ackRecover(accountId, btn) {
    if (!confirm('确认账号 #' + accountId + ' 问题已解决?将立即触发探活。')) return;
    const note = prompt('备注 (可选, 充值来源/操作人)');
    btn.disabled = true;
    try {
        const r = await authFetch('/dashboard/api/cooldown/' + accountId + '/ack-recover', {
            method: 'POST',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({note: note || ''})
        });
        if (r.ok) {
            btn.closest('.pr-card').remove();
            await loadPendingSummary();
        } else {
            const data = await r.json().catch(() => ({}));
            alert('确认失败: ' + (data.detail || r.status));
            btn.disabled = false;
        }
    } catch (e) {
        alert('操作失败: ' + e.message);
        btn.disabled = false;
    }
}

async function manualDisable(accountId, btn) {
    if (!confirm('确认禁用账号 #' + accountId + '?\n路由将永久排除该账号 (除非手动启用)。')) return;
    btn.disabled = true;
    try {
        const r = await authFetch('/dashboard/api/accounts/' + accountId + '/manual-disable', {method: 'POST'});
        if (r.ok) {
            btn.closest('.pr-card').remove();
            await loadPendingSummary();
        } else {
            alert('禁用失败: HTTP ' + r.status);
            btn.disabled = false;
        }
    } catch (e) {
        alert('操作失败: ' + e.message);
        btn.disabled = false;
    }
}

async function manualEnable(accountId, btn) {
    if (!confirm('启用账号 #' + accountId + '?')) return;
    btn.disabled = true;
    try {
        const r = await authFetch('/dashboard/api/accounts/' + accountId + '/manual-enable', {method: 'POST'});
        if (r.ok) {
            btn.closest('.pr-card').remove();
            await loadPendingSummary();
        } else {
            alert('启用失败: HTTP ' + r.status);
            btn.disabled = false;
        }
    } catch (e) {
        alert('操作失败: ' + e.message);
        btn.disabled = false;
    }
}

// (待处理卡由运维页调度器拉起; 顶栏 badge 走 refreshBadges 30s — Phase 3a)

// ============================================================
// V6.0 Phase 2 (2026-09-03): 成本审计 — 标价 vs 实付
// docs/next-major-v6-plan.md §2.3 Phase B
// - KPI: 实付 / 官方标价 / 节省 / 标价覆盖率
// - 趋势图: cost-trend (标价 vs 实付 双线)
// - 下钻: cost-by-model / cost-by-group / cost-by-user 三个 tab
// 节省口径: 只统计标价已知 (list_cost_estimate 非空) 的行, 覆盖率低时数字偏保守
// ============================================================

let _costTab = 'model';

function _costFmt(n) {
    return fmtCNY(n);
}

function _costKeyLabel(key) {
    return { model: '模型', channel_name: '渠道', group_id: '分组', username: '用户' }[key] || key;
}

// V6.13: KPI 环比单元格 (本窗口 vs 等长上一窗口)
// CSS 语义固定 up=绿/down=红, 故"涨了是好事还是坏事"由 lowerIsBetter 决定用哪个类。
function _costTrendCell(cur, prev, lowerIsBetter) {
    if (prev === null || prev === undefined) return '<span class="meta">—</span>';
    const c = Number(cur) || 0, p = Number(prev) || 0;
    if (p === 0) return c ? '<span class="meta">上期 0</span>' : '<span class="meta">持平</span>';
    const pct = (c - p) / Math.abs(p) * 100;
    if (Math.abs(pct) < 0.5) return '<span class="meta">持平</span>';
    const rising = pct > 0;
    const good = lowerIsBetter ? !rising : rising;
    const cls = good ? 'kpi-trend-up' : 'kpi-trend-down';
    return '<span class="' + cls + '">' + (rising ? '▲' : '▼') + ' '
        + Math.abs(pct).toFixed(1) + '%</span><span class="meta"> vs 上期</span>';
}

async function loadCostAudit() {
    const table = document.getElementById('cost-audit-table');
    if (!table) return;
    try {
        // 明细: 模型 tab 用 model×channel 交叉端点 (供展开下钻), 其余维度同构
        const dimUrl = _costTab === 'model'
            ? `/dashboard/api/usage/cost-by-model-channels?days=${fmtDays()}`
            : `/dashboard/api/usage/cost-by-${_costTab}?days=${fmtDays()}`;
        // 环比: 全窗口聚合 (维度无关) — KPI 取自它, 切 tab 不闪
        const fetches = [
            authFetch(dimUrl),
            authFetch(`/dashboard/api/usage/cost-compare?days=${fmtDays()}`),
        ];
        if (_costTab === 'user') {
            fetches.push(authFetch(`/dashboard/api/stats/per-user?days=${fmtDays()}`));
        }
        const resps = await Promise.all(fetches);
        for (const r of resps) {
            if (!r.ok) {
                table.innerHTML = '<p class="error">加载失败: HTTP ' + r.status + '</p>';
                return;
            }
        }
        const dim = await resps[0].json();
        const cmp = await resps[1].json();

        // key 下钻: caller_id -> keys[] (仅 user tab)
        let userKeyMap = null;
        if (_costTab === 'user') {
            const perUser = await resps[2].json();
            userKeyMap = {};
            for (const item of (perUser.items || [])) {
                userKeyMap[item.caller_id === null ? 'null' : String(item.caller_id)] =
                    (item.keys || []).filter(k => k.key_id);
            }
        }

        // --- KPI (窗口总计 + 环比, 与 tab 无关) ---
        const t = cmp.current || {};
        const p = cmp.previous || {};
        const set = (id, v) => { const e = document.getElementById(id); if (e) e.textContent = v; };
        const setTrend = (id, cell) => { const e = document.getElementById(id); if (e) e.innerHTML = cell; };
        set('kpi-cost-paid', _costFmt(t.cost_yuan));
        set('kpi-cost-list', _costFmt(t.list_cost_yuan));
        set('kpi-cost-saved', _costFmt(t.saved_yuan));
        // 平均单价: 实付 ÷ 总 token × 1e6 (窗口总计, 与免费渠道摊薄后的真实单位成本)
        const tok = (t.input_tokens || 0) + (t.output_tokens || 0);
        const pTok = (p.input_tokens || 0) + (p.output_tokens || 0);
        const unit = tok ? (t.cost_yuan || 0) / tok * 1e6 : 0;
        const prevUnit = pTok ? (p.cost_yuan || 0) / pTok * 1e6 : 0;
        set('kpi-cost-unit', '¥' + unit.toFixed(2));
        setTrend('kpi-trend-paid', _costTrendCell(t.cost_yuan, p.cost_yuan, true));
        setTrend('kpi-trend-list', _costTrendCell(t.list_cost_yuan, p.list_cost_yuan, true));
        setTrend('kpi-trend-saved', _costTrendCell(t.saved_yuan, p.saved_yuan, false));
        setTrend('kpi-trend-unit', _costTrendCell(unit, prevUnit, true));
        // 覆盖率降级为徽章 (数据质量提示, 不占 KPI 格)
        const cov = t.list_coverage_pct || 0;
        const covEl = document.getElementById('kpi-cost-cov');
        if (covEl) {
            covEl.textContent = '覆盖率 ' + cov + '%';
            covEl.style.color = cov < 50 ? 'var(--color-warning, #f0b132)' : '';
        }

        // --- 下钻表 ---
        renderCostTable(dim, userKeyMap);
    } catch (e) {
        if (table) table.innerHTML = '<p class="error">加载失败: ' + esc(e.message) + '</p>';
    }
}

function renderCostTable(dim, userKeyMap) {
    const table = document.getElementById('cost-audit-table');
    if (!table) return;
    const items = dim.items || [];
    const key = { model: 'model', channel: 'channel_name', group: 'group_id', user: 'username' }[_costTab];
    if (items.length === 0) {
        table.innerHTML = '<p class="empty">近 ' + (dim.days || fmtDays()) + ' 天无用量数据</p>';
        return;
    }
    const isUserTab = _costTab === 'user';
    const isModelTab = _costTab === 'model';
    let html = '<div class="scroll-y-300"><table><thead><tr>'
        + '<th>' + _costKeyLabel(key) + '</th>'
        + (isUserTab ? '<th>Input</th><th>Output</th><th' + mdTitle('reasoning') + '>思考</th>' : '')
        + '<th' + mdTitle('requests') + '>请求</th><th' + mdTitle('tokens') + '>Token</th>'
        + '<th' + mdTitle('paid') + '>实付</th><th' + mdTitle('listPrice') + '>官方标价</th>'
        + '<th' + mdTitle('listSaved') + '>标价节省</th><th' + mdTitle('coverage') + '>标价覆盖率</th>'
        + '</tr></thead><tbody>';
    for (const it of items) {
        const name = it.model || it.channel_name || it.group_id || it.username || '-';
        const label = it.display_name ? esc(name) + ' (' + esc(it.display_name) + ')' : esc(name);
        const cov = it.request_count ? Math.round((it.list_known_requests || 0) / it.request_count * 100) : 0;
        const savedTxt = it.list_known_requests === 0
            ? '<span class="text-muted">标价未知</span>'
            : '<span class="text-success">' + _costFmt(it.saved_yuan) + '</span>';

        // 展开下钻: user tab → key 列表 (/api/stats/per-user); model tab → 渠道列表 (交叉端点内嵌)
        const keys = isUserTab && userKeyMap
            ? (userKeyMap[it.caller_id === null ? 'null' : String(it.caller_id)] || [])
            : [];
        const channels = isModelTab ? (it.channels || []) : [];
        const expandable = (isUserTab && keys.length > 0) || (isModelTab && channels.length > 0);

        html += '<tr class="' + (expandable ? 'expandable-row' : '') + '"'
            + (expandable ? ' onclick="toggleKeyDetail(this)"' : '') + '>'
            + '<td>' + (expandable ? '<span class="expand-icon">▸</span> ' : '')
            + '<code class="text-mono">' + label + '</code></td>'
            + (isUserTab
                ? '<td>' + fmtNum(it.input_tokens || 0) + '</td>'
                  + '<td>' + fmtNum(it.output_tokens || 0) + '</td>'
                  + '<td class="mono">' + (it.reasoning_tokens ? fmtNum(it.reasoning_tokens) : '<span class="text-muted">—</span>') + '</td>'
                : '')
            + '<td>' + fmtNum(it.request_count) + '</td>'
            + '<td>' + fmtNum((it.input_tokens || 0) + (it.output_tokens || 0)) + '</td>'
            + '<td>' + _costFmt(it.cost_yuan) + '</td>'
            + '<td>' + _costFmt(it.list_cost_yuan) + '</td>'
            + '<td>' + savedTxt + '</td>'
            + '<td>' + cov + '%</td>'
            + '</tr>';

        if (expandable) {
            html += '<tr class="key-detail-row" style="display:none;">'
                + '<td colspan="' + (isUserTab ? 10 : 7) + '">';
            if (isModelTab) {
                // 模型 → 渠道: 同一模型在各渠道的单价差 (回答"这个模型在哪买最便宜")
                html += '<table class="sub-table"><thead><tr>'
                    + '<th>渠道</th><th>请求</th><th>Token</th><th>实付</th>'
                    + '<th>官方标价</th><th>标价节省</th><th>覆盖率</th>'
                    + '</tr></thead><tbody>';
                for (const c of channels) {
                    const ccov = c.request_count ? Math.round((c.list_known_requests || 0) / c.request_count * 100) : 0;
                    html += '<tr>'
                        + '<td>' + esc(c.channel_name) + '</td>'
                        + '<td>' + fmtNum(c.request_count) + '</td>'
                        + '<td>' + fmtNum((c.input_tokens || 0) + (c.output_tokens || 0)) + '</td>'
                        + '<td>' + _costFmt(c.cost_yuan) + '</td>'
                        + '<td>' + _costFmt(c.list_cost_yuan) + '</td>'
                        + '<td>' + (c.list_known_requests === 0
                            ? '<span class="text-muted">标价未知</span>'
                            : '<span class="text-success">' + _costFmt(c.saved_yuan) + '</span>') + '</td>'
                        + '<td>' + ccov + '%</td>'
                        + '</tr>';
                }
            } else {
                html += '<table class="sub-table"><thead><tr>'
                    + '<th>Key Label</th><th>请求</th><th>Input</th><th>Output</th><th>Token</th><th>实付</th>'
                    + '</tr></thead><tbody>';
                for (const k of keys) {
                    html += '<tr>'
                        + '<td>' + esc(k.label) + '</td>'
                        + '<td>' + fmtNum(k.request_count) + '</td>'
                        + '<td>' + fmtNum(k.input_tokens) + '</td>'
                        + '<td>' + fmtNum(k.output_tokens) + '</td>'
                        + '<td>' + fmtNum(k.total_tokens) + (k.reasoning_tokens ? ' <span class="text-muted">🧠' + fmtNum(k.reasoning_tokens) + '</span>' : '') + '</td>'
                        + '<td>' + _costFmt(k.total_cost) + '</td>'
                        + '</tr>';
                }
            }
            html += '</tbody></table></td></tr>';
        }
    }
    html += '</tbody></table></div>';
    table.innerHTML = html;
}

function switchCostTab(tab) {
    _costTab = tab;
    // tab 高亮 (btn-primary 只有当前 tab)
    for (const t of ['model', 'channel', 'group', 'user']) {
        const btn = document.getElementById('cost-tab-' + t);
        if (btn) btn.classList.toggle('btn-primary', t === tab);
    }
    loadCostAudit();
}

// 初始 tab 高亮 (数据加载由成本页调度器负责, 不在此触发请求)
for (const t of ['model', 'channel', 'group', 'user']) {
    const btn = document.getElementById('cost-tab-' + t);
    if (btn) btn.classList.toggle('btn-primary', t === 'model');
}

// UI-3 (2026-09-04): 图表颜色读 CSS 变量 — 浅色主题 (style.css @media prefers-color-scheme: light)
// 下轴线/网格/数据线自动跟随, 不再硬编码深色配色. fill 需要 alpha 通道, 6 位 hex 变量手动转 rgba.
function _cssVar(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
}
function _cssColor(name, alpha) {
    const hex = _cssVar(name);
    if (/^#[0-9a-fA-F]{6}$/.test(hex)) {
        const n = parseInt(hex.slice(1), 16);
        return `rgba(${(n >> 16) & 255}, ${(n >> 8) & 255}, ${n & 255}, ${alpha})`;
    }
    return hex || '#71767b';
}

// (V6.13 前的成本页 loader/renderer 已由上方新版取代 — 见 loadCostAudit/renderCostTable)

// ============================================================
// V6.10 (2026-09-20): 性能统计卡 (用量页) — latency 分位 / 有效 tok/s / TTFT
// /dashboard/api/usage/perf?days=&dim=model|channel|account|user|key
// V6.12 (2026-09-23): dim 扩 user/key (用户维度性能视角)
// ============================================================
let _perfTab = 'model';

function switchPerfTab(tab) {
    _perfTab = tab;
    for (const t of ['model', 'channel', 'account', 'user', 'key']) {
        const btn = document.getElementById('perf-tab-' + t);
        if (btn) btn.classList.toggle('btn-primary', t === tab);
    }
    loadPerf();
}

// 初始 tab 高亮 (数据由用量页调度器负责)
for (const t of ['model', 'channel', 'account', 'user', 'key']) {
    const btn = document.getElementById('perf-tab-' + t);
    if (btn) btn.classList.toggle('btn-primary', t === 'model');
}

async function loadPerf() {
    const body = document.getElementById('perf-body');
    if (!body) return;
    try {
        const resp = await authFetch(`/dashboard/api/usage/perf?days=${fmtDays()}&dim=${_perfTab}`);
        if (!resp.ok) {
            body.innerHTML = '<p class="error">加载失败: HTTP ' + resp.status + '</p>';
            return;
        }
        renderPerfTable(await resp.json());
    } catch (e) {
        body.innerHTML = '<p class="error">加载失败: ' + esc(e.message) + '</p>';
    }
}

function renderPerfTable(data) {
    const body = document.getElementById('perf-body');
    if (!body) return;
    const nd = n => n === null || n === undefined ? '—' : fmtNum(n);
    const items = (data && data.items) || [];
    // 副标题由 syncRangeLabels 统一维护 (全局 range 口径: 近 24 小时/近 7 天/近 30 天)
    if (items.length === 0) {
        body.innerHTML = '<p class="meta">窗口内无成功请求</p>';
        return;
    }
    let html = '<table class="table table-sm"><thead><tr>' +
        '<th>' + ({ model: '模型', channel: '渠道', account: '账号', user: '用户', key: 'Key' }[_perfTab] || '模型') + '</th>' +
        '<th' + mdTitle('requests') + '>请求数</th>' +
        '<th' + mdTitle('latency') + '>平均延迟</th>' +
        '<th' + mdTitle('p50Latency') + '>P50</th>' +
        '<th' + mdTitle('p95Latency') + '>P95</th>' +
        '<th>平均输入</th><th>平均输出</th>' +
        '<th' + mdTitle('effTokPerS') + '>有效 tok/s</th>' +
        '<th' + mdTitle('ttft') + '>TTFT<span class="meta">(覆盖)</span></th>' +
        '<th' + mdTitle('cacheReadPct') + '>缓存命中</th>' +
        '</tr></thead><tbody>';
    for (const it of items) {
        const ttftCov = it.ttft_n ? ` ${it.ttft_n}/${it.n}` : '';
        html += '<tr>' +
            `<td>${esc(it.key)}</td>` +
            `<td>${nd(it.n)}</td>` +
            `<td>${fmtLatency(it.avg_latency_ms)}</td>` +
            `<td>${fmtLatency(it.p50_latency_ms)}</td>` +
            `<td>${fmtLatency(it.p95_latency_ms)}</td>` +
            `<td>${fmtTokens(it.avg_input_tokens)}</td>` +
            `<td>${fmtTokens(it.avg_output_tokens)}</td>` +
            `<td>${nd(it.eff_tok_per_s)}</td>` +
            `<td>${it.ttft_ms === null || it.ttft_ms === undefined ? '—' : fmtLatency(it.ttft_ms) + '<span class="meta">' + ttftCov + '</span>'}</td>` +
            `<td>${fmtPct(it.cache_pct, it.n > 0)}</td>` +
            '</tr>';
    }
    html += '</tbody></table>';
    body.innerHTML = html;
}

// ============================================================
// V6.12 (2026-09-23): 用户与 Key 用量 + 用户趋势 (用量页)
// - 用户与 Key 用量: /dashboard/api/usage/by-user (双 tab: 按用户含 key 下钻 / 按Key 平铺)
// - 用户趋势: /dashboard/api/usage/user-trend (stacked bar, dim user/key + metric token/请求)
// 与成本页按用户 tab 差异化: 这里聚焦「量与占比」(不放钱列), 成本页管「钱」。
// ============================================================

let _userUsageTab = 'user';
let _userUsageData = null; // 缓存 by-user 响应, tab 切换不重复请求

function switchUserUsageTab(tab) {
    _userUsageTab = tab;
    for (const t of ['user', 'key']) {
        const btn = document.getElementById('user-usage-tab-' + t);
        if (btn) btn.classList.toggle('btn-primary', t === tab);
    }
    if (_userUsageData) renderUserUsage(_userUsageData);
}

for (const t of ['user', 'key']) {
    const btn = document.getElementById('user-usage-tab-' + t);
    if (btn) btn.classList.toggle('btn-primary', t === 'user');
}

async function loadUserUsage() {
    const body = document.getElementById('user-usage-body');
    if (!body) return;
    try {
        const resp = await authFetch(`/dashboard/api/usage/by-user?days=${fmtDays()}`);
        if (!resp.ok) {
            body.innerHTML = '<p class="error">加载失败: HTTP ' + resp.status + '</p>';
            return;
        }
        _userUsageData = await resp.json();
        renderUserUsage(_userUsageData);
    } catch (e) {
        body.innerHTML = '<p class="error">加载失败: ' + esc(e.message) + '</p>';
    }
}

// 占比单元格: 横向条 + 百分比文字 (denominator=0 时显示 —)
function _shareCell(value, denominator) {
    if (!denominator) return '<span class="text-muted">—</span>';
    const pct = Math.round(value / denominator * 1000) / 10;
    return '<div class="bar-track" style="min-width:80px;">'
        + '<div class="bar-fill" style="width:' + Math.min(pct, 100) + '%;"></div></div>'
        + '<span class="meta">' + pct.toFixed(1) + '%</span>';
}

function renderUserUsage(data) {
    const body = document.getElementById('user-usage-body');
    if (!body) return;
    const users = (data && data.users) || [];
    const totals = (data && data.totals) || {};
    if (users.length === 0) {
        body.innerHTML = '<p class="meta">窗口内无用量数据</p>';
        return;
    }
    const totalTokens = totals.total_tokens || 0;
    let html = '<div class="scroll-y-300"><table><thead><tr>';
    if (_userUsageTab === 'user') {
        html += '<th>用户</th><th' + mdTitle('requests') + '>请求</th>'
            + '<th class="mono">Input</th><th class="mono">Output</th>'
            + '<th' + mdTitle('reasoning') + '>思考</th><th' + mdTitle('tokens') + '>Token</th>'
            + '<th' + mdTitle('share') + '>占比</th></tr></thead><tbody>';
        for (const u of users) {
            const name = u.username || '-';
            const label = u.display_name ? esc(name) + ' (' + esc(u.display_name) + ')' : esc(name);
            const keys = u.keys || [];
            const expandable = keys.length > 0;
            html += '<tr class="' + (expandable ? 'expandable-row' : '') + '"'
                + (expandable ? ' onclick="toggleKeyDetail(this)"' : '') + '>'
                + '<td>' + (expandable ? '<span class="expand-icon">▸</span> ' : '')
                + '<code class="text-mono">' + label + '</code></td>'
                + '<td>' + fmtNum(u.request_count || 0) + '</td>'
                + '<td class="mono">' + fmtTokens(u.input_tokens || 0) + '</td>'
                + '<td class="mono">' + fmtTokens(u.output_tokens || 0) + '</td>'
                + '<td class="mono">' + (u.reasoning_tokens ? fmtTokens(u.reasoning_tokens) : '<span class="text-muted">—</span>') + '</td>'
                + '<td class="mono">' + fmtTokens(u.total_tokens || 0) + '</td>'
                + '<td>' + _shareCell(u.total_tokens || 0, totalTokens) + '</td>'
                + '</tr>';
            if (expandable) {
                const userTotal = u.total_tokens || 0;
                html += '<tr class="key-detail-row" style="display:none;">'
                    + '<td colspan="7">'
                    + '<table class="sub-table"><thead><tr>'
                    + '<th>Key</th><th>请求</th><th>Input</th><th>Output</th><th>Token</th>'
                    + '<th' + mdTitle('shareOfUser') + '>占比 (用户内)</th>'
                    + '</tr></thead><tbody>';
                for (const k of keys) {
                    html += '<tr>'
                        + '<td>' + esc(k.label) + '</td>'
                        + '<td>' + fmtNum(k.request_count) + '</td>'
                        + '<td>' + fmtNum(k.input_tokens || 0) + '</td>'
                        + '<td>' + fmtNum(k.output_tokens || 0) + '</td>'
                        + '<td>' + fmtNum(k.total_tokens || 0) + (k.reasoning_tokens ? ' <span class="text-muted">🧠' + fmtNum(k.reasoning_tokens) + '</span>' : '') + '</td>'
                        + '<td>' + _shareCell(k.total_tokens || 0, userTotal) + '</td>'
                        + '</tr>';
                }
                html += '</tbody></table></td></tr>';
            }
        }
    } else { // key tab: 扁平化所有用户的 keys
        html += '<th>Key</th><th>所属用户</th><th' + mdTitle('requests') + '>请求</th>'
            + '<th class="mono">Input</th><th class="mono">Output</th>'
            + '<th' + mdTitle('reasoning') + '>思考</th><th' + mdTitle('tokens') + '>Token</th>'
            + '<th' + mdTitle('share') + '>占比</th></tr></thead><tbody>';
        const flat = [];
        for (const u of users) {
            for (const k of (u.keys || [])) {
                flat.push({ ...k, owner: u.display_name ? u.username + ' (' + u.display_name + ')' : (u.username || '-') });
            }
        }
        flat.sort((a, b) => (b.total_tokens || 0) - (a.total_tokens || 0));
        for (const k of flat) {
            html += '<tr>'
                + '<td><code class="text-mono">' + esc(k.label) + '</code></td>'
                + '<td>' + esc(k.owner) + '</td>'
                + '<td>' + fmtNum(k.request_count) + '</td>'
                + '<td class="mono">' + fmtTokens(k.input_tokens || 0) + '</td>'
                + '<td class="mono">' + fmtTokens(k.output_tokens || 0) + '</td>'
                + '<td class="mono">' + (k.reasoning_tokens ? fmtTokens(k.reasoning_tokens) : '<span class="text-muted">—</span>') + '</td>'
                + '<td class="mono">' + fmtTokens(k.total_tokens || 0) + '</td>'
                + '<td>' + _shareCell(k.total_tokens || 0, totalTokens) + '</td>'
                + '</tr>';
        }
    }
    html += '</tbody></table></div>';
    body.innerHTML = html;
}

// ---- 用户用量趋势 (stacked bar) ----

let _userTrendDim = 'user';
let _userTrendMetric = 'tokens'; // 'tokens' | 'requests'
let _userTrendChart = null;
let _userTrendData = null; // 缓存响应, dim/metric 切换不重复请求

function _trendMetricLabel() {
    const m = _userTrendMetric === 'requests' ? '按请求数堆叠' : '按 Token 堆叠';
    const lbl = { "1": "近 24 小时", "7": "近 7 天", "30": "近 30 天" }[_timeRange] || "近 7 天";
    return lbl + ' · ' + m;
}

function switchUserTrendDim(dim) {
    _userTrendDim = dim;
    _userTrendData = null; // dim 变了须重新拉
    for (const t of ['user', 'key']) {
        const btn = document.getElementById('user-trend-tab-' + t);
        if (btn) btn.classList.toggle('btn-primary', t === dim);
    }
    loadUserTrend();
}

function switchUserTrendMetric(metric) {
    _userTrendMetric = metric;
    for (const t of ['tokens', 'requests']) {
        const btn = document.getElementById('user-trend-metric-' + t);
        if (btn) btn.classList.toggle('btn-primary', t === metric);
    }
    if (_userTrendData) renderUserTrend(_userTrendData);
    syncRangeLabels(); // 副标题随 metric 变
}

for (const t of ['user', 'key']) {
    const btn = document.getElementById('user-trend-tab-' + t);
    if (btn) btn.classList.toggle('btn-primary', t === 'user');
}
for (const t of ['tokens', 'requests']) {
    const btn = document.getElementById('user-trend-metric-' + t);
    if (btn) btn.classList.toggle('btn-primary', t === 'tokens');
}

async function loadUserTrend() {
    const canvas = document.getElementById('user-trend-chart');
    if (!canvas) return;
    try {
        const resp = await authFetch(`/dashboard/api/usage/user-trend?days=${fmtDays()}&dim=${_userTrendDim}`);
        if (!resp.ok) return;
        _userTrendData = await resp.json();
        renderUserTrend(_userTrendData);
    } catch (e) { console.warn('user trend failed:', e); }
}

function renderUserTrend(data) {
    const canvas = document.getElementById('user-trend-chart');
    if (!canvas) return;
    const buckets = (data && data.buckets) || [];
    const series = (data && data.series) || [];
    const hourly = fmtDays() === 1;
    const tick = b => hourly ? String(b).slice(11, 16) : b;
    if (_userTrendChart) { _userTrendChart.destroy(); _userTrendChart = null; }
    if (buckets.length === 0 || series.length === 0) return;
    const metricLabel = _userTrendMetric === 'requests' ? '请求数' : 'Token';
    _userTrendChart = new Chart(canvas, {
        type: 'bar',
        data: {
            labels: buckets.map(tick),
            datasets: series.map((s, i) => ({
                label: s.key,
                data: s[_userTrendMetric] || [],
                backgroundColor: _paletteColor(i, 0.75),
                borderRadius: 2,
            })),
        },
        options: {
            responsive: true,
            maintainAspectRatio: false,
            plugins: {
                legend: { labels: { color: _cssVar('--text-secondary'), boxWidth: 12 } },
                tooltip: { callbacks: { label: ctx => ctx.dataset.label + ': ' + fmtNum(ctx.parsed.y) + ' ' + (_userTrendMetric === 'requests' ? '次' : 'tok') } },
            },
            scales: {
                x: { stacked: true, ticks: { color: _cssVar('--text-muted'), maxRotation: 0, autoSkipPadding: 12 }, grid: { display: false } },
                y: { stacked: true, ticks: { color: _cssVar('--text-muted') }, grid: { color: _cssVar('--border-muted') }, beginAtZero: true,
                     title: { display: true, text: metricLabel, color: _cssVar('--text-muted') } },
            },
        },
    });
}

// ============================================================
// Phase 3a (2026-09-05): 页面调度器 — docs/dashboard-phase3-design.md §2.3
// - 侧边栏 6 页哈希路由, 只轮询当前页 (切页停旧定时器)
// - 原 htmx 轮询卡全部转 JS loader (loadJsonCard + 既有 renderXxx)
// - 顶栏 badge 独立 30s 常驻轮询
// ============================================================

// 通用 JSON 卡 loader: 拉接口 → textContent 暂存 → 复用既有 renderXxx 解析渲染
async function loadJsonCard(containerId, url, renderer, after) {
    const container = document.getElementById(containerId);
    if (!container) return;
    try {
        const resp = await authFetch(url);
        if (!resp.ok) return;
        container.textContent = await resp.text();
        renderer(container);
        if (after) after();
    } catch (e) { console.warn(containerId + ' failed:', e); }
}

function loadChannelsCard() { return loadJsonCard('channels-list', '/dashboard/api/channels', renderChannels, filterChannels); }
function loadPricesCard() { return loadJsonCard('prices-list', '/dashboard/api/prices', renderPrices, filterChannels); }

// ===== 评测 P3: 使用数据回流修正 (2026-12-04) =====
async function loadEvalUsageSuggestions() {
    const container = document.getElementById('eval-usage-list');
    if (!container) return;
    try {
        const resp = await authFetch('/dashboard/api/eval/usage-suggestions?limit=50');
        if (!resp.ok) return;
        const data = await resp.json();
        const items = data.items || [];
        if (!items.length) {
            container.innerHTML = '<p class="loading">暂无用量回流建议 — 点「生成建议」或等周一 09:10 自动跑</p>';
            return;
        }
        const rows = items.map(s => {
            const badge = s.status === 'pending' ? 'badge-warn' : (s.status === 'approved' || s.status === 'applied') ? 'badge-info' : '';
            return '<tr>'
                + '<td>#' + s.id + '</td>'
                + '<td><b>' + esc(s.model_id) + '</b></td>'
                + '<td>' + esc(s.change_type) + '</td>'
                + '<td>' + esc(_suggestionChangeText(s)) + '</td>'
                + '<td>' + (s.confidence !== null && s.confidence !== undefined ? Number(s.confidence).toFixed(2) : '—') + '</td>'
                + '<td><span class="badge ' + badge + '">' + esc(s.status) + '</span></td>'
                + '<td style="font-size:12px;max-width:420px">' + esc(s.reason || '') + '</td>'
                + '<td>' + (s.created_at || '').replace('T', ' ').slice(0, 19) + '</td>'
                + '</tr>';
        }).join('');
        container.innerHTML = '<table><thead><tr>'
            + '<th>#</th><th>模型</th><th>类型</th><th>变更</th><th>置信</th><th>状态</th><th>依据</th><th>时间</th>'
            + '</tr></thead><tbody>' + rows + '</tbody></table>';
    } catch (e) { console.warn('loadEvalUsageSuggestions failed:', e); }
}

async function evalUsageRun() {
    const state = document.getElementById('eval-usage-state');
    const btn = document.getElementById('eval-usage-run-btn');
    if (btn) btn.disabled = true;
    if (state) state.textContent = '生成中…';
    try {
        const resp = await authFetch('/dashboard/api/eval/usage-suggestions/run', { method: 'POST' });
        if (resp.ok) {
            if (state) state.textContent = '已触发，完成后列表自动刷新';
            scheduleEvalPoll();
        } else {
            if (state) state.textContent = '触发失败: ' + resp.status;
        }
    } catch (e) {
        if (state) state.textContent = '触发失败: ' + e;
    } finally {
        if (btn) btn.disabled = false;
    }
}

// ===== 评测 V6.23n: 边界 Agent 评测 (POC — 只对 T0/T1 + 订阅/免费渠道模型开放) =====
// 2026-12-18: 评测页 20s 定时刷新会重跑 loadAgentEval 重建整张表, 展开态会丢 →
// 用 _agentEvalExpanded 记住已展开的模型行, 重建后按它恢复展开。
const _agentEvalExpanded = new Set();

function toggleAgentEvalDetail(row) {
    const detail = row.nextElementSibling;
    if (!detail || !detail.classList.contains('key-detail-row')) return;
    const model = row.dataset.model || '';
    const open = detail.style.display === 'none';
    detail.style.display = open ? '' : 'none';
    const icon = row.querySelector('.expand-icon');
    if (icon) icon.textContent = open ? '▾' : '▸';
    if (open) _agentEvalExpanded.add(model); else _agentEvalExpanded.delete(model);
}

// 2026-12-18: 评测页按需刷新 — 进页/切回拉一次; 后台任务 (agent 评测 / 用量建议
// 生成, 都是 fire-and-forget) 在跑时每 5s 跟进度, 跑完自动停 (不再 20s 常驻轮询)
let _evalPollTimer = null;
let _evalRunningSeen = { agent: false, usage: false };

function stopEvalPoll() {
    if (_evalPollTimer) { clearTimeout(_evalPollTimer); _evalPollTimer = null; }
    _evalRunningSeen = { agent: false, usage: false };
}

function scheduleEvalPoll() {
    if (_evalPollTimer) return;
    _evalPollTimer = setTimeout(_checkEvalRunning, 5000);
}

async function _checkEvalRunning() {
    _evalPollTimer = null;
    if (_currentPage !== 'eval') return;
    try {
        const resp = await authFetch('/dashboard/api/eval/running');
        if (!resp.ok) return;
        const st = await resp.json();
        const agentRunning = (st.agent || []).length > 0;
        const usageRunning = !!st.usage;
        // 在跑 → 拉最新结果; 刚跑完 (上一拍还在跑) → 再拉一次最终结果
        if (agentRunning || _evalRunningSeen.agent) loadAgentEval();
        if (usageRunning || _evalRunningSeen.usage) loadEvalUsageSuggestions();
        _evalRunningSeen = { agent: agentRunning, usage: usageRunning };
        if (agentRunning || usageRunning) scheduleEvalPoll();
    } catch (e) { /* 静默: 切页/手动刷新兜底 */ }
}

async function loadAgentEval() {
    const runsEl = document.getElementById('agent-eval-runs-list');
    const sel = document.getElementById('agent-eval-model-select');
    const btn = document.getElementById('agent-eval-run-btn');
    let models = [];
    try {
        const resp = await authFetch('/dashboard/api/eval/agent-models');
        if (resp.ok) models = (await resp.json()).items || [];
    } catch (e) { console.warn('agent models failed:', e); }
    if (sel) {
        if (models.length) {
            const cur = sel.value;
            sel.innerHTML = '<option value="">' + models.length + ' 个候选 (T0/T1 + 订阅/免费渠道)</option>'
                + models.map(m => '<option value="' + esc(m.model) + '">' + esc(m.model)
                    + ' (' + esc(m.tier) + ' · ' + esc(m.channel_name) + ')</option>').join('');
            sel.value = cur;
            if (btn) btn.disabled = false;
        } else {
            sel.innerHTML = '<option value="">无候选 (需 T0/T1 且有订阅/免费渠道)</option>';
            if (btn) btn.disabled = true;
        }
    }
    if (!runsEl) return;
    try {
        const resp = await authFetch('/dashboard/api/eval/agent-runs');
        if (!resp.ok) return;
        const items = (await resp.json()).items || [];
        if (!items.length) {
            runsEl.innerHTML = '<p class="loading">暂无 Agent 评测 — 选候选模型点「开始」</p>';
            return;
        }
        const rows = items.map(r => {
            const scoreTxt = r.score == null ? '—' : Math.round(r.score * 100) + '% (' + r.passed + '/' + r.samples + ')';
            const failBadge = r.tasks_failed > 0
                ? ' <span class="badge badge-warn">' + r.tasks_failed + ' 供给失败</span>' : '';
            const skipBadge = r.tasks_skipped > 0
                ? ' <span class="badge">' + r.tasks_skipped + ' 跳过</span>' : '';
            const opened = _agentEvalExpanded.has(r.model);
            let html = '<tr class="expandable-row" data-model="' + esc(r.model) + '" onclick="toggleAgentEvalDetail(this)">'
                + '<td><span class="expand-icon">' + (opened ? '▾' : '▸') + '</span> <b>' + esc(r.model) + '</b></td>'
                + '<td>' + scoreTxt + '</td>'
                + '<td>' + r.tasks + ' 任务' + failBadge + skipBadge + '</td>'
                + '<td><span class="text-muted">' + esc(r.suite || '—') + '</span></td>'
                + '<td class="text-muted">' + (r.last_at || '').replace('T', ' ').slice(0, 19) + '</td>'
                + '</tr>';
            const details = (r.task_details || []).map(t => {
                const ok = t.status === 'completed';
                const badge = ok ? 'badge-info' : (t.status === 'supply_failed' ? 'badge-warn' : '');
                const tScore = ok
                    ? Math.round((t.score || 0) * 100) + '% (' + t.passed + '/' + t.samples + ')'
                    : '—';
                return '<tr>'
                    + '<td><div>' + esc(t.title || t.task_id) + ' <span class="text-muted" style="font-size:11px">'
                    + esc(t.task_id) + '</span></div>'
                    + (t.desc ? '<div class="text-muted" style="font-size:11px;">' + esc(t.desc) + '</div>' : '')
                    + '</td>'
                    + '<td><span class="badge ' + badge + '">' + esc(t.status) + '</span></td>'
                    + '<td>' + tScore + '</td>'
                    + '<td style="font-size:12px;max-width:460px">' + esc(t.detail || '') + '</td>'
                    + '<td class="text-muted" style="font-size:11px">'
                    + (t.at || '').replace('T', ' ').slice(0, 19) + '</td>'
                    + '</tr>';
            }).join('');
            html += '<tr class="key-detail-row" style="display:' + (opened ? '' : 'none') + ';"><td colspan="5" style="padding:8px 12px;">'
                + '<table class="table" style="margin:0;font-size:12px;"><thead><tr>'
                + '<th>任务 / 简述</th><th>状态</th><th>通过</th><th>说明</th><th>时间</th>'
                + '</tr></thead><tbody>' + details + '</tbody></table></td></tr>';
            return html;
        }).join('');
        runsEl.innerHTML = '<table class="table"><thead><tr><th>模型</th><th>通过率</th>'
            + '<th>任务</th><th>任务集</th><th>时间</th></tr></thead><tbody>' + rows + '</tbody></table>'
            + '<div class="text-muted" style="font-size:11px;padding:4px 12px;">'
            + '点行展开逐任务明细；每任务采样 3 次，取最近一轮（供给失败单独标记，不计能力 0 分；文本模型跳过视觉任务）。</div>';
    } catch (e) { console.warn('agent runs failed:', e); }
}

async function agentEvalStart() {
    const sel = document.getElementById('agent-eval-model-select');
    const state = document.getElementById('agent-eval-state');
    const btn = document.getElementById('agent-eval-run-btn');
    if (!sel || !sel.value) return;
    btn.disabled = true;
    if (state) state.textContent = '启动中…';
    try {
        const resp = await authFetch('/dashboard/api/eval/agent-run', {
            method: 'POST', headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({model: sel.value}),
        });
        if (resp.ok) {
            if (state) state.textContent = '已启动（约 1-3 分钟），完成后列表自动刷新';
            scheduleEvalPoll();
        } else {
            const err = await resp.json().catch(() => ({}));
            if (state) state.textContent = '启动失败: ' + (err.detail || resp.status);
            btn.disabled = false;
        }
    } catch (e) {
        if (state) state.textContent = '启动失败: ' + e;
        btn.disabled = false;
    }
}

async function agentEvalSuggest() {
    // V6.25: agent 评测结果 → 建议中心 (pending, source=agent_eval)。
    // 人工在「运维 → 建议中心」审批, apply_suggestions 生效。
    const state = document.getElementById('agent-eval-state');
    const btn = document.getElementById('agent-suggest-btn');
    if (btn) btn.disabled = true;
    if (state) state.textContent = '生成中…';
    try {
        const resp = await authFetch('/dashboard/api/eval/agent-suggest', { method: 'POST' });
        if (resp.ok) {
            if (state) state.textContent = '已生成 pending 建议 — 到「建议中心」审批后生效';
            setTimeout(loadAgentEval, 4000);
        } else {
            if (state) state.textContent = '生成失败: ' + resp.status;
        }
    } catch (e) {
        if (state) state.textContent = '生成失败: ' + e;
    } finally {
        if (btn) btn.disabled = false;
    }
}

// ===== 评测 P2: 按建议入组 (预检 + 人工确认) =====
async function evalOpenGroupPlan(runId) {
    const box = document.getElementById('eval-group-plan');
    if (!box) return;
    box.innerHTML = '<p class="loading">预检中…</p>';
    try {
        const resp = await authFetch('/dashboard/api/eval/runs/' + runId + '/group-plan');
        if (!resp.ok) {
            const err = await resp.json().catch(() => ({}));
            box.innerHTML = '<p class="badge badge-warn" style="display:inline-block">预检失败: '
                + esc(err.detail || resp.status) + '</p>';
            return;
        }
        const p = await resp.json();
        const checks = (p.checks || []).map(c =>
            '<li>' + (c.ok ? '✓' : '<b style="color:var(--color-danger)">✗</b>') + ' '
            + esc(c.detail) + '</li>').join('');
        const warns = (p.warnings || []).map(w =>
            '<li style="color:var(--color-warning)">⚠ ' + esc(w) + '</li>').join('');
        const needsActivate = (p.checks || []).some(c => c.key === 'registry' && !c.ok)
            && p.current && p.current.registry_status && p.current.registry_status !== 'active';
        box.innerHTML = '<div style="margin-top:10px;padding:10px;border:1px solid var(--border);border-radius:6px">'
            + '<div style="font-size:12px;color:var(--text-secondary);margin-bottom:6px">'
            + '评测建议: <b>' + esc(p.suggested.tier || '—') + '</b> → <b>' + esc(p.suggested.group || '—')
            + '</b> (置信 ' + esc(p.suggested.confidence || '—') + ')</div>'
            + '<ul style="margin:0 0 8px 18px;font-size:12px">' + checks + warns + '</ul>'
            + '<div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;font-size:12px">'
            + '<label>tier <select id="eval-plan-tier" class="btn" style="padding:2px 6px">'
            + ['T0', 'T1', 'T2', 'T3'].map(t => '<option value="' + t + '"'
                + (t === (p.prefill.tier || '') ? ' selected' : '') + '>' + t + '</option>').join('')
            + '</select></label>'
            + '<label>组 <input id="eval-plan-group" class="btn" style="padding:2px 6px;min-width:150px" value="'
            + esc(p.prefill.group || '') + '"></label>'
            + '<label>priority <input id="eval-plan-priority" type="number" class="btn" style="padding:2px 6px;width:80px" value="'
            + (p.prefill.priority !== null && p.prefill.priority !== undefined ? p.prefill.priority : '') + '"></label>'
            + (needsActivate ? '<label><input type="checkbox" id="eval-plan-activate"> 同时激活 registry</label>' : '')
            + '</div>'
            + '<div style="margin-top:10px;display:flex;gap:10px;align-items:center">'
            + '<button class="btn btn-primary btn-sm" id="eval-plan-apply-btn" onclick="evalApplyGroupPlan(' + runId + ')">确认入组</button>'
            + '<button class="btn btn-sm" onclick="document.getElementById(\'eval-group-plan\').innerHTML=\'\'">取消</button>'
            + '<span id="eval-plan-state" class="meta"></span></div></div>';
    } catch (e) {
        box.innerHTML = '<p class="loading">预检失败: ' + esc(String(e)) + '</p>';
    }
}

async function evalApplyGroupPlan(runId) {
    const state = document.getElementById('eval-plan-state');
    const btn = document.getElementById('eval-plan-apply-btn');
    const tier = document.getElementById('eval-plan-tier');
    const group = document.getElementById('eval-plan-group');
    const prio = document.getElementById('eval-plan-priority');
    const act = document.getElementById('eval-plan-activate');
    if (btn) btn.disabled = true;
    if (state) state.textContent = '写入中…';
    const payload = {
        tier: tier ? tier.value : null,
        group: group ? group.value.trim() : null,
        priority: prio && prio.value !== '' ? parseInt(prio.value, 10) : null,
        activate_registry: act ? act.checked : false,
    };
    try {
        const resp = await authFetch('/dashboard/api/eval/runs/' + runId + '/group-apply', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        });
        if (!resp.ok) {
            const err = await resp.json().catch(() => ({}));
            if (state) state.textContent = '失败: ' + (err.detail || resp.status);
            if (btn) btn.disabled = false;
            return;
        }
        const r = await resp.json();
        const actionTxt = { inserted: '已新增成员', reactivated: '已复活软删成员', already_member: '已是成员（未改动）' }[r.member_action] || r.member_action;
        if (state) {
            state.textContent = actionTxt + ' · priority=' + r.priority
                + (r.tier_changed ? ' · tier→' + r.tier : '')
                + (r.cache_refreshed ? ' · 路由缓存已刷新' : ' · 缓存 60s 内自愈');
        }
        // 刷新下拉与列表 (组态变了)
        setTimeout(() => { loadEvalModels(); loadEvalRuns(); }, 1200);
    } catch (e) {
        if (state) state.textContent = '失败: ' + e;
        if (btn) btn.disabled = false;
    }
}

async function evalOpenDetail(runId) {
    const card = document.getElementById('eval-detail-card');
    const title = document.getElementById('eval-detail-title');
    const body = document.getElementById('eval-detail-body');
    if (!card || !body) return;
    card.hidden = false;
    body.innerHTML = '<p class="loading">加载中…</p>';
    try {
        const resp = await authFetch('/dashboard/api/eval/runs/' + runId);
        if (!resp.ok) { body.innerHTML = '<p class="loading">加载失败</p>'; return; }
        const r = await resp.json();
        if (title) title.textContent = '#' + r.id + ' ' + r.model;
        let html = '';
        if (r.channel_error) {
            html += '<p class="badge badge-warn" style="display:inline-block">渠道级失败: ' + esc(r.channel_error) + '</p>';
        } else {
            const dims = r.dim_scores || {};
            html += '<div style="display:flex;gap:16px;flex-wrap:wrap;margin:6px 0 10px;">';
            Object.keys(dims).forEach(k => {
                const v = dims[k];
                const pct = Math.round(v * 100);
                html += '<div style="min-width:130px"><div style="font-size:11px;color:var(--text-secondary)">'
                    + esc(k) + ' · ' + pct + ' 分</div>'
                    + '<div class="confidence-bar"><div class="confidence-fill' + (pct >= 70 ? ' confidence-fill-high' : pct >= 50 ? ' confidence-fill-mid' : ' confidence-fill-low') + '" style="width:' + pct + '%"></div></div></div>';
            });
            html += '</div>';
            html += '<p style="margin:2px 0">总分 <b>' + (r.total_score === null ? '—' : Math.round(r.total_score * 100)) + '</b>'
                + ' · 定级 <b>' + esc(r.tier || '—') + '</b> → ' + esc(r.group || '')
                + ' · 置信 <b>' + esc(r.confidence || '—') + '</b>'
                + ' · 渠道 <code>' + esc(r.channel_name || '—') + '</code>'
                + ' · 上游 <code>' + esc(r.upstream_model || '—') + '</code></p>';
            (r.notes || []).forEach(n => { html += '<p style="font-size:12px;color:var(--text-muted);margin:1px 0">· ' + esc(n) + '</p>'; });
        }
        html += '<table class="table" style="margin-top:10px"><thead><tr>'
            + '<th>题</th><th>维度</th><th>得分</th><th>耗时</th><th>判定/说明</th>'
            + '</tr></thead><tbody>';
        (r.questions || []).forEach(q => {
            let scoreTxt = '<b>' + Math.round(q.score * 100) + '</b>';
            if (q.skipped) scoreTxt = '<span class="badge badge-info">跳过</span>';
            else if (q.errored) scoreTxt = '<span class="badge badge-warn">失败</span>';
            html += '<tr><td>' + esc(q.question_id) + '</td><td>' + esc(q.dimension) + '</td>'
                + '<td>' + scoreTxt + '</td>'
                + '<td>' + (q.latency_ms !== null ? Math.round(q.latency_ms / 1000) + 's' : '—') + '</td>'
                + '<td style="font-size:12px;max-width:420px">' + esc(q.detail || '') + '</td></tr>';
        });
        html += '</tbody></table>';
        // P2: 有定级建议 → 给"按建议入组"入口 (预检 + 人工确认)
        if (r.status === 'completed' && r.group) {
            html += '<div style="margin-top:12px;display:flex;gap:10px;align-items:center;flex-wrap:wrap;">'
                + '<button class="btn btn-sm" onclick="evalOpenGroupPlan(' + r.id + ')">按建议入组…</button>'
                + '<span class="meta">先预检，人工确认后才写库</span></div>'
                + '<div id="eval-group-plan"></div>';
        }
        body.innerHTML = html;
    } catch (e) { body.innerHTML = '<p class="loading">加载失败: ' + esc(String(e)) + '</p>'; }
}

// 待补价卡 (2026-10-15): model_list 自动同步的 NULL 价格行盘点, 无待补时隐藏
async function loadUnpricedCard() {
    const card = document.getElementById('unpriced-card');
    const container = document.getElementById('unpriced-list');
    if (!card || !container) return;
    try {
        const resp = await authFetch('/dashboard/api/pricing/unpriced');
        if (!resp.ok) { card.hidden = true; return; }
        const data = await resp.json();
        const pending = data.chat_pending || [];
        if (!pending.length) { card.hidden = true; return; }
        card.hidden = false;
        const badge = document.getElementById('unpriced-count');
        if (badge) badge.textContent = pending.length + ' 待补';
        const byChannel = {};
        pending.forEach(x => { (byChannel[x.channel] = byChannel[x.channel] || []).push(x.model); });
        let html = '';
        for (const [ch, models] of Object.entries(byChannel)) {
            html += '<div style="margin-bottom:6px;"><b style="font-size:12px;">' + esc(ch) + '</b>'
                + ' <span class="text-muted" style="font-size:11px;">' + models.length + ' 个</span>'
                + '<div style="font-size:11px;color:var(--text-secondary);margin-top:2px;">'
                + models.slice(0, 8).map(m => '<code>' + esc(m) + '</code>').join(' · ')
                + (models.length > 8 ? ' …等 ' + models.length + ' 个' : '') + '</div></div>';
        }
        html += '<div style="font-size:11px;color:var(--text-muted);margin-top:4px;">'
            + esc(data.hint || '') + (data.non_chat_count ? ' · 另有 ' + data.non_chat_count + ' 个非聊天类(语音/生图等)未列' : '') + '</div>';
        container.innerHTML = html;
    } catch (e) { card.hidden = true; }
}
function loadRegistryModelsCard() { return loadJsonCard('registry-models-list', '/dashboard/api/registry/models', renderRegistryModels, filterRegistry); }
function loadRegistryGroupsCard() { return loadJsonCard('registry-groups-list', '/dashboard/api/registry/groups', renderRegistryGroups); }
function loadPromotionsCard() { return loadJsonCard('promotions-list', '/dashboard/api/promotions', renderPromotions); }
function loadPromotionReviewsCard() { return loadJsonCard('promotion-review-list', '/dashboard/api/promotion-reviews', renderPromotionReview); }
function loadPendingReviewCard() { return loadJsonCard('pending-review-list', '/dashboard/api/pending-review', renderPendingReview); }
function loadPriceSuggestionsCard() { return loadJsonCard('price-suggestions-list', '/dashboard/api/price-suggestions', renderPriceSuggestions); }
function loadUnroutableCard() { return loadUnroutableModels(); }
function loadAccountsCard() { loadAccounts(); loadActiveChannels(); }
// loadWeeklyReportLatest 定义在周报 markdown 渲染区 (带 marked.parse, 此处不重复)

// ---- 概览新增卡 ----

let _overviewTrendChart = null;

// 标价 vs 实付 趋势 (概览缩略版, 配置与成本审计趋势一致)
async function loadOverviewTrend() {
    const canvas = document.getElementById('overview-trend-chart');
    if (!canvas) return;
    try {
        const resp = await authFetch(`/dashboard/api/usage/cost-trend?days=${fmtDays()}`);
        if (!resp.ok) return;
        const trend = await resp.json();
        // 24h 档为小时桶 ("2026-09-12 09:00"), 刻度只取 HH:00; 日桶用完整日期
        const tick = d => fmtDays() === 1 ? (d.date || '').slice(11, 16) : d.date;
        if (_overviewTrendChart) { _overviewTrendChart.destroy(); _overviewTrendChart = null; }
        _overviewTrendChart = new Chart(canvas, {
            type: 'line',
            data: {
                labels: (trend.items || []).map(tick),
                datasets: [{
                    label: '官方标价 ¥',
                    data: (trend.items || []).map(d => d.list_cost_yuan),
                    borderColor: _cssColor('--color-info', 1),
                    backgroundColor: _cssColor('--color-info', 0.15),
                    tension: 0.3,
                    fill: true,
                }, {
                    label: '实付 ¥',
                    data: (trend.items || []).map(d => d.cost_yuan),
                    borderColor: _cssColor('--color-success', 1),
                    backgroundColor: _cssColor('--color-success', 0.15),
                    tension: 0.3,
                    fill: true,
                }],
            },
            options: {
                responsive: true,
                    maintainAspectRatio: false,
                plugins: { legend: { labels: { color: _cssVar('--text-secondary') } } },
                scales: {
                    x: { ticks: { color: _cssVar('--text-muted') }, grid: { color: _cssVar('--border-muted') } },
                    y: { ticks: { color: _cssVar('--text-muted') }, grid: { color: _cssVar('--border-muted') }, beginAtZero: true }
                }
            }
        });
    } catch (e) { console.warn('overview trend failed:', e); }
}

// Top 模型 (前 5)
async function loadUsageTop() {
    const el = document.getElementById('usage-top-list');
    if (!el) return;
    try {
        const resp = await authFetch(`/dashboard/api/usage/cost-by-model?days=${fmtDays()}`);
        if (!resp.ok) return;
        const items = (await resp.json()).items || [];
        // 接口默认按标价降序 (成本审计口径); 概览卡是流量视角, 标价未知的高流量
        // 模型 (如 PaddleOCR/minimax) 会被沉底截掉, 这里改按请求数排
        const rows = items.filter(it => it.model)
            .sort((a, b) => (b.request_count || 0) - (a.request_count || 0));
        if (rows.length === 0) {
            el.innerHTML = '<p class="empty">近 ' + fmtDays() + ' 天无用量数据</p>';
            return;
        }
        let html = '<table><thead><tr><th>模型</th><th' + mdTitle('requests') + '>请求</th><th' + mdTitle('paid') + '>实付</th><th' + mdTitle('listPrice') + '>标价</th></tr></thead><tbody>';
        for (const it of rows.slice(0, 5)) {
            html += '<tr><td><code class="text-mono">' + esc(it.model || '—') + '</code></td>'
                + '<td>' + fmtNum(it.request_count) + '</td>'
                + '<td class="mono">' + _costFmt(it.cost_yuan) + '</td>'
                + '<td class="mono">' + _costFmt(it.list_cost_yuan) + '</td></tr>';
        }
        html += '</tbody></table>';
        el.innerHTML = html;
    } catch (e) { console.warn('usage top failed:', e); }
}

// 分组概览 (前 3 tier)
async function loadGroupOverview() {
    const el = document.getElementById('group-overview-list');
    if (!el) return;
    try {
        const resp = await authFetch(`/dashboard/api/usage/cost-by-group?days=${fmtDays()}`);
        if (!resp.ok) return;
        const items = (await resp.json()).items || [];
        if (items.length === 0) {
            el.innerHTML = '<p class="empty">近 ' + fmtDays() + ' 天无分组用量</p>';
            return;
        }
        const totalReq = items.reduce((s, it) => s + (it.request_count || 0), 0) || 1;
        let html = '<table><thead><tr><th>分组</th><th' + mdTitle('requests') + '>请求</th><th>占比</th><th' + mdTitle('paid') + '>实付</th></tr></thead><tbody>';
        for (const it of items.slice(0, 3)) {
            const pct = Math.round((it.request_count || 0) / totalReq * 100);
            html += '<tr><td><code class="text-mono">' + esc(it.group_id || '—') + '</code></td>'
                + '<td>' + fmtNum(it.request_count) + '</td>'
                + '<td><div class="bar-track"><div class="bar-fill" style="width:' + pct + '%"></div></div></td>'
                + '<td class="mono">' + _costFmt(it.cost_yuan) + '</td></tr>';
        }
        html += '</tbody></table>';
        el.innerHTML = html;
    } catch (e) { console.warn('group overview failed:', e); }
}

// 今日摘要: 过去 24h 请求 + 账号/队列异常一行速览
async function loadTodaySummary() {
    const el = document.getElementById('today-summary');
    if (!el) return;
    try {
        const [usageResp, acctResp, pendResp] = await Promise.all([
            authFetch('/dashboard/api/usage/summary?days=1'),
            authFetch('/dashboard/api/accounts'),
            authFetch('/dashboard/api/pending-summary'),
        ]);
        const usage = usageResp.ok ? await usageResp.json() : [];
        const reqs = (usage || []).reduce((s, r) => s + (r.request_count || 0), 0);
        const accounts = acctResp.ok ? ((await acctResp.json()).accounts || []) : [];
        const inactive = accounts.filter(a => (a.status || 'active') !== 'active').length;
        const pending = pendResp.ok ? ((await pendResp.json()).total || 0) : 0;
        const issues = [];
        if (inactive > 0) issues.push(inactive + ' 个账号非 active');
        if (pending > 0) issues.push(pending + ' 项待处理');
        if (issues.length === 0) {
            el.innerHTML = '<div class="text-success" style="font-size:13px;padding:4px 0;">✓ 一切正常 — 24h 内 ' + fmtNum(reqs) + ' 个请求 · 全部账号 active · 无待处理积压</div>';
        } else {
            el.innerHTML = '<div style="font-size:13px;padding:4px 0;">24h 内 ' + fmtNum(reqs) + ' 个请求 · '
                + '<span style="color:var(--color-warning);">' + issues.join(' · ') + '</span>'
                + ' — 详情见 <a href="#/ops">运维</a></div>';
        }
    } catch (e) { console.warn('today summary failed:', e); }
}

// ---- 顶栏 badge (唯一跨页常驻轮询) ----

async function refreshBadges() {
    try {
        const [pendResp, suggResp] = await Promise.all([
            // V6.3.1: badge 只数持久项 — 瞬时冷却 15~60s 自愈, 30s 轮询撞上
            // 冷却窗口就会出现 "badge 有数、进运维页已空" 的竞态假警报
            authFetch('/dashboard/api/pending-summary?exclude_transient=true'),
            authFetch('/dashboard/api/suggestions/unified?status=pending'),
        ]);
        let pend = 0;
        if (pendResp.ok) pend = (await pendResp.json()).total || 0;
        let sugg = 0;
        if (suggResp.ok) {
            const d = await suggResp.json();
            sugg = (d.items || []).length;
        }
        const bp = document.getElementById('badge-pending');
        if (bp) { bp.hidden = pend === 0; const b = bp.querySelector('b'); if (b) b.textContent = pend; }
        const bs = document.getElementById('badge-suggestions');
        if (bs) { bs.hidden = sugg === 0; const b = bs.querySelector('b'); if (b) b.textContent = sugg; }
    } catch (e) { /* badge 静默失败, 不干扰页面 */ }
}

// ---- 页面注册表 + 调度器 ----

const PAGE_ROUTES = {
    // setup: 首启引导页 (仅无任何渠道账号时自动进入; 不在侧边栏, 数据仅在进页时拉)
    setup:    { title: '初始化配置', ms: 600000, loaders: [], once: [loadSetupCatalog] },
    overview: { title: '概览', ms: 60000, loaders: [loadOverviewKPIs, loadOverviewTrend, loadUsageTop, loadGroupOverview, loadTodaySummary] },
    cost:     { title: '成本', ms: 60000, loaders: [loadCostAudit, loadCacheStatsList] },
    usage:    { title: '用量', ms: 60000, loaders: [loadUsageChart, loadUserUsage, loadUserTrend, loadGroupRouting, loadPerf, loadRequests], once: [loadRequestFilterOptions] },
    // channels: 渠道状态会随冷却自愈与上下架变动, 保留 30s 轮询;
    // 价格表 / registry 模型/分组/用户 Key/采集源是配置类数据 (仅人为或脚本操作才变, 进页即新),
    // 周报周级生成 — 以上均只在进页时加载一次 (once).
    // 注意: 情报页三张审批卡必须留在轮询 — 批准/拒绝只做本地 card.remove(), 卡间联动全靠轮询.
    channels: { title: '渠道', ms: 30000, loaders: [loadChannelsCard], once: [loadUnpricedCard, loadPricesCard, loadRegistryModelsCard, loadRegistryGroupsCard] },
    intel:    { title: '情报', ms: 120000, loaders: [loadPromotionsCard, loadPromotionReviewsCard, loadPendingReviewCard, loadPriceSuggestionsCard, loadUnroutableCard], once: [loadReportsList, loadWeeklyReportLatest] },
    ops:      { title: '运维', ms: 60000, loaders: [loadOpsOverview, loadPendingSummary, loadCooldownEvents, loadJobsHealth, loadSuggestionsList, loadAccountsCard], once: [loadUserKeys, loadSources, renderMetricDefs] },
    // eval: 评测页 = P3 用量回流 + Agent 边界评测 (静态题库评测已下线 V6.24)。
    // 2026-12-18: 改为按需刷新 — 进页/切回拉一次, 不再 20s 常驻轮询 (数据只在
    // 手动触发后台任务或周级调度时变); 有任务在跑时由 scheduleEvalPoll 5s 跟进度。
    eval:     { title: '评测', ms: 0, loaders: [loadEvalUsageSuggestions, loadAgentEval] },
};

let _currentPage = null;
let _pageTimer = null;

function showPage(name) {
    if (!PAGE_ROUTES[name]) name = 'overview';
    _currentPage = name;
    document.querySelectorAll('.page').forEach(p => p.classList.toggle('active', p.id === 'page-' + name));
    document.querySelectorAll('.nav-item').forEach(n => n.classList.toggle('active', n.dataset.page === name));
    if (location.hash !== '#/' + name) {
        try { history.replaceState(null, '', '#/' + name); } catch (e) { /* ignore */ }
    }
    if (_pageTimer) clearInterval(_pageTimer);
    window.scrollTo(0, 0); // 切页回到顶部 (长页切换不必来回滚)
    const page = PAGE_ROUTES[name];
    const runAll = () => page.loaders.forEach(fn => { try { fn(); } catch (e) { console.warn(name + ' loader failed:', e); } });
    (page.once || []).forEach(fn => { try { fn(); } catch (e) { console.warn(name + ' once-loader failed:', e); } });
    runAll();
    // ms=0 → 无常驻轮询 (按需刷新的页面, 如评测页)
    _pageTimer = page.ms ? setInterval(runAll, page.ms) : null;
    // 评测页: 进页时检查是否有后台任务在跑 (有则 5s 跟进度); 离开则停掉跟进轮询
    if (name === 'eval') scheduleEvalPoll(); else stopEvalPoll();
}

function initNav() {
    document.querySelectorAll('.nav-item').forEach(n => {
        n.addEventListener('click', (e) => { e.preventDefault(); showPage(n.dataset.page); });
    });
    window.addEventListener('hashchange', () => {
        const r = location.hash.replace(/^#\//, '') || 'overview';
        if (r !== _currentPage) showPage(r);
    });
    // 返回顶部按钮: 滚动超 400px 出现
    const backTop = document.getElementById('back-top');
    if (backTop) {
        window.addEventListener('scroll', () => { backTop.hidden = window.scrollY < 400; }, { passive: true });
        backTop.addEventListener('click', () => window.scrollTo({ top: 0, behavior: 'smooth' }));
    }
    showPage(location.hash.replace(/^#\//, '') || 'overview');
}

// ============================================================
// Phase 3b (2026-09-05): 请求日志 — docs/dashboard-phase3-design.md §3
// 列表: usage_logs 明细 (状态/模型/渠道/Key 过滤 + 分页); 转录: 行内按钮开抽屉,
// 后端按 model+时间窗 best-effort 匹配, 仅 admin key 可见 (中间件保证)。
// ============================================================

// V6.18 (2026-10-22): ErrorCategory → 中文标签 (9 类, 与 gateway/error_classifier.py 对齐)
const _ERR_TYPE_LABELS = {
    quota_exhausted: '配额耗尽', auth_failed: '鉴权失败', rate_limited: '限流',
    model_unsupported: '模型不支持', context_window: '上下文超限',
    network_transient: '网络抖动', upstream_5xx: '上游 5xx',
    client_error: '客户端错误', unknown: '未知错误',
};
function errTypeLabel(t) { return _ERR_TYPE_LABELS[t] || t || ''; }

let _reqPage = 1, _reqStatus = 'all', _reqModel = '', _reqChannel = '', _reqKey = '', _reqUser = '', _reqDebounce = null;

function requestsFilterChanged() {
    const s = document.getElementById('req-status');
    const m = document.getElementById('req-model');
    const c = document.getElementById('req-channel');
    const k = document.getElementById('req-key');
    const u = document.getElementById('req-user');
    _reqStatus = s ? s.value : 'all';
    _reqModel = m ? m.value.trim() : '';
    _reqChannel = c ? c.value : '';
    _reqKey = k ? k.value : '';
    _reqUser = u ? u.value : '';
    _reqPage = 1;
    clearTimeout(_reqDebounce);
    _reqDebounce = setTimeout(loadRequests, 300);
}

// 渠道/Key 筛选选项 — 配置类数据, 进用量页时刷一次 (PAGE_ROUTES once), 不进 60s 轮询。
// Key 显示名与后端 key_label_map 同规则: label||prefix, 同名 label 跨用户时追加 (username);
// 已吊销 key 保留在选项里 (历史请求仍可按它过滤), 标注区分。
async function loadRequestFilterOptions() {
    const cSel = document.getElementById('req-channel');
    const kSel = document.getElementById('req-key');
    const uSel = document.getElementById('req-user');
    if (!cSel || !kSel) return;
    try {
        const [chResp, keyResp] = await Promise.all([
            authFetch('/dashboard/api/channels'),
            authFetch('/dashboard/api/keys'),
        ]);
        if (chResp.ok) {
            const channels = await chResp.json();
            const cur = cSel.value;
            cSel.innerHTML = '<option value="">全部渠道</option>' + channels.map(ch =>
                '<option value="' + ch.id + '">' + esc(ch.name) + (ch.status !== 'active' ? ' (停用)' : '') + '</option>'
            ).join('');
            if ([...cSel.options].some(o => o.value === cur)) cSel.value = cur;
        }
        if (keyResp.ok) {
            const data = await keyResp.json();
            const entries = [];
            for (const u of (data.users || [])) {
                for (const k of (u.keys || [])) {
                    const base = k.label || k.key_prefix;
                    if (base) entries.push({ id: k.id, base, username: u.username, status: k.status });
                }
            }
            const owners = {};
            for (const e of entries) (owners[e.base] = owners[e.base] || new Set()).add(e.username);
            const cur = kSel.value;
            kSel.innerHTML = '<option value="">全部 Key</option>' + entries.map(e => {
                let text = e.base;
                if (e.username && owners[e.base].size > 1) text += ' (' + e.username + ')';
                if (e.status === 'revoked') text += ' (已吊销)';
                return '<option value="' + e.id + '">' + esc(text) + '</option>';
            }).join('');
            if ([...kSel.options].some(o => o.value === cur)) kSel.value = cur;
            // V6.12: 用户筛选下拉 — 同一 /api/keys 响应顺带填充 (含零用量用户)
            if (uSel) {
                const curU = uSel.value;
                uSel.innerHTML = '<option value="">全部用户</option>' + (data.users || []).map(u =>
                    '<option value="' + u.id + '">' + esc(u.display_name ? u.username + ' (' + u.display_name + ')' : u.username) + '</option>'
                ).join('');
                if ([...uSel.options].some(o => o.value === curU)) uSel.value = curU;
            }
        }
    } catch (e) { /* 选项加载失败不阻塞日志主列表, 下拉退化为只有"全部" */ }
}

function requestsPage(delta) {
    _reqPage = Math.max(1, _reqPage + delta);
    loadRequests();
}

async function loadRequests() {
    const list = document.getElementById('requests-list');
    if (!list) return;
    try {
        const params = new URLSearchParams({
            days: String(fmtDays()), status: _reqStatus,
            page: String(_reqPage), page_size: '50',
        });
        if (_reqModel) params.set('model', _reqModel);
        if (_reqChannel) params.set('channel_id', _reqChannel);
        if (_reqKey) params.set('key_id', _reqKey);
        if (_reqUser) params.set('caller_id', _reqUser);
        const resp = await authFetch(`/dashboard/api/requests?${params}`);
        if (!resp.ok) {
            list.innerHTML = '<p class="error">加载失败: HTTP ' + resp.status + '</p>';
            return;
        }
        const data = await resp.json();
        const totalPages = Math.max(1, Math.ceil(data.total / data.page_size));
        const meta = document.getElementById('req-meta');
        if (meta) meta.textContent = '共 ' + fmtNum(data.total) + ' 条 · 第 ' + data.page + '/' + totalPages + ' 页';
        const prev = document.getElementById('req-prev');
        const next = document.getElementById('req-next');
        if (prev) prev.disabled = data.page <= 1;
        if (next) next.disabled = data.page >= totalPages;
        if (!data.items.length) {
            list.innerHTML = '<p class="empty">当前过滤条件下无请求记录</p>';
            return;
        }
        let html = '<div class="scroll-y-420"><table><thead><tr><th>时间</th><th>模型</th><th>渠道</th><th>Key</th><th>状态</th><th>延迟</th><th>Token</th><th>实付</th><th></th></tr></thead><tbody>';
        for (const r of data.items) {
            const cls = r.status_code >= 500 ? 'st-error' : (r.status_code >= 400 ? 'st-warn' : 'st-ok');
            // V6.18: 错误分类 tooltip (非流式失败此前 error_type 全空, 落库后可见)
            const errTip = r.error_type
                ? ' title="' + esc((r.error_type + (r.error_msg ? ': ' + r.error_msg : '')).slice(0, 200)) + '"'
                : '';
            const errTag = r.error_type
                ? ' <span class="text-muted" style="font-size:11px;">' + esc(errTypeLabel(r.error_type)) + '</span>'
                : '';
            html += '<tr>'
                + '<td class="mono" style="font-size:11px;">' + esc((r.created_at || '').replace('T', ' ').slice(5, 19)) + '</td>'
                + '<td><code class="text-mono">' + esc(r.model || '—') + '</code></td>'
                + '<td>' + esc(r.channel_name || '—')
                + (r.account_name ? ' <span class="text-muted" style="font-size:11px;" title="上游服务账号">· ' + esc(r.account_name) + '</span>' : '')
                + '</td>'
                + '<td>' + esc(r.key_label || '—') + '</td>'
                + '<td' + errTip + '><span class="status-pill ' + cls + '">' + esc(String(r.status_code)) + '</span>' + errTag + '</td>'
                + '<td class="mono">' + fmtLatency(r.latency_ms) + '</td>'
                + '<td class="mono">' + fmtTokens((r.input_tokens || 0) + (r.output_tokens || 0)) + (r.reasoning_tokens ? ' <span class="text-muted" title="其中思考 token (上游返回)">🧠' + fmtTokens(r.reasoning_tokens) + '</span>' : '') + '</td>'
                + '<td class="mono">' + fmtCNY(r.cost_yuan) + '</td>'
                + '<td><button class="btn-tiny" onclick="openRequestDrawer(' + r.id + ')">详情</button></td>'
                + '</tr>';
        }
        html += '</tbody></table></div>';
        list.innerHTML = html;
    } catch (e) {
        list.innerHTML = '<p class="error">加载失败: ' + esc(e.message) + '</p>';
    }
}

async function openRequestDrawer(id) {
    const overlay = document.getElementById('drawer-overlay');
    const drawer = document.getElementById('req-drawer');
    if (!drawer) return;
    if (overlay) overlay.hidden = false;
    drawer.hidden = false;
    const meta = document.getElementById('drawer-meta');
    const reqPre = document.getElementById('drawer-req');
    const respPre = document.getElementById('drawer-resp');
    const errBox = document.getElementById('drawer-err');
    const errHead = document.getElementById('drawer-err-h');
    if (meta) meta.textContent = '#' + id + ' 加载中…';
    if (reqPre) reqPre.textContent = '加载中…';
    if (respPre) respPre.textContent = '';
    if (errBox) { errBox.innerHTML = ''; errBox.hidden = true; }
    if (errHead) errHead.hidden = true;
    try {
        const resp = await authFetch(`/dashboard/api/requests/${id}/transcript`);
        const data = await resp.json();
        if (!resp.ok) {
            if (reqPre) reqPre.textContent = '加载失败: HTTP ' + resp.status + (resp.status === 403 ? ' (仅 admin key 可看转录)' : '');
            return;
        }
        if (meta) meta.textContent = '#' + id
            + (data.account_name ? ' · 账号 ' + data.account_name : '')
            + (data.truncated ? ' · 已截断 (超 256KB)' : '')
            + (data.transcript_created_at ? ' · 转录时间 ' + data.transcript_created_at.replace('T', ' ').slice(0, 19) : '');
        renderRequestError(errBox, errHead, data);
        if (reqPre) reqPre.textContent = data.request_body || '(无)';
        if (respPre) respPre.textContent = data.response_body || '(无)';
    } catch (e) {
        if (reqPre) reqPre.textContent = '加载失败: ' + e.message;
    }
}

// V6.18 (2026-10-22): 渲染错误分类 + 失败链 (断在哪一跳)
function renderRequestError(errBox, errHead, data) {
    if (!errBox) return;
    const etype = data.error_type;
    const chain = Array.isArray(data.failed_channels) ? data.failed_channels : [];
    if (!etype && !chain.length) return;

    let html = '';
    if (etype) {
        html += '<div style="font-size:12px;margin-bottom:6px;">'
            + '<strong>' + esc(errTypeLabel(etype)) + '</strong>'
            + (data.error_msg ? ' — ' + esc(String(data.error_msg).slice(0, 300)) : '')
            + '</div>';
    }
    if (chain.length) {
        html += '<div style="font-size:12px;">失败链 (' + chain.length + ' 跳, 本跳之前):</div>';
        html += '<div class="scroll-y-420"><table><thead><tr><th>渠道</th><th>账号</th><th>状态</th><th>分类</th><th>错误</th></tr></thead><tbody>';
        for (const c of chain) {
            html += '<tr>'
                + '<td>' + esc(c.channel || '—') + '</td>'
                + '<td>' + esc(c.account || '—') + '</td>'
                + '<td><span class="status-pill ' + (c.status >= 500 ? 'st-error' : 'st-warn') + '">' + esc(String(c.status || '?')) + '</span></td>'
                + '<td>' + esc(errTypeLabel(c.error_type)) + '</td>'
                + '<td style="font-size:11px;">' + esc(String(c.error_msg || '').slice(0, 120)) + '</td>'
                + '</tr>';
        }
        html += '</tbody></table></div>';
    }
    errBox.innerHTML = html;
    errBox.hidden = false;
    if (errHead) errHead.hidden = false;
}

function closeRequestDrawer() {
    const o = document.getElementById('drawer-overlay');
    const d = document.getElementById('req-drawer');
    if (o) o.hidden = true;
    if (d) d.hidden = true;
}

document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') closeRequestDrawer();
});

// ============================================================
// V6.3 F3 (自动化收口, 2026-09-05): 自动入组观察卡
// 纯只读埋点展示; S3 已于 2026-09-11 生效 (AUTO_JOIN_NON_T0=True, 门槛 0.9),
// 本卡转为持续监控. Playwright 促销采集 2026-10-12 下线后 auto-join 源
// (announcement/benchmark) 已停, 仅 httpx model_list registry 元信息更新在跑.
// ============================================================

// V6.x (2027-01-01, Phase A): 运维页「系统总览」— 单端点 /api/ops/status
// 调度器健康 / 外部 systemd timer (只读) / 备份 / 周报 / 待处理计数 / 观察 (不可路由)
async function loadOpsOverview() {
    const body = document.getElementById('ops-overview-body');
    const badge = document.getElementById('ops-overview-badge');
    if (!body) return;
    try {
        const resp = await authFetch('/dashboard/api/ops/status');
        if (!resp.ok) {
            body.innerHTML = '<p class="text-danger">加载失败: HTTP ' + resp.status + '</p>';
            return;
        }
        const d = await resp.json();
        const sched = d.scheduler || {};
        const h = sched.health || {};
        const counts = d.counts || {};
        const unr = d.unroutable || {};
        const backups = d.backups || {};
        const weekly = d.weekly_report || {};
        const push = weekly.push;
        const chips = [];
        chips.push(sched.running
            ? '<span class="badge badge-info">调度器运行中</span>'
            : '<span class="badge badge-danger">调度器未运行</span>');
        chips.push('<span class="badge">job ' + (sched.jobs_total || 0) + '</span>');
        chips.push('<span class="badge">healthy ' + (h.healthy || 0) + '</span>');
        if (h.warning) chips.push('<span class="badge badge-warn">warning ' + h.warning + '</span>');
        if (h.stale) chips.push('<span class="badge badge-danger">stale ' + h.stale + '</span>');
        if (h.unknown) chips.push('<span class="badge">unknown ' + h.unknown + '</span>');
        if (counts.needs_human) chips.push('<span class="badge badge-danger">需人工 ' + counts.needs_human + '</span>');
        if (counts.cooldown) chips.push('<span class="badge badge-warn">冷却中 ' + counts.cooldown + '</span>');
        let html = '<div style="display:flex;gap:6px;flex-wrap:wrap;margin-bottom:8px;">'
            + chips.join('') + '</div>';
        if (badge) badge.textContent = d.version || '—';

        html += '<div style="font-weight:600;font-size:12px;margin:8px 0 2px;">外部定时器 (systemd · 只读)</div>';
        html += '<table class="data-table" style="width:100%;font-size:12px;"><thead><tr>'
            + '<th>任务</th><th>计划</th><th>状态</th><th>上次触发</th><th>下次触发</th></tr></thead><tbody>';
        for (const t of (d.timers || [])) {
            html += '<tr><td>' + esc(t.name) + '</td><td>' + esc(t.schedule || '—') + '</td>'
                + '<td>' + (t.available === false ? '不可用' : esc(t.active || '—')) + '</td>'
                + '<td class="text-muted">' + esc(t.last_run || '—') + '</td>'
                + '<td class="text-muted">' + esc(t.next_run || '—') + '</td></tr>';
        }
        html += '</tbody></table>';

        const latest = backups.latest || {};
        html += '<div style="font-weight:600;font-size:12px;margin:8px 0 2px;">备份</div>';
        html += '<div style="font-size:12px;">心跳: <code>' + esc(backups.last_ok_at || '—') + '</code>'
            + ' · 本地 ' + (backups.count || 0) + ' 份 · 最新 <code>' + esc(latest.name || '—') + '</code></div>';

        html += '<div style="font-weight:600;font-size:12px;margin:8px 0 2px;">周报</div>';
        let pushTxt = '<span class="text-muted">无推送记录</span>';
        if (push) {
            pushTxt = (push.ok ? '<span class="text-success">推送成功</span>' : '<span class="text-danger">推送失败</span>')
                + ' (' + esc(push.channel || '?') + ', ' + esc(push.at || '?') + ')';
        }
        html += '<div style="font-size:12px;">最新: <code>' + esc(weekly.latest || '—') + '</code>'
            + ' (' + esc(weekly.latest_mtime || '—') + ') · ' + pushTxt + '</div>';

        html += '<div style="font-weight:600;font-size:12px;margin:8px 0 2px;">待处理 / 观察</div>';
        html += '<div style="font-size:12px;">待审建议 ' + (counts.pending_suggestions || 0)
            + ' · 待确认能力变更(ai_infer) ' + (counts.pending_ai_infer || 0)
            + ' · 优惠审查 ' + (counts.pending_promotions || 0)
            + ' · 不可路由 ' + (unr.count || 0)
            + ' (在活跃组 <b class="text-danger">' + ((unr.a_in_group || []).length) + '</b>)</div>';
        if ((unr.a_in_group || []).length) {
            html += '<div class="text-muted" style="font-size:11px;">不可路由(在活跃组): '
                + unr.a_in_group.map(esc).join(', ') + '</div>';
        }
        body.innerHTML = html;
    } catch (e) {
        body.innerHTML = '<p class="text-danger">系统总览加载失败: ' + esc(String(e)) + '</p>';
    }
}

async function loadAutoJoinMetrics() {
    const container = document.getElementById('auto-join-metrics-list');
    const meta = document.getElementById('aj-metrics-meta');
    if (!container) return;
    try {
        const resp = await authFetch('/dashboard/api/ops/auto-join-metrics?days=14');
        if (!resp.ok) {
            container.innerHTML = '<p class="error">加载失败: HTTP ' + resp.status + '</p>';
            return;
        }
        const data = await resp.json();
        if (meta) meta.textContent = '近 ' + data.days + ' 天 · AUTO_JOIN_NON_T0=' + (data.auto_join_enabled ? 'True' : 'False');

        const pr = data.pending_review || {};
        const gr = data.group_routing || {};
        const bs = data.tier_blind_spot || {};
        const rb = data.review_burden || {};
        const td = data.tier_distribution || {};

        // 积压概览行
        let html = '<div class="flex-col gap-sm">';
        html += '<div class="pr-card"><div class="pr-row"><strong>待审积压 (approved=0)</strong>'
            + '<span class="badge ' + (pr.total > 20 ? 'badge-danger' : 'badge') + '" style="margin-left:auto;">' + fmtNum(pr.total) + '</span></div>';
        if (pr.weekly && pr.weekly.length) {
            html += '<div style="font-size:11px;margin-top:6px;color:var(--text-secondary);">'
                + pr.weekly.map(w => esc(w.bucket) + ': ' + fmtNum(w.count)).join(' · ')
                + ' (新增按 created_at 归桶)</div>';
        }
        html += '</div>';

        // 审批负担 + 盲区
        html += '<div class="pr-card"><div class="pr-row"><strong>审批负担 (近 ' + data.days + ' 天)</strong>'
            + '<span class="badge" style="margin-left:auto;">' + fmtNum(rb.reviewed_count) + ' 次处理</span></div>'
            + '<div style="font-size:11px;margin-top:6px;color:var(--text-secondary);">'
            + '批准 ' + fmtNum(rb.approved_count || 0) + ' / 拒绝 ' + fmtNum(rb.rejected_count || 0)
            + (rb.note ? ' · ' + esc(rb.note) : '') + '</div></div>';

        html += '<div class="pr-card"><div class="pr-row"><strong title="metadata 行中 inferred_tier=null 占比 — 这些模型无法从模型名推断参数规模, 永远无法自动入组">infer_tier 盲区</strong>'
            + '<span class="badge ' + (bs.pct > 30 ? 'badge-danger' : 'badge') + '" style="margin-left:auto;">' + fmtPct(bs.pct, bs.metadata_total > 0) + '</span></div>'
            + '<div style="font-size:11px;margin-top:6px;color:var(--text-secondary);">'
            + fmtNum(bs.tier_null) + ' / ' + fmtNum(bs.metadata_total) + ' 条 AI 推断缺参数规模依据</div></div>';

        // tier 分布
        const tierOrder = ['T0', 'T1', 'T2', 'T3', 'T4'];
        const tierTotal = Object.values(td).reduce((a, b) => a + b, 0);
        let tierParts = [];
        for (const t of tierOrder) {
            if (td[t]) tierParts.push(t + ': ' + fmtNum(td[t]));
        }
        if (td['(null)']) tierParts.push('null: ' + fmtNum(td['(null)']));
        html += '<div class="pr-card"><div class="pr-row"><strong>推断 tier 分布 (ai_infer 全量)</strong>'
            + '<span class="badge" style="margin-left:auto;">' + fmtNum(tierTotal) + ' 条</span></div>'
            + '<div style="font-size:11px;margin-top:6px;color:var(--text-secondary);">'
            + (tierParts.length ? esc(tierParts.join(' · ')) : '暂无 tier 推断记录') + '</div></div>';

        // 组路由命中
        html += '<div class="pr-card"><div class="pr-row"><strong>组路由命中 (近 ' + data.days + ' 天请求)</strong>'
            + '<span class="badge" style="margin-left:auto;">' + fmtPct(gr.grouped_pct, gr.total_requests > 0) + '</span></div>'
            + '<div style="font-size:11px;margin-top:6px;color:var(--text-secondary);">tier: 组请求 '
            + fmtNum(gr.grouped_requests) + ' / 总 ' + fmtNum(gr.total_requests) + ' (其余为精确模型名路由)</div>';
        if (gr.items && gr.items.length) {
            html += '<div style="font-size:11px;margin-top:4px;color:var(--text-secondary);">'
                + gr.items.slice(0, 6).map(g => esc(g.group_id) + ': ' + fmtNum(g.count) + ' (' + g.pct + '%)').join(' · ')
                + '</div>';
        }
        html += '</div>';

        html += '<div style="font-size:11px;color:var(--text-muted);">S3 已于 2026-09-11 生效 (AUTO_JOIN_NON_T0=True, 门槛 0.9), 本卡转为持续监控; Playwright 促销采集下线后 auto-join 源(announcement/benchmark)已停, 仅 httpx model_list 的 registry 元信息更新在跑, 详见 docs/dev/intel-auto-outgroup.md</div>';
        html += '</div>';
        container.innerHTML = html;
    } catch (e) {
        container.innerHTML = '<p class="error">加载失败: ' + esc(e.message) + '</p>';
    }
}

// ============================================================
// 初始化配置页 (onboarding, 2026-10-13)
// 首启 (无任何渠道账号) 自动进入; 渠道目录/文案来自后端 channels_catalog
// ============================================================

const ONBOARDING_STATUS_URL = '/dashboard/api/onboarding/status';
let _onboardingDone = null;   // null = 未拉取
let _onboardingData = null;
let _obSaving = {};           // key -> 'saved' 标记

// 启动钩子: 拉取 onboarding 状态, 未完成 → 自动进入引导页
// (鉴权启用且 token 无效时 authFetch 会先跳 login, 这里自然落在其后)
(async function checkOnboardingOnLoad() {
    await new Promise(r => setTimeout(r, 300));  // 让鉴权检查 IIFE 先走
    try {
        const resp = await authFetch(ONBOARDING_STATUS_URL);
        if (!resp.ok) return;
        const data = await resp.json();
        _onboardingDone = !!data.setup_done;
        if (!_onboardingDone) {
            _onboardingData = data;
            renderSetupPage(data);
            _setupCatalogRendered = true;  // 与 once-loader 共用守卫, 防双渲染
            if ((location.hash.replace(/^#\//, '') || 'overview') !== 'setup') {
                showPage('setup');
            }
        }
    } catch (e) {
        console.warn('onboarding check failed (non-fatal):', e);
        _onboardingDone = true;   // 接口异常不挡看板
    }
})();

// 已完成初始化后再次访问 #/setup 也要渲染渠道目录 (2026-10-15):
// 原逻辑只在 setup_done=false 时渲染, 老用户进引导页永远停在「加载渠道目录…」,
// 看不到注册链接/邀请码卡片
// 2026-10-16: 加模块级守卫 — 每次进入 #/setup 整页重渲染会清掉未保存的
// API key 输入 (保存流程本身局部更新 DOM, 无需重渲染)
let _setupCatalogRendered = false;
async function loadSetupCatalog() {
    if (_setupCatalogRendered) return;
    const container = document.getElementById('setup-catalog');
    if (!container) return;
    try {
        const resp = await authFetch(ONBOARDING_STATUS_URL);
        if (!resp.ok) return;
        const data = await resp.json();
        _onboardingDone = !!data.setup_done;
        _onboardingData = data;
        renderSetupPage(data);
        _setupCatalogRendered = true;
    } catch (e) { console.warn('setup catalog load failed (non-fatal):', e); }
}

function renderSetupPage(data) {
    const container = document.getElementById('setup-catalog');
    if (!container) return;
    const byCategory = {};
    (data.catalog || []).forEach(ch => {
        (byCategory[ch.category] = byCategory[ch.category] || []).push(ch);
    });
    const meta = data.categories || {};
    let html = '';
    for (const cat of ['free', 'paid', 'subscription']) {
        const list = byCategory[cat];
        if (!list || !list.length) continue;
        const cm = meta[cat] || {};
        html += '<div style="margin:16px 0 8px;font-weight:600;font-size:13px;">' + esc(cm.title || cat)
            + (cm.hint ? ' <span style="font-weight:400;font-size:11px;color:var(--text-muted);">— ' + esc(cm.hint) + '</span>' : '') + '</div>';
        for (const ch of list) html += _setupChannelCard(ch);
    }
    const pg = data.pr_guide || {};
    if (pg.repo_url) {
        html += '<div class="card"><div class="card-body">'
            + '<div style="font-size:13px;font-weight:600;">没有你要的服务商？欢迎提 PR</div>'
            + '<div style="font-size:12px;color:var(--text-secondary);margin:6px 0 0;">'
            + '在 <a href="' + esc(pg.repo_url) + '" target="_blank" rel="noopener">GitHub 仓库</a>'
            + ' 点 Fork → 修改 <code>' + esc(pg.file || 'channels_catalog.py') + '</code>'
            + '（条目格式参考文件内现有渠道）→ 发起 Pull Request。</div>'
            + '</div></div>';
    }
    container.innerHTML = html;
    const doneBtn = document.getElementById('setup-done-btn');
    if (doneBtn) doneBtn.addEventListener('click', completeOnboarding);
}

function _setupChannelCard(ch) {
    const saved = _obSaving[ch.key] === 'saved';
    return '<div class="card" style="margin-bottom:12px;">'
        + '<div class="card-title"><span class="card-title-main">' + esc(ch.display || ch.key)
        + ' <span class="card-title-sub">' + esc(ch.tagline || '') + '</span></span>'
        + '<a class="btn btn-sm" style="margin-left:auto;" href="' + esc(ch.register_url || '#') + '" target="_blank" rel="noopener">注册 ↗</a></div>'
        + '<div class="card-body">'
        + '<p style="font-size:13px;margin:0 0 6px;">' + esc(ch.description || '') + '</p>'
        + (ch.invite_code ? '<p style="font-size:13px;margin:0 0 6px;">🔑 邀请码: <code class="text-mono" style="font-weight:700;font-size:14px;">' + esc(ch.invite_code) + '</code> '
            // JSON.stringify+&quot; 转义: invite_code 未来来自 PR 目录, 防 JS 字符串/属性逃逸
            + '<button class="btn btn-sm" style="font-size:11px;padding:2px 10px;" onclick="copyInviteCode(' + JSON.stringify(String(ch.invite_code)).replace(/"/g, '&quot;') + ', this)">复制</button>'
            + '<span style="font-size:11px;color:var(--text-muted);margin-left:6px;">注册页不自动带出时请手动填写</span></p>' : '')
        + (ch.poster ? '<div style="margin:0 0 8px;"><img src="' + esc(ch.poster) + '" alt="活动海报" loading="lazy"'
            + ' onclick="showPosterOverlay(\'' + esc(ch.poster) + '\')"'
            + ' style="max-width:200px;max-height:260px;width:auto;border:1px solid var(--border, #333);border-radius:8px;cursor:zoom-in;display:block;"></div>' : '')
        + (ch.invite ? '<p style="font-size:11px;margin:0 0 6px;color:var(--text-muted);">ℹ ' + esc(ch.invite) + '</p>' : '')
        + (ch.setup_note ? '<p style="font-size:12px;margin:0 0 6px;color:var(--text-secondary);">⚠ ' + esc(ch.setup_note) + '</p>' : '')
        + '<p style="font-size:11px;margin:0 0 8px;color:var(--text-muted);">模型: ' + esc((ch.models || []).join(' / ')) + '</p>'
        + '<div style="display:flex;gap:8px;flex-wrap:wrap;">'
        + '<input id="ob-key-' + esc(ch.key) + '" type="password" placeholder="粘贴 API Key"' + (saved ? ' disabled' : '')
        + ' style="flex:1;min-width:220px;padding:8px 10px;border:1px solid var(--border, #333);border-radius:6px;background:var(--bg-secondary, transparent);color:inherit;">'
        + '<button class="btn btn-sm" id="ob-test-' + esc(ch.key) + '" onclick="testOnboardingKey(\'' + esc(ch.key) + '\')">测试</button>'
        + '<button class="btn btn-sm" id="ob-save-' + esc(ch.key) + '" onclick="saveOnboardingChannel(\'' + esc(ch.key) + '\')">保存</button>'
        + '</div>'
        + '<div id="ob-msg-' + esc(ch.key) + '" style="font-size:12px;margin-top:6px;min-height:16px;"></div>'
        + '</div></div>';
}

function _obMsg(key, text, ok) {
    const el = document.getElementById('ob-msg-' + key);
    if (el) { el.textContent = text; el.style.color = ok ? 'var(--success, #3fb950)' : 'var(--danger, #f85149)'; }
}

// 海报放大弹层 (初始化页渠道卡缩略图点击触发; 点任意处关闭)
function showPosterOverlay(src) {
    const ov = document.createElement('div');
    ov.style.cssText = 'position:fixed;inset:0;background:rgba(0,0,0,.75);z-index:9999;'
        + 'display:flex;align-items:center;justify-content:center;cursor:zoom-out;';
    const img = document.createElement('img');
    img.src = src;
    img.alt = '活动海报';
    img.style.cssText = 'max-width:90vw;max-height:90vh;border-radius:8px;';
    ov.appendChild(img);
    ov.addEventListener('click', () => ov.remove());
    document.body.appendChild(ov);
}

async function copyInviteCode(code, btn) {
    try {
        await navigator.clipboard.writeText(code);
    } catch (e) {
        // 非安全上下文 (http) 无 clipboard API — 退化用临时 textarea
        const ta = document.createElement('textarea');
        ta.value = code;
        document.body.appendChild(ta);
        ta.select();
        document.execCommand('copy');
        ta.remove();
    }
    if (btn) { const old = btn.textContent; btn.textContent = '已复制 ✓'; setTimeout(() => { btn.textContent = old; }, 1500); }
}

async function testOnboardingKey(key) {
    const input = document.getElementById('ob-key-' + key);
    if (!input || !input.value.trim()) { _obMsg(key, '先粘贴 API Key 再测试', false); return; }
    _obMsg(key, '测试中…', true);
    try {
        const resp = await authFetch('/dashboard/api/onboarding/test', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ key: key, api_key: input.value.trim() })
        });
        const data = await resp.json();
        _obMsg(key, data.detail || (data.ok ? 'key 有效' : '测试失败'), !!data.ok);
    } catch (e) { _obMsg(key, '测试请求失败: ' + e.message, false); }
}

async function saveOnboardingChannel(key) {
    const input = document.getElementById('ob-key-' + key);
    if (!input || !input.value.trim()) { _obMsg(key, '先粘贴 API Key', false); return; }
    const btn = document.getElementById('ob-save-' + key);
    if (btn) btn.disabled = true;
    try {
        const resp = await authFetch('/dashboard/api/onboarding/channels/' + encodeURIComponent(key), {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ api_key: input.value.trim() })
        });
        const data = await resp.json().catch(() => ({}));
        if (resp.ok && data.ok) {
            _obMsg(key, '✓ 已保存: ' + (data.channel || key) + ' / ' + (data.account || '')
                + '（价格 ' + (data.prices || 0) + ' 行）。可继续添加其他渠道，或点底部「完成初始化」。', true);
            _obSaving[key] = 'saved';
            input.disabled = true;
            if (btn) btn.textContent = '已保存 ✓';
        } else {
            _obMsg(key, data.detail || ('保存失败 (' + resp.status + ')'), false);
            if (btn) btn.disabled = false;
        }
    } catch (e) {
        _obMsg(key, '保存请求失败: ' + e.message, false);
        if (btn) btn.disabled = false;
    }
}

async function completeOnboarding() {
    try {
        await authFetch('/dashboard/api/onboarding/complete', { method: 'POST' });
    } catch (e) { /* 忽略 — 本地状态照切 */ }
    _onboardingDone = true;
    showPage('overview');
}

