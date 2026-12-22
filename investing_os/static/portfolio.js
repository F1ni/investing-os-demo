"use strict";

(() => {
  /* ------------------------------------------------------------------
     Theme management (Light-first Daylight Clarity + Dark mode toggle)
     ------------------------------------------------------------------ */
  const THEME_KEY = "ios-theme";
  const root = document.documentElement;
  const themeBtn = document.getElementById("theme-toggle");

  function applyTheme(mode) {
    const dark = mode === "dark";
    root.dataset.theme = dark ? "dark" : "light";
    if (themeBtn) {
      themeBtn.textContent = dark ? "☀ Light" : "☾ Dark";
      themeBtn.setAttribute("aria-pressed", String(dark));
      themeBtn.setAttribute("aria-label", dark ? "Switch to light theme" : "Switch to dark theme");
    }
  }

  let savedTheme = "light";
  try {
    const stored = window.localStorage.getItem(THEME_KEY);
    if (stored === "dark" || stored === "light") savedTheme = stored;
  } catch {
    /* ignore storage unavailability */
  }
  applyTheme(savedTheme);

  if (themeBtn) {
    themeBtn.addEventListener("click", () => {
      const next = root.dataset.theme === "dark" ? "light" : "dark";
      applyTheme(next);
      try {
        window.localStorage.setItem(THEME_KEY, next);
      } catch {
        /* ignore storage unavailability */
      }
      window.dispatchEvent(new CustomEvent("ios-theme-change", { detail: { theme: next } }));
    });
  }

  /* ------------------------------------------------------------------
     Mobile navigation drawer toggle
     ------------------------------------------------------------------ */
  const navToggle = document.getElementById("nav-toggle");
  const primaryNav = document.getElementById("primary-nav");
  if (navToggle && primaryNav) {
    navToggle.addEventListener("click", () => {
      const open = primaryNav.classList.toggle("is-open");
      navToggle.setAttribute("aria-expanded", String(open));
      navToggle.textContent = open ? "Close" : "Menu";
    });
  }

  /* ------------------------------------------------------------------
     Accessible client-side card tabs (e.g. Today's movers / Activity)
     ------------------------------------------------------------------ */
  for (const group of document.querySelectorAll("[data-tab-group]")) {
    const name = group.dataset.tabGroup;
    const buttons = [...group.querySelectorAll("[data-tab-target]")];
    const container = group.closest("section") || document;
    const panels = [...container.querySelectorAll(`[data-tab-panel][data-tab-owner="${name}"]`)];
    const heading = container.querySelector("[data-tab-heading]");

    for (const button of buttons) {
      button.addEventListener("click", () => {
        const target = button.dataset.tabTarget;
        for (const item of buttons) {
          const active = item === button;
          item.setAttribute("aria-selected", String(active));
          item.classList.toggle("is-active", active);
        }
        for (const panel of panels) {
          panel.hidden = panel.dataset.tabPanel !== target;
        }
        if (heading && button.dataset.tabTitle) {
          heading.textContent = button.dataset.tabTitle;
        }
      });
    }
  }

  /* ------------------------------------------------------------------
     Auto-submit portfolio selector dropdown when changed
     ------------------------------------------------------------------ */
  for (const select of document.querySelectorAll("select.auto-submit-select")) {
    select.addEventListener("change", () => {
      const form = select.closest("form");
      if (form) form.submit();
    });
  }
})();

/* --------------------------------------------------------------------
   Refresh poller (private mode)
   -------------------------------------------------------------------- */
const refreshStatus = document.getElementById("refresh-status");
if (refreshStatus) {
  const generation = Number(refreshStatus.dataset.generation);
  const revision = JSON.stringify(JSON.parse(refreshStatus.dataset.revision));
  const settings = refreshStatus.dataset.page === "settings";
  let editingSettings = false;
  if (settings) {
    for (const form of document.querySelectorAll(".account-form")) {
      form.addEventListener("input", () => { editingSettings = true; });
      form.addEventListener("change", () => { editingSettings = true; });
    }
  }

  async function checkRefresh() {
    try {
      const response = await fetch("/refresh/status", { cache: "no-store" });
      if (!response.ok) throw new Error("Refresh status unavailable");
      const job = await response.json();
      if (job.generation !== generation || job.state !== "running") {
        if (editingSettings) {
          refreshStatus.textContent = "The refresh status changed. Save your edits or reload this page to see the result.";
        } else {
          window.location.reload();
        }
      } else if (!editingSettings && JSON.stringify(job.revision) !== revision) {
        window.location.reload();
      } else {
        window.setTimeout(checkRefresh, 1200);
      }
    } catch {
      refreshStatus.textContent = "Refresh status is unavailable. Reload this page to check again.";
    }
  }

  window.setTimeout(checkRefresh, 1200);
}

