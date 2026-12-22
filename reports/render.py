"""Render the investment report Markdown format as self-contained HTML."""

import argparse
import json
import re
import unicodedata
from decimal import Decimal
from html import escape
from pathlib import Path
from urllib.parse import urlsplit


HEADING = re.compile(r"^(#{1,6}) (.+)$")
LIST_ITEM = re.compile(r"^(-|\d+\.) (.+)$")
TABLE_RULE = re.compile(r":?-{3,}:?")
COMMENT = re.compile(r"^<!--.*?-->", re.DOTALL)
DIRECTIVE = re.compile(r"<!--\s*(chart|table|flow):\s*(.+?)\s*-->")
INLINE = re.compile(
    r"\[([^\]\n]+)\]\(((?:[^\s()]|\([^\s()]*\))+)\)"
    r"|\*\*(.+?)\*\*|(?<!\*)\*([^*\n]+)\*|\x60([^\x60\n]+)\x60"
)
CITATIONS_ONLY = re.compile(r'(?:\s*<sup class="citation"><a [^>]+>\d+</a></sup>)+')
NUMBER = re.compile(r"([+\-−]?)(?:[$€£])?([+\-−]?)(\d+(?:,\d{3})*(?:\.\d+)?)(%?)")
MISSING = {"—", "–", "-", "n/a", "unavailable", ""}


def inline(value, cite=None):
    """Escape text and recognise the small set of inline report elements."""
    parts = []
    end = 0
    for match in INLINE.finditer(value):
        parts.append(escape(value[end:match.start()]))
        label, url, bold, emphasis, code = match.groups()
        if url is not None:
            try:
                target = urlsplit(url)
                allowed = (target.scheme in {"https", "http"} and target.hostname
                           or url.startswith("#"))
            except ValueError:
                allowed = False
            if allowed and cite and not url.startswith("#"):
                parts.append(cite(label, url))
            elif allowed:
                parts.append(f'<a href="{escape(url)}">{inline(label)}</a>')
            else:
                parts.append(inline(label))
        elif bold is not None:
            parts.append(f"<strong>{inline(bold, cite)}</strong>")
        elif emphasis is not None:
            parts.append(f"<em>{inline(emphasis, cite)}</em>")
        else:
            parts.append(f"<code>{escape(code)}</code>")
        end = match.end()
    parts.append(escape(value[end:]))
    return re.sub(r'(</sup>)\s*·\s*(?=<sup class="citation">)', r"\1 ", "".join(parts))


def cells(line):
    return [cell.strip().replace(r"\|", "|")
            for cell in re.split(r"(?<!\\)\|", line.strip().removeprefix("|").removesuffix("|"))]


def render_table(header, rules, rows, spec, text):
    if not isinstance(spec, dict) or set(spec) - {"latest", "overview", "groups", "status", "unit"}:
        raise ValueError("Table options must use latest, overview, groups, status or unit.")
    latest, status, unit = (spec.get(key, "") for key in ("latest", "status", "unit"))
    overview, groups = spec.get("overview", []), spec.get("groups", {})
    labels = [row[0] for row in rows]
    if not all(isinstance(field, str) for field in (latest, status, unit)):
        raise ValueError("Table latest, status and unit must be text.")
    if latest and header[1:].count(latest) != 1:
        raise ValueError("Table latest must identify one data column.")
    if status not in ("", "reported", "forecast"):
        raise ValueError("Table status must be reported or forecast.")
    if (not isinstance(overview, list) or len(overview) > 4 or (overview and not latest)
            or any(labels.count(label) != 1 or overview.count(label) != 1 for label in overview)):
        raise ValueError("Table overview needs up to four distinct row labels and a latest column.")
    if not isinstance(groups, dict) or any(
        labels.count(label) != 1 or not isinstance(group, str) for label, group in groups.items()
    ):
        raise ValueError("Table groups must map starting row labels to group names.")

    current = header.index(latest, 1) if latest else -1
    alignment = ["left"] + [
        "center" if rule.startswith(":") and rule.endswith(":")
        else "right" if rule.endswith(":") else "left"
        for rule in rules[1:]
    ]
    classes = [f"{align} latest" if i == current else align for i, align in enumerate(alignment)]
    headings = "".join(
        f'<th scope="col" class="{style}">{text(cell)}'
        f'{"<small>Latest</small>" if i == current else ""}</th>'
        for i, (cell, style) in enumerate(zip(header, classes))
    )
    bodies = [[]]
    for row in rows:
        label, *values = row
        if label in groups:
            if bodies[-1]:
                bodies.append([])
            bodies[-1].append(f'<tr class="table-group"><th scope="rowgroup" colspan="{len(header)}">'
                              f'<span>{text(groups[label])}</span></th></tr>')
        values = "".join(f'<td class="{style}">{text(cell)}</td>'
                         for cell, style in zip(values, classes[1:]))
        bodies[-1].append(f'<tr><th scope="row">{text(label)}</th>{values}</tr>')
    body = "".join(f'<tbody>{"".join(group)}</tbody>' for group in bodies)
    summary = ""
    by_label = {row[0]: row for row in rows}
    cards = []
    for label in overview:
        value = by_label[label][current]
        if value.lower() in MISSING:
            continue
        cards.append(f'<div><dt>{text(label)}</dt><dd>{text(value)}</dd></div>')
    if cards:
        context = " · ".join(part for part in (latest, unit) if part)
        summary = (f'<div class="overview"><p>{text(context)}</p>'
                   f'<dl aria-label="Financial overview">{"".join(cards)}</dl></div>')
    caption = {"reported": "Reported results", "forecast": "Forecasts and estimates"}.get(status, "")
    caption_html = f'<caption><span>{caption}</span></caption>' if caption else ""
    return (f'{summary}<div class="table-wrap {status}" role="region" '
            f'aria-label="{caption or "Report table"}" tabindex="0">'
            f'<table>{caption_html}<thead><tr>{headings}</tr></thead>{body}</table></div>')


