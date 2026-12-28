(() => {
  const liveStatus = document.getElementById("live-status");
  let announceTimer = null;

  function announce(msg, debounceMs = 0) {
    if (!liveStatus) return;
    if (announceTimer) clearTimeout(announceTimer);
    announceTimer = setTimeout(() => {
      liveStatus.textContent = "";
      requestAnimationFrame(() => {
        liveStatus.textContent = msg;
      });
    }, debounceMs);
  }

  // --- 2-state color-scheme toggle (system default <-> literal opposite) ---
  const metaScheme = document.querySelector('meta[name="color-scheme"]');
  const themeBtn = document.getElementById("theme-toggle");
  const systemDark = window.matchMedia("(prefers-color-scheme: dark)");

  function getStoredScheme() {
    try {
      const val = localStorage.getItem("color-scheme");
      return val === "light" || val === "dark" ? val : null;
    } catch {
      return null;
    }
  }

  function applyScheme(stored) {
    if (metaScheme) {
      metaScheme.content = stored ?? "light dark";
    }
  }

  if (themeBtn && metaScheme) {
    themeBtn.addEventListener("click", () => {
      const currentStored = getStoredScheme();
      const osScheme = systemDark.matches ? "dark" : "light";
      const rendered = currentStored ?? osScheme;
      const target = rendered === "dark" ? "light" : "dark";
      const nextStored = target === osScheme ? null : target;
      try {
        if (nextStored === null) {
          localStorage.removeItem("color-scheme");
        } else {
          localStorage.setItem("color-scheme", nextStored);
        }
      } catch {}
      applyScheme(nextStored);
      announce(
        nextStored === null
          ? "システム設定のカラーテーマに戻しました"
          : target === "dark"
            ? "ダークテーマに切り替えました"
            : "ライトテーマに切り替えました"
      );
    });

    window.addEventListener("storage", (e) => {
      if (e.key === "color-scheme") {
        applyScheme(getStoredScheme());
      }
    });
  }

  // --- Accessible tabs (selection follows focus + hidden="until-found") ---
  const tabsRoot = document.getElementById("tui-tabs");
  if (tabsRoot) {
    const tablist = tabsRoot.querySelector('[role="tablist"]');
    const tabs = Array.from(tabsRoot.querySelectorAll('[role="tab"]'));
    const panels = Array.from(tabsRoot.querySelectorAll('[role="tabpanel"]'));

    function selectTab(targetTab, moveFocus = false) {
      const targetId = targetTab.id;
      for (const tab of tabs) {
        const isSel = tab === targetTab;
        tab.setAttribute("aria-selected", String(isSel));
        tab.toggleAttribute("focusgroupstart", isSel);
        if (!("focusGroup" in HTMLElement.prototype)) {
          tab.tabIndex = isSel ? 0 : -1;
        }
      }
      for (const panel of panels) {
        const match = panel.getAttribute("aria-labelledby") === targetId;
        if (match) {
          panel.removeAttribute("hidden");
          panel.setAttribute("tabindex", "0");
        } else {
          panel.hidden = "until-found";
          panel.removeAttribute("tabindex");
        }
      }
      targetTab.scrollIntoView({ block: "nearest", inline: "nearest" });
      if (moveFocus) {
        targetTab.focus();
      }
    }

    tabs.forEach((tab, idx) => {
      tab.addEventListener("click", () => selectTab(tab, false));
      tab.addEventListener("keydown", (e) => {
        let nextIdx = null;
        if (e.key === "ArrowRight") nextIdx = (idx + 1) % tabs.length;
        else if (e.key === "ArrowLeft") nextIdx = (idx - 1 + tabs.length) % tabs.length;
        else if (e.key === "Home") nextIdx = 0;
        else if (e.key === "End") nextIdx = tabs.length - 1;
        if (nextIdx !== null) {
          e.preventDefault();
          selectTab(tabs[nextIdx], true);
        }
      });
    });

    panels.forEach((panel) => {
      panel.addEventListener("beforematch", () => {
        const ownerId = panel.getAttribute("aria-labelledby");
        const owner = tabs.find((t) => t.id === ownerId);
        if (owner) selectTab(owner, false);
      });
    });

    // Edge-fade fallback for browsers without scroll-driven animations
    if (tablist && !CSS.supports("animation-timeline", "scroll()")) {
      const first = tablist.firstElementChild;
      const last = tablist.lastElementChild;
      if (first && last) {
        const io = new IntersectionObserver(
          (entries) => {
            for (const { target, intersectionRatio } of entries) {
              if (target === first) {
                tablist.classList.toggle("more-start", intersectionRatio < 1);
              }
              if (target === last) {
                tablist.classList.toggle("more-end", intersectionRatio < 1);
              }
            }
          },
          { root: tablist, threshold: 1, rootMargin: "1px" }
        );
        io.observe(first);
        io.observe(last);
      }
    }
  }

  // --- Mixer FADER <-> METER toggle ---
  const mixerToggle = document.getElementById("mixer-mode-toggle");
  const viewFader = document.getElementById("mixer-view-fader");
  const viewMeter = document.getElementById("mixer-view-meter");
  if (mixerToggle && viewFader && viewMeter) {
    mixerToggle.addEventListener("click", () => {
      const showMeter = viewMeter.hidden;
      viewFader.hidden = showMeter;
      viewMeter.hidden = !showMeter;
      mixerToggle.textContent = showMeter
        ? "MODE:FADER に切替（現在 METER）"
        : "MODE:METER に切替（現在 FADER）";
      announce(
        showMeter
          ? "ミキサー表示を METER（再生中実測ピーク）に切り替えました"
          : "ミキサー表示を FADER（停止中フェーダー）に切り替えました"
      );
    });
  }

  // --- Architecture diagram dialog ---
  const openArchBtn = document.getElementById("open-arch-dialog");
  const archDialog = document.getElementById("arch-dialog");
  if (openArchBtn && archDialog) {
    openArchBtn.addEventListener("click", () => {
      archDialog.showModal();
    });

    // Mandatory fallback for browsers without closedby support
    if (!("closedBy" in HTMLDialogElement.prototype)) {
      archDialog.addEventListener("click", (event) => {
        if (event.target !== archDialog) return;
        const rect = archDialog.getBoundingClientRect();
        const inside =
          rect.top <= event.clientY &&
          event.clientY <= rect.top + rect.height &&
          rect.left <= event.clientX &&
          event.clientX <= rect.left + rect.width;
        if (!inside) archDialog.close();
      });
    }
  }

  // --- Copy-to-clipboard buttons ---
  document.querySelectorAll(".copy-btn").forEach((btn) => {
    const origLabel = btn.textContent;
    btn.addEventListener("click", async () => {
      const targetId = btn.getAttribute("data-copy-target");
      const codeEl = targetId ? document.getElementById(targetId) : null;
      if (!codeEl) return;
      try {
        await navigator.clipboard.writeText(codeEl.textContent || "");
        btn.textContent = "コピー済";
        announce("コマンドをクリップボードにコピーしました");
        setTimeout(() => {
          btn.textContent = origLabel;
        }, 1600);
      } catch {
        announce("コピーに失敗しました。手動で選択してください。");
      }
    });
  });

  // --- Keybinding reference filter ---
  const keyFilter = document.getElementById("key-filter");
  const keyRows = Array.from(document.querySelectorAll("#keys-table tbody tr"));
  const chips = Array.from(document.querySelectorAll(".filter-chips .chip"));
  let activeCat = "all";

  function applyKeyFilter() {
    const q = (keyFilter?.value || "").trim().toLowerCase();
    let shown = 0;
    for (const row of keyRows) {
      const cat = row.getAttribute("data-cat") || "";
      const catOk = activeCat === "all" || cat === activeCat;
      const textOk = !q || (row.textContent || "").toLowerCase().includes(q);
      const vis = catOk && textOk;
      row.hidden = !vis;
      if (vis) shown++;
    }
    announce(`${shown} 件のショートカットを表示中`, 220);
  }

  if (keyFilter) {
    keyFilter.addEventListener("input", applyKeyFilter);
  }
  chips.forEach((chip) => {
    chip.addEventListener("click", () => {
      activeCat = chip.getAttribute("data-cat") || "all";
      chips.forEach((c) => c.setAttribute("aria-pressed", String(c === chip)));
      applyKeyFilter();
    });
  });
})();