/* --------------------------------------------------------------------
   Fixture mode helpers & allocation donut
   -------------------------------------------------------------------- */
const filterStatus = document.querySelector(".filter-status");
if (filterStatus && filterStatus.closest("form")) {
  filterStatus.closest("form").addEventListener("submit", () => {
    filterStatus.textContent = "Loading snapshot…";
  });
  window.addEventListener("pageshow", () => {
    filterStatus.textContent = "";
  });
}

const startDate = document.getElementById("start");
const trailingRange = document.getElementById("period");
if (startDate && trailingRange) {
  startDate.addEventListener("change", () => {
    if (startDate.value) trailingRange.value = "";
  });
  trailingRange.addEventListener("change", () => {
    if (trailingRange.value) startDate.value = "";
  });
}

const chartHost = document.getElementById("allocation-chart");
if (chartHost && window.echarts) {
  const rows = Array.from(document.querySelectorAll("[data-allocation]"));
  const data = rows.map((row) => ({
    name: row.querySelector(".allocation-label").textContent,
    value: Number(row.dataset.allocation),
  }));
  const number = new Intl.NumberFormat("en-GB", { style: "currency", currency: "GBP" });
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  chartHost.hidden = false;
  const chart = window.echarts.init(chartHost, null, { renderer: "canvas" });

  function renderFixtureDonut() {
    const theme = getComputedStyle(document.documentElement);
    const muted = theme.getPropertyValue("--muted").trim();
    const chartColors = rows.map((row) =>
      getComputedStyle(row.querySelector(".allocation-key")).backgroundColor
    );
    chart.setOption({
      animation: !reducedMotion,
      color: chartColors,
      tooltip: {
        trigger: "item",
        renderMode: "richText",
        confine: true,
        backgroundColor: theme.getPropertyValue("--panel").trim(),
        borderColor: theme.getPropertyValue("--line").trim(),
        textStyle: { color: theme.getPropertyValue("--ink").trim() },
        formatter: ({ dataIndex }) => number.format(data[dataIndex].value),
      },
      graphic: [
        {
          type: "text",
          left: "center",
          top: "middle",
          silent: true,
          style: { text: "GBP", fill: muted, font: "700 13px system-ui" },
        },
      ],
      series: [
        {
          type: "pie",
          radius: ["66%", "92%"],
          padAngle: 2,
          label: { show: false },
          itemStyle: { borderColor: theme.getPropertyValue("--panel").trim(), borderWidth: 2 },
          data,
        },
      ],
    });
  }

  renderFixtureDonut();
  window.addEventListener("ios-theme-change", renderFixtureDonut);

  for (const [dataIndex, row] of rows.entries()) {
    if (data[dataIndex].value === 0) continue;
    const label = row.querySelector(".allocation-label");
    const button = document.createElement("button");
    button.className = "chart-key-button";
    button.textContent = label.textContent;
    button.type = "button";
    button.addEventListener("focus", () => {
      chart.dispatchAction({ type: "highlight", seriesIndex: 0, dataIndex });
    });
    button.addEventListener("click", () => {
      chart.dispatchAction({ type: "showTip", seriesIndex: 0, dataIndex });
    });
    button.addEventListener("blur", () => {
      chart.dispatchAction({ type: "downplay", seriesIndex: 0, dataIndex });
      chart.dispatchAction({ type: "hideTip" });
    });
    label.replaceWith(button);
  }

  new ResizeObserver(() => chart.resize()).observe(chartHost);
}

const connectorPrompt = document.getElementById("local-connector-prompt");
if (connectorPrompt) {
  const copyButton = document.getElementById("copy-connector-prompt");
  const copyStatus = document.getElementById("connector-copy-status");
  copyButton.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(connectorPrompt.value);
      copyStatus.textContent = "Prompt copied.";
    } catch {
      connectorPrompt.select();
      copyStatus.textContent = "Prompt selected. Use your copy shortcut.";
    }
  });
}
