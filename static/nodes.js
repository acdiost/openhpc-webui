/**
 * Nodes Page - Slurm 节点管理
 */

let allNodes = [];
let allNodesConfig = [];
let mergedAllNodes = [];
let visibleNodes = [];
const selectedNodes = new Set();
let nodeActionRunning = false;
let nodeViewMode = 'table';
let nodeStateFilter = 'ALL';

function escapeNodeText(value) {
    return String(value).replace(/[&<>"']/g, char => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    })[char]);
}

function updateNodeSelection() {
    const count = selectedNodes.size;
    const hasConfigs = count > 0 && [...selectedNodes].every(name =>
        allNodesConfig.some(node => node.name === name));
    const selectAll = document.getElementById('selectAllNodes');
    selectAll.checked = visibleNodes.length > 0 && count === visibleNodes.length;
    selectAll.indeterminate = count > 0 && count < visibleNodes.length;
    selectAll.disabled = nodeActionRunning || visibleNodes.length === 0;
    document.getElementById('nodeSelectionCount').textContent =
        `${nodeActionRunning ? '正在处理，' : ''}已选 ${count} 个节点`;
    const toolbar = document.getElementById('nodeSelectionToolbar');
    if (toolbar && toolbar.classList) toolbar.classList.toggle('is-active', count > 0);
    for (const action of ['Drain', 'Resume', 'Clear']) {
        document.getElementById(`node${action}Selected`).disabled = nodeActionRunning || count === 0;
    }
    document.getElementById('nodeEditSelected').disabled = nodeActionRunning || count !== 1 || !hasConfigs;
    document.getElementById('nodeDeleteSelected').disabled = nodeActionRunning || !hasConfigs;
    document.querySelectorAll('.node-selector').forEach(input => {
        input.checked = selectedNodes.has(input.value);
        input.disabled = nodeActionRunning;
        const row = input.closest ? input.closest('tr') : null;
        if (row) row.classList.toggle('node-selected', input.checked);
        const tile = input.closest ? input.closest('.cc-node-tile') : null;
        if (tile) tile.classList.toggle('is-selected', input.checked);
    });
}

function selectNode(name, checked) {
    if (nodeActionRunning) return;
    if (checked && visibleNodes.some(node => node.name === name)) selectedNodes.add(name);
    else selectedNodes.delete(name);
    updateNodeSelection();
}

function selectAllNodes(checked) {
    if (nodeActionRunning) return;
    selectedNodes.clear();
    if (checked) visibleNodes.forEach(node => selectedNodes.add(node.name));
    updateNodeSelection();
}

function editSelectedNode() {
    if (!nodeActionRunning && selectedNodes.size === 1) editNode([...selectedNodes][0]);
}

function runSelectedNodeAction(action) {
    if (nodeActionRunning || selectedNodes.size === 0) return;
    const actions = {
        drain: {label: '下线', api: drainNodeAPI, detail: '节点将停止接受新作业。'},
        resume: {label: '上线', api: resumeNodeAPI, detail: '节点将恢复接受新作业。'},
        delete: {label: '删除', api: deleteNodeConfigAPI, detail: '将从配置文件中移除所选节点。'}
    };
    const operation = actions[action];
    if (!operation) return;
    const names = [...selectedNodes];
    if (action === 'delete' && names.some(name => !allNodesConfig.some(node => node.name === name))) {
        showToast('所选节点中有节点缺少对应配置，无法删除', 'error');
        return;
    }
    showConfirmModal(
        `${operation.label}所选节点`,
        `确定要${operation.label}以下 ${names.length} 个节点吗？${operation.detail}\n${names.join('、')}`,
        async () => {
            if (nodeActionRunning) return;
            nodeActionRunning = true;
            updateNodeSelection();
            const failures = [];
            try {
                // 配置写入必须串行，避免并发覆盖同一文件。
                for (const name of names) {
                    try {
                        if (await operation.api(name)) selectedNodes.delete(name);
                        else failures.push(name);
                    } catch (error) {
                        failures.push(name);
                    }
                }
                showToast(`${operation.label}完成：成功 ${names.length - failures.length} 个，失败 ${failures.length} 个` +
                    (failures.length ? `（${failures.join('、')}）` : ''), failures.length ? 'error' : 'success');
                await loadNodes();
            } finally {
                nodeActionRunning = false;
                updateNodeSelection();
            }
        }
    );
}

// 页面加载时初始化
document.addEventListener('DOMContentLoaded', async () => {
    await loadNodes();
});

// 加载所有节点
async function loadNodes() {
    // 并行加载运行时状态和配置文件
    const [runtimeNodes, configNodes] = await Promise.all([
        fetchNodes(),
        fetchNodesConfig()
    ]);

    allNodes = runtimeNodes;
    allNodesConfig = configNodes;

    // 合并运行时状态和配置信息
    mergedAllNodes = mergeNodeData(runtimeNodes, configNodes);
    populateNodePartitionFilter(mergedAllNodes);
    updateNodeStateChips(mergedAllNodes);
    applyNodeFilters();
}

function classifyNodeState(state) {
    const up = (state || '').toUpperCase();
    if (up.includes('DRAIN') || up.includes('DOWN') || up.includes('INVAL')) return 'OFFLINE';
    if (up.includes('MIX')) return 'MIX';
    if (up.includes('ALLOC')) return 'ALLOC';
    if (up.includes('IDLE')) return 'IDLE';
    return 'OTHER';
}

function parseNodeCpuSummary(rawCpu, fallbackTotal) {
    const text = String(rawCpu || '').trim();
    const parts = text.split('/');
    if (parts.length === 4) {
        const alloc = Number(parts[0]);
        const total = Number(parts[3]);
        if (Number.isFinite(alloc) && Number.isFinite(total) && total > 0) {
            const pct = Math.min(100, Math.max(0, Math.round((alloc / total) * 100)));
            return { alloc, total, pct, text: `${alloc} / ${total}`, hasRatio: true };
        }
    }
    const single = Number(text || fallbackTotal);
    if (Number.isFinite(single) && single > 0) {
        return { alloc: 0, total: single, pct: 0, text: String(single), hasRatio: false };
    }
    return { alloc: 0, total: 0, pct: 0, text: text || '-', hasRatio: false };
}

function formatNodeMemory(rawMem) {
    const mb = Number(rawMem);
    if (!Number.isFinite(mb) || mb <= 0) {
        return { display: rawMem ? String(rawMem) : '-', title: '' };
    }
    if (mb >= 1024) {
        const gb = mb / 1024;
        const formatted = Number.isInteger(gb) ? `${gb} GB` : `${gb.toFixed(gb >= 100 ? 0 : 1)} GB`;
        return { display: formatted, title: `${mb} MB` };
    }
    return { display: `${mb} MB`, title: `${mb} MB` };
}

function renderNodePartitionChips(partitionStr) {
    const parts = String(partitionStr || '')
        .split(',')
        .map(s => s.trim())
        .filter(s => s && s !== 'N/A' && s !== '-');
    if (parts.length === 0) {
        return '<span style="color:var(--cc-text-faint);">—</span>';
    }
    return parts
        .map(p => `<span class="cc-table-chip" style="margin-right:4px;">${escapeNodeText(p)}</span>`)
        .join('');
}

function populateNodePartitionFilter(nodes) {
    const select = document.getElementById('nodePartitionFilter');
    if (!select) return;
    const prev = select.value;
    const parts = new Set();
    nodes.forEach(n => {
        String(n.partition || '').split(',').forEach(part => {
            const p = part.trim();
            if (p && p !== 'N/A') parts.add(p);
        });
    });
    select.innerHTML = '<option value="">所有分区</option>' +
        [...parts].sort().map(p => `<option value="${escapeNodeText(p)}">${escapeNodeText(p)}</option>`).join('');
    if (prev && parts.has(prev)) select.value = prev;
}

function updateNodeStateChips(nodes) {
    const setVal = (id, val) => {
        const el = document.getElementById(id);
        if (el) el.textContent = String(val);
    };
    setVal('nodeChipAll', nodes.length);
    setVal('nodeChipIdle', nodes.filter(n => classifyNodeState(n.state) === 'IDLE').length);
    setVal('nodeChipAlloc', nodes.filter(n => classifyNodeState(n.state) === 'ALLOC').length);
    setVal('nodeChipMix', nodes.filter(n => classifyNodeState(n.state) === 'MIX').length);
    setVal('nodeChipOffline', nodes.filter(n => classifyNodeState(n.state) === 'OFFLINE').length);
}

function setNodeStateFilter(nextState) {
    nodeStateFilter = nextState || 'ALL';
    document.querySelectorAll('#nodeStateChips [data-node-state]').forEach(btn => {
        btn.classList.toggle('is-active', btn.dataset.nodeState === nodeStateFilter);
    });
    applyNodeFilters();
}

function setNodeViewMode(mode) {
    nodeViewMode = mode === 'matrix' ? 'matrix' : 'table';
    const tableBtn = document.getElementById('nodeViewTableBtn');
    const matrixBtn = document.getElementById('nodeViewMatrixBtn');
    const tableWrap = document.getElementById('nodesTableContainer');
    const matrixWrap = document.getElementById('nodesMatrixContainer');
    if (tableBtn) tableBtn.classList.toggle('is-active', nodeViewMode === 'table');
    if (matrixBtn) matrixBtn.classList.toggle('is-active', nodeViewMode === 'matrix');
    if (tableWrap) tableWrap.hidden = nodeViewMode !== 'table';
    if (matrixWrap) matrixWrap.hidden = nodeViewMode !== 'matrix';
    if (nodeViewMode === 'matrix') renderNodesMatrix(visibleNodes);
}

function applyNodeFilters() {
    const searchEl = document.getElementById('nodeSearchInput');
    const partEl = document.getElementById('nodePartitionFilter');
    const q = String(searchEl?.value || '').trim().toLowerCase();
    const part = String(partEl?.value || '');

    const filtered = mergedAllNodes.filter(node => {
        if (nodeStateFilter !== 'ALL' && classifyNodeState(node.state) !== nodeStateFilter) return false;
        if (part) {
            const parts = String(node.partition || '').split(',').map(s => s.trim());
            if (!parts.includes(part)) return false;
        }
        if (q) {
            const hay = `${node.name || ''} ${node.partition || ''} ${node.state || ''} ${node.config?.gres || node.gres || ''}`.toLowerCase();
            if (!hay.includes(q)) return false;
        }
        return true;
    });

    const summary = document.getElementById('nodeFilterSummary');
    if (summary) summary.textContent = `显示 ${filtered.length} / ${mergedAllNodes.length} 个节点`;
    renderNodesTable(filtered);
    if (nodeViewMode === 'matrix') renderNodesMatrix(filtered);
}

function renderNodesMatrix(nodes) {
    const container = document.getElementById('nodesMatrixContainer');
    if (!container) return;
    if (!nodes || nodes.length === 0) {
        container.innerHTML = '<div class="text-center text-gray-500 py-8">没有匹配的节点数据</div>';
        return;
    }

    const groups = new Map();
    nodes.forEach(node => {
        const key = String(node.partition || '未分区').split(',')[0].trim() || '未分区';
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push(node);
    });

    container.innerHTML = [...groups.entries()].map(([partName, partNodes]) => `
        <div class="cc-matrix-section">
            <div class="cc-matrix-head">
                <div><strong class="cc-mono">${escapeNodeText(partName)}</strong> <span style="color:var(--cc-text-muted);margin-left:6px;">${partNodes.length} 台节点</span></div>
            </div>
            <div class="cc-matrix-grid">
                ${partNodes.map(node => {
                    const checked = selectedNodes.has(node.name);
                    const stateKind = classifyNodeState(node.state);
                    const stateCls = stateKind === 'IDLE'
                        ? 'state-idle'
                        : stateKind === 'OFFLINE'
                            ? 'state-down'
                            : stateKind === 'MIX'
                                ? 'state-mix'
                                : stateKind === 'ALLOC'
                                    ? 'state-alloc'
                                    : '';
                    const cpu = parseNodeCpuSummary(node.cpus, node.config?.cpus);
                    const mem = formatNodeMemory(node.memory || node.config?.real_memory);
                    const gres = node.config?.gres || node.gres || '';
                    const fillCls = cpu.pct >= 95 ? 'is-danger' : cpu.pct >= 80 ? 'is-warn' : '';
                    return `
                        <div class="cc-node-tile ${stateCls}${checked ? ' is-selected' : ''}">
                            <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px;">
                                <label style="display:inline-flex;align-items:center;gap:7px;font-weight:700;font-size:13px;cursor:pointer;" class="cc-mono">
                                    <input class="node-selector" type="checkbox" value="${escapeNodeText(node.name)}" ${checked ? 'checked' : ''} aria-label="选择节点 ${escapeNodeText(node.name)}">
                                    ${escapeNodeText(node.name)}
                                </label>
                                ${getStateBadge(node.state)}
                            </div>
                            <div class="node-tile-progress-top cc-mono">
                                <span>CPU ${escapeNodeText(cpu.text)}</span>
                                <span>${cpu.hasRatio ? `${cpu.pct}%` : ''}</span>
                            </div>
                            <div class="node-tile-track">
                                <div class="node-tile-fill ${fillCls}" style="width:${cpu.hasRatio ? cpu.pct : 0}%"></div>
                            </div>
                            <div class="node-tile-meta cc-mono">
                                <span title="${escapeNodeText(mem.title)}">${escapeNodeText(mem.display)}</span>
                                <span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;max-width:120px;" title="${escapeNodeText(gres || '无 Gres')}">${gres && gres !== '-' ? escapeNodeText(gres) : '无 GPU'}</span>
                            </div>
                        </div>
                    `;
                }).join('')}
            </div>
        </div>
    `).join('');

    container.querySelectorAll('.node-selector').forEach(input => {
        input.addEventListener('change', () => selectNode(input.value, input.checked));
    });
    updateNodeSelection();
}

// 合并节点运行时状态和配置信息
function mergeNodeData(runtimeNodes, configNodes) {
    const merged = [];
    const processedNodes = new Set();

    // 去重：同一节点可能出现在多个分区，需要合并
    const nodeMap = new Map();

    runtimeNodes.forEach(node => {
        if (!nodeMap.has(node.name)) {
            nodeMap.set(node.name, {
                ...node,
                partitions: [node.partition]
            });
        } else {
            // 合并分区信息
            const existing = nodeMap.get(node.name);
            if (node.partition && !existing.partitions.includes(node.partition)) {
                existing.partitions.push(node.partition);
            }
        }
    });

    // 将 Map 转换为数组，并添加配置信息
    nodeMap.forEach((node, nodeName) => {
        const config = configNodes.find(c => c.name === nodeName);
        merged.push({
            ...node,
            partition: node.partitions.join(', '),  // 显示所有分区
            config: config || null
        });
        processedNodes.add(nodeName);
    });

    // 添加配置中存在但运行时不存在的节点
    configNodes.forEach(config => {
        if (!processedNodes.has(config.name)) {
            merged.push({
                name: config.name,
                state: 'N/A',
                cpus: config.cpus || 'N/A',
                memory: config.real_memory || 'N/A',
                partition: 'N/A',
                config: config
            });
        }
    });

    return merged;
}

// 渲染节点表格
function renderNodesTable(nodes) {
    const tbody = document.getElementById('nodesTableBody');
    if (!tbody) return;

    visibleNodes = nodes;
    const availableNames = new Set(nodes.map(node => node.name));
    for (const name of selectedNodes) {
        if (!availableNames.has(name)) selectedNodes.delete(name);
    }

    if (nodes.length === 0) {
        tbody.innerHTML = '<tr><td colspan="7" class="text-center text-gray-500 py-8">暂无节点数据</td></tr>';
        updateNodeSelection();
        return;
    }

    tbody.innerHTML = nodes.map(node => {
        const stateBadge = getStateBadge(node.state);
        const gres = node.config?.gres || node.gres || '-';
        const cpu = parseNodeCpuSummary(node.cpus, node.config?.cpus);
        const mem = formatNodeMemory(node.memory || node.config?.real_memory);
        const cpuHtml = cpu.hasRatio
            ? `<span class="cc-mono">${escapeNodeText(cpu.text)}</span><span style="color:var(--cc-text-faint,#94a3b8);font-size:11px;margin-left:4px;">(${cpu.pct}%)</span>`
            : `<span class="cc-mono">${escapeNodeText(cpu.text)}</span>`;

        return `
            <tr>
                <td><input class="node-selector" type="checkbox" value="${escapeNodeText(node.name)}" aria-label="选择节点 ${escapeNodeText(node.name)}"></td>
                <td><strong class="cc-cell-primary cc-mono">${escapeNodeText(node.name)}</strong></td>
                <td class="col-status">${stateBadge}</td>
                <td title="${escapeNodeText(node.partition || '-')}">${renderNodePartitionChips(node.partition)}</td>
                <td class="col-number">${cpuHtml}</td>
                <td class="col-number cc-mono" title="${escapeNodeText(mem.title)}">${escapeNodeText(mem.display)}</td>
                <td>${gres && gres !== '-' ? `<span class="cc-code-tag" title="${escapeNodeText(gres)}">${escapeNodeText(gres)}</span>` : '<span style="color:var(--cc-text-faint);">—</span>'}</td>
            </tr>
        `;
    }).join('');
    tbody.querySelectorAll('.node-selector').forEach(input => {
        input.addEventListener('change', () => selectNode(input.value, input.checked));
    });
    updateNodeSelection();
}

// 获取状态徽章
function getStateBadge(state) {
    const stateUpper = (state || 'N/A').toUpperCase();
    if (stateUpper.includes('DRAIN')) {
        return '<span class="badge badge-warning"><span class="cc-dot"></span>DRAIN</span>';
    } else if (stateUpper.includes('DOWN') || stateUpper.includes('INVAL')) {
        return '<span class="badge badge-error"><span class="cc-dot"></span>DOWN</span>';
    } else if (stateUpper.includes('MIX')) {
        return '<span class="badge badge-warning"><span class="cc-dot"></span>MIX</span>';
    } else if (stateUpper.includes('ALLOC')) {
        return '<span class="badge badge-info"><span class="cc-dot"></span>ALLOC</span>';
    } else if (stateUpper.includes('IDLE')) {
        return '<span class="badge badge-success"><span class="cc-dot"></span>IDLE</span>';
    } else if (stateUpper === 'N/A') {
        return '<span class="badge">N/A</span>';
    } else {
        return `<span class="badge">${escapeNodeText(state)}</span>`;
    }
}

// 添加和编辑使用相同的节点配置字段。
function nodeConfigFields() {
    return `
        <div class="cc-dyn-section">
            <div class="cc-dyn-section-title"><span>网络与高级配置（可选）</span></div>
            <div class="cc-dyn-grid-2" style="margin-bottom:12px;">
                <div class="cc-dyn-field">
                    <label>NodeAddr</label>
                    <input type="text" name="node_addr" placeholder="如 172.90.50.6">
                </div>
                <div class="cc-dyn-field">
                    <label>State（配置状态）</label>
                    <input type="text" name="state" placeholder="如 UNKNOWN">
                </div>
            </div>
            <div class="cc-dyn-field">
                <label>Parameters</label>
                <input type="text" name="parameters" placeholder="如 numa_node_as_socket">
                <p class="cc-form-note">多个参数用逗号分隔，需与节点 Slurm 版本及 CPU 拓扑匹配；节点上线或下线请使用列表批量操作。</p>
            </div>
        </div>
    `;
}

// 显示添加节点模态框
function showAddNodeModal() {
    const backdrop = document.createElement('div');
    backdrop.className = 'fixed inset-0 flex items-center justify-center cc-modal-backdrop';
    backdrop.id = 'addNodeModal';
    backdrop.style.zIndex = 1050;

    const modal = document.createElement('div');
    modal.className = 'cc-dyn-modal cc-dyn-modal--lg';

    modal.innerHTML = `
        <div class="cc-dyn-header">
            <div class="cc-dyn-header-main">
                <h3>添加计算节点</h3>
                <p class="cc-dyn-subtitle">配置写入 /etc/slurm/node.conf 并自动执行 scontrol reconfigure</p>
            </div>
            <button type="button" onclick="closeAddNodeModal()" class="modal-close" aria-label="关闭添加节点弹窗">&times;</button>
        </div>
        <form id="addNodeForm" class="cc-dyn-form">
            <div class="cc-dyn-body">
                <div class="cc-dyn-section">
                    <div class="cc-dyn-section-title"><span>基础标识与算力</span></div>
                    <div class="cc-dyn-field">
                        <label>节点名称 *</label>
                        <input type="text" name="name" required placeholder="如 node01 或 node[01-08]" autocomplete="off">
                    </div>
                    <div class="cc-dyn-grid-2" style="margin-bottom:12px;">
                        <div class="cc-dyn-field">
                            <label>CPUs *</label>
                            <input type="number" name="cpus" required min="1" placeholder="如 256">
                        </div>
                        <div class="cc-dyn-field">
                            <label>RealMemory (MB)</label>
                            <input type="number" name="real_memory" min="1" placeholder="如 385000">
                        </div>
                    </div>
                    <div class="cc-dyn-field">
                        <label>Gres（GPU / 异构资源，可选）</label>
                        <input type="text" name="gres" placeholder="如 gpu:nvidia_geforce_rtx_4090:1">
                    </div>
                </div>

                <div class="cc-dyn-section">
                    <div class="cc-dyn-section-title"><span>CPU 硬件拓扑（可选）</span></div>
                    <div class="cc-dyn-grid-2">
                        <div class="cc-dyn-field">
                            <label>Boards</label>
                            <input type="number" name="boards" min="1" placeholder="1">
                        </div>
                        <div class="cc-dyn-field">
                            <label>SocketsPerBoard</label>
                            <input type="number" name="sockets_per_board" min="1" placeholder="2">
                        </div>
                        <div class="cc-dyn-field">
                            <label>CoresPerSocket</label>
                            <input type="number" name="cores_per_socket" min="1" placeholder="128">
                        </div>
                        <div class="cc-dyn-field">
                            <label>ThreadsPerCore</label>
                            <input type="number" name="threads_per_core" min="1" placeholder="1">
                        </div>
                    </div>
                </div>

                ${nodeConfigFields()}
            </div>

            <div class="cc-dyn-footer">
                <button type="button" onclick="closeAddNodeModal()" class="btn btn-secondary">取消</button>
                <button type="submit" class="btn btn-primary">添加节点</button>
            </div>
        </form>
    `;

    backdrop.appendChild(modal);
    document.body.appendChild(backdrop);

    // 处理表单提交
    document.getElementById('addNodeForm').addEventListener('submit', async (e) => {
        e.preventDefault();
        await handleAddNode(e.target);
    });

    backdrop.addEventListener('click', (e) => {
        if (e.target === backdrop) closeAddNodeModal();
    });
}

// 处理添加节点
async function handleAddNode(form) {
    const formData = new FormData(form);

    const nodeData = {
        name: formData.get('name'),
        cpus: parseInt(formData.get('cpus')),
        boards: parseInt(formData.get('boards')) || null,
        sockets_per_board: parseInt(formData.get('sockets_per_board')) || null,
        cores_per_socket: parseInt(formData.get('cores_per_socket')) || null,
        threads_per_core: parseInt(formData.get('threads_per_core')) || null,
        real_memory: parseInt(formData.get('real_memory')) || null,
        gres: formData.get('gres') || null,
        node_addr: formData.get('node_addr').trim(),
        parameters: formData.get('parameters').trim(),
        state: formData.get('state').trim()
    };

    const success = await createNode(nodeData);
    if (success) {
        closeAddNodeModal();
        await loadNodes();
    }
}

function closeAddNodeModal() {
    const modal = document.getElementById('addNodeModal');
    if (modal) {
        modal.style.opacity = '0';
        setTimeout(() => modal.remove(), 200);
    }
}

// 编辑节点
function editNode(nodeName) {
    const nodeConfig = allNodesConfig.find(n => n.name === nodeName);
    if (!nodeConfig) {
        showToast('节点配置不存在', 'error');
        return;
    }

    const backdrop = document.createElement('div');
    backdrop.className = 'fixed inset-0 flex items-center justify-center cc-modal-backdrop';
    backdrop.id = 'editNodeModal';
    backdrop.style.zIndex = 1050;

    const modal = document.createElement('div');
    modal.className = 'cc-dyn-modal cc-dyn-modal--lg';

    modal.innerHTML = `
        <div class="cc-dyn-header">
            <div class="cc-dyn-header-main">
                <h3>编辑节点：${escapeNodeText(nodeName)}</h3>
                <p class="cc-dyn-subtitle">更新 /etc/slurm/node.conf 配置并自动重载 Slurm</p>
            </div>
            <button type="button" onclick="closeEditNodeModal()" class="modal-close" aria-label="关闭编辑节点弹窗">&times;</button>
        </div>
        <form id="editNodeForm" class="cc-dyn-form">
            <div class="cc-dyn-body">
                <div class="cc-dyn-section">
                    <div class="cc-dyn-section-title"><span>基础算力与异构资源</span></div>
                    <div class="cc-dyn-grid-2" style="margin-bottom:12px;">
                        <div class="cc-dyn-field">
                            <label>CPUs</label>
                            <input type="number" name="cpus" value="${escapeNodeText(nodeConfig.cpus || '')}" min="1">
                        </div>
                        <div class="cc-dyn-field">
                            <label>RealMemory (MB)</label>
                            <input type="number" name="real_memory" value="${escapeNodeText(nodeConfig.real_memory || '')}" min="1">
                        </div>
                    </div>
                    <div class="cc-dyn-field">
                        <label>Gres</label>
                        <input type="text" name="gres" value="${escapeNodeText(nodeConfig.gres || '')}">
                    </div>
                </div>

                <div class="cc-dyn-section">
                    <div class="cc-dyn-section-title"><span>CPU 硬件拓扑（可选）</span></div>
                    <div class="cc-dyn-grid-2">
                        <div class="cc-dyn-field">
                            <label>Boards</label>
                            <input type="number" name="boards" value="${escapeNodeText(nodeConfig.boards || '')}" min="1">
                        </div>
                        <div class="cc-dyn-field">
                            <label>SocketsPerBoard</label>
                            <input type="number" name="sockets_per_board" value="${escapeNodeText(nodeConfig.sockets_per_board || '')}" min="1">
                        </div>
                        <div class="cc-dyn-field">
                            <label>CoresPerSocket</label>
                            <input type="number" name="cores_per_socket" value="${escapeNodeText(nodeConfig.cores_per_socket || '')}" min="1">
                        </div>
                        <div class="cc-dyn-field">
                            <label>ThreadsPerCore</label>
                            <input type="number" name="threads_per_core" value="${escapeNodeText(nodeConfig.threads_per_core || '')}" min="1">
                        </div>
                    </div>
                </div>

                ${nodeConfigFields()}
            </div>

            <div class="cc-dyn-footer">
                <button type="button" onclick="closeEditNodeModal()" class="btn btn-secondary">取消</button>
                <button type="submit" class="btn btn-primary">保存配置</button>
            </div>
        </form>
    `;

    backdrop.appendChild(modal);
    document.body.appendChild(backdrop);

    const editForm = document.getElementById('editNodeForm');
    for (const field of ['node_addr', 'parameters', 'state']) {
        editForm.elements[field].value = nodeConfig[field] || '';
    }

    document.getElementById('editNodeForm').addEventListener('submit', async (e) => {
        e.preventDefault();
        await handleEditNode(nodeName, e.target);
    });

    backdrop.addEventListener('click', (e) => {
        if (e.target === backdrop) closeEditNodeModal();
    });
}

// 处理编辑节点
async function handleEditNode(nodeName, form) {
    const formData = new FormData(form);

    const nodeData = {
        cpus: parseInt(formData.get('cpus')) || null,
        boards: parseInt(formData.get('boards')) || null,
        sockets_per_board: parseInt(formData.get('sockets_per_board')) || null,
        cores_per_socket: parseInt(formData.get('cores_per_socket')) || null,
        threads_per_core: parseInt(formData.get('threads_per_core')) || null,
        real_memory: parseInt(formData.get('real_memory')) || null,
        gres: formData.get('gres') || null,
        node_addr: formData.get('node_addr').trim(),
        parameters: formData.get('parameters').trim(),
        state: formData.get('state').trim()
    };

    const success = await updateNodeConfig(nodeName, nodeData);
    if (success) {
        closeEditNodeModal();
        await loadNodes();
    }
}

function closeEditNodeModal() {
    const modal = document.getElementById('editNodeModal');
    if (modal) {
        modal.style.opacity = '0';
        setTimeout(() => modal.remove(), 200);
    }
}

// 导出函数供全局使用
window.showAddNodeModal = showAddNodeModal;
window.closeAddNodeModal = closeAddNodeModal;
window.editNode = editNode;
window.closeEditNodeModal = closeEditNodeModal;
window.selectAllNodes = selectAllNodes;
window.editSelectedNode = editSelectedNode;
window.runSelectedNodeAction = runSelectedNodeAction;
window.loadNodes = loadNodes;
