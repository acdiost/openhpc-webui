/**
 * Partitions Page - Slurm 分区管理
 */

let allNodes = [];
let allNodesConfig = [];  // 节点配置列表（来自 /etc/slurm/node.conf）
let allPartitions = [];
let loadedPartitions = [];

function escapePartitionText(value) {
    return String(value ?? '').replace(/[&<>"']/g, char => ({
        '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
    })[char]);
}

// 页面加载时初始化
document.addEventListener('DOMContentLoaded', async () => {
    await loadPartitions();
    await loadNodes();
    await loadNodesConfig();  // 加载节点配置用于创建分区
});

// 加载所有分区
async function loadPartitions() {
    const partitions = await fetchPartitions();
    allPartitions = partitions;
    loadedPartitions = partitions;
    applyPartitionFilter();
}

function applyPartitionFilter() {
    const query = String(document.getElementById('partitionSearchInput')?.value || '').trim().toLowerCase();
    const filtered = allPartitions
        .map((partition, partitionIndex) => ({ partition, partitionIndex }))
        .filter(({ partition }) => {
            if (!query) return true;
            const hay = `${partition.name || ''} ${partition.state || ''} ${partition.node_state || ''} ${partition.max_time || ''}`.toLowerCase();
            return hay.includes(query);
        });
    const meta = document.getElementById('partitionCountMeta');
    if (meta) {
        meta.textContent = query ? `显示 ${filtered.length} / ${allPartitions.length} 个分区` : `总计: ${allPartitions.length} 个分区`;
    }
    renderPartitionsTable(filtered);
}

// 加载所有节点
async function loadNodes() {
    const nodes = await fetchNodes();
    allNodes = nodes;
}

// 加载节点配置（用于创建分区时的节点选择）
async function loadNodesConfig() {
    const nodes = await fetchNodesConfig();
    allNodesConfig = nodes;
}

// 渲染分区表格
function renderPartitionsTable(items) {
    const tbody = document.getElementById('partitionsTableBody');
    if (!tbody) return;

    const rows = Array.isArray(items) && items.length > 0 && items[0].partition
        ? items
        : (items || []).map((partition, partitionIndex) => ({ partition, partitionIndex }));

    if (rows.length === 0) {
        tbody.innerHTML = '<tr><td colspan="9" class="text-center text-gray-500 py-8">暂无分区数据</td></tr>';
        return;
    }

    tbody.innerHTML = rows.map(({ partition, partitionIndex }) => {
        const stateBadge = getStateBadge(partition.state);
        const defaultTag = partition.default
            ? '<span class="cc-chip-tag is-info" style="margin-left:6px;">默认</span>'
            : '';

        // 解析节点状态
        const nodeStats = parseNodeStats(partition);

        // 生成节点状态徽章
        const nodeStateBadges = getNodeStateBadges(partition.node_state);

        return `
            <tr>
                <td>
                    <div style="display:flex;align-items:center;flex-wrap:wrap;gap:4px;">
                        <strong class="cc-cell-primary">${escapePartitionText(partition.name)}</strong>${defaultTag}
                    </div>
                </td>
                <td class="col-status">${stateBadge}</td>
                <td class="col-number cc-mono">${nodeStats.total}</td>
                <td class="col-number cc-mono">${nodeStats.alloc}</td>
                <td class="col-number cc-mono" style="color:${nodeStats.idle > 0 ? 'var(--cc-success)' : 'inherit'};">${nodeStats.idle}</td>
                <td class="col-number cc-mono" style="color:${nodeStats.down > 0 ? 'var(--cc-danger)' : 'var(--cc-text-muted)'};">${nodeStats.down}</td>
                <td style="white-space: nowrap;">${nodeStateBadges}</td>
                <td><span class="cc-code-tag">${escapePartitionText(partition.max_time || 'INFINITE')}</span></td>
                <td class="col-actions"><div class="data-table-actions">
                    <button onclick="editPartition(loadedPartitions[${partitionIndex}].name)" class="btn btn-secondary btn-sm">编辑</button>
                    <button onclick="deletePartition(loadedPartitions[${partitionIndex}].name)" class="btn btn-danger-soft btn-sm">删除</button>
                </div></td>
            </tr>
        `;
    }).join('');
}

