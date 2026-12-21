// ==================== 引流素材工作台（双栏文件管理器 + 云端小号浏览） ====================

const _RISK_WORDS = [
    '微信', '微信号', '加v', 'vx', 'v信', '二维码', '扫码进群',
    '加群', 'qq群', 'q群', '电报', 'telegram', '免费领', '刷单', '兼职',
];

const _studio = {
    mode: 'local', // 'local' | 'cloud'
    viewMode: 'list', // 'list' | 'grid'
    packages: [],
    adSourceAccounts: [],
    cloudBrowserAccounts: [],
    publications: [],
    customAdConfig: { enabled: false, ad_share_urls: {} },
    siteContext: { site_name: 'AY云盘搜', site_url: 'https://pan.aykeji.work' },
    healthResults: {},

    // 本地文件管理器状态
    selectedPkgId: null,
    currentDir: '',
    currentEntries: [],
    breadcrumbs: [],
    selectedPaths: new Set(),

    // 云端小号浏览状态
    cloudAccountId: null,
    cloudDiskKey: '',
    cloudDir: '',
    cloudHistory: [], // [{name, dir}] 供迅雷 ID 目录面包屑回退
    cloudItems: [],
    cloudSelectedIds: new Set(),
};

function _esc(str) {
    return String(str || '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

function _jsArg(str) {
    return _esc(
        JSON.stringify(String(str ?? ''))
            .replace(/</g, '\\u003c')
            .replace(/>/g, '\\u003e')
            .replace(/\u2028/g, '\\u2028')
            .replace(/\u2029/g, '\\u2029')
    );
}

function _encodeRelPath(relPath) {
    return String(relPath || '')
        .split('/')
        .map(encodeURIComponent)
        .join('/');
}

function _fmtSize(bytes) {
    const n = Number(bytes || 0);
    if (n <= 0) return '-';
    if (n < 1024) return `${n} B`;
    if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
    return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

function _notify(msg, type = 'info') {
    if (typeof showToast === 'function') {
        showToast(msg, type);
    } else {
        alert(msg);
    }
}

function switchStudioMode(mode) {
    _studio.mode = mode === 'cloud' ? 'cloud' : 'local';
    document.getElementById('studioPaneLocal')?.classList.toggle('hidden', _studio.mode !== 'local');
    document.getElementById('studioPaneCloud')?.classList.toggle('hidden', _studio.mode !== 'cloud');
    document.getElementById('tabBtnLocal')?.classList.toggle('is-active', _studio.mode === 'local');
    document.getElementById('tabBtnCloud')?.classList.toggle('is-active', _studio.mode === 'cloud');

    if (_studio.mode === 'cloud') {
        renderCloudAccountSelect();
        if (_studio.cloudAccountId && !_studio.cloudItems.length) {
            cloudBrowserLoadDir(_studio.cloudDir, false);
        }
    }
}

async function studioLoadOverview(keepPkgId = null, keepDir = null) {
    try {
        const res = await fetch('/admin/api/ad-packages', { credentials: 'same-origin' });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.message || `HTTP ${res.status}`);

        _studio.packages = data.packages || [];
        _studio.adSourceAccounts = data.ad_source_accounts || [];
        _studio.cloudBrowserAccounts = data.cloud_browser_accounts || [];
        _studio.publications = data.publications || [];
        _studio.customAdConfig = data.custom_ad_config || { enabled: false, ad_share_urls: {} };
        if (data.site_context) _studio.siteContext = data.site_context;

        const targetPkg = keepPkgId ?? _studio.selectedPkgId;
        const found = _studio.packages.find(p => p.id === targetPkg);
        if (found) {
            _studio.selectedPkgId = found.id;
            _studio.currentDir = keepDir !== null ? keepDir : _studio.currentDir;
        } else if (_studio.packages.length > 0) {
            _studio.selectedPkgId = _studio.packages[0].id;
            _studio.currentDir = '';
        } else {
            _studio.selectedPkgId = null;
            _studio.currentDir = '';
        }

        renderInjectionHeaderBadge();
        renderSmallAccountsSidebar();
        renderPackageTreeSidebar();
        renderPublicationsTable();
        renderCloudAccountSelect();

        if (_studio.selectedPkgId) {
            await studioLoadEntries(_studio.selectedPkgId, _studio.currentDir);
        } else {
            renderEmptyExplorer();
        }
    } catch (err) {
        console.error('加载引流工作台失败:', err);
        _notify(`加载引流素材工作台失败：${err.message}`, 'danger');
    }
}

function renderInjectionHeaderBadge() {
    const el = document.getElementById('studioInjectionStateBadge');
    if (!el) return;
    const on = Boolean(_studio.customAdConfig?.enabled);
    if (on) {
        el.className = 'inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-semibold bg-emerald-50 text-emerald-700 border border-emerald-200';
        el.innerHTML = '<span class="w-1.5 h-1.5 rounded-full bg-emerald-500"></span><span>引流植入：已开启</span>';
    } else {
        el.className = 'inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full text-xs font-semibold bg-amber-50 text-amber-700 border border-amber-200';
        el.innerHTML = '<span class="w-1.5 h-1.5 rounded-full bg-amber-500"></span><span>引流植入：未开启</span>';
    }
}

function renderSmallAccountsSidebar() {
    const box = document.getElementById('studioSmallAccountsBox');
    if (!box) return;
    const items = _studio.adSourceAccounts || [];
    if (!items.length) {
        box.innerHTML = '<div class="text-slate-400">暂无支持网盘</div>';
        return;
    }

    box.innerHTML = items.map(item => {
        const health = _studio.healthResults[item.disk_key];
        let healthTag = '';
        if (health) {
            const cls = health.state === 'ok'
                ? 'bg-emerald-50 text-emerald-700 border-emerald-200'
                : (health.state === 'bad' ? 'bg-rose-50 text-rose-700 border-rose-200' : 'bg-amber-50 text-amber-700 border-amber-200');
            const label = health.state === 'ok' ? '链接有效' : (health.state === 'bad' ? '链接已失效' : '待确认');
            healthTag = `<span class="px-1.5 py-0.5 rounded text-[10px] font-semibold border ${cls}" title="${_esc(health.summary)}">${label}</span>`;
        }

        const firstAcc = (item.accounts || [])[0];
        const statusHtml = item.ready
            ? `<span class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-emerald-50 text-emerald-700 border border-emerald-200">就绪 (${item.ready_count})</span>`
            : (item.active_count > 0
                ? `<span class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-amber-50 text-amber-700 border border-amber-200">待测活</span>`
                : `<a href="/admin/cloud-accounts" class="text-[10px] font-semibold text-amber-600 hover:underline">去添加小号 &rarr;</a>`);

        const browseBtn = firstAcc
            ? `<button type="button" onclick="openCloudBrowserForAccount(${firstAcc.id})"
                    class="text-[10px] font-semibold text-sky-600 hover:text-sky-700 hover:underline cursor-pointer">浏览云端 &rarr;</button>`
            : '';

        return `
            <div class="p-2.5 rounded-xl bg-slate-50 border border-slate-200/70 space-y-1.5">
                <div class="flex items-center justify-between gap-1">
                    <span class="font-bold text-slate-800">${_esc(item.cloud_name)}</span>
                    <div class="flex items-center gap-1">${statusHtml}${healthTag}</div>
                </div>
                <div class="text-[11px] font-mono text-slate-500 truncate" title="${_esc(item.current_ad_share_url || '未发布')}">
                    ${item.current_ad_share_url ? _esc(item.current_ad_share_url) : '<span class="text-slate-400 font-sans">尚未生成引流链接</span>'}
                </div>
                ${browseBtn ? `<div class="flex justify-end">${browseBtn}</div>` : ''}
            </div>
        `;
    }).join('');
}

function renderPackageTreeSidebar() {
    const box = document.getElementById('studioPackageTree');
    if (!box) return;
    const pkgs = _studio.packages || [];
    if (!pkgs.length) {
        box.innerHTML = '<div class="p-4 text-center text-slate-400">点击右上角「新建包」开始</div>';
        return;
    }

    box.innerHTML = pkgs.map(pkg => {
        const isCurrentPkg = pkg.id === _studio.selectedPkgId;
        const isRootActive = isCurrentPkg && _studio.currentDir === '';
        const folders = pkg.folders_tree || [];

        const folderRows = isCurrentPkg && folders.length
            ? `<div class="mt-1 ml-3 pl-2 border-l border-slate-200 space-y-0.5">
                ${folders.map(f => {
                    const active = _studio.currentDir === f.rel_path;
                    const pad = Math.max(0, (f.depth - 1) * 10);
                    return `
                        <button type="button" onclick="studioNavigateTo(${pkg.id}, ${_jsArg(f.rel_path)})"
                            style="padding-left: ${8 + pad}px"
                            class="w-full text-left pr-2 py-1.5 rounded-lg flex items-center justify-between gap-1.5 transition-colors ${active ? 'tree-item-active' : 'text-slate-600 hover:bg-slate-100'}">
                            <span class="truncate flex items-center gap-1.5">
                                <i class="fas fa-folder ${active ? 'text-indigo-500' : 'text-amber-400'} text-[11px]"></i>
                                <span class="truncate">${_esc(f.name)}</span>
                            </span>
                            <span class="text-[10px] text-slate-400 shrink-0">${f.file_count}</span>
                        </button>
                    `;
                }).join('')}
               </div>`
            : '';

        return `
            <div>
                <button type="button" onclick="studioNavigateTo(${pkg.id}, '')"
                    class="w-full text-left px-2.5 py-2 rounded-xl flex items-center justify-between gap-1.5 transition-colors ${isRootActive ? 'tree-item-active' : (isCurrentPkg ? 'bg-slate-100/90 text-slate-900 font-semibold' : 'text-slate-700 hover:bg-slate-50')}">
                    <span class="truncate flex items-center gap-2 min-w-0">
                        <i class="fas fa-box-open ${isCurrentPkg ? 'text-indigo-600' : 'text-slate-400'} text-xs shrink-0"></i>
                        <span class="truncate">${_esc(pkg.name)}</span>
                    </span>
                    <span class="flex items-center gap-1 shrink-0">
                        ${pkg.is_default ? '<span class="px-1 py-0.5 rounded text-[9px] bg-indigo-100 text-indigo-700">默认</span>' : ''}
                        <span class="text-[10px] text-slate-400">${pkg.file_count || 0}</span>
                    </span>
                </button>
                ${folderRows}
            </div>
        `;
    }).join('');
}

async function studioNavigateTo(pkgId, relDir) {
    _studio.selectedPkgId = pkgId;
    _studio.currentDir = relDir || '';
    _studio.selectedPaths.clear();
    renderPackageTreeSidebar();
    await studioLoadEntries(pkgId, _studio.currentDir);
}

async function studioLoadEntries(pkgId, relDir = '') {
    try {
        const res = await fetch(`/admin/api/ad-packages/${pkgId}/entries?dir=${encodeURIComponent(relDir)}`, {
            credentials: 'same-origin',
        });
        const data = await res.json();
        if (!res.ok || !data.success) {
            if (relDir) {
                _studio.currentDir = '';
                return await studioLoadEntries(pkgId, '');
            }
            throw new Error(data.message || `HTTP ${res.status}`);
        }

        // 同步最新 package 对象到缓存
        const idx = _studio.packages.findIndex(p => p.id === pkgId);
        if (idx >= 0 && data.package) _studio.packages[idx] = data.package;

        _studio.currentDir = data.current_dir || '';
        _studio.breadcrumbs = data.breadcrumbs || [];
        _studio.currentEntries = data.entries || [];
        _studio.selectedPaths.clear();

        renderPackageTreeSidebar();
        renderExplorerHeader(data.package);
        renderExplorerCanvas();
    } catch (err) {
        _notify(`读取目录失败：${err.message}`, 'danger');
    }
}

function renderEmptyExplorer() {
    document.getElementById('studioBreadcrumbs').innerHTML = '';
    document.getElementById('studioAuditBanner').innerHTML = '';
    document.getElementById('studioFilesCanvas').innerHTML =
        '<div class="p-10 text-center text-xs text-slate-400">暂无引流素材包，请点击左侧「新建包」</div>';
}

function renderExplorerHeader(pkg) {
    const bc = document.getElementById('studioBreadcrumbs');
    if (bc) {
        bc.innerHTML = (_studio.breadcrumbs || []).map((item, i) => {
            const isLast = i === _studio.breadcrumbs.length - 1;
            const sep = i > 0 ? '<i class="fas fa-chevron-right text-[9px] text-slate-300 mx-1"></i>' : '';
            if (isLast) {
                return `${sep}<span class="font-bold text-slate-800">${_esc(item.name)}</span>`;
            }
            return `${sep}<button type="button" onclick="studioNavigateTo(${pkg.id}, ${_jsArg(item.rel_path)})" class="text-indigo-600 hover:underline font-medium cursor-pointer">${_esc(item.name)}</button>`;
        }).join('');
    }

    const stats = document.getElementById('studioPkgMetaStats');
    if (stats && pkg) {
        stats.textContent = `全包 ${pkg.file_count || 0} 文件 · ${pkg.folder_count || 0} 子目录 · ${_fmtSize(pkg.total_size_bytes)}`;
    }

    document.getElementById('studioSetDefaultBtn')?.classList.toggle('hidden', Boolean(pkg?.is_default));
    document.getElementById('studioDeletePkgBtn')?.classList.toggle('hidden', Boolean(pkg?.is_default));

    const auditBox = document.getElementById('studioAuditBanner');
    if (auditBox && pkg) {
        const audit = pkg.audit || { ok: true, errors: [], warnings: [] };
        if ((audit.errors || []).length) {
            auditBox.innerHTML = `<div class="p-2.5 rounded-xl bg-rose-50 border border-rose-200 text-xs text-rose-700">${audit.errors.map(e => `<div><i class="fas fa-circle-xmark mr-1.5"></i>${_esc(e)}</div>`).join('')}</div>`;
        } else if ((audit.warnings || []).length) {
            auditBox.innerHTML = `
                <div class="p-2.5 rounded-xl bg-amber-50 border border-amber-200 text-xs text-amber-800 space-y-1">
                    <div class="font-semibold"><i class="fas fa-triangle-exclamation mr-1"></i>发前自检提醒（${audit.warnings.length} 项）：</div>
                    ${audit.warnings.map(w => `<div class="pl-4">• <strong>${_esc(w.file)}</strong>：${_esc(w.message)}</div>`).join('')}
                </div>`;
        } else {
            auditBox.innerHTML = `
                <div class="px-3 py-2 rounded-xl bg-emerald-50/75 border border-emerald-200/70 text-xs text-emerald-700 flex items-center justify-between flex-wrap gap-2">
                    <span><i class="fas fa-shield-check mr-1.5"></i>递归自检通过：未命中广告过滤词与平台高风控词</span>
                    <span class="text-[11px] opacity-80">支持直接拖拽文件到下方上传</span>
                </div>`;
        }
    }

    updateBatchDeleteBar();
}

function studioSetViewMode(mode) {
    _studio.viewMode = mode === 'grid' ? 'grid' : 'list';
    const bList = document.getElementById('btnViewList');
    const bGrid = document.getElementById('btnViewGrid');
    if (bList && bGrid) {
        bList.className = _studio.viewMode === 'list' ? 'px-2 py-1 text-xs bg-indigo-50 text-indigo-600' : 'px-2 py-1 text-xs text-slate-500 hover:bg-slate-50';
        bGrid.className = _studio.viewMode === 'grid' ? 'px-2 py-1 text-xs bg-indigo-50 text-indigo-600' : 'px-2 py-1 text-xs text-slate-500 hover:bg-slate-50';
    }
    renderExplorerCanvas();
}

function updateBatchDeleteBar() {
    const count = _studio.selectedPaths.size;
    const btn = document.getElementById('studioBatchDelBtn');
    const countEl = document.getElementById('studioSelectedCount');
    if (countEl) countEl.textContent = String(count);
    if (btn) btn.classList.toggle('hidden', count === 0);
}

function studioToggleSelectPath(relPath, checked) {
    if (checked) _studio.selectedPaths.add(relPath);
    else _studio.selectedPaths.delete(relPath);
    updateBatchDeleteBar();
}

function studioToggleSelectAll(checked) {
    _studio.selectedPaths.clear();
    if (checked) {
        _studio.currentEntries.forEach(e => _studio.selectedPaths.add(e.rel_path));
    }
    renderExplorerCanvas();
    updateBatchDeleteBar();
}

function _getFileBadgeStyle(item) {
    const ext = (item.ext || '').toLowerCase();
    if (item.is_text) return { icon: 'fa-file-lines', box: 'bg-indigo-50 text-indigo-600 border-indigo-100' };
    if (item.is_video || ext === '.mp4' || ext === '.mov') return { icon: 'fa-file-video', box: 'bg-purple-50 text-purple-600 border-purple-100' };
    if (item.is_archive || ['.dzip', '.zip', '.7z', '.rar'].includes(ext)) return { icon: 'fa-file-zipper', box: 'bg-amber-50 text-amber-600 border-amber-100' };
    if (ext === '.pdf') return { icon: 'fa-file-pdf', box: 'bg-rose-50 text-rose-600 border-rose-100' };
    if (ext === '.doc' || ext === '.docx') return { icon: 'fa-file-word', box: 'bg-sky-50 text-sky-600 border-sky-100' };
    if (ext === '.html') return { icon: 'fa-file-code', box: 'bg-emerald-50 text-emerald-600 border-emerald-100' };
    return { icon: 'fa-file', box: 'bg-slate-100 text-slate-600 border-slate-200' };
}

function renderExplorerCanvas() {
    const canvas = document.getElementById('studioFilesCanvas');
    if (!canvas) return;
    const entries = _studio.currentEntries || [];
    const pkgId = _studio.selectedPkgId;

    if (!entries.length) {
        const upBtn = _studio.currentDir
            ? `<button type="button" class="btn btn-outline-secondary btn-xs mt-2" onclick="studioGoParentDir()"><i class="fas fa-arrow-up mr-1"></i>返回上级目录</button>`
            : '';
        canvas.innerHTML = `
            <div class="py-12 px-4 text-center text-xs text-slate-400 border-2 border-dashed border-slate-200 rounded-xl bg-slate-50/50">
                <i class="fas fa-folder-open text-3xl text-slate-300 mb-2 block"></i>
                <div>当前目录为空，可点击上方按钮新建文件夹/文本，或直接将图片/文档拖拽到此处上传</div>
                ${upBtn}
            </div>
        `;
        return;
    }

    if (_studio.viewMode === 'grid') {
        canvas.innerHTML = `
            <div class="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 gap-3">
                ${entries.map(item => {
                    const checked = _studio.selectedPaths.has(item.rel_path);
                    const fileUrl = `/admin/api/ad-packages/${pkgId}/files/${_encodeRelPath(item.rel_path)}`;
                    let visual = '';
                    let openAction = '';
                    if (item.is_dir) {
                        visual = `<div class="h-24 rounded-xl bg-amber-50/80 border border-amber-100 flex items-center justify-center text-4xl text-amber-400 cursor-pointer hover:bg-amber-50" onclick="studioNavigateTo(${pkgId}, ${_jsArg(item.rel_path)})"><i class="fas fa-folder"></i></div>`;
                        openAction = `studioNavigateTo(${pkgId}, ${_jsArg(item.rel_path)})`;
                    } else if (item.is_image) {
                        visual = `<div class="h-24 rounded-xl bg-slate-900 overflow-hidden border border-slate-200 flex items-center justify-center cursor-zoom-in" onclick="studioPreviewImage(${_jsArg(fileUrl)}, ${_jsArg(item.name)})"><img src="${fileUrl}?t=${encodeURIComponent(item.updated_at)}" class="w-full h-full object-cover" alt="${_esc(item.name)}"></div>`;
                        openAction = `studioPreviewImage(${_jsArg(fileUrl)}, ${_jsArg(item.name)})`;
                    } else if (item.is_video) {
                        visual = `<div class="h-24 rounded-xl bg-purple-50/80 border border-purple-100 flex items-center justify-center text-3xl text-purple-600 cursor-pointer hover:bg-purple-50" onclick="studioPreviewVideo(${_jsArg(fileUrl)}, ${_jsArg(item.name)})"><i class="fas fa-circle-play"></i></div>`;
                        openAction = `studioPreviewVideo(${_jsArg(fileUrl)}, ${_jsArg(item.name)})`;
                    } else {
                        const st = _getFileBadgeStyle(item);
                        visual = `<div class="h-24 rounded-xl ${st.box} border flex items-center justify-center text-3xl cursor-pointer" onclick="${item.is_text ? `studioOpenTextEditor(${_jsArg(item.rel_path)})` : ''}"><i class="fas ${st.icon}"></i></div>`;
                        openAction = item.is_text ? `studioOpenTextEditor(${_jsArg(item.rel_path)})` : '';
                    }
                    return `
                        <div class="group relative p-2.5 rounded-xl border ${checked ? 'border-indigo-400 bg-indigo-50/30' : 'border-slate-200/80 bg-white hover:border-indigo-200'} transition-all flex flex-col gap-2">
                            <input type="checkbox" ${checked ? 'checked' : ''} onchange="studioToggleSelectPath(${_jsArg(item.rel_path)}, this.checked)"
                                class="absolute top-3.5 left-3.5 z-10 rounded border-slate-300 text-indigo-600 cursor-pointer">
                            ${visual}
                            <div class="min-w-0">
                                <div class="text-xs font-bold text-slate-800 truncate cursor-pointer hover:text-indigo-600" onclick="${openAction}" title="${_esc(item.name)}">${_esc(item.name)}</div>
                                <div class="text-[10px] text-slate-400 mt-0.5">${item.is_dir ? `${item.child_count} 项` : _fmtSize(item.size_bytes)}</div>
                            </div>
                            <div class="flex items-center justify-end gap-1 pt-1 border-t border-slate-100">
                                <button type="button" class="px-1.5 py-0.5 rounded text-[10px] text-slate-500 hover:bg-slate-100 hover:text-indigo-600" onclick="studioRenameEntry(${_jsArg(item.rel_path)}, ${_jsArg(item.name)})" title="重命名"><i class="fas fa-pen"></i></button>
                                ${item.is_text ? `<button type="button" class="px-1.5 py-0.5 rounded text-[10px] text-indigo-600 hover:bg-indigo-50" onclick="studioOpenTextEditor(${_jsArg(item.rel_path)})" title="编辑文本"><i class="fas fa-code"></i></button>` : ''}
                                <button type="button" class="px-1.5 py-0.5 rounded text-[10px] text-rose-500 hover:bg-rose-50" onclick="studioDeleteSingle(${_jsArg(item.rel_path)}, ${_jsArg(item.name)})" title="删除"><i class="fas fa-trash-can"></i></button>
                            </div>
                        </div>
                    `;
                }).join('')}
            </div>
        `;
        return;
    }

    const allChecked = entries.length > 0 && entries.every(e => _studio.selectedPaths.has(e.rel_path));
    canvas.innerHTML = `
        <div class="overflow-x-auto rounded-xl border border-slate-200/80">
            <table class="w-full text-left text-xs">
                <thead class="bg-slate-50 text-slate-500 border-b border-slate-200/80">
                    <tr>
                        <th class="w-9 px-3 py-2.5 text-center">
                            <input type="checkbox" ${allChecked ? 'checked' : ''} onchange="studioToggleSelectAll(this.checked)" class="rounded border-slate-300 text-indigo-600 cursor-pointer">
                        </th>
                        <th class="px-3 py-2.5 font-semibold">名称</th>
                        <th class="px-3 py-2.5 font-semibold w-24">大小</th>
                        <th class="px-3 py-2.5 font-semibold w-36">修改时间</th>
                        <th class="px-3 py-2.5 font-semibold text-right w-40">操作</th>
                    </tr>
                </thead>
                <tbody class="divide-y divide-slate-100 bg-white">
                    ${_studio.currentDir ? `
                        <tr class="hover:bg-slate-50 cursor-pointer" onclick="studioGoParentDir()">
                            <td class="px-3 py-2 text-center text-slate-300"><i class="fas fa-level-up-alt"></i></td>
                            <td colspan="4" class="px-3 py-2 text-slate-500 font-medium">.. 返回上级目录</td>
                        </tr>
                    ` : ''}
                    ${entries.map(item => {
                        const checked = _studio.selectedPaths.has(item.rel_path);
                        const fileUrl = `/admin/api/ad-packages/${pkgId}/files/${_encodeRelPath(item.rel_path)}`;
                        const st = _getFileBadgeStyle(item);
                        const iconHtml = item.is_dir
                            ? '<span class="w-8 h-8 rounded-lg bg-amber-50 text-amber-500 border border-amber-100 flex items-center justify-center shrink-0"><i class="fas fa-folder"></i></span>'
                            : (item.is_image
                                ? `<img src="${fileUrl}?t=${encodeURIComponent(item.updated_at)}" class="w-8 h-8 rounded-lg object-cover border border-slate-200 shrink-0 bg-slate-900" alt="">`
                                : `<span class="w-8 h-8 rounded-lg ${st.box} border flex items-center justify-center shrink-0"><i class="fas ${st.icon}"></i></span>`);
                        const clickHandler = item.is_dir
                            ? `studioNavigateTo(${pkgId}, ${_jsArg(item.rel_path)})`
                            : (item.is_image
                                ? `studioPreviewImage(${_jsArg(fileUrl)}, ${_jsArg(item.name)})`
                                : (item.is_video
                                    ? `studioPreviewVideo(${_jsArg(fileUrl)}, ${_jsArg(item.name)})`
                                    : (item.is_text ? `studioOpenTextEditor(${_jsArg(item.rel_path)})` : '')));
                        return `
                            <tr class="${checked ? 'bg-indigo-50/40' : 'hover:bg-slate-50/70'} transition-colors">
                                <td class="px-3 py-2.5 text-center">
                                    <input type="checkbox" ${checked ? 'checked' : ''} onchange="studioToggleSelectPath(${_jsArg(item.rel_path)}, this.checked)" class="rounded border-slate-300 text-indigo-600 cursor-pointer">
                                </td>
                                <td class="px-3 py-2.5">
                                    <div class="flex items-center gap-2.5 min-w-0 cursor-pointer group" onclick="${clickHandler}">
                                        ${iconHtml}
                                        <span class="font-semibold text-slate-800 group-hover:text-indigo-600 truncate">${_esc(item.name)}</span>
                                        ${item.is_dir ? `<span class="text-[10px] px-1.5 py-0.5 rounded bg-slate-100 text-slate-500">${item.child_count} 项</span>` : ''}
                                    </div>
                                </td>
                                <td class="px-3 py-2.5 text-slate-500 whitespace-nowrap">${item.is_dir ? '文件夹' : _fmtSize(item.size_bytes)}</td>
                                <td class="px-3 py-2.5 text-slate-400 whitespace-nowrap">${_esc((item.updated_at || '').substring(5, 16))}</td>
                                <td class="px-3 py-2.5 text-right whitespace-nowrap space-x-1">
                                    ${item.is_text ? `<button type="button" class="btn btn-outline-primary btn-xs px-2 py-0.5 text-[11px]" onclick="studioOpenTextEditor(${_jsArg(item.rel_path)})">编辑</button>` : ''}
                                    ${item.is_image ? `<button type="button" class="btn btn-outline-secondary btn-xs px-2 py-0.5 text-[11px]" onclick="studioPreviewImage(${_jsArg(fileUrl)}, ${_jsArg(item.name)})">预览</button>` : ''}
                                    ${item.is_video ? `<button type="button" class="btn btn-outline-secondary btn-xs px-2 py-0.5 text-[11px]" onclick="studioPreviewVideo(${_jsArg(fileUrl)}, ${_jsArg(item.name)})">播放</button>` : ''}
                                    <button type="button" class="btn btn-outline-secondary btn-xs px-2 py-0.5 text-[11px]" onclick="studioRenameEntry(${_jsArg(item.rel_path)}, ${_jsArg(item.name)})">重命名</button>
                                    <button type="button" class="btn btn-outline-danger btn-xs px-2 py-0.5 text-[11px]" onclick="studioDeleteSingle(${_jsArg(item.rel_path)}, ${_jsArg(item.name)})"><i class="fas fa-trash-can"></i></button>
                                </td>
                            </tr>
                        `;
                    }).join('')}
                </tbody>
            </table>
        </div>
    `;
}

function studioGoParentDir() {
    if (!_studio.currentDir) return;
    const parts = _studio.currentDir.split('/');
    parts.pop();
    studioNavigateTo(_studio.selectedPkgId, parts.join('/'));
}

// ==================== 本地包与文件 CRUD 操作 ====================

async function studioCreatePackage() {
    const name = prompt('请输入新引流素材包名称（如：影视追更专用包）：');
    if (!name || !name.trim()) return;
    const description = prompt('可选备注说明（直接确定跳过）：') || '';
    try {
        const res = await fetch('/admin/api/ad-packages', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify({ name: name.trim(), description: description.trim() }),
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.message || '创建失败');
        _notify('引流素材包已创建', 'success');
        await studioLoadOverview(data.package?.id, '');
    } catch (err) {
        _notify(`创建失败：${err.message}`, 'danger');
    }
}

async function studioRenameCurrentPkg() {
    const pkg = _studio.packages.find(p => p.id === _studio.selectedPkgId);
    if (!pkg) return;
    const newName = prompt('重命名引流素材包：', pkg.name);
    if (!newName || !newName.trim() || newName.trim() === pkg.name) return;
    try {
        const res = await fetch(`/admin/api/ad-packages/${pkg.id}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify({ name: newName.trim() }),
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.message || '重命名失败');
        _notify('素材包已重命名', 'success');
        await studioLoadOverview(pkg.id, _studio.currentDir);
    } catch (err) {
        _notify(`重命名失败：${err.message}`, 'danger');
    }
}

async function studioSetCurrentPkgDefault() {
    if (!_studio.selectedPkgId) return;
    try {
        const res = await fetch(`/admin/api/ad-packages/${_studio.selectedPkgId}`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify({ is_default: true }),
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.message || '设置失败');
        _notify('已设为默认引流包', 'success');
        await studioLoadOverview(_studio.selectedPkgId, _studio.currentDir);
    } catch (err) {
        _notify(`设置失败：${err.message}`, 'danger');
    }
}

async function studioDeleteCurrentPkg() {
    const pkg = _studio.packages.find(p => p.id === _studio.selectedPkgId);
    if (!pkg || pkg.is_default) return;
    if (!confirm(`确定删除整个引流素材包「${pkg.name}」吗？（不会影响已发布到网盘的链接）`)) return;
    try {
        const res = await fetch(`/admin/api/ad-packages/${pkg.id}`, {
            method: 'DELETE',
            credentials: 'same-origin',
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.message || '删除失败');
        _notify('素材包已删除', 'success');
        await studioLoadOverview(null, '');
    } catch (err) {
        _notify(`删除失败：${err.message}`, 'danger');
    }
}

async function studioCreateSubfolder() {
    if (!_studio.selectedPkgId) return;
    const folderName = prompt('请输入新建子文件夹名称（例如：00-AY云盘搜补链指南）：');
    if (!folderName || !folderName.trim()) return;
    try {
        const res = await fetch(`/admin/api/ad-packages/${_studio.selectedPkgId}/folders`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify({ dir: _studio.currentDir, folder_name: folderName.trim() }),
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.message || '创建失败');
        _notify(`已新建文件夹：${folderName.trim()}`, 'success');
        await studioLoadEntries(_studio.selectedPkgId, _studio.currentDir);
    } catch (err) {
        _notify(`创建文件夹失败：${err.message}`, 'danger');
    }
}

async function studioRenameEntry(relPath, currentName) {
    const newName = prompt('请输入新名称：', currentName);
    if (!newName || !newName.trim() || newName.trim() === currentName) return;
    try {
        const res = await fetch(`/admin/api/ad-packages/${_studio.selectedPkgId}/rename`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify({ rel_path: relPath, new_name: newName.trim() }),
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.message || '重命名失败');
        _notify(`已重命名为：${newName.trim()}`, 'success');
        await studioLoadEntries(_studio.selectedPkgId, _studio.currentDir);
    } catch (err) {
        _notify(`重命名失败：${err.message}`, 'danger');
    }
}

async function studioDeleteSingle(relPath, displayName) {
    if (!confirm(`确定删除「${displayName}」吗？`)) return;
    try {
        const res = await fetch(`/admin/api/ad-packages/${_studio.selectedPkgId}/files/${_encodeRelPath(relPath)}`, {
            method: 'DELETE',
            credentials: 'same-origin',
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.message || '删除失败');
        _notify(`已删除 ${displayName}`, 'success');
        await studioLoadEntries(_studio.selectedPkgId, _studio.currentDir);
    } catch (err) {
        _notify(`删除失败：${err.message}`, 'danger');
    }
}

async function studioBatchDeleteSelected() {
    const paths = Array.from(_studio.selectedPaths);
    if (!paths.length) return;
    if (!confirm(`确定批量删除选中的 ${paths.length} 个文件/文件夹吗？`)) return;
    try {
        const res = await fetch(`/admin/api/ad-packages/${_studio.selectedPkgId}/delete-batch`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify({ rel_paths: paths }),
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.message || '删除失败');
        _notify(data.message || '批量删除完成', 'success');
        await studioLoadEntries(_studio.selectedPkgId, _studio.currentDir);
    } catch (err) {
        _notify(`批量删除失败：${err.message}`, 'danger');
    }
}

async function studioUploadFilesList(fileList) {
    if (!_studio.selectedPkgId || !fileList || !fileList.length) return;
    const fd = new FormData();
    fd.append('dir', _studio.currentDir || '');
    for (const f of fileList) {
        fd.append('file', f);
    }
    try {
        const res = await fetch(`/admin/api/ad-packages/${_studio.selectedPkgId}/files/upload`, {
            method: 'POST',
            credentials: 'same-origin',
            body: fd,
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.message || '上传失败');
        _notify(data.message || '上传成功', 'success');
        await studioLoadEntries(_studio.selectedPkgId, _studio.currentDir);
    } catch (err) {
        _notify(`上传失败：${err.message}`, 'danger');
    }
}

function studioHandleUploadInput(inputEl) {
    if (inputEl?.files?.length) {
        studioUploadFilesList(inputEl.files).finally(() => {
            inputEl.value = '';
        });
    }
}

// ==================== 分栏实时预览文本编辑弹窗 ====================

async function studioOpenTextEditor(relPath) {
    const modal = document.getElementById('studioTextModal');
    const nameInput = document.getElementById('studioTextFilename');
    const contentInput = document.getElementById('studioTextContent');
    const titleEl = document.getElementById('studioTextModalTitle');
    if (!modal || !nameInput || !contentInput) return;

    if (relPath) {
        const base = relPath.split('/').pop();
        titleEl.innerHTML = `<i class="fas fa-file-pen text-indigo-600"></i><span>编辑文件：${_esc(relPath)}</span>`;
        nameInput.value = base;
        nameInput.dataset.editingRelPath = relPath;
        nameInput.readOnly = true;
        contentInput.value = '正在加载...';
        studioUpdateTextLivePreview();
        modal.style.display = 'flex';
        try {
            const res = await fetch(`/admin/api/ad-packages/${_studio.selectedPkgId}/files/${_encodeRelPath(relPath)}?format=json`, {
                credentials: 'same-origin',
            });
            const data = await res.json();
            if (!res.ok || !data.success) throw new Error(data.message || '读取失败');
            contentInput.value = data.content || '';
            studioUpdateTextLivePreview();
        } catch (err) {
            contentInput.value = '';
            _notify(`读取文本失败：${err.message}`, 'danger');
        }
    } else {
        titleEl.innerHTML = '<i class="fas fa-file-circle-plus text-indigo-600"></i><span>在当前目录新建说明文本</span>';
        nameInput.value = '00-资源说明与补链指南.txt';
        delete nameInput.dataset.editingRelPath;
        nameInput.readOnly = false;
        contentInput.value = '感谢转存本资源！\n\n如遇链接失效、缺集补链或查找更多资源，请直接在浏览器访问 {site_name}：\n{site_url}\n';
        studioUpdateTextLivePreview();
        modal.style.display = 'flex';
    }
}

function studioCloseTextModal() {
    const modal = document.getElementById('studioTextModal');
    if (modal) modal.style.display = 'none';
}

function studioInsertPlaceholder(token) {
    const ta = document.getElementById('studioTextContent');
    if (!ta) return;
    const start = ta.selectionStart ?? ta.value.length;
    const end = ta.selectionEnd ?? ta.value.length;
    ta.value = ta.value.slice(0, start) + token + ta.value.slice(end);
    ta.focus();
    ta.selectionStart = ta.selectionEnd = start + token.length;
    studioUpdateTextLivePreview();
}

function studioUpdateTextLivePreview() {
    const raw = document.getElementById('studioTextContent')?.value || '';
    const previewEl = document.getElementById('studioTextLivePreview');
    const badgeEl = document.getElementById('studioTextRiskBadge');
    const rendered = raw
        .replaceAll('{site_name}', _studio.siteContext?.site_name || 'AY云盘搜')
        .replaceAll('{site_url}', _studio.siteContext?.site_url || 'https://pan.aykeji.work');
    if (previewEl) previewEl.textContent = rendered;

    if (badgeEl) {
        const lower = raw.toLowerCase();
        const hits = _RISK_WORDS.filter(w => lower.includes(w));
        if (hits.length) {
            badgeEl.className = 'text-[11px] text-amber-600 font-semibold';
            badgeEl.textContent = `风险提示：含敏感词 [${hits.join(', ')}]`;
        } else {
            badgeEl.className = 'text-[11px] text-emerald-600 font-medium';
            badgeEl.textContent = '自检安全：未发现平台高风控词';
        }
    }
}

async function studioSaveTextFromModal() {
    const nameInput = document.getElementById('studioTextFilename');
    const content = document.getElementById('studioTextContent')?.value || '';
    const targetName = nameInput?.dataset.editingRelPath || (nameInput?.value || '').trim();
    if (!targetName) {
        _notify('请输入有效文件名（.txt 或 .md）', 'warning');
        return;
    }
    try {
        const res = await fetch(`/admin/api/ad-packages/${_studio.selectedPkgId}/files/text`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify({
                filename: targetName,
                dir: nameInput?.dataset.editingRelPath ? '' : _studio.currentDir,
                content,
            }),
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.message || '保存失败');
        studioCloseTextModal();
        _notify('说明文本已保存', 'success');
        await studioLoadEntries(_studio.selectedPkgId, _studio.currentDir);
    } catch (err) {
        _notify(`保存失败：${err.message}`, 'danger');
    }
}

function studioPreviewImage(url, title) {
    const modal = document.getElementById('studioImgModal');
    const imgEl = document.getElementById('studioImgPreviewEl');
    const vidEl = document.getElementById('studioVideoPreviewEl');
    const titleEl = document.getElementById('studioImgModalTitle');
    if (!modal || !imgEl) return;
    if (titleEl) titleEl.textContent = title || '图片预览';
    if (vidEl) {
        vidEl.pause();
        vidEl.removeAttribute('src');
        vidEl.classList.add('hidden');
    }
    imgEl.classList.remove('hidden');
    imgEl.src = `${url}?t=${Date.now()}`;
    modal.style.display = 'flex';
}

function studioPreviewVideo(url, title) {
    const modal = document.getElementById('studioImgModal');
    const imgEl = document.getElementById('studioImgPreviewEl');
    const vidEl = document.getElementById('studioVideoPreviewEl');
    const titleEl = document.getElementById('studioImgModalTitle');
    if (!modal || !vidEl) return;
    if (titleEl) titleEl.textContent = title || '视频预览';
    if (imgEl) {
        imgEl.classList.add('hidden');
        imgEl.removeAttribute('src');
    }
    vidEl.classList.remove('hidden');
    vidEl.src = `${url}?t=${Date.now()}`;
    modal.style.display = 'flex';
}

function studioCloseImgModal() {
    const modal = document.getElementById('studioImgModal');
    const vidEl = document.getElementById('studioVideoPreviewEl');
    if (vidEl) {
        vidEl.pause();
        vidEl.removeAttribute('src');
    }
    if (modal) modal.style.display = 'none';
}

// ==================== 发布、历史回滚与测活 ====================

async function studioPublishCurrent(clouds, btnEl) {
    if (!_studio.selectedPkgId) return;
    const enableInjection = Boolean(document.getElementById('studioEnableInjectionOnPublish')?.checked);
    const orig = btnEl ? btnEl.innerHTML : '';
    if (btnEl) {
        btnEl.disabled = true;
        btnEl.innerHTML = '<i class="fas fa-spinner fa-spin mr-1"></i> 发布中...';
    }
    try {
        const res = await fetch(`/admin/api/ad-packages/${_studio.selectedPkgId}/publish`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify({
                clouds,
                auto_apply: true,
                enable_injection: enableInjection,
            }),
        });
        const data = await res.json();
        const msg = (data.results || [])
            .map(r => `[${r.cloud_name}] ${r.success ? '发布成功' : r.message}`)
            .join('；');
        _notify(msg || data.message || '发布完成', data.success ? (data.all_success ? 'success' : 'warning') : 'danger');
        await studioLoadOverview(_studio.selectedPkgId, _studio.currentDir);
    } catch (err) {
        _notify(`发布异常：${err.message}`, 'danger');
    } finally {
        if (btnEl) {
            btnEl.disabled = false;
            btnEl.innerHTML = orig;
        }
    }
}

function renderPublicationsTable() {
    const box = document.getElementById('studioPublicationsBox');
    if (!box) return;
    const pubs = _studio.publications || [];
    if (!pubs.length) {
        box.innerHTML = '<div class="text-xs text-slate-400 text-center py-4">暂无发布记录</div>';
        return;
    }

    box.innerHTML = `
        <div class="overflow-x-auto rounded-xl border border-slate-200/80">
            <table class="w-full text-left text-xs">
                <thead class="bg-slate-50 text-slate-500 border-b border-slate-200/80">
                    <tr>
                        <th class="px-3 py-2 font-semibold">时间</th>
                        <th class="px-3 py-2 font-semibold">来源 / 网盘</th>
                        <th class="px-3 py-2 font-semibold">云端路径与永久分享链接</th>
                        <th class="px-3 py-2 font-semibold">状态</th>
                        <th class="px-3 py-2 font-semibold text-right">操作</th>
                    </tr>
                </thead>
                <tbody class="divide-y divide-slate-100 bg-white">
                    ${pubs.slice(0, 12).map(pub => {
                        const ok = pub.status === 'success';
                        const badge = ok
                            ? '<span class="px-1.5 py-0.5 rounded bg-emerald-50 text-emerald-700 border border-emerald-200 text-[10px] font-semibold">成功</span>'
                            : `<span class="px-1.5 py-0.5 rounded bg-rose-50 text-rose-700 border border-rose-200 text-[10px] font-semibold" title="${_esc(pub.error_message)}">失败</span>`;
                        const body = ok && pub.share_url
                            ? `<div class="font-mono text-[11px] text-indigo-600 truncate max-w-[340px]" title="${_esc(pub.share_url)}">${_esc(pub.share_url)}</div>
                               <div class="text-[10px] text-slate-400">${_esc(pub.remote_dir)} · ${(pub.file_names || []).length} 项</div>`
                            : `<div class="text-[11px] text-rose-600 truncate max-w-[340px]" title="${_esc(pub.error_message)}">${_esc(pub.error_message || '发布失败')}</div>`;
                        return `
                            <tr>
                                <td class="px-3 py-2 text-slate-400 whitespace-nowrap">${_esc((pub.created_at || '').substring(5, 16))}</td>
                                <td class="px-3 py-2 whitespace-nowrap">
                                    <div class="font-semibold text-slate-800">${_esc(pub.cloud_name)} <span class="text-slate-400 font-normal">(${_esc(pub.account_name || '-')})</span></div>
                                    <div class="text-[10px] text-slate-400">${_esc(pub.package_name)}</div>
                                </td>
                                <td class="px-3 py-2">${body}</td>
                                <td class="px-3 py-2 whitespace-nowrap">${badge}</td>
                                <td class="px-3 py-2 text-right whitespace-nowrap">
                                    ${ok && pub.share_url ? `<button type="button" class="btn btn-outline-secondary btn-xs px-2 py-0.5 text-[11px]" onclick="studioApplyPublication(${pub.id})">应用此链接</button>` : '<span class="text-slate-300">-</span>'}
                                </td>
                            </tr>
                        `;
                    }).join('')}
                </tbody>
            </table>
        </div>
    `;
}

async function studioApplyPublication(pubId) {
    try {
        const res = await fetch(`/admin/api/ad-packages/publications/${pubId}/apply`, {
            method: 'POST',
            credentials: 'same-origin',
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.message || '回滚失败');
        _notify(data.message || '已应用历史链接', 'success');
        await studioLoadOverview(_studio.selectedPkgId, _studio.currentDir);
    } catch (err) {
        _notify(`操作失败：${err.message}`, 'danger');
    }
}

async function studioCheckAdLinksHealth(btnEl) {
    const orig = btnEl ? btnEl.innerHTML : '';
    if (btnEl) {
        btnEl.disabled = true;
        btnEl.innerHTML = '<i class="fas fa-spinner fa-spin mr-1"></i> 测活中...';
    }
    try {
        const res = await fetch('/admin/api/ad-packages/health-check', {
            method: 'POST',
            credentials: 'same-origin',
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.message || '测活失败');
        _studio.healthResults = {};
        (data.results || []).forEach(r => { _studio.healthResults[r.disk_key] = r; });
        renderSmallAccountsSidebar();
        if (!data.checked_count) {
            _notify('当前尚未配置任何引流源分享链接', 'info');
        } else if (data.bad_count > 0) {
            _notify(`测活完成：${data.healthy_count}/${data.checked_count} 有效，${data.bad_count} 个已失效，请重新一键发布！`, 'warning');
        } else {
            _notify(`测活完成：全部 ${data.healthy_count}/${data.checked_count} 个引流链接有效`, 'success');
        }
    } catch (err) {
        _notify(`测活异常：${err.message}`, 'danger');
    } finally {
        if (btnEl) {
            btnEl.disabled = false;
            btnEl.innerHTML = orig;
        }
    }
}

// ==================== TAB 2: 云端引流小号实时目录浏览 ====================

function renderCloudAccountSelect() {
    const sel = document.getElementById('cloudBrowserAccountSelect');
    if (!sel) return;
    const accs = _studio.cloudBrowserAccounts || [];
    if (!accs.length) {
        sel.innerHTML = '<option value="">暂无百度/迅雷账号，请先去「网盘账号」添加</option>';
        _studio.cloudAccountId = null;
        return;
    }

    const prevId = _studio.cloudAccountId;
    sel.innerHTML = accs.map(a => {
        const roleTag = a.account_role === 'ad_source' ? '[引流小号]' : '[常规主号]';
        const stateTag = a.is_active ? (a.is_valid ? '' : ' - 凭据异常') : ' - 已停用';
        return `<option value="${a.id}">${_esc(roleTag)} ${_esc(a.cloud_name)} · ${_esc(a.account_name)}${_esc(stateTag)}</option>`;
    }).join('');

    if (prevId && accs.some(a => a.id === prevId)) {
        sel.value = String(prevId);
    } else {
        _studio.cloudAccountId = accs[0].id;
        _studio.cloudDiskKey = accs[0].disk_key;
        sel.value = String(accs[0].id);
    }
}

function openCloudBrowserForAccount(accountId) {
    _studio.cloudAccountId = accountId;
    const acc = _studio.cloudBrowserAccounts.find(a => a.id === accountId);
    _studio.cloudDiskKey = acc ? acc.disk_key : '';
    _studio.cloudDir = _studio.cloudDiskKey === 'baidu' ? '/' : '';
    _studio.cloudHistory = [{ name: '网盘根目录', dir: _studio.cloudDir }];
    _studio.cloudItems = [];
    switchStudioMode('cloud');
    cloudBrowserLoadDir(_studio.cloudDir, false);
}

function cloudBrowserOnAccountChange() {
    const sel = document.getElementById('cloudBrowserAccountSelect');
    const accId = parseInt(sel?.value || '0', 10);
    if (!accId) return;
    _studio.cloudAccountId = accId;
    const acc = _studio.cloudBrowserAccounts.find(a => a.id === accId);
    _studio.cloudDiskKey = acc ? acc.disk_key : '';
    _studio.cloudDir = _studio.cloudDiskKey === 'baidu' ? '/' : '';
    _studio.cloudHistory = [{ name: '网盘根目录', dir: _studio.cloudDir }];
    cloudBrowserLoadDir(_studio.cloudDir, false);
}

function cloudBrowserReload() {
    if (!_studio.cloudAccountId) return;
    cloudBrowserLoadDir(_studio.cloudDir, false);
}

async function cloudBrowserLoadDir(dirVal, pushHistoryName = null) {
    if (!_studio.cloudAccountId) return;
    const canvas = document.getElementById('cloudBrowserCanvas');
    if (canvas) {
        canvas.innerHTML = '<div class="p-10 text-center text-xs text-slate-400"><i class="fas fa-spinner fa-spin mr-1.5"></i>正在连接云端拉取实时目录...</div>';
    }
    _studio.cloudSelectedIds.clear();
    updateCloudSelectionBar();

    try {
        const res = await fetch(
            `/admin/api/ad-cloud/accounts/${_studio.cloudAccountId}/list?dir=${encodeURIComponent(dirVal || '')}`,
            { credentials: 'same-origin' }
        );
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.message || `HTTP ${res.status}`);

        _studio.cloudDiskKey = data.account?.disk_key || _studio.cloudDiskKey;
        _studio.cloudDir = data.dir || '';
        _studio.cloudItems = data.items || [];

        if (pushHistoryName) {
            _studio.cloudHistory.push({ name: pushHistoryName, dir: _studio.cloudDir });
        } else if (!_studio.cloudHistory.length) {
            _studio.cloudHistory = [{ name: '网盘根目录', dir: _studio.cloudDiskKey === 'baidu' ? '/' : '' }];
        }

        renderCloudBreadcrumbs();
        renderCloudBrowserTable();
    } catch (err) {
        if (canvas) {
            canvas.innerHTML = `<div class="p-6 text-center text-xs text-rose-600 bg-rose-50 rounded-xl border border-rose-200"><i class="fas fa-circle-exclamation mr-1.5"></i>${_esc(err.message)}</div>`;
        }
    }
}

function renderCloudBreadcrumbs() {
    const bc = document.getElementById('cloudBrowserBreadcrumbs');
    if (!bc) return;
    if (_studio.cloudDiskKey === 'baidu') {
        const norm = (_studio.cloudDir || '/').replace(/\/+$/, '') || '/';
        const parts = norm === '/' ? [] : norm.slice(1).split('/');
        const crumbs = [{ name: '百度根目录 (/)', dir: '/' }];
        let acc = '';
        parts.forEach(seg => {
            acc += '/' + seg;
            crumbs.push({ name: seg, dir: acc });
        });
        bc.innerHTML = crumbs.map((c, idx) => {
            const sep = idx > 0 ? '<i class="fas fa-chevron-right text-[9px] text-slate-300 mx-1"></i>' : '';
            if (idx === crumbs.length - 1) return `${sep}<span class="font-bold text-slate-800">${_esc(c.name)}</span>`;
            return `${sep}<button type="button" onclick="cloudBrowserLoadDir(${_jsArg(c.dir)}, null)" class="text-sky-600 hover:underline font-medium cursor-pointer">${_esc(c.name)}</button>`;
        }).join('');
    } else {
        bc.innerHTML = _studio.cloudHistory.map((c, idx) => {
            const sep = idx > 0 ? '<i class="fas fa-chevron-right text-[9px] text-slate-300 mx-1"></i>' : '';
            if (idx === _studio.cloudHistory.length - 1) return `${sep}<span class="font-bold text-slate-800">${_esc(c.name)}</span>`;
            return `${sep}<button type="button" onclick="cloudBrowserJumpHistory(${idx})" class="text-sky-600 hover:underline font-medium cursor-pointer">${_esc(c.name)}</button>`;
        }).join('');
    }
}

function cloudBrowserJumpHistory(index) {
    if (index < 0 || index >= _studio.cloudHistory.length) return;
    _studio.cloudHistory = _studio.cloudHistory.slice(0, index + 1);
    const target = _studio.cloudHistory[index];
    cloudBrowserLoadDir(target.dir, null);
}

function updateCloudSelectionBar() {
    const count = _studio.cloudSelectedIds.size;
    const countEl = document.getElementById('cloudSelectedCount');
    if (countEl) countEl.textContent = String(count);
    document.getElementById('cloudBrowserDeleteSelectedBtn')?.classList.toggle('hidden', count === 0);
}

function cloudToggleSelect(id, checked) {
    if (checked) _studio.cloudSelectedIds.add(id);
    else _studio.cloudSelectedIds.delete(id);
    updateCloudSelectionBar();
}

function renderCloudBrowserTable() {
    const canvas = document.getElementById('cloudBrowserCanvas');
    if (!canvas) return;
    const items = _studio.cloudItems || [];
    if (!items.length) {
        canvas.innerHTML = '<div class="p-10 text-center text-xs text-slate-400 border border-dashed border-slate-200 rounded-xl">该云端目录为空，可点击上方「云端新建目录」或「上传到此目录」</div>';
        return;
    }

    canvas.innerHTML = `
        <div class="overflow-x-auto rounded-xl border border-slate-200/80">
            <table class="w-full text-left text-xs">
                <thead class="bg-slate-50 text-slate-500 border-b border-slate-200/80">
                    <tr>
                        <th class="w-9 px-3 py-2.5 text-center">选</th>
                        <th class="px-3 py-2.5 font-semibold">云端文件 / 文件夹</th>
                        <th class="px-3 py-2.5 font-semibold w-24">大小</th>
                        <th class="px-3 py-2.5 font-semibold w-36">修改时间</th>
                        <th class="px-3 py-2.5 font-semibold text-right w-44">快捷操作</th>
                    </tr>
                </thead>
                <tbody class="divide-y divide-slate-100 bg-white">
                    ${items.map(it => {
                        const checked = _studio.cloudSelectedIds.has(it.id);
                        const icon = it.is_dir
                            ? '<i class="fas fa-folder text-amber-400 text-sm"></i>'
                            : '<i class="fas fa-file text-sky-500 text-sm"></i>';
                        const openDirAttr = it.is_dir
                            ? `onclick="cloudBrowserLoadDir(${_jsArg(it.path)}, ${_jsArg(it.name)})"`
                            : '';
                        return `
                            <tr class="${checked ? 'bg-sky-50/40' : 'hover:bg-slate-50/70'}">
                                <td class="px-3 py-2.5 text-center">
                                    <input type="checkbox" ${checked ? 'checked' : ''} onchange="cloudToggleSelect(${_jsArg(it.id)}, this.checked)" class="rounded border-slate-300 text-indigo-600 cursor-pointer">
                                </td>
                                <td class="px-3 py-2.5">
                                    <div class="flex items-center gap-2.5 ${it.is_dir ? 'cursor-pointer group' : ''}" ${openDirAttr}>
                                        ${icon}
                                        <span class="font-semibold text-slate-800 ${it.is_dir ? 'group-hover:text-sky-600' : ''}">${_esc(it.name)}</span>
                                    </div>
                                </td>
                                <td class="px-3 py-2.5 text-slate-500 whitespace-nowrap">${it.is_dir ? '文件夹' : _fmtSize(it.size_bytes)}</td>
                                <td class="px-3 py-2.5 text-slate-400 whitespace-nowrap">${_esc(it.updated_at || '-')}</td>
                                <td class="px-3 py-2.5 text-right whitespace-nowrap">
                                    <button type="button" class="btn btn-outline-primary btn-xs px-2 py-0.5 text-[11px]"
                                        onclick="cloudBrowserQuickShareSingle(${_jsArg(it.id)}, ${_jsArg(it.name)}, this)">
                                        <i class="fas fa-share-nodes mr-1"></i>设为引流链接
                                    </button>
                                </td>
                            </tr>
                        `;
                    }).join('')}
                </tbody>
            </table>
        </div>
    `;
}

async function cloudBrowserMkdir() {
    if (!_studio.cloudAccountId) return;
    const name = prompt('请输入要在云端新建的文件夹名称：');
    if (!name || !name.trim()) return;
    try {
        const res = await fetch(`/admin/api/ad-cloud/accounts/${_studio.cloudAccountId}/mkdir`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify({ parent_dir: _studio.cloudDir, folder_name: name.trim() }),
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.message || '新建失败');
        _notify(data.message || '云端文件夹已创建', 'success');
        await cloudBrowserLoadDir(_studio.cloudDir, null);
    } catch (err) {
        _notify(`云端新建目录失败：${err.message}`, 'danger');
    }
}

async function cloudBrowserUploadFiles(inputEl) {
    if (!_studio.cloudAccountId || !inputEl?.files?.length) return;
    const fd = new FormData();
    fd.append('dir', _studio.cloudDir || '');
    for (const f of inputEl.files) {
        fd.append('file', f);
    }
    try {
        _notify('正在上传到云端小号，请稍候...', 'info');
        const res = await fetch(`/admin/api/ad-cloud/accounts/${_studio.cloudAccountId}/upload`, {
            method: 'POST',
            credentials: 'same-origin',
            body: fd,
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.message || '上传失败');
        _notify(data.message || '云端上传成功', 'success');
        await cloudBrowserLoadDir(_studio.cloudDir, null);
    } catch (err) {
        _notify(`云端上传失败：${err.message}`, 'danger');
    } finally {
        inputEl.value = '';
    }
}

async function _cloudShareIds(fileIds, fileNames, btnEl) {
    const enableInjection = Boolean(document.getElementById('cloudShareEnableInjectionCheck')?.checked);
    const orig = btnEl ? btnEl.innerHTML : '';
    if (btnEl) {
        btnEl.disabled = true;
        btnEl.innerHTML = '<i class="fas fa-spinner fa-spin mr-1"></i> 生成中...';
    }
    try {
        const res = await fetch(`/admin/api/ad-cloud/accounts/${_studio.cloudAccountId}/share`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify({
                file_ids: fileIds,
                file_names: fileNames,
                remote_dir: _studio.cloudDir,
                auto_apply: true,
                enable_injection: enableInjection,
            }),
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.message || '创建永久分享失败');
        _notify(`${data.message}：${data.share_url}`, 'success');
        await studioLoadOverview(_studio.selectedPkgId, _studio.currentDir);
    } catch (err) {
        _notify(`生成分享失败：${err.message}`, 'danger');
    } finally {
        if (btnEl) {
            btnEl.disabled = false;
            btnEl.innerHTML = orig;
        }
    }
}

function cloudBrowserQuickShareSingle(id, name, btnEl) {
    _cloudShareIds([id], [name], btnEl);
}

function cloudBrowserShareSelected(btnEl) {
    const ids = Array.from(_studio.cloudSelectedIds);
    if (!ids.length) {
        _notify('请先在下方列表勾选一个或多个文件/文件夹', 'warning');
        return;
    }
    const names = ids.map(id => (_studio.cloudItems.find(it => it.id === id) || {}).name || id);
    _cloudShareIds(ids, names, btnEl);
}

async function cloudBrowserDeleteSelected(btnEl) {
    const ids = Array.from(_studio.cloudSelectedIds);
    if (!ids.length) return;
    if (!confirm(`确定从云端物理删除选中的 ${ids.length} 项吗？`)) return;

    const targets = ids.map(id => {
        const item = _studio.cloudItems.find(it => it.id === id);
        return _studio.cloudDiskKey === 'baidu' ? (item?.path || id) : id;
    });

    const orig = btnEl ? btnEl.innerHTML : '';
    if (btnEl) {
        btnEl.disabled = true;
        btnEl.innerHTML = '<i class="fas fa-spinner fa-spin mr-1"></i> 删除中...';
    }
    try {
        const res = await fetch(`/admin/api/ad-cloud/accounts/${_studio.cloudAccountId}/delete`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify({ targets }),
        });
        const data = await res.json();
        if (!res.ok || !data.success) throw new Error(data.message || '删除失败');
        _notify(data.message || '云端删除成功', 'success');
        await cloudBrowserLoadDir(_studio.cloudDir, null);
    } catch (err) {
        _notify(`云端删除失败：${err.message}`, 'danger');
    } finally {
        if (btnEl) {
            btnEl.disabled = false;
            btnEl.innerHTML = orig;
        }
    }
}

// ==================== 拖拽上传事件绑定 ====================

function bindStudioDragAndDrop() {
    const zone = document.getElementById('studioDropZone');
    const hint = document.getElementById('studioDragHint');
    if (!zone) return;

    let dragDepth = 0;
    ['dragenter', 'dragover'].forEach(evtName => {
        zone.addEventListener(evtName, e => {
            e.preventDefault();
            e.stopPropagation();
            if (evtName === 'dragenter') dragDepth += 1;
            zone.classList.add('is-dragover');
            if (hint) hint.classList.remove('hidden');
        });
    });

    ['dragleave', 'drop'].forEach(evtName => {
        zone.addEventListener(evtName, e => {
            e.preventDefault();
            e.stopPropagation();
            if (evtName === 'dragleave') {
                dragDepth = Math.max(0, dragDepth - 1);
                if (dragDepth > 0) return;
            } else {
                dragDepth = 0;
            }
            zone.classList.remove('is-dragover');
            if (hint) hint.classList.add('hidden');
            if (evtName === 'drop' && e.dataTransfer?.files?.length) {
                studioUploadFilesList(e.dataTransfer.files);
            }
        });
    });
}

document.addEventListener('DOMContentLoaded', () => {
    bindStudioDragAndDrop();
    studioLoadOverview();
});
