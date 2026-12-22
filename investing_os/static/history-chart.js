"use strict";

const historyChart = document.getElementById("history-chart");
if (historyChart && window.echarts) {
  const points = Array.from(
    document.querySelectorAll("#valuation-history tr[data-date]"),
    (row) => [row.dataset.date, row.dataset.value === "" ? null : Number(row.dataset.value)],
  );
  if (points.filter((point) => point[1] !== null).length > 1) {
    const theme = getComputedStyle(document.documentElement);
    const text = theme.getPropertyValue("--muted").trim();
    const line = theme.getPropertyValue("--line").trim();
    const date = new Intl.DateTimeFormat("en-GB", {
      day: "numeric", month: "short", year: "numeric", timeZone: "UTC",
    });
    const axisDate = new Intl.DateTimeFormat("en-GB", {
      day: "numeric", month: "short", timeZone: "UTC",
      ...(points[0][0].slice(0, 4) === points.at(-1)[0].slice(0, 4) ? {} : { year: "2-digit" }),
    });
    const amount = new Intl.NumberFormat("en-GB", { style: "currency", currency: "GBP" });
    const axisAmount = new Intl.NumberFormat("en-GB", {
      style: "currency", currency: "GBP", minimumFractionDigits: 0, maximumFractionDigits: 2,
    });

    historyChart.hidden = false;
    const chart = window.echarts.init(historyChart);
    chart.setOption({
      useUTC: true,
      animation: false,
      grid: { left: 5, right: 16, top: 16, bottom: 8, outerBoundsMode: "same" },
      tooltip: {
        trigger: "item",
        renderMode: "richText",
        confine: true,
        backgroundColor: theme.getPropertyValue("--surface").trim(),
        borderColor: line,
        textStyle: { color: theme.getPropertyValue("--ink").trim() },
        formatter: ({ value }) => [date.format(new Date(value[0])), amount.format(value[1])].join("\n"),
      },
      xAxis: {
        type: "time",
        boundaryGap: ["5%", "5%"],
        axisLine: { lineStyle: { color: line } },
        axisLabel: { color: text, hideOverlap: true, formatter: (value) => axisDate.format(value) },
        axisTick: { show: false },
        splitLine: { show: false },
      },
      yAxis: {
        type: "value",
        scale: true,
        splitNumber: 4,
        axisLabel: { color: text, formatter: (value) => axisAmount.format(value) },
        splitLine: { lineStyle: { color: line } },
      },
      series: [{
        name: "Saved value",
        type: "scatter",
        data: points,
        symbolSize: 9,
        itemStyle: { color: theme.getPropertyValue("--accent").trim() },
      }],
    });
    new ResizeObserver(() => chart.resize()).observe(historyChart);
  }
}
