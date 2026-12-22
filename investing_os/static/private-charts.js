"use strict";

(() => {
  if (!window.echarts) return;

  const instances = [];

  function readTokens() {
    const cs = getComputedStyle(document.documentElement);
    const get = (name) => cs.getPropertyValue(`--${name}`).trim();
    const isDark = document.documentElement.dataset.theme === "dark";
    return {
      isDark,
      palette: Array.from({ length: 10 }, (_, idx) => get(`chart-slice-${idx}`) || get("accent")),
      cashColor: get("chart-slice-cash") || "#94A3B8",
      accent: get("accent") || "#2563EB",
      muted: get("muted") || "#64748B",
      ink: get("ink") || "#0F172A",
      line: get("line") || "#E2E8F0",
      panel: get("panel") || "#FFFFFF",
      surface: get("surface") || "#F8FAFC",
      positive: get("positive") || "#059669",
      negative: get("negative") || "#DC2626",
      font: get("font") || "system-ui, sans-serif",
    };
  }

  function tooltipStyle(t) {
    return {
      trigger: "item",
      renderMode: "richText",
      confine: true,
      backgroundColor: t.isDark ? "#1E293B" : "#0F172A",
      borderColor: t.isDark ? t.line : "#0F172A",
      borderWidth: t.isDark ? 1 : 0,
      textStyle: { color: "#F8FAFC", fontSize: 12 },
    };
  }

  function ensureChart(host) {
    host.hidden = false;
    let chart = window.echarts.getInstanceByDom(host);
    if (!chart) {
      chart = window.echarts.init(host, null, { renderer: "canvas" });
      const observer = new ResizeObserver(() => chart.resize());
      observer.observe(host);
    }
    return chart;
  }

  function buildTimelineOption(host, t) {
    const rows = [...host.closest("section").querySelectorAll("[data-chart-date]")].reverse();
    if (!rows.length) return null;
    const monthly = host.dataset.privateChart === "dividends";
    const mode = host.dataset.mode || "value";
    const seriesStyle = host.dataset.seriesStyle || "scatter";
    const rangeCode = host.dataset.range || "max";
    const showContrib = host.dataset.showContributions === "true";
    const direction = host.dataset.direction || "neutral";

    // Daylight Clarity: confident Cobalt primary curve for portfolio value; semantic green/red for return/stock
    let strokeColor = t.accent;
    let areaTop = t.isDark ? "rgba(96, 165, 250, 0.24)" : "rgba(37, 99, 235, 0.16)";
    if (direction === "negative") {
      strokeColor = t.negative;
      areaTop = t.isDark ? "rgba(248, 113, 113, 0.22)" : "rgba(220, 38, 38, 0.14)";
    } else if (host.dataset.privateChart === "stock" || mode === "performance") {
      strokeColor = direction === "positive" ? t.positive : t.accent;
      if (direction === "positive") {
        areaTop = t.isDark ? "rgba(52, 211, 153, 0.22)" : "rgba(5, 150, 105, 0.15)";
      }
    }
    const areaBottom = t.isDark ? "rgba(13, 17, 23, 0.01)" : "rgba(255, 255, 255, 0.01)";

    const currency = host.dataset.currency || "GBP";
    const isPence = currency === "GBp" || currency === "GBX";
    const amount = isPence
      ? { format: (v) => `${Number(v).toLocaleString("en-GB", { maximumFractionDigits: 2 })} ${currency}` }
      : new Intl.NumberFormat("en-GB", { style: "currency", currency });
    const axisAmount = isPence
      ? { format: (v) => `${Number(v).toLocaleString("en-GB", { maximumFractionDigits: 1 })}p` }
      : new Intl.NumberFormat("en-GB", {
          style: "currency", currency, notation: "compact", maximumFractionDigits: 2,
        });
    const signedPct = (n) => `${n > 0 ? "+" : n < 0 ? "−" : ""}${Math.abs(n).toFixed(2)}%`;

    /* Monthly dividends use a clean category axis (fixes single-month Jan 22-30 bug!) */
    if (monthly) {
      const monthFmt = new Intl.DateTimeFormat("en-GB", { month: "short", year: "numeric", timeZone: "UTC" });
      const longMonthFmt = new Intl.DateTimeFormat("en-GB", { month: "long", year: "numeric", timeZone: "UTC" });
      const labels = [];
      const longLabels = [];
      const barValues = [];
      for (const row of rows) {
        const ts = Date.parse(row.dataset.chartDate);
        const num = Number(row.dataset.chartValue);
        if (!Number.isFinite(num)) continue;
        labels.push(Number.isFinite(ts) ? monthFmt.format(ts) : row.dataset.chartDate.slice(0, 7));
        longLabels.push(Number.isFinite(ts) ? longMonthFmt.format(ts) : row.dataset.chartDate.slice(0, 7));
        barValues.push(num);
      }
      if (!barValues.length) return null;
      return {
        animation: false,
        grid: { left: 10, right: 14, top: 16, bottom: 10, containLabel: true },
        tooltip: {
          ...tooltipStyle(t),
          trigger: "axis",
          axisPointer: { type: "shadow" },
          formatter: (params) => {
            const item = Array.isArray(params) ? params[0] : params;
            if (!item) return "";
            return `${longLabels[item.dataIndex] || item.name}\nDividends received: ${amount.format(item.value)}`;
          },
        },
        xAxis: {
          type: "category",
          data: labels,
          axisLine: { lineStyle: { color: t.line } },
          axisTick: { show: false },
          axisLabel: { color: t.muted, fontSize: 11.5 },
        },
        yAxis: {
          type: "value",
          position: "right",
          splitNumber: 4,
          axisLine: { show: false },
          axisTick: { show: false },
          axisLabel: { color: t.muted, fontSize: 11.5, formatter: (v) => axisAmount.format(v) },
          splitLine: { lineStyle: { color: t.line, type: "dashed" } },
        },
        series: [{
          type: "bar",
          name: "Dividends received",
          barMaxWidth: 36,
          itemStyle: { color: t.palette[0], borderRadius: [6, 6, 0, 0] },
          data: barValues,
        }],
      };
    }

    const values = rows.map((row) => {
      const ts = Date.parse(row.dataset.chartDate);
      const raw = mode === "performance" ? row.dataset.chartReturn : row.dataset.chartValue;
      const num = raw === "" || raw === undefined ? null : Number(raw);
      return {
        value: [ts, Number.isFinite(num) ? num : null],
        origin: row.dataset.chartOrigin || "broker_observed",
        contributions: row.dataset.chartContributions ? Number(row.dataset.chartContributions) : null,
      };
    });
    if (!values.some((pt) => pt.value[1] !== null)) return null;

    const isIntraday = rangeCode === "1d";
    const dateLabel = new Intl.DateTimeFormat("en-GB", isIntraday
      ? { hour: "2-digit", minute: "2-digit", timeZone: "UTC" }
      : { day: "numeric", month: "short", timeZone: "UTC" });
    const longDateLabel = new Intl.DateTimeFormat("en-GB", isIntraday
      ? { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", timeZone: "UTC" }
      : { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });

    const series = [];
    if (seriesStyle === "line") {
      const seriesName = host.dataset.privateChart === "stock"
        ? "Share price"
        : (mode === "performance" ? "Investment return" : "Portfolio value");
      series.push({
        type: "line",
        name: seriesName,
        connectNulls: false,
        showSymbol: values.length <= 16,
        symbolSize: 5,
        smooth: false,
        lineStyle: { color: strokeColor, width: 2.5 },
        itemStyle: { color: strokeColor },
        areaStyle: {
          color: {
            type: "linear", x: 0, y: 0, x2: 0, y2: 1,
            colorStops: [
              { offset: 0, color: areaTop },
              { offset: 1, color: areaBottom },
            ],
          },
        },
        ...(mode === "performance" ? {
          markLine: {
            silent: true, symbol: "none",
            lineStyle: { color: t.muted, type: "dashed", width: 1 },
            data: [{ yAxis: 0 }],
            label: { show: false },
          },
        } : {}),
        data: values,
      });
    } else {
      series.push({
        type: "scatter",
        name: mode === "performance" ? "Observed return" : "Saved value",
        itemStyle: { color: strokeColor },
        symbolSize: 9,
        data: values,
      });
    }

    if (mode === "value" && showContrib) {
      const contribPoints = values
        .filter((pt) => pt.contributions !== null && Number.isFinite(pt.contributions))
        .map((pt) => [pt.value[0], pt.contributions]);
      if (contribPoints.length >= 2) {
        series.push({
          type: "line",
          name: "Net contributions",
          showSymbol: false,
          lineStyle: { color: t.muted, width: 1.6, type: "dashed" },
          itemStyle: { color: t.muted },
          data: contribPoints,
        });
      }
    }

    return {
      animation: false,
      useUTC: true,
      grid: { left: 10, right: 16, top: 14, bottom: 10, containLabel: true },
      tooltip: {
        ...tooltipStyle(t),
        trigger: "axis",
        axisPointer: { type: "line", lineStyle: { color: t.muted, type: "dashed" } },
        formatter: (params) => {
          const items = Array.isArray(params) ? params : [params];
          const primary = items[0];
          if (!primary || !primary.value) return "";
          const dt = longDateLabel.format(primary.value[0]);
          const lines = [dt];
          for (const item of items) {
            if (!item.value || item.value[1] === null) continue;
            const formatted = mode === "performance" ? signedPct(item.value[1]) : amount.format(item.value[1]);
            lines.push(`${item.seriesName}: ${formatted}`);
          }
          if (primary.data && primary.data.origin) {
            const niceOrigin = {
              broker_observed: "Broker snapshot",
              reconstructed_daily: "Reconstructed daily",
              reconstructed_intraday: "Reconstructed intraday",
            }[primary.data.origin] || primary.data.origin.replace(/_/g, " ");
            lines.push(niceOrigin);
          }
          return lines.join("\n");
        },
      },
      xAxis: {
        type: "time",
        boundaryGap: seriesStyle === "line" ? ["2%", "3%"] : ["7%", "7%"],
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: { color: t.muted, fontSize: 11.5, hideOverlap: true, formatter: (v) => dateLabel.format(v) },
        splitLine: { show: false },
      },
      yAxis: {
        type: "value",
        position: "right",
        scale: true,
        splitNumber: 4,
        axisLine: { show: false },
        axisTick: { show: false },
        axisLabel: {
          color: t.muted,
          fontSize: 11.5,
          formatter: (v) => mode === "performance" ? `${v > 0 ? "+" : ""}${v.toFixed(1)}%` : axisAmount.format(v),
        },
        splitLine: { lineStyle: { color: t.line, type: "dashed" } },
      },
      series,
    };
  }

  function initTimeline(host) {
    const t = readTokens();
    const option = buildTimelineOption(host, t);
    if (!option) return;
    const chart = ensureChart(host);
    chart.setOption(option, true);
    instances.push({
      refresh: () => {
        const next = buildTimelineOption(host, readTokens());
        if (next) chart.setOption(next, true);
      },
    });
  }

  function initAllocation(host) {
    const section = host.closest("section");
    const rows = [...section.querySelectorAll("[data-allocation-value]")];
    const plotted = rows.filter((row) => Number(row.dataset.allocationValue) > 0);
    if (!plotted.length) return;
    const currency = host.dataset.currency || "GBP";
    const totalValue = Number(host.dataset.total || plotted.reduce((sum, row) => sum + Number(row.dataset.allocationValue), 0));
    const basisLabel = host.dataset.basisLabel || "Total portfolio";
    const amount = new Intl.NumberFormat("en-GB", { style: "currency", currency });
    const pct = (value) => `${Number(value).toFixed(2)}%`;

    const buildData = (t) => {
      let nonCashIndex = 0;
      return plotted.map((row) => {
        const isCash = row.dataset.allocationCash === "true";
        const swatch = isCash ? "cash" : String(nonCashIndex % t.palette.length);
        const fill = isCash ? t.cashColor : t.palette[nonCashIndex % t.palette.length];
        if (!isCash) nonCashIndex += 1;
        const name = row.dataset.allocationName || row.querySelector(".private-allocation-name, .private-allocation-label").textContent.trim();
        const ticker = row.dataset.allocationTicker || "";
        const value = Number(row.dataset.allocationValue);
        const weight = Number(row.dataset.allocationWeight || (totalValue > 0 ? (value / totalValue) * 100 : 0));
        return {
          name,
          ticker,
          value,
          weight,
          swatch,
          isCash,
          itemStyle: { color: fill, borderColor: t.panel, borderWidth: 2, borderRadius: 4 },
        };
      });
    };

    let currentTokens = readTokens();
    let data = buildData(currentTokens);

    const centerTitle = (heading, subheading, t) => ({
      text: heading,
      subtext: subheading,
      left: "center",
      top: "middle",
      itemGap: 3,
      textStyle: { color: t.ink, fontSize: 14, fontWeight: 800, fontFamily: t.font },
      subtextStyle: { color: t.muted, fontSize: 11, fontWeight: 600, fontFamily: t.font },
    });

    const shortLabel = (item) => {
      const label = item.ticker && !item.isCash ? item.ticker : item.name;
      return label.length > 14 ? `${label.slice(0, 13)}…` : label;
    };

    const defaultCenter = (t) => centerTitle(amount.format(totalValue), basisLabel, t);
    const activeCenter = (index, t) => {
      const item = data[index];
      return centerTitle(amount.format(item.value), `${shortLabel(item)} · ${pct(item.weight)}`, t);
    };

    const buildDonutOption = (t, activeIdx) => ({
      animation: false,
      title: activeIdx === null ? defaultCenter(t) : activeCenter(activeIdx, t),
      tooltip: {
        ...tooltipStyle(t),
        formatter: ({ dataIndex }) => {
          const item = data[dataIndex];
          const title = item.ticker && item.ticker !== item.name ? `${item.name} (${item.ticker})` : item.name;
          return `${title}\n${amount.format(item.value)} · ${pct(item.weight)}`;
        },
      },
      series: [{
        type: "pie",
        radius: ["66%", "90%"],
        center: ["50%", "50%"],
        padAngle: 2,
        avoidLabelOverlap: true,
        label: { show: false },
        emphasis: {
          scale: true,
          scaleSize: 4,
          itemStyle: { borderColor: t.ink, borderWidth: 1.5 },
        },
        data,
      }],
    });

    const chart = ensureChart(host);
    let selectedIndex = null;
    chart.setOption(buildDonutOption(currentTokens, null), true);

    const buttons = [];

    function syncVisual(activeIndex) {
      for (const [idx, row] of plotted.entries()) {
        row.dataset.active = idx === activeIndex ? "true" : "false";
        if (buttons[idx]) buttons[idx].setAttribute("aria-pressed", String(idx === selectedIndex));
      }
      chart.setOption({ title: activeIndex === null ? defaultCenter(currentTokens) : activeCenter(activeIndex, currentTokens) });
    }

    function highlightSlice(index) {
      chart.dispatchAction({ type: "downplay", seriesIndex: 0 });
      chart.dispatchAction({ type: "highlight", seriesIndex: 0, dataIndex: index });
      syncVisual(index);
    }

    function resetVisual() {
      chart.dispatchAction({ type: "downplay", seriesIndex: 0 });
      if (selectedIndex !== null) {
        chart.dispatchAction({ type: "highlight", seriesIndex: 0, dataIndex: selectedIndex });
      }
      syncVisual(selectedIndex);
    }

    chart.on("mouseover", ({ dataIndex }) => {
      if (typeof dataIndex === "number") syncVisual(dataIndex);
    });
    chart.on("mouseout", () => resetVisual());
    chart.on("click", ({ dataIndex }) => {
      if (typeof dataIndex !== "number") return;
      selectedIndex = selectedIndex === dataIndex ? null : dataIndex;
      resetVisual();
    });

    for (const [dataIndex, row] of plotted.entries()) {
      const label = row.querySelector(".private-allocation-label");
      if (!label) continue;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "chart-key-button private-allocation-label";
      button.dataset.swatch = data[dataIndex].swatch;
      button.setAttribute("aria-pressed", "false");
      const swatch = document.createElement("i");
      swatch.setAttribute("aria-hidden", "true");
      button.append(swatch, ...label.childNodes);
      button.addEventListener("mouseenter", () => highlightSlice(dataIndex));
      button.addEventListener("mouseleave", () => resetVisual());
      button.addEventListener("focus", () => highlightSlice(dataIndex));
      button.addEventListener("blur", () => resetVisual());
      button.addEventListener("click", () => {
        selectedIndex = selectedIndex === dataIndex ? null : dataIndex;
        if (selectedIndex !== null) {
          highlightSlice(selectedIndex);
          chart.dispatchAction({ type: "showTip", seriesIndex: 0, dataIndex: selectedIndex });
        } else {
          chart.dispatchAction({ type: "hideTip" });
          resetVisual();
        }
      });
      row.addEventListener("mouseenter", () => highlightSlice(dataIndex));
      row.addEventListener("mouseleave", () => resetVisual());
      label.replaceWith(button);
      buttons.push(button);
    }

    section.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && selectedIndex !== null) {
        selectedIndex = null;
        chart.dispatchAction({ type: "hideTip" });
        resetVisual();
      }
    });

    instances.push({
      refresh: () => {
        currentTokens = readTokens();
        data = buildData(currentTokens);
        chart.setOption(buildDonutOption(currentTokens, selectedIndex), true);
      },
    });
  }

  for (const host of document.querySelectorAll("[data-private-chart]")) {
    if (host.dataset.privateChart === "donut") initAllocation(host);
    else initTimeline(host);
  }

  window.addEventListener("ios-theme-change", () => {
    for (const item of instances) item.refresh();
  });
})();