// 解析节点统计信息
function parseNodeStats(partition) {
    // 直接使用后端返回的节点状态统计
    let stats = {
        total: parseInt(partition.total_nodes) || 0,
        alloc: parseInt(partition.alloc_nodes) || 0,
        idle: parseInt(partition.idle_nodes) || 0,
        down: parseInt(partition.offline_nodes) || 0
    };

    return stats;
}

// 获取状态徽章
function getStateBadge(state) {
    const stateUpper = (state || 'UP').toUpperCase();
    if (stateUpper === 'UP') {
        return '<span class="badge badge-success">UP</span>';
    } else if (stateUpper === 'DOWN') {
        return '<span class="badge badge-danger">DOWN</span>';
    } else if (stateUpper.includes('DRAIN')) {
        return '<span class="badge badge-warning">DRAIN</span>';
    } else {
        return `<span class="badge">${escapePartitionText(state)}</span>`;
    }
}

// 生成节点状态徽章
function getNodeStateBadges(nodeStateStr) {
    if (!nodeStateStr || nodeStateStr === 'N/A') {
        return '<span class="text-gray-400">-</span>';
    }

    // 解析逗号分隔的状态
    const states = nodeStateStr.split(',').map(s => s.trim());
    const uniqueStates = [...new Set(states)];

    // 为每个状态生成徽章
    const badges = uniqueStates.map(state => {
        const stateUpper = state.toUpperCase();
        let badgeClass = 'badge';
        let badgeText = state;

        if (stateUpper === 'IDLE') {
            badgeClass = 'badge badge-success';
            badgeText = '空闲';
        } else if (stateUpper === 'MIXED') {
            badgeClass = 'badge badge-info';
            badgeText = '混合';
        } else if (stateUpper === 'ALLOCATED' || stateUpper === 'ALLOC') {
            badgeClass = 'badge badge-warning';
            badgeText = '已分配';
        } else if (stateUpper === 'DRAINED' || stateUpper === 'DRAIN' || stateUpper === 'DRAINING') {
            badgeClass = 'badge badge-warning';
            badgeText = '维护中';
        } else if (stateUpper === 'DOWN' || stateUpper === 'INVAL' || stateUpper === 'INVALID') {
            badgeClass = 'badge badge-danger';
            badgeText = stateUpper === 'DOWN' ? '离线' : '异常';
        } else {
            badgeClass = 'badge';
            badgeText = state;
        }

        return `<span class="${badgeClass}" style="font-size: 11px; margin-right: 4px;">${escapePartitionText(badgeText)}</span>`;
    });

    return badges.join('');
}