def chart_number(value):
    if value.lower() in MISSING:
        return None
    match = NUMBER.fullmatch(value)
    if not match or (match[1] and match[2]):
        raise ValueError(f"Chart value must be a single number or a missing marker: {value!r}")
    sign, currency_sign, digits, _ = match.groups()
    return Decimal((sign or currency_sign).replace("−", "-") + digits.replace(",", ""))


def chart_legend(labels, values, swatches=False):
    items = []
    for i, (label, value) in enumerate(zip(labels, values)):
        marker = (f'<i class="swatch" style="--swatch:var(--series-{i % 5})" aria-hidden="true"></i>'
                  if swatches else "")
        items.append(f'<li>{marker}<span>{inline(label)}</span><strong>{escape(value)}</strong></li>')
    return f'<ul class="chart-legend">{"".join(items)}</ul>'


def composition(kind, labels, values, numbers, maximum):
    if any(number is None for number in numbers):
        return ""
    total = sum(numbers)
    if any(number < 0 for number in numbers) or not total or (maximum is not None and maximum != total):
        raise ValueError("A composition chart needs nonnegative parts that add up to its stated total.")
    stops = [Decimal(0)]
    for number in numbers:
        stops.append(stops[-1] + number)
    cuts = [point / total * 100 for point in stops]
    segments = "".join(
        f'<i class="swatch" style="--swatch:var(--series-{i % 5});width:{number / total * 100:.6f}%"></i>'
        for i, number in enumerate(numbers)
    )
    graphic = f'<div class="stacked-track" aria-hidden="true">{segments}</div>'
    if kind == "donut":
        colors = ", ".join(f'var(--series-{i % 5}) {left:.6f}% {right:.6f}%'
                           for i, (left, right) in enumerate(zip(cuts, cuts[1:])))
        graphic = f'<div class="donut-track" style="--segments:{colors}" aria-hidden="true"></div>'
    return f'<div class="composition {kind}">{graphic}{chart_legend(labels, values, True)}</div>'


def line_chart(labels, values, numbers, low, high):
    if len(numbers) < 2:
        raise ValueError("A line chart needs at least two ordered periods.")
    span = high - low or Decimal(1)
    points = [(high - number) / span * 100 if number is not None else None for number in numbers]
    step = Decimal(100) / (len(points) - 1)
    paths = []
    for i, point in enumerate(points):
        if point is None:
            continue
        x = step * i
        paths.append(f'<i class="line-dot" style="left:{x:.6f}%;top:{point:.6f}%"></i>')
        if i + 1 < len(points) and points[i + 1] is not None:
            paths.append(f'<i class="line-segment" style="left:{x:.6f}%;width:{step:.6f}%;'
                         f'--from:{point:.6f}%;--to:{points[i + 1]:.6f}%"></i>')
    scale = f'<div class="line-scale" aria-hidden="true"><span>{high:f}</span><span>{low:f}</span></div>'
    return (f'<div class="line-chart" aria-hidden="true">{scale}<div>{"".join(paths)}</div></div>'
            + chart_legend(labels, values))


