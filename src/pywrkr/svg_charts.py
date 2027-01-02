# NOTE: keep this module stdlib-only and importable on Python 3.8 (no 3.9+ syntax
# evaluated at runtime): infra/jenkins/generate_report.py loads it by file path on
# a Jenkins agent that has no pywrkr installed.
"""Dependency-free inline SVG charts for the self-contained HTML report.

Every function returns a single ``<svg>`` string with a ``viewBox`` and
``width:100%`` styling, so it scales with its container and needs no script,
stylesheet or network access. Each bar, point and slice carries an SVG
``<title>`` child, which browsers show as a hover tooltip.

All caller-supplied text is escaped. Non-finite or negative values are
treated as zero so a bad sample can never produce ``nan`` in the markup or a
division by zero.
"""

from __future__ import annotations

import math
from html import escape
from typing import Sequence

__all__ = ["bar_chart", "line_chart", "donut_chart", "nice_ticks"]

_TEXT = "#999"
_GRID = "rgba(255,255,255,0.1)"
_DEFAULT_BAR_COLOR = "#4caf50"
_MAX_VALUE = 1e15  # larger values are clamped so formatting and geometry stay finite
_MIN_AXIS = 1e-9  # a maximum below this is indistinguishable from zero on an axis
_CHAR_W = 6.6  # estimated width of one 11px tick-label character
_FONT = "font-family:'Segoe UI',system-ui,sans-serif"


def _esc(value: object) -> str:
    """Escape text for use in SVG text nodes and attribute values."""
    return escape(str(value), quote=True)


def _clean(values: Sequence[float]) -> list[float]:
    """Return values with non-finite and negative entries replaced by zero."""
    out: list[float] = []
    for v in values:
        try:
            f = float(v)
        except (TypeError, ValueError):
            f = 0.0
        out.append(min(f, _MAX_VALUE) if math.isfinite(f) and f > 0 else 0.0)
    return out


def _fmt(value: float) -> str:
    """Format a number compactly for tick labels and tooltips."""
    if not math.isfinite(value):
        return "0"
    if abs(value) < 1e15 and value == int(value):
        return f"{int(value):,}"
    if abs(value) >= 100:
        return f"{value:,.0f}"
    # A 0.005 step can yield five default-axis ticks above zero, through 0.025.
    if abs(value) <= 0.025:
        return f"{value:.3g}"
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def _num(value: float) -> str:
    """Format a coordinate with limited precision."""
    return f"{value:.2f}".rstrip("0").rstrip(".") or "0"


def nice_ticks(max_value: float, target: int = 5) -> list[float]:
    """Compute round axis ticks from zero up to at least ``max_value``.

    Args:
        max_value: Largest value that must fit on the axis. Non-finite or
            non-positive values yield the default ``[0, 1]`` axis.
        target: Approximate number of intervals wanted.

    Returns:
        Ascending tick values starting at 0; the last tick is >= max_value.
    """
    if not math.isfinite(max_value) or max_value < _MIN_AXIS:
        return [0.0, 1.0]
    max_value = min(max_value, _MAX_VALUE)
    raw = max_value / max(1, target)
    magnitude = 10 ** math.floor(math.log10(raw))
    step = magnitude
    for mult in (1, 2, 2.5, 5, 10):
        step = mult * magnitude
        if step >= raw:
            break
    count = max(1, min(25, math.ceil(max_value / step - 1e-9)))
    # Multiply instead of accumulating, and round to significant digits, so
    # the ticks are exact multiples of the step at any magnitude.
    ticks = [float(f"{k * step:.12g}") for k in range(count + 1)]
    return ticks


def _left_margin(ticks: Sequence[float], y_title: str) -> int:
    """Left margin wide enough for the widest tick label and the rotated title."""
    widest = max((len(_fmt(t)) for t in ticks), default=1) * _CHAR_W
    return int(max(56, (26 if y_title else 8) + widest + 6))


def _open(width: int, height: int, label: str) -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" '
        f'role="img" aria-label="{_esc(label)}" '
        f'style="width:100%;height:auto;display:block;{_FONT}">'
    )


def _text(
    x: float,
    y: float,
    content: str,
    anchor: str = "middle",
    size: int = 11,
    color: str = _TEXT,
) -> str:
    return (
        f'<text x="{_num(x)}" y="{_num(y)}" text-anchor="{anchor}" '
        f'font-size="{size}" fill="{_esc(color)}">{_esc(content)}</text>'
    )