// 显示创建分区模态框
async function showCreatePartitionModal() {
    // 确保节点配置已加载
    if (allNodesConfig.length === 0) {
        await loadNodesConfig();
    }

    const backdrop = document.createElement('div');
    backdrop.className = 'fixed inset-0 flex items-center justify-center cc-modal-backdrop';
    backdrop.id = 'createPartitionModal';
    backdrop.style.zIndex = 1050;

    const modal = document.createElement('div');
    modal.className = 'cc-dyn-modal cc-dyn-modal--lg';

    // 生成节点选择列表（使用配置文件中的节点，避免重复）
    const nodesHTML = allNodesConfig.length > 0
        ? generateNodesCheckboxes()
        : '<div style="padding:18px;text-align:center;color:var(--cc-text-muted);font-size:13px;">暂无可用节点，请先在节点管理页面创建节点配置</div>';

    modal.innerHTML = `
        <div class="cc-dyn-header">
            <div class="cc-dyn-header-main">
                <h3>创建新分区</h3>
                <p class="cc-dyn-subtitle">配置写入 /etc/slurm/partition.conf 并自动执行 scontrol reconfigure</p>
            </div>
            <button type="button" onclick="closeCreatePartitionModal()" class="modal-close" aria-label="关闭创建分区弹窗">&times;</button>
        </div>
        <form id="createPartitionForm" class="cc-dyn-form">
            <div class="cc-dyn-body">
                <div class="cc-dyn-section">
                    <div class="cc-dyn-section-title"><span>基础属性与访问控制</span></div>
                    <div class="cc-dyn-grid-2" style="margin-bottom:12px;">
                        <div class="cc-dyn-field">
                            <label>分区名称 *</label>
                            <input type="text" name="name" required placeholder="如 gpu_a100" autocomplete="off">
                        </div>
                        <div class="cc-dyn-field">
                            <label>状态</label>
                            <select name="state">
                                <option value="UP">UP（正常接收作业）</option>
                                <option value="DOWN">DOWN（停用）</option>
                                <option value="DRAIN">DRAIN（排空）</option>
                            </select>
                        </div>
                        <div class="cc-dyn-field">
                            <label>最大运行时长 (MaxTime)</label>
                            <input type="text" name="max_time" placeholder="INFINITE 或 24:00:00">
                        </div>
                        <div class="cc-dyn-field">
                            <label>允许的用户组 (AllowGroups)</label>
                            <input type="text" name="allow_groups" placeholder="group1,group2 或留空不限">
                        </div>
                    </div>
                    <div class="cc-dyn-field" style="margin-bottom:12px;">
                        <label>其他自定义参数（可选）</label>
                        <textarea name="extra_params" rows="2" class="cc-mono" placeholder="如 PriorityTier=100 OverSubscribe=NO MaxNodes=4（空格分隔 Key=Value）" style="font-size:12.5px;resize:vertical;"></textarea>
                        <p class="cc-form-note">用于配置表单未覆盖的 Slurm 分区参数，请勿重复填写 PartitionName / Nodes / State / Default / MaxTime / AllowGroups。</p>
                    </div>
                    <label for="defaultCheckbox" class="cc-dyn-check-card">
                        <input type="checkbox" name="default" id="defaultCheckbox">
                        <span><strong>设为集群默认分区</strong>（用户未指定 <code>-p</code> 时默认提交到此分区）</span>
                    </label>
                </div>

                <div class="cc-dyn-section">
                    <div class="cc-dyn-section-title">
                        <span>节点归属 *</span>
                        ${allNodesConfig.length > 0 ? '<div style="display:flex;gap:6px;"><button type="button" class="btn btn-ghost btn-sm" data-part-select-all style="height:24px;padding:0 8px;font-size:11.5px;">全选</button><button type="button" class="btn btn-ghost btn-sm" data-part-clear-all style="height:24px;padding:0 8px;font-size:11.5px;">清空</button></div>' : ''}
                    </div>
                    <div class="cc-node-pick-box" style="margin-bottom:12px;">
                        ${nodesHTML}
                    </div>
                    <div class="cc-dyn-field">
                        <label for="nodesManualInput">或手动输入节点范围（优先于上方勾选）</label>
                        <input type="text" id="nodesManualInput" name="nodes_manual" placeholder="如 node[01-08] 或留空使用上方勾选">
                    </div>
                </div>
            </div>

            <div class="cc-dyn-footer">
                <button type="button" onclick="closeCreatePartitionModal()" class="btn btn-secondary">取消</button>
                <button type="submit" class="btn btn-primary">创建分区</button>
            </div>
        </form>
    `;

    backdrop.appendChild(modal);
    document.body.appendChild(backdrop);

    const formEl = document.getElementById('createPartitionForm');
    formEl.querySelector('[data-part-select-all]')?.addEventListener('click', () => {
        formEl.querySelectorAll('input[name="node_checkbox"]').forEach(cb => { cb.checked = true; });
    });
    formEl.querySelector('[data-part-clear-all]')?.addEventListener('click', () => {
        formEl.querySelectorAll('input[name="node_checkbox"]').forEach(cb => { cb.checked = false; });
    });

    // 处理表单提交
    formEl.addEventListener('submit', async (e) => {
        e.preventDefault();
        await handleCreatePartition(e.target);
    });

    backdrop.addEventListener('click', (e) => {
        if (e.target === backdrop) closeCreatePartitionModal();
    });
}