def bars_chart(kind, labels, values, numbers, low, high, fixed):
    waterfall = kind == "waterfall"
    if waterfall:
        if len(numbers) < 3:
            raise ValueError("A waterfall needs an opening total, changes and a closing total.")
        if any(number is None for number in numbers):
            return ""
        running = numbers[0]
        ranges = [(0, running)]
        for number in numbers[1:-1]:
            ranges.append((running, running + number))
            running += number
        if running != numbers[-1]:
            return '<p class="chart-note">Chart omitted. The displayed changes do not reconcile to the closing total.</p>'
        ranges.append((0, numbers[-1]))
        low = min(0, *(min(start, end) for start, end in ranges))
        high = max(high, *(max(start, end) for start, end in ranges))
    else:
        ranges = [(0, number) for number in numbers]
    span = high - low or Decimal(1)
    zero = -low / span * 100
    bars = []
    for i, (label, value, (start, end)) in enumerate(zip(labels, values, ranges)):
        bar = ""
        if end is not None:
            left = (min(start, end) - low) / span * 100
            width = abs(end - start) / span * 100
            style = ("change" if waterfall and 0 < i < len(ranges) - 1
                     else "zero" if start == end else "total")
            bar = f'<span class="bar {style}" style="left:{left:.5f}%;width:{width:.5f}%"></span>'
        bars.append(f'<li><span>{inline(label)}</span><span class="bar-track" aria-hidden="true">'
                    f'{bar}</span><span class="bar-value">{escape(value)}</span></li>')
    scale = (f'<div class="chart-scale"><span>0</span><span>{high:f}</span></div>'
             if fixed else "")
    return f'<div class="bar-chart" style="--zero:{zero:.5f}%">{scale}<ul>{"".join(bars)}</ul></div>'


def render_chart(spec, table):
    if table is None:
        raise ValueError("Place each chart immediately after its source table.")
    if not isinstance(spec, dict):
        raise ValueError("Chart configuration must be a JSON object.")
    title, unit = spec.get("title"), spec.get("unit")
    if not all(isinstance(field, str) and field.strip() for field in (title, unit)):
        raise ValueError("Each chart needs a title and a unit.")
    kind, note = spec.get("type", "bar"), spec.get("note", "")
    if kind not in ("bar", "line", "stacked", "donut", "waterfall") or not isinstance(note, str):
        raise ValueError("Chart type must be bar, line, stacked, donut or waterfall; note must be text.")
    header, *rows = table
    selection = set(spec) - {"maximum", "type", "note"}
    if selection == {"title", "unit", "row", "columns"}:
        matching = [row[1:] for row in rows if row[0] == spec["row"]]
        labels = spec["columns"]
        if len(matching) != 1 or not isinstance(labels, list) or not labels:
            raise ValueError("A row chart needs one matching row and a list of columns.")
        if any(header[1:].count(label) != 1 or labels.count(label) != 1 for label in labels):
            raise ValueError("Chart columns must match unique data headers.")
        values = [matching[0][header.index(label, 1) - 1] for label in labels]
    elif selection in ({"title", "unit", "column"}, {"title", "unit", "column", "rows"}) and (
        header[1:].count(spec["column"]) == 1
    ):
        column = header.index(spec["column"], 1)
        row_names = [row[0] for row in rows]
        labels = spec.get("rows", row_names)
        if "rows" in spec and (not isinstance(labels, list) or not labels
                               or any(row_names.count(label) != 1 or labels.count(label) != 1 for label in labels)):
            raise ValueError("Chart rows must match unique data row labels.")
        values = [rows[row_names.index(label)][column] for label in labels] if "rows" in spec else [
            row[column] for row in rows
        ]
    else:
        raise ValueError("Select a data column or select a row with its data columns.")

    numbers = [chart_number(value) for value in values]
    present = [number for number in numbers if number is not None]
    if not present:
        return ""
    low, high = min(0, *present), max(0, *present)
    maximum = None
    if "maximum" in spec:
        maximum = chart_number(str(spec["maximum"]))
        if maximum is None or maximum <= 0 or maximum < high or low < 0 or kind == "waterfall":
            raise ValueError("A fixed chart maximum needs nonnegative values within the scale.")
        high = maximum
    shown = [value if number is not None else "Unavailable" for number, value in zip(numbers, values)]
    if kind in ("stacked", "donut"):
        graphic = composition(kind, labels, shown, numbers, maximum)
    elif kind == "line":
        graphic = line_chart(labels, shown, numbers, low, high)
    else:
        graphic = bars_chart(kind, labels, shown, numbers, low, high, maximum is not None)
    if not graphic:
        return ""
    note_html = f'<p class="chart-note">{inline(note)}</p>' if note else ""
    return (f'<figure class="chart"><figcaption>'
            f'<strong>{inline(title)}</strong><span>{escape(unit)}</span></figcaption>'
            f'{graphic}{note_html}</figure>')


