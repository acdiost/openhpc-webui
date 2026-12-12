/* ============================================================
   OpenHPC WebUI — Cloud Console Shell Interactive Controller
   Handles: Mega Menu + Star Pinning, Sub-Sidebar Collapse,
   Cluster & User Dropdowns, and ⌘K Command Palette.
   ============================================================ */

(function () {
    "use strict";

    const SUB_COLLAPSE_KEY = "openhpc_cloud_sub_collapsed_v1";
    const PIN_STORAGE_KEY = "openhpc_cloud_pinned_routes_v1";

    const $ = (id) => document.getElementById(id);

    function getServiceCatalog() {
        const isAdmin = Boolean(window.__USER__ && window.__USER__.isAdmin);
        const terminalEnabled = Boolean(window.__USER__ && window.__USER__.terminalEnabled);
        const items = [
            { path: "/", title: isAdmin ? "系统总览" : "个人总览", group: "工作台", desc: isAdmin ? "集群算力水位与近期作业" : "我的作业与本月核时/卡时" },
            { path: "/jobs", title: "作业管理", group: "工作台", desc: "Slurm 活动队列、监控与优先级" },
            { path: "/files", title: "文件管理", group: "工作台", desc: "目录浏览、上传与在线编辑" },
        ];
        if (terminalEnabled) {
            items.push({ path: "/terminal", title: "Web 终端", group: "工作台", desc: "内置 xterm 命令行与 AI 辅助" });
        }
        if (isAdmin) {
            items.push(
                { path: "/nodes", title: "节点管理", group: "算力与调度", desc: "计算节点列表/矩阵与批量上下线" },
                { path: "/partitions", title: "分区管理", group: "算力与调度", desc: "Slurm 分区配置与节点分配" },
                { path: "/qos", title: "QoS 管理", group: "算力与调度", desc: "并发、时长与 MaxTRES 限额" },
                { path: "/users", title: "用户管理", group: "身份与计费", desc: "系统登录身份与存储/机时配额" },
                { path: "/groups", title: "组管理", group: "身份与计费", desc: "POSIX 用户组与成员管理" },
                { path: "/accounts", title: "集群账户", group: "身份与计费", desc: "sacctmgr 课题账户与余额" },
                { path: "/slurm-users", title: "Slurm 用户管理", group: "身份与计费", desc: "用户默认账户与允许分区" },
                { path: "/cluster-users", title: "Slurm 用户关联", group: "身份与计费", desc: "Association 关联与限额" },
                { path: "/admin", title: "权限管理", group: "系统运维", desc: "管理员权限授予与撤销" },
                { path: "/settings", title: "系统设置", group: "系统运维", desc: "LDAP、Slurm 与终端公告配置" }
            );
        }
        items.push(
            { path: "/slurm-guide", title: "Slurm 操作手册", group: "使用帮助", desc: "常用命令与 sbatch 脚本示例" },
            { path: "/account", title: "个人账户设置", group: "个人设置", desc: "查看身份信息与修改密码" }
        );
        return items;
    }

    function loadPins(catalog) {
        const validPaths = new Set(catalog.map((c) => c.path));
        try {
            const raw = localStorage.getItem(PIN_STORAGE_KEY);
            if (raw) {
                const parsed = JSON.parse(raw);
                if (Array.isArray(parsed)) {
                    return parsed.filter((p) => validPaths.has(p));
                }
            }
        } catch (_) {}
        const defaults = (window.__USER__ && window.__USER__.isAdmin)
            ? ["/nodes", "/users", "/accounts"]
            : ["/slurm-guide"];
        return defaults.filter((p) => validPaths.has(p));
    }

    function savePins(pins) {
        try {
            localStorage.setItem(PIN_STORAGE_KEY, JSON.stringify(pins));
        } catch (_) {}
    }

    function initCloudConsole() {
        const shell = $("cloudShell");
        if (!shell) return;

        const catalog = getServiceCatalog();
        const catalogMap = new Map(catalog.map((item) => [item.path, item]));
        let pinnedPaths = loadPins(catalog);

        // 1. Sub-sidebar collapse state
        const setSubCollapsed = (collapsed, persist) => {
            shell.classList.toggle("is-sub-collapsed", collapsed);
            document.documentElement.classList.toggle("cc-sub-collapsed", collapsed);
            if (persist) {
                try {
                    localStorage.setItem(SUB_COLLAPSE_KEY, collapsed ? "1" : "0");
                } catch (_) {}
            }
        };

        try {
            const shouldCollapse = localStorage.getItem(SUB_COLLAPSE_KEY) === "1" && window.innerWidth > 900;
            setSubCollapsed(shouldCollapse, false);
        } catch (_) {}

        if (document.documentElement.classList.contains("cc-sub-preload")) {
            const releasePreload = () => document.documentElement.classList.remove("cc-sub-preload");
            if (typeof window.requestAnimationFrame === "function") {
                window.requestAnimationFrame(() => window.requestAnimationFrame(releasePreload));
            } else {
                releasePreload();
            }
        }

        const collapseBtn = $("ccSubCollapseBtn");
        const expandBtn = $("ccSubExpandBtn");
        if (collapseBtn) collapseBtn.addEventListener("click", () => setSubCollapsed(true, true));
        if (expandBtn) expandBtn.addEventListener("click", () => setSubCollapsed(false, true));

        // Mobile drawer toggle
        const mobileBtn = $("ccMobileMenuBtn");
        const mobileBackdrop = $("ccMobileBackdrop");
        if (mobileBtn) {
            mobileBtn.addEventListener("click", () => {
                closeMegaMenu();
                shell.classList.toggle("is-mobile-sub-open");
            });
        }
        if (mobileBackdrop) {
            mobileBackdrop.addEventListener("click", () => {
                shell.classList.remove("is-mobile-sub-open");
            });
        }

        // 2. Dropdowns (Cluster + User)
        const clusterBtn = $("ccClusterBtn");
        const clusterDrop = $("ccClusterDropdown");
        const userBtn = $("ccUserBtn");
        const userDrop = $("ccUserPopover");

        function closeDropdowns() {
            if (clusterDrop) clusterDrop.hidden = true;
            if (clusterBtn) clusterBtn.setAttribute("aria-expanded", "false");
            if (userDrop) userDrop.hidden = true;
            if (userBtn) userBtn.setAttribute("aria-expanded", "false");
        }

        if (clusterBtn && clusterDrop) {
            clusterBtn.addEventListener("click", (e) => {
                e.stopPropagation();
                closeMegaMenu();
                const open = clusterDrop.hidden;
                closeDropdowns();
                clusterDrop.hidden = !open;
                clusterBtn.setAttribute("aria-expanded", String(open));
            });
        }

        if (userBtn && userDrop) {
            userBtn.addEventListener("click", (e) => {
                e.stopPropagation();
                closeMegaMenu();
                const open = userDrop.hidden;
                closeDropdowns();
                userDrop.hidden = !open;
                userBtn.setAttribute("aria-expanded", String(open));
            });
        }

        document.addEventListener("click", (e) => {
            if (!e.target.closest(".cc-cluster-wrap") && !e.target.closest(".cc-user-wrap")) {
                closeDropdowns();
            }
        });

        // 3. Nine-Dot Mega Menu & Pinned Favorites
        const megaBtn = $("ccMegaMenuBtn");
        const megaMenu = $("ccMegaMenu");
        const megaBackdrop = $("ccMegaBackdrop");
        const megaSearch = $("ccMegaSearch");

        function syncPinnedUI() {
            document.querySelectorAll(".cc-mega-star[data-pin-path]").forEach((btn) => {
                const pinned = pinnedPaths.includes(btn.dataset.pinPath);
                btn.classList.toggle("is-pinned", pinned);
                btn.setAttribute("aria-pressed", String(pinned));
                btn.title = pinned ? "取消固定" : "固定到我的常用";
                const svg = btn.querySelector("svg");
                if (svg) svg.setAttribute("fill", pinned ? "currentColor" : "none");
            });

            const pinList = $("ccPinnedNavList");
            if (!pinList) return;
            pinList.replaceChildren();
            if (!pinnedPaths.length) {
                const empty = document.createElement("div");
                empty.className = "cc-pin-empty";
                empty.textContent = "点击左上角 ⊞ 星标固定常用页面";
                pinList.appendChild(empty);
                return;
            }
            const currentPath = window.location.pathname;
            pinnedPaths.forEach((path) => {
                const item = catalogMap.get(path);
                if (!item) return;
                const link = document.createElement("a");
                link.href = item.path;
                link.className = "nav-item" + (currentPath === item.path ? " active" : "");

                const dot = document.createElement("span");
                dot.style.cssText = "width:6px;height:6px;border-radius:50%;background:#f59e0b;flex-shrink:0;";
                const label = document.createElement("span");
                label.textContent = item.title;

                link.appendChild(dot);
                link.appendChild(label);
                pinList.appendChild(link);
            });
        }

        function openMegaMenu() {
            if (!megaMenu || !megaBackdrop) return;
            closeDropdowns();
            megaMenu.hidden = false;
            megaBackdrop.hidden = false;
            if (megaBtn) megaBtn.setAttribute("aria-expanded", "true");
            if (megaSearch) {
                megaSearch.value = "";
                filterMegaItems("");
                setTimeout(() => megaSearch.focus(), 10);
            }
        }

        function closeMegaMenu() {
            if (!megaMenu || !megaBackdrop) return;
            megaMenu.hidden = true;
            megaBackdrop.hidden = true;
            if (megaBtn) megaBtn.setAttribute("aria-expanded", "false");
        }

        function filterMegaItems(query) {
            const q = query.trim().toLowerCase();
            document.querySelectorAll(".cc-mega-item").forEach((el) => {
                const text = (el.dataset.searchText || el.textContent || "").toLowerCase();
                el.hidden = Boolean(q) && !text.includes(q);
            });
        }

        if (megaBtn) {
            megaBtn.addEventListener("click", (e) => {
                e.stopPropagation();
                if (megaMenu && megaMenu.hidden) openMegaMenu();
                else closeMegaMenu();
            });
        }
        if (megaBackdrop) megaBackdrop.addEventListener("click", closeMegaMenu);
        if (megaSearch) megaSearch.addEventListener("input", (e) => filterMegaItems(e.target.value));

        const pinManageBtn = $("ccManagePinsBtn");
        if (pinManageBtn) pinManageBtn.addEventListener("click", openMegaMenu);

        document.querySelectorAll(".cc-mega-star[data-pin-path]").forEach((btn) => {
            btn.addEventListener("click", (e) => {
                e.preventDefault();
                e.stopPropagation();
                const path = btn.dataset.pinPath;
                if (pinnedPaths.includes(path)) {
                    pinnedPaths = pinnedPaths.filter((p) => p !== path);
                } else {
                    pinnedPaths.push(path);
                }
                savePins(pinnedPaths);
                syncPinnedUI();
            });
        });

        syncPinnedUI();

        // 4. Command Palette (⌘K / Ctrl+K)
        const cmdBtn = $("ccOpenCmdBtn");
        const cmdBackdrop = $("ccCmdBackdrop");
        const cmdInput = $("ccCmdInput");
        const cmdResults = $("ccCmdResults");

        function renderCmdResults(query) {
            if (!cmdResults) return;
            const q = query.trim().toLowerCase();
            const matched = catalog.filter(
                (item) => !q || `${item.title} ${item.group} ${item.desc} ${item.path}`.toLowerCase().includes(q)
            );
            cmdResults.replaceChildren();
            if (!matched.length) {
                const empty = document.createElement("div");
                empty.style.cssText = "padding:24px;text-align:center;color:#64748b;font-size:13px;";
                empty.textContent = "未找到匹配页面";
                cmdResults.appendChild(empty);
                return;
            }
            const byGroup = new Map();
            matched.forEach((item) => {
                if (!byGroup.has(item.group)) byGroup.set(item.group, []);
                byGroup.get(item.group).push(item);
            });
            byGroup.forEach((items, groupName) => {
                const heading = document.createElement("div");
                heading.className = "cc-cmd-group-title";
                heading.textContent = groupName;
                cmdResults.appendChild(heading);

                items.forEach((item) => {
                    const link = document.createElement("a");
                    link.href = item.path;
                    link.className = "cc-cmd-item";

                    const left = document.createElement("strong");
                    left.textContent = item.title;
                    const right = document.createElement("span");
                    right.className = "cc-cmd-sub";
                    right.textContent = item.desc;

                    link.appendChild(left);
                    link.appendChild(right);
                    cmdResults.appendChild(link);
                });
            });
        }

        function openCmdPalette() {
            if (!cmdBackdrop || !cmdInput) return;
            closeMegaMenu();
            closeDropdowns();
            cmdBackdrop.hidden = false;
            cmdInput.value = "";
            renderCmdResults("");
            setTimeout(() => cmdInput.focus(), 10);
        }

        function closeCmdPalette() {
            if (!cmdBackdrop) return;
            cmdBackdrop.hidden = true;
        }

        if (cmdBtn) cmdBtn.addEventListener("click", openCmdPalette);
        if (cmdBackdrop) {
            cmdBackdrop.addEventListener("click", (e) => {
                if (e.target === cmdBackdrop) closeCmdPalette();
            });
        }
        if (cmdInput) {
            cmdInput.addEventListener("input", (e) => renderCmdResults(e.target.value));
            cmdInput.addEventListener("keydown", (e) => {
                if (e.key === "Enter") {
                    const firstLink = cmdResults && cmdResults.querySelector("a.cc-cmd-item");
                    if (firstLink) {
                        closeCmdPalette();
                        firstLink.click();
                    }
                }
            });
        }

        // 5. Global static modal backdrop click & Escape close
        const GUARDED_BACKDROP_MODALS = new Set([
            "fileDialog",
            "unsavedDialog",
            "terminalLeaveDialog",
            "terminalAutoApproveDialog",
            "terminalAIConfigDialog",
            "slurmUserModal",
            "slurmPartitionModal",
            "userReportModal",
        ]);

        function dismissStaticModal(modalEl) {
            if (!modalEl) return false;
            const closeBtn = modalEl.querySelector(".modal-close");
            if (closeBtn && !closeBtn.disabled) {
                closeBtn.click();
                return true;
            }
            modalEl.style.display = "none";
            return true;
        }

        document.addEventListener("click", (e) => {
            const target = e.target;
            if (!target || !target.classList || !target.classList.contains("modal")) return;
            if (target.getAttribute("role") === "alertdialog") return;
            if (target.id && GUARDED_BACKDROP_MODALS.has(target.id)) return;
            dismissStaticModal(target);
        });

        // Global shortcuts
        document.addEventListener("keydown", (e) => {
            if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
                e.preventDefault();
                if (cmdBackdrop && cmdBackdrop.hidden) openCmdPalette();
                else closeCmdPalette();
                return;
            }
            const tag = document.activeElement ? document.activeElement.tagName : "";
            const isEditable = /INPUT|TEXTAREA|SELECT/.test(tag) || (document.activeElement && document.activeElement.isContentEditable);
            if (e.key === "[" && !isEditable && window.innerWidth > 900) {
                setSubCollapsed(!shell.classList.contains("is-sub-collapsed"), true);
                return;
            }
            if (e.key === "Escape") {
                if (cmdBackdrop && !cmdBackdrop.hidden) {
                    closeCmdPalette();
                    return;
                }
                if (megaMenu && !megaMenu.hidden) {
                    closeMegaMenu();
                    return;
                }
                if (document.getElementById("confirmModal") && typeof window.closeConfirmModal === "function") {
                    window.closeConfirmModal();
                    return;
                }
                const dynamicBackdrops = Array.from(document.querySelectorAll(".cc-modal-backdrop"));
                if (dynamicBackdrops.length > 0) {
                    const topBackdrop = dynamicBackdrops[dynamicBackdrops.length - 1];
                    const closeBtn = topBackdrop.querySelector(".modal-close");
                    if (closeBtn && !closeBtn.disabled) closeBtn.click();
                    else if (typeof window.closeModal === "function") window.closeModal(topBackdrop.id);
                    return;
                }
                const openModals = Array.from(document.querySelectorAll(".modal")).filter((el) => {
                    if (el.getAttribute("role") === "alertdialog") return false;
                    if (el.id && GUARDED_BACKDROP_MODALS.has(el.id)) return false;
                    return window.getComputedStyle(el).display !== "none";
                });
                if (openModals.length > 0) {
                    dismissStaticModal(openModals[openModals.length - 1]);
                    return;
                }
                closeDropdowns();
            }
        });
        // 6. Progressive Enhancement for Interactive Form Controls
        //    - Password visibility toggle (eye button)
        //    - Search box clear button (×)
        //    - Live character counter for maxlength textareas
        const EYE_OPEN_SVG = '<svg fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.8" d="M2.458 12C3.732 7.943 7.523 5 12 5c4.478 0 8.268 2.943 9.542 7-1.274 4.057-5.064 7-9.542 7-4.477 0-8.268-2.943-9.542-7z"/><circle cx="12" cy="12" r="3" stroke-width="1.8"/></svg>';
        const EYE_OFF_SVG = '<svg fill="none" stroke="currentColor" viewBox="0 0 24 24" aria-hidden="true"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="1.8" d="M13.875 18.825A10.05 10.05 0 0112 19c-4.478 0-8.268-2.943-9.543-7a9.97 9.97 0 012.228-3.592M6.228 6.228A9.956 9.956 0 0112 5c4.478 0 8.268 2.943 9.543 7a10.025 10.025 0 01-4.132 5.411M6.228 6.228L3 3m3.228 3.228l3.65 3.65m7.894 7.894L21 21m-3.228-3.228l-3.65-3.65m0 0a3 3 0 10-4.243-4.243m4.242 4.242L9.88 9.88"/></svg>';

        function enhanceInteractiveControls(root) {
            const scope = root || document;

            // (a) Search box clear buttons
            scope.querySelectorAll(".cc-search-box").forEach((box) => {
                if (box.dataset.ccClearEnhanced) return;
                const input = box.querySelector("input");
                if (!input) return;
                box.dataset.ccClearEnhanced = "1";
                const clearBtn = document.createElement("button");
                clearBtn.type = "button";
                clearBtn.className = "cc-search-clear";
                clearBtn.setAttribute("aria-label", "清空搜索");
                clearBtn.textContent = "×";
                const syncClear = () => clearBtn.classList.toggle("is-visible", Boolean(input.value));
                clearBtn.addEventListener("click", () => {
                    input.value = "";
                    syncClear();
                    input.dispatchEvent(new Event("input", { bubbles: true }));
                    input.focus();
                });
                input.addEventListener("input", syncClear);
                input.addEventListener("focus", syncClear);
                box.appendChild(clearBtn);
                syncClear();
            });

            // (b) Password visibility toggles
            scope.querySelectorAll('input[type="password"]').forEach((input) => {
                if (input.dataset.ccPwdEnhanced || input.closest(".cc-password-wrap")) return;
                if (!input.parentNode) return;
                input.dataset.ccPwdEnhanced = "1";
                const wrap = document.createElement("div");
                wrap.className = "cc-password-wrap";
                input.parentNode.insertBefore(wrap, input);
                wrap.appendChild(input);

                const toggle = document.createElement("button");
                toggle.type = "button";
                toggle.className = "cc-password-toggle";
                toggle.setAttribute("aria-label", "显示密码");
                toggle.setAttribute("aria-pressed", "false");
                toggle.innerHTML = EYE_OPEN_SVG;
                toggle.addEventListener("click", () => {
                    const reveal = input.type === "password";
                    input.type = reveal ? "text" : "password";
                    toggle.setAttribute("aria-label", reveal ? "隐藏密码" : "显示密码");
                    toggle.setAttribute("aria-pressed", String(reveal));
                    toggle.innerHTML = reveal ? EYE_OFF_SVG : EYE_OPEN_SVG;
                    input.focus();
                });
                wrap.appendChild(toggle);
            });

            // (c) Live char counter for maxlength textareas (skip custom-counter & code editors)
            scope.querySelectorAll("textarea[maxlength]").forEach((textarea) => {
                if (textarea.dataset.ccCounterEnhanced) return;
                if (textarea.classList.contains("file-editor") || textarea.id === "terminal_announcement_message") return;
                const max = parseInt(textarea.getAttribute("maxlength"), 10);
                if (!Number.isFinite(max) || max <= 0) return;
                textarea.dataset.ccCounterEnhanced = "1";
                const counter = document.createElement("div");
                counter.className = "cc-textarea-counter";
                const syncCount = () => {
                    const len = (textarea.value || "").length;
                    counter.textContent = `${len} / ${max}`;
                    counter.classList.toggle("is-warn", len >= max * 0.85 && len < max);
                    counter.classList.toggle("is-limit", len >= max);
                };
                textarea.addEventListener("input", syncCount);
                textarea.addEventListener("change", syncCount);
                textarea.addEventListener("focus", syncCount);
                const form = textarea.closest("form");
                if (form) form.addEventListener("reset", () => setTimeout(syncCount, 0));
                textarea.insertAdjacentElement("afterend", counter);
                syncCount();
            });
        }

        enhanceInteractiveControls(document);
    }

    document.addEventListener("DOMContentLoaded", initCloudConsole);
})();