// 生成节点复选框列表（使用配置文件数据，避免重复）
function generateNodesCheckboxes() {
    if (allNodesConfig.length === 0) return '<div style="padding:16px;text-align:center;color:var(--cc-text-muted);font-size:13px;">无可用节点</div>';

    return allNodesConfig.map(node => {
        const cpuInfo = node.cpus ? `${node.cpus} CPUs` : 'N/A';
        const memInfo = node.real_memory ? `${node.real_memory} MB` : '';
        const configDisplay = [cpuInfo, memInfo].filter(x => x).join(' · ');

        return `
            <label class="cc-node-pick-item">
                <span class="cc-node-pick-left">
                    <input type="checkbox" name="node_checkbox" value="${escapePartitionText(node.name)}">
                    <span class="cc-node-pick-name">${escapePartitionText(node.name)}</span>
                </span>
                <span class="cc-node-pick-spec">${escapePartitionText(configDisplay)}</span>
            </label>
        `;
    }).join('');
}

// 处理创建分区
async function handleCreatePartition(form) {
    const formData = new FormData(form);

    // 获取节点：优先使用手动输入，否则使用勾选的节点
    let nodes = formData.get('nodes_manual');
    if (!nodes) {
        const checkedNodes = Array.from(form.querySelectorAll('input[name="node_checkbox"]:checked'))
            .map(cb => cb.value);

        if (checkedNodes.length === 0) {
            showToast('请选择节点或手动输入节点范围', 'error');
            return;
        }

        // 将选中的节点转换为逗号分隔
        nodes = checkedNodes.join(',');
    }

    const rawExtraParams = String(formData.get('extra_params') ?? '').trim().replace(/\s+/g, ' ');
    const partitionData = {
        name: formData.get('name'),
        nodes: nodes,
        state: formData.get('state'),
        max_time: formData.get('max_time') || null,
        allow_groups: formData.get('allow_groups') || null,
        extra_params: rawExtraParams || null,
        default: formData.get('default') === 'on'
    };

    const success = await createPartition(partitionData);
    if (success) {
        closeCreatePartitionModal();
        await loadPartitions();
    }
}

function closeCreatePartitionModal() {
    const modal = document.getElementById('createPartitionModal');
    if (modal) {
        modal.style.opacity = '0';
        setTimeout(() => modal.remove(), 200);
    }
}