class Report:
    def __init__(self):
        self.headings = []
        self.ids = {"report-content", "reference-index"}
        self.references = {}
        self.in_sources = False

    def cite(self, label, url):
        if url not in self.references:
            self.references[url] = (len(self.references) + 1, [])
        number, labels = self.references[url]
        if label not in labels:
            labels.append(label)
        description = escape(f"Source {number}. {label}")
        return (f'<sup class="citation"><a href="#reference-{number}" '
                f'aria-label="{description}" title="{description}">{number}</a></sup>')

    def text(self, value):
        return inline(value, None if self.in_sources else self.cite)

    def source_index(self):
        if not self.references:
            return ""
        items = []
        for url, (number, labels) in self.references.items():
            details = ""
            if len(labels) > 1:
                details = '<p>' + " · ".join(inline(label) for label in labels[1:]) + '</p>'
            hostname = urlsplit(url).hostname
            items.append(f'<li id="reference-{number}" tabindex="-1"><a href="{escape(url)}">{inline(labels[0])}</a>'
                         f'<span class="source-domain">{escape(hostname)}</span>{details}</li>')
        return ('<section class="references" aria-labelledby="reference-index"><h2 id="reference-index">'
                'Source index</h2><ol>' + "".join(items) + '</ol></section>')

    def heading(self, depth, label):
        ascii_label = unicodedata.normalize("NFKD", label).encode("ascii", "ignore").decode()
        base = re.sub(r"[^a-z0-9]+", "-", ascii_label.lower()).strip("-") or "section"
        anchor = base
        index = 1
        while anchor in self.ids or re.fullmatch(r"reference-\d+", anchor):
            index += 1
            anchor = f"{base}-{index}"
        self.ids.add(anchor)
        if depth in (2, 3):
            self.headings.append((depth, label, anchor))
        if depth == 2:
            self.in_sources = label.casefold() in {"sources", "core sources", "references"}
        return f'<h{depth} id="{anchor}">{inline(label)}</h{depth}>'

    def blocks(self, lines):
        result = []
        last_table = None
        table_spec = None
        i = 0
        while i < len(lines):
            line = lines[i]
            i += 1
            if not line.strip():
                continue
            if directive := DIRECTIVE.fullmatch(line):
                try:
                    kind, payload = directive.groups()
                    spec = json.loads(payload)
                    if table_spec is not None:
                        raise ValueError("Place table options before the Markdown table.")
                    if kind == "chart":
                        result.append(render_chart(spec, last_table))
                        continue
                    if kind == "table":
                        if not isinstance(spec, dict):
                            raise ValueError("Table options must be a JSON object.")
                        table_spec = spec
                    elif (isinstance(spec, list) and len(spec) >= 2
                          and all(isinstance(step, str) and step.strip() for step in spec)):
                        steps = "".join(f"<li>{inline(step)}</li>" for step in spec)
                        result.append(f'<ol class="flow" aria-label="Causal sequence">{steps}</ol>')
                    else:
                        raise ValueError("A flow needs a list of at least two text steps.")
                except ValueError as error:
                    raise ValueError(f"{error} {line}") from error
                last_table = None
                continue
            last_table = None
            if table_spec is not None and not line.startswith("|"):
                raise ValueError("Place table options before the Markdown table.")
            if line.startswith("<!--"):
                comment = COMMENT.match("\n".join([line, *lines[i:]]))
                if not comment:
                    raise ValueError("Unclosed Markdown comment.")
                i += comment[0].count("\n")
            elif heading := HEADING.fullmatch(line):
                result.append(self.heading(len(heading[1]), heading[2]))
            elif line.startswith(">"):
                quote = [line[1:].removeprefix(" ")]
                while i < len(lines) and lines[i].startswith(">"):
                    quote.append(lines[i][1:].removeprefix(" "))
                    i += 1
                if quote[0].startswith("[!LEARN] "):
                    title = inline(quote[0].removeprefix("[!LEARN] "))
                    content = self.blocks(quote[1:])
                    result.append(f'<details class="lesson" open><summary>{title}</summary>'
                                  f'<div class="lesson-body">{content}</div></details>')
                else:
                    result.append(f"<blockquote>{self.blocks(quote)}</blockquote>")
            elif line.startswith("|") and i < len(lines) and lines[i].startswith("|") and all(
                TABLE_RULE.fullmatch(cell) for cell in cells(lines[i])
            ):
                header, rules = cells(line), cells(lines[i])
                i += 1
                rows = []
                while i < len(lines) and lines[i].startswith("|"):
                    rows.append(cells(lines[i]))
                    i += 1
                if len(header) < 2 or any(len(row) != len(header) for row in [rules, *rows]):
                    raise ValueError(f"Table column counts do not match: {line}")
                last_table = [header, *rows]
                result.append(render_table(header, rules, rows, table_spec or {}, self.text))
                table_spec = None
            elif item := LIST_ITEM.fullmatch(line):
                tag = "ul" if item[1] == "-" else "ol"
                items = [item[2]]
                while i < len(lines) and (item := LIST_ITEM.fullmatch(lines[i])):
                    if (item[1] == "-") != (tag == "ul"):
                        break
                    items.append(item[2])
                    i += 1
                entries = "".join(f"<li>{self.text(item)}</li>" for item in items)
                result.append(f"<{tag}>{entries}</{tag}>")
            else:
                paragraph = [line]
                while i < len(lines) and lines[i].strip() and not (
                    lines[i].startswith((">", "|", "<!--"))
                    or HEADING.fullmatch(lines[i]) or LIST_ITEM.fullmatch(lines[i])
                ):
                    paragraph.append(lines[i])
                    i += 1
                content = "\n".join(paragraph)
                rendered = "<br>\n".join(map(self.text, re.split(r" {2,}\n", content)))
                if CITATIONS_ONLY.fullmatch(rendered):
                    result.append(f'<p class="table-sources">Sources {rendered}</p>')
                else:
                    callout = re.match(r"^\*\*(Takeaway|Assumption|Early signal|Milestone)\.\*\* ", content)
                    opening = '<p class="reading-note">' if callout else "<p>"
                    result.append(f"{opening}{rendered}</p>")
        if table_spec is not None:
            raise ValueError("Place table options before the Markdown table.")
        return "\n".join(result)

    def render(self, markdown, css):
        lines = markdown.strip().splitlines()
        if not lines or not lines[0].startswith("# "):
            raise ValueError("Start the Markdown report with a level-one title.")
        title = lines[0][2:]
        start = next((i for i, line in enumerate(lines[1:], 1)
                      if HEADING.fullmatch(line)), len(lines))
        introduction = self.blocks(lines[1:start])
        body = self.blocks(lines[start:])
        sources = self.source_index()
        if sources:
            self.headings.append((2, "Source index", "reference-index"))
        contents = "".join(f'<li class="level-{depth}"><a href="#{anchor}">{inline(label)}</a></li>'
                           for depth, label, anchor in self.headings)
        nav = (f'<nav aria-label="Contents"><h2>Contents</h2><ul>{contents}</ul></nav>'
               if contents else "")
        active_links = ",\n".join(f'body:has(#{anchor}:target) nav a[href="#{anchor}"]'
                                  for _, _, anchor in self.headings)
        active_style = f"{active_links} {{ background: var(--tint); color: var(--accent); }}" if active_links else ""
        return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
  <title>{escape(title)}</title>
  <style>{css}
{active_style}</style>
</head>
<body>
  <a class="skip" href="#report-content">Skip to report</a>
  <header class="masthead">
    <h1>{inline(title)}</h1>
    {introduction}
  </header>
  <div class="layout{' with-toc' if contents else ''}">
    {nav}
    <main id="report-content">
      {body}
      {sources}
    </main>
  </div>
</body>
</html>
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("markdown", type=Path, help="UTF-8 report Markdown file")
    parser.add_argument("--replace", action="store_true", help="replace an existing matching HTML file")
    args = parser.parse_args()
    if args.markdown.suffix.lower() != ".md":
        parser.error("the input must be a Markdown (.md) file")
    output = args.markdown.with_suffix(".html")
    try:
        markdown = args.markdown.read_text(encoding="utf-8-sig")
        css = Path(__file__).with_name("report.css").read_text(encoding="utf-8")
        rendered = Report().render(markdown, css)
        with output.open("w" if args.replace else "x", encoding="utf-8", newline="\n") as file:
            file.write(rendered)
    except (OSError, ValueError) as error:
        parser.exit(2, f"render.py: {error}\n")
    print(output)


if __name__ == "__main__":
    main()