def _empty(width: int, height: int, label: str, color: str = _TEXT, text: str = "No data") -> str:
    return (
        _open(width, height, label)
        + _text(width / 2, height / 2, text, size=13, color=color)
        + "</svg>"
    )


def _pick_labels(count: int, limit: int) -> set[int]:
    """Choose evenly spaced indexes to label so the axis stays readable."""
    if count <= limit:
        return set(range(count))
    stride = math.ceil(count / limit)
    return set(range(0, count, stride))


def bar_chart(
    labels: Sequence[str],
    values: Sequence[float],
    colors: Sequence[str] | str = _DEFAULT_BAR_COLOR,
    *,
    x_title: str = "",
    y_title: str = "",
    horizontal: bool = False,
    unit: str = "",
    width: int = 600,
    height: int = 300,
    max_labels: int = 15,
    text_color: str = _TEXT,
    empty_text: str = "No data",
    tooltip_labels: Sequence[str] | None = None,
) -> str:
    """Render a bar chart as inline SVG.

    Args:
        labels: One label per bar (also used in the hover tooltip).
        values: One value per bar; non-finite or negative values count as 0.
        colors: A single colour or a sequence cycled across bars. An empty
            sequence uses the default colour.
        x_title: Title under the horizontal axis.
        y_title: Title beside the vertical axis.
        horizontal: Draw horizontal bars (categories on the vertical axis).
        unit: Text appended to values in tooltips, for example ``" ms"``.
        width: viewBox width.
        height: viewBox height.
        max_labels: Maximum category labels drawn on a vertical-bar axis; fewer
            when they would overlap.
        text_color: Colour of axis labels and titles.
        empty_text: Text drawn when there is nothing to plot.
        tooltip_labels: Override labels for bar tooltips. Bars without an
            override use their axis label.

    Returns:
        An ``<svg>`` string.
    """
    n = min(len(labels), len(values))
    if n == 0:
        return _empty(width, height, y_title or "Bar chart", text_color, empty_text)
    vals = _clean(values[:n])
    if not isinstance(colors, str) and len(colors) == 0:
        colors = _DEFAULT_BAR_COLOR
    cols = [colors] * n if isinstance(colors, str) else [colors[i % len(colors)] for i in range(n)]
    ticks = nice_ticks(max(vals))
    top = ticks[-1]
    left = 110 if horizontal else _left_margin(ticks, y_title)
    right, up, down = 16, 12, 54
    if horizontal:
        # The final tick is centered on the right edge of the plot.
        right = max(right, math.ceil(len(_fmt(top)) * _CHAR_W / 2) + 2)
    pw, ph = width - left - right, height - up - down
    parts = [_open(width, height, y_title or x_title or "Bar chart")]

    for t in ticks:
        frac = t / top
        if horizontal:
            x = left + frac * pw
            parts.append(
                f'<line x1="{_num(x)}" y1="{up}" x2="{_num(x)}" y2="{up + ph}" stroke="{_GRID}"/>'
            )
            parts.append(_text(x, up + ph + 16, _fmt(t), color=text_color))
        else:
            y = up + ph - frac * ph
            parts.append(
                f'<line x1="{left}" y1="{_num(y)}" x2="{left + pw}" y2="{_num(y)}" '
                f'stroke="{_GRID}"/>'
            )
            parts.append(_text(left - 6, y + 4, _fmt(t), anchor="end", color=text_color))

    slot = (ph if horizontal else pw) / n
    thick = slot * 0.8
    tips = () if tooltip_labels is None else tooltip_labels
    widest = max(len(str(label)) for label in labels[:n]) * _CHAR_W + 6
    shown = _pick_labels(n, max(1, min(max_labels, int(pw / widest))))
    for i in range(n):
        label = tips[i] if i < len(tips) else labels[i]
        title = f"<title>{_esc(label)}: {_esc(_fmt(vals[i]))}{_esc(unit)}</title>"
        length = vals[i] / top * (pw if horizontal else ph)
        if horizontal:
            y = up + i * slot + (slot - thick) / 2
            parts.append(
                f'<rect x="{left}" y="{_num(y)}" width="{_num(length)}" height="{_num(thick)}" '
                f'rx="3" fill="{_esc(cols[i])}">{title}</rect>'
            )
            parts.append(
                _text(left - 6, y + thick / 2 + 4, labels[i], anchor="end", color=text_color)
            )
        else:
            x = left + i * slot + (slot - thick) / 2
            parts.append(
                f'<rect x="{_num(x)}" y="{_num(up + ph - length)}" width="{_num(thick)}" '
                f'height="{_num(length)}" rx="2" fill="{_esc(cols[i])}">{title}</rect>'
            )
            if i in shown:
                parts.append(_text(x + thick / 2, up + ph + 16, labels[i], color=text_color))

    if x_title:
        parts.append(_text(left + pw / 2, height - 8, x_title, color=text_color))
    if y_title:
        parts.append(
            f'<text transform="translate(12 {_num(up + ph / 2)}) rotate(-90)" '
            f'text-anchor="middle" font-size="11" fill="{_esc(text_color)}">{_esc(y_title)}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def line_chart(
    labels: Sequence[str],
    values: Sequence[float],
    color: str = "#4caf50",
    fill: str = "rgba(76,175,80,0.12)",
    *,
    x_title: str = "",
    y_title: str = "",
    unit: str = "",
    point_radius: float = 3,
    width: int = 600,
    height: int = 300,
    max_labels: int = 15,
    empty_text: str = "No data",
) -> str:
    """Render a filled line chart as inline SVG.

    Args:
        labels: One label per point.
        values: One value per point; non-finite or negative values count as 0.
        color: Line and point colour.
        fill: Area fill colour under the line.
        x_title: Title under the horizontal axis.
        y_title: Title beside the vertical axis.
        unit: Text appended to values in tooltips.
        point_radius: Radius of the point markers.
        width: viewBox width.
        height: viewBox height.
        max_labels: Maximum x-axis labels drawn.
        empty_text: Text drawn when there is nothing to plot.

    Returns:
        An ``<svg>`` string. A single point is drawn as a marker only.
    """
    n = min(len(labels), len(values))
    if n == 0:
        return _empty(width, height, y_title or "Line chart", text=empty_text)
    vals = _clean(values[:n])
    ticks = nice_ticks(max(vals))
    top = ticks[-1]
    left = _left_margin(ticks, y_title)
    right, up, down = 16, 12, 54
    shown = _pick_labels(n, max_labels)
    if n > 1 and n - 1 in shown:
        # The final tick (e.g. p99.99) is centered on the rightmost point.
        half_label = math.ceil(len(str(labels[n - 1])) * _CHAR_W / 2)
        right = max(right, min(half_label + 2, (width - left) // 2))
    pw, ph = width - left - right, height - up - down
    parts = [_open(width, height, y_title or x_title or "Line chart")]

    for t in ticks:
        y = up + ph - t / top * ph
        parts.append(
            f'<line x1="{left}" y1="{_num(y)}" x2="{left + pw}" y2="{_num(y)}" stroke="{_GRID}"/>'
        )
        parts.append(_text(left - 6, y + 4, _fmt(t), anchor="end"))

    def px(i: int) -> float:
        return left + (pw / 2 if n == 1 else i * pw / (n - 1))

    def py(v: float) -> float:
        return up + ph - v / top * ph

    pts = [(px(i), py(vals[i])) for i in range(n)]
    if n > 1:
        line = " ".join(f"{_num(x)},{_num(y)}" for x, y in pts)
        area = f"{_num(pts[0][0])},{_num(up + ph)} {line} {_num(pts[-1][0])},{_num(up + ph)}"
        parts.append(f'<polygon points="{area}" fill="{_esc(fill)}"/>')
        parts.append(
            f'<polyline points="{line}" fill="none" stroke="{_esc(color)}" stroke-width="2"/>'
        )
    for i, (x, y) in enumerate(pts):
        title = f"<title>{_esc(labels[i])}: {_esc(_fmt(vals[i]))}{_esc(unit)}</title>"
        # Invisible larger hit target keeps tooltips easy to trigger.
        parts.append(
            f'<circle cx="{_num(x)}" cy="{_num(y)}" r="{_num(max(point_radius, 6))}" '
            f'fill="transparent">{title}</circle>'
        )
        parts.append(
            f'<circle class="pt" cx="{_num(x)}" cy="{_num(y)}" r="{_num(point_radius)}" '
            f'fill="{_esc(color)}" pointer-events="none"/>'
        )
        if i in shown:
            parts.append(_text(x, up + ph + 16, labels[i]))

    if x_title:
        parts.append(_text(left + pw / 2, height - 8, x_title))
    if y_title:
        parts.append(
            f'<text transform="translate(12 {_num(up + ph / 2)}) rotate(-90)" '
            f'text-anchor="middle" font-size="11" fill="{_TEXT}">{_esc(y_title)}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


def _arc(cx: float, cy: float, r_out: float, r_in: float, a0: float, a1: float) -> str:
    """Path for a ring segment between angles a0 and a1 (radians, 0 = top)."""

    def pt(r: float, a: float) -> str:
        return f"{_num(cx + r * math.sin(a))} {_num(cy - r * math.cos(a))}"

    large = 1 if a1 - a0 > math.pi else 0

    def edge(r: float, start: float, end: float, sweep: int) -> str:
        first, last = pt(r, start), pt(r, end)
        radius = _num(r)
        arc = f"A {radius} {radius} 0"
        if large and first == last:
            # SVG omits an arc whose endpoints coincide. Split a nearly full
            # edge at its midpoint so rounding cannot erase the ring.
            midpoint = pt(r, (start + end) / 2)
            return f"{first} {arc} 0 {sweep} {midpoint} {arc} 0 {sweep} {last}"
        return f"{first} {arc} {large} {sweep} {last}"

    return f"M {edge(r_out, a0, a1, 1)} L {edge(r_in, a1, a0, 0)} Z"


def donut_chart(
    labels: Sequence[str],
    values: Sequence[float],
    colors: Sequence[str],
    *,
    width: int = 600,
    height: int = 300,
    text_color: str = _TEXT,
) -> str:
    """Render a donut chart with a legend as inline SVG.

    Args:
        labels: One label per slice.
        values: One value per slice; non-finite or negative values count as 0.
        colors: One colour per slice (cycled if shorter than ``labels``).
        width: viewBox width.
        height: viewBox height.
        text_color: Colour of the legend text.

    Returns:
        An ``<svg>`` string. If every value is zero, an empty-state chart.
    """
    n = min(len(labels), len(values))
    vals = _clean(values[:n])
    total = sum(vals)
    if n == 0 or total <= 0 or not colors:
        return _empty(width, height, "Distribution", text_color)
    row = 22
    # Every slice gets a legend row; grow the viewBox rather than drop entries.
    full_height = max(height, n * row + 24)
    cx, cy = height / 2 + 10, full_height / 2
    r_out = height / 2 - 12
    r_in = r_out * 0.6
    parts = [_open(width, full_height, "Distribution")]
    nonzero = [i for i in range(n) if vals[i] > 0]
    angle = 0.0
    for i in nonzero:
        pct = vals[i] / total * 100
        title = f"<title>{_esc(labels[i])}: {_esc(_fmt(vals[i]))} ({pct:.1f}%)</title>"
        fill = _esc(colors[i % len(colors)])
        if len(nonzero) == 1:
            # A single 360-degree arc is degenerate; draw a ring instead.
            mid = (r_out + r_in) / 2
            parts.append(
                f'<circle cx="{_num(cx)}" cy="{_num(cy)}" r="{_num(mid)}" fill="none" '
                f'stroke="{fill}" stroke-width="{_num(r_out - r_in)}">{title}</circle>'
            )
        else:
            sweep = vals[i] / total * 2 * math.pi
            parts.append(
                f'<path d="{_arc(cx, cy, r_out, r_in, angle, angle + sweep)}" '
                f'fill="{fill}">{title}</path>'
            )
            angle += sweep
    lx = cx + r_out + 32
    ly = cy - n * row / 2 + 12
    for i in range(n):
        y = ly + i * row
        parts.append(
            f'<rect x="{_num(lx)}" y="{_num(y - 10)}" width="12" height="12" rx="2" '
            f'fill="{_esc(colors[i % len(colors)])}"/>'
        )
        parts.append(
            _text(
                lx + 18,
                y,
                f"{labels[i]} ({_fmt(vals[i])})",
                anchor="start",
                size=12,
                color=text_color,
            )
        )
    parts.append("</svg>")
    return "".join(parts)