// 编辑分区
function editPartition(partitionName) {
    const partition = allPartitions.find(p => p.name === partitionName);
    if (!partition) {
        showToast('分区不存在', 'error');
        return;
    }

    const backdrop = document.createElement('div');
    backdrop.className = 'fixed inset-0 flex items-center justify-center cc-modal-backdrop';
    backdrop.id = 'editPartitionModal';
    backdrop.style.zIndex = 1050;

    const modal = document.createElement('div');
    modal.className = 'cc-dyn-modal cc-dyn-modal--md';

    const knownStates = ['UP', 'DOWN', 'DRAIN', 'INACTIVE'];
    const currentState = String(partition.state || 'UP').trim() || 'UP';
    const stateOptions = knownStates.includes(currentState)
        ? knownStates
        : [...knownStates, currentState];
    const stateOptionsHtml = stateOptions
        .map((st) => `<option value="${escapePartitionText(st)}" ${currentState === st ? 'selected' : ''}>${escapePartitionText(st)}</option>`)
        .join('');

    modal.innerHTML = `
        <div class="cc-dyn-header">
            <div class="cc-dyn-header-main">
                <h3>编辑分区：${escapePartitionText(partition.name)}</h3>
                <p class="cc-dyn-subtitle">保存后自动更新 /etc/slurm/partition.conf 并重载集群</p>
            </div>
            <button type="button" onclick="closeEditPartitionModal()" class="modal-close" aria-label="关闭编辑分区弹窗">&times;</button>
        </div>
        <form id="editPartitionForm" class="cc-dyn-form">
            <div class="cc-dyn-body">
                <div class="cc-dyn-field">
                    <label>节点范围 (Nodes)</label>
                    <input type="text" name="nodes" value="${escapePartitionText(partition.nodes || '')}" placeholder="如 node[01-08]">
                </div>

                <div class="cc-dyn-grid-2" style="margin-bottom:12px;">
                    <div class="cc-dyn-field">
                        <label>状态</label>
                        <select name="state">
                            ${stateOptionsHtml}
                        </select>
                    </div>
                    <div class="cc-dyn-field">
                        <label>最大运行时长 (MaxTime)</label>
                        <input type="text" name="max_time" value="${escapePartitionText(partition.max_time || '')}" placeholder="INFINITE 或 24:00:00">
                    </div>
                </div>

                <div class="cc-dyn-field">
                    <label>允许的用户组 (AllowGroups)</label>
                    <input type="text" name="allow_groups" value="${escapePartitionText(partition.allow_groups || '')}" placeholder="group1,group2 或留空">
                </div>

                <div class="cc-dyn-field">
                    <label>其他自定义参数（未解析参数）</label>
                    <textarea name="extra_params" rows="2" class="cc-mono" placeholder="如 PriorityTier=100 OverSubscribe=NO MaxNodes=4（留空将清除现有自定义参数）" style="font-size:12.5px;resize:vertical;">${escapePartitionText(partition.extra_params || '')}</textarea>
                    <p class="cc-form-note">自动回显当前分区配置行中未在上方表单解析的参数，可增删改；多个参数以空格分隔。</p>
                </div>

                <label for="editDefaultCheckbox" class="cc-dyn-check-card">
                    <input type="checkbox" name="default" id="editDefaultCheckbox" ${partition.default ? 'checked' : ''}>
                    <span>设为默认分区</span>
                </label>
            </div>

            <div class="cc-dyn-footer">
                <button type="button" onclick="closeEditPartitionModal()" class="btn btn-secondary">取消</button>
                <button type="submit" class="btn btn-primary">保存分区</button>
            </div>
        </form>
    `;

    backdrop.appendChild(modal);
    document.body.appendChild(backdrop);

    document.getElementById('editPartitionForm').addEventListener('submit', async (e) => {
        e.preventDefault();
        await handleEditPartition(partitionName, e.target);
    });

    backdrop.addEventListener('click', (e) => {
        if (e.target === backdrop) closeEditPartitionModal();
    });
}

// 处理编辑分区
async function handleEditPartition(partitionName, form) {
    const formData = new FormData(form);

    const rawNodes = String(formData.get('nodes') ?? '').trim();
    const rawMaxTime = String(formData.get('max_time') ?? '').trim();
    const rawAllowGroups = String(formData.get('allow_groups') ?? '').trim();
    const rawExtraParams = String(formData.get('extra_params') ?? '').trim().replace(/\s+/g, ' ');

    const partitionData = {
        nodes: rawNodes || null,
        state: formData.get('state'),
        max_time: rawMaxTime,
        allow_groups: rawAllowGroups,
        extra_params: rawExtraParams,
        default: formData.get('default') === 'on'
    };

    const success = await updatePartition(partitionName, partitionData);
    if (success) {
        closeEditPartitionModal();
        await loadPartitions();
    }
}

function closeEditPartitionModal() {
    const modal = document.getElementById('editPartitionModal');
    if (modal) {
        modal.style.opacity = '0';
        setTimeout(() => modal.remove(), 200);
    }
}

// 删除分区
function deletePartition(partitionName) {
    showConfirmModal(
        '删除分区',
        `确定要删除分区 "${partitionName}" 吗？此操作将从配置文件中移除该分区。`,
        async () => {
            const success = await deletePartitionAPI(partitionName);
            if (success) {
                await loadPartitions();
            }
        }
    );
}

// 导出函数供全局使用
window.showCreatePartitionModal = showCreatePartitionModal;
window.closeCreatePartitionModal = closeCreatePartitionModal;
window.editPartition = editPartition;
window.closeEditPartitionModal = closeEditPartitionModal;
window.deletePartition = deletePartition;
window.loadPartitions = loadPartitions;
window.applyPartitionFilter = applyPartitionFilter;
