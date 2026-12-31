"""`dop compare --html`: the comparison and the wave trends as one self-contained HTML page.

The page holds its style and its charts inline (SVG), loads nothing and runs no script. It draws
only what `dop compare` computes: normalised values (per task, per size, shares). An unknown value
is a gap in a line and a dash in a table, never 0; measured and estimated cost have their own rows
and charts.
"""

from __future__ import annotations

import math
from html import escape
from typing import Any

# (key in a trend point, chart title, unit shown on the axis, whether the axis is a share)
MEASURES: list[tuple[str, str, str, bool]] = [
    ("cost_per_task", "Cost per task, measured", "$", False),
    ("cost_per_task_estimated", "Cost per task, estimated", "~$", False),
    ("cost_per_size", "Cost per size, measured", "$", False),
    ("cost_per_size_estimated", "Cost per size, estimated", "~$", False),
    ("minutes_per_task", "Time per task (median)", "min", False),
    ("failed_attempt_share", "Share of attempts that failed a gate", "%", True),
    ("review_rounds_per_task", "Review rounds per task", "", False),
    ("defect_share", "Defects after the run (share of judged tasks)", "%", True),
    ("rework_cost_per_judged_task", "Rework cost per judged task", "$", False),
    ("human_minutes_per_judged_task", "Human minutes per judged task", "min", False),
]

# colour-blind-safe series colours; light and dark share them, the page sets the surface
PALETTE = ["#4c78a8", "#e45756", "#54a24b", "#f2a93b", "#8e6bbf", "#2a9d8f", "#b07aa1", "#9c755f"]

STYLE = """
:root{color-scheme:light dark;--bg:#fff;--fg:#1d2330;--mute:#5c6577;--line:#d6dae3;--card:#f6f7fa;--mark:#b3261e}
@media (prefers-color-scheme:dark){:root{--bg:#14171f;--fg:#e6e9f0;--mute:#9aa3b5;--line:#2c3342;--card:#1b1f2a;--mark:#ff8a80}}
body{font:14px/1.45 system-ui,sans-serif;background:var(--bg);color:var(--fg);margin:0 auto;padding:1.5rem;max-width:72rem}
h1{font-size:1.4rem;margin:0 0 .25rem}h2{font-size:1.1rem;margin:2rem 0 .5rem}h3{font-size:.95rem;margin:0 0 .25rem}
.sub{color:var(--mute);margin:0 0 1rem}table{border-collapse:collapse;margin:.5rem 0 1rem}
th,td{border:1px solid var(--line);padding:.25rem .6rem;text-align:right}th:first-child,td:first-child{text-align:left}
th{background:var(--card)}.ready{color:#2a9d8f}.notready{color:var(--mute)}
.charts{display:grid;grid-template-columns:repeat(auto-fill,minmax(22rem,1fr));gap:1rem}
.chart{background:var(--card);border:1px solid var(--line);border-radius:.4rem;padding:.6rem}
svg{width:100%;height:auto;display:block}svg text{fill:var(--mute);font:10px system-ui,sans-serif}
.axis{stroke:var(--line);stroke-width:1}.mark{stroke:var(--mark);stroke-dasharray:3 3;stroke-width:1}
.markhead{fill:var(--mark)}.empty{fill:var(--mute)}
.legend{display:flex;flex-wrap:wrap;gap:.2rem 1rem;margin:.5rem 0}.legend i{display:inline-block;width:.8rem;height:.2rem;margin-right:.3rem;vertical-align:middle}
.note{color:var(--mute);font-size:.85rem}
"""


def _num(value: float | None, prefix: str = "", suffix: str = "", digits: int = 4) -> str:
    """A figure as text; an unknown one is a dash."""
    if value is None:
        return "—"
    text = f"{value:.{digits}f}".rstrip("0").rstrip(".") if "." in f"{value:.{digits}f}" else f"{value}"
    return f"{prefix}{text}{' ' + suffix if suffix else ''}"


def _share(value: float | None) -> str:
    return "—" if value is None else f"{value:.0%}"


def _wave_label(run_id: str) -> str:
    """The short name of a wave on the axis: the id's suffix after the time."""
    return run_id.rsplit("-", 1)[-1][:6]


def _table(data: dict[str, Any], name: str, exp: dict[str, Any], per: str | None) -> str:
    arms = exp["arms"]
    ready = "ready to decide" if exp["ready_to_decide"] else "not ready to decide"
    klass = "ready" if exp["ready_to_decide"] else "notready"
    least = exp["min_samples_per_arm"]
    rows: list[tuple[str, list[str]]] = [
        ("samples (n)", [str(a["samples"]) for a in arms.values()]),
        ("outcomes", [", ".join(f"{k} {n}" for k, n in a["outcomes"].items()) or "—" for a in arms.values()]),
        ("cost, measured (sum)", [_num(a["cost_usd"]["measured"], "$") for a in arms.values()]),
        ("cost, estimated (sum)", [_num(a["cost_usd"]["estimated"], "~$") for a in arms.values()]),
        ("nodes of unknown cost", [str(a["cost_usd"]["unknown"]) for a in arms.values()]),
    ]
    if any(a["overcounted_attempts"] for a in arms.values()):
        rows.append(("resumed attempts counted too high", [str(a["overcounted_attempts"]) for a in arms.values()]))
    if per:
        rows += [
            (f"cost per {per}, measured", [_num(a["per"]["cost_usd"], "$") for a in arms.values()]),
            (f"cost per {per}, estimated", [_num(a["per"]["cost_usd_estimated"], "~$") for a in arms.values()]),
        ]
    rows += [
        ("time per task (median)", [_num(None if a["duration_ms"]["median"] is None else a["duration_ms"]["median"] / 60000, "", "min", 2) for a in arms.values()]),
        ("review rounds per task (mean)", [_num(a["review_rounds"]["mean"]) for a in arms.values()]),
        ("findings fixed", [str(a["findings"]["fixed"]) for a in arms.values()]),
        ("findings rejected", [str(a["findings"]["rejected"]) for a in arms.values()]),
    ]
    if any("feedback" in a for a in arms.values()):
        rows += [
            ("judged tasks", [str(a["feedback"]["judged"]) if "feedback" in a else "—" for a in arms.values()]),
            ("later defects (tasks)", [str(a["feedback"]["defect_tasks"]) if "feedback" in a else "—" for a in arms.values()]),
            ("escaped defect rate", [_share(a["feedback"]["escaped_defect_rate"]) if "feedback" in a else "—" for a in arms.values()]),
        ]
    head = "".join(f"<th>{escape(arm)}</th>" for arm in arms)
    body = "".join(
        f"<tr><td>{escape(label)}</td>{''.join(f'<td>{escape(c)}</td>' for c in cells)}</tr>" for label, cells in rows
    )
    left_out = exp.get("left_out") or {}
    left_note = ""
    if left_out.get("total"):
        total = left_out["total"]
        reasons = ", ".join(f"{n} {k}" for k, n in (left_out.get("by_reason") or {}).items())
        noun = "run" if total == 1 else "runs"
        left_note = f" · left out {total} {noun} ({escape(reasons)})"
    return (
        f'<h3>{escape(name)} <span class="{klass}">· {ready}</span></h3>'
        f'<p class="note">source {escape(exp["source"])} · min samples per arm {least if least else "—"}{left_note}</p>'
        f"<table><tr><th></th>{head}</tr>{body}</table>"
    )


def _scale(known: list[float]) -> list[float]:
    """The ticks of a chart's axis, from 0 to the first round value that holds every known one.

    Three to five ticks, each a multiple of 1, 2, 2.5 or 5 times a power of ten, so the axis
    of a share ends at 1 at the latest.
    Without a value above 0 the axis has the one tick 0."""
    highest = max(known, default=0.0)
    if highest <= 0:
        return [0.0]
    power = 10.0 ** math.floor(math.log10(highest / 4))
    step = next(m * power for m in (1, 2, 2.5, 5, 10) if m * power * 4 >= highest * (1 - 1e-9))
    count = math.ceil(highest / step - 1e-9)
    return [round(step * i, 10) for i in range(max(count, 2) + 1)]


def _tick(value: float, step: float, is_share: bool) -> str:
    """A tick's text with as many decimals as its step needs, so no two ticks read alike."""
    shown = step * 100 if is_share else step
    digits = next((d for d in range(6) if abs(round(shown, d) - shown) < 1e-9), 6)
    return f"{value * 100:.{digits}f}%" if is_share else f"{value:.{digits}f}"


def _chart(
    title: str,
    key: str,
    unit: str,
    is_share: bool,
    trends: dict[str, Any],
    colours: dict[str, str],
) -> str:
    waves = trends["waves"]
    width, height, left, right, top, bottom = 360, 190, 44, 10, 16, 34
    n = len(waves)
    xs = [left + (width - left - right) * (i + 0.5) / n for i in range(n)]
    known = [p[key] for s in trends["series"] for p in s["points"] if p[key] is not None]
    if not known:
        return (
            f'<div class="chart"><h3>{escape(title)}</h3><svg viewBox="0 0 {width} 60" role="img" '
            f'aria-label="{escape(title)}: no value yet"><text class="empty" x="8" y="34">'
            "no value in any wave: a gap, not 0</text></svg></div>"
        )
    ticks = _scale(known)
    top_value = ticks[-1] or 1.0

    def y(v: float) -> float:
        return top + (height - top - bottom) * (1 - v / top_value)

    def exact(v: float) -> str:
        return f"{v:.1%}" if is_share else f"{v:.2f}"

    out = [f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="{escape(title)}">']
    for v in ticks:
        out.append(f'<line class="axis" x1="{left}" x2="{width - right}" y1="{y(v):.1f}" y2="{y(v):.1f}"/>')
        out.append(f'<text x="{left - 4}" y="{y(v) + 3:.1f}" text-anchor="end">{_tick(v, top_value if len(ticks) == 1 else ticks[1], is_share)}</text>')
    if len(ticks) == 1:
        out.append(f'<text class="empty" x="{left + 6}" y="{top + 12}">0 in every wave with a value</text>')
    for i, wave in enumerate(waves):
        if all(p[key] is None for s in trends["series"] for p in [s["points"][i]]):
            out.append(
                f'<text x="{xs[i]:.1f}" y="{y(0) - 4:.1f}" text-anchor="middle"><title>no value in this wave</title>–</text>'
            )
        out.append(
            f'<text x="{xs[i]:.1f}" y="{height - bottom + 12}" text-anchor="middle">'
            f"<title>{escape(wave['run_id'])}</title>{escape(_wave_label(wave['run_id']))}</text>"
        )
    for mark in trends["marks"]:
        if mark["wave"] is None:
            continue
        x = xs[mark["wave"]] - 5 if mark["kind"] == "start" else xs[mark["wave"]] + 5
        label = f"{mark['expectation']}: {mark['kind']}" + (f" {mark['status']}" if "status" in mark else "")
        out.append(
            f'<g><title>{escape(label)}</title><line class="mark" x1="{x:.1f}" x2="{x:.1f}" y1="{top}" '
            f'y2="{height - bottom}"/><path class="markhead" d="M{x - 3:.1f} {top - 8} h6 l-3 6 z"/></g>'
        )
    for s in trends["series"]:
        colour = colours[s["name"]]
        run: list[str] = []
        pts = s["points"]
        for i, p in enumerate(pts):
            v = p[key]
            if v is None:
                continue
            tip = f"{s['name']} · {wave_id(waves, i)} · {exact(v)}{'' if is_share else ' ' + unit} · {p['tasks']} tasks"
            out.append(
                f'<circle cx="{xs[i]:.1f}" cy="{y(v):.1f}" r="3" fill="{colour}"><title>{escape(tip)}</title></circle>'
            )
        # a line joins only neighbouring waves that both have a value; a missing one breaks it
        for i in range(n - 1):
            a, b = pts[i][key], pts[i + 1][key]
            if a is not None and b is not None:
                run.append(
                    f'<line x1="{xs[i]:.1f}" y1="{y(a):.1f}" x2="{xs[i + 1]:.1f}" y2="{y(b):.1f}" '
                    f'stroke="{colour}" stroke-width="1.6"/>'
                )
        out.extend(run)
    out.append("</svg>")
    return f'<div class="chart"><h3>{escape(title)}</h3>{"".join(out)}</div>'


def wave_id(waves: list[dict[str, Any]], i: int) -> str:
    return str(waves[i]["run_id"])


def render_html(data: dict[str, Any], trends: dict[str, Any], *, title: str = "dop compare") -> str:
    """The page for `data` (`compare`) and `trends` (`wave_trends`)."""
    colours = {s["name"]: PALETTE[i % len(PALETTE)] for i, s in enumerate(trends["series"])}
    per = trends.get("per")
    parts = [
        "<!DOCTYPE html>",
        '<html lang="en"><head><meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width,initial-scale=1">',
        f"<title>{escape(title)}</title><style>{STYLE}</style></head><body>",
        f"<h1>{escape(title)}</h1>",
        (
            f'<p class="sub">{data["runs"]} runs · {data["tasks"]} tasks · {len(trends["waves"])} waves. '
        "Every value is per task, per size or a share. A dash or a break in a line is an unknown value, never 0. "
        "Measured and estimated cost are kept apart.</p>"
        ),
        "<h2>Experiments</h2>",
    ]
    # every wave point's tasks are among the runs' samples, so the run total covers the charts
    if data["overcounted_attempts"]:
        parts.insert(
            -1,
            f'<p class="note">{data["overcounted_attempts"]} resumed attempts are counted too high: their tokens '
            "and cost hold their session's earlier attempts again, and so do the figures and charts built on them.</p>",
        )
    if data["experiments"]:
        parts += [_table(data, name, exp, per) for name, exp in data["experiments"].items()]
    else:
        parts.append('<p class="note">no experiment in these runs</p>')
    parts.append("<h2>Trends per wave</h2>")
    if not trends["waves"]:
        parts.append('<p class="note">no wave run in these runs: nothing to draw a trend from</p>')
    else:
        legend = "".join(
            f'<span><i style="background:{colours[s["name"]]}"></i>{escape(s["name"])}</span>' for s in trends["series"]
        )
        parts.append(f'<div class="legend">{legend}</div>')
        if not per:
            parts.append('<p class="note">cost per size needs <code>--per &lt;recorded output&gt;</code>.</p>')
        if trends["marks"]:
            parts.append(
                '<p class="note">Marks on the axis come from the expectation files: a mark at the left of a wave is '
                "an expectation's start commit, one at the right a status change or a verdict; hover for the id.</p>"
            )
        parts.append('<div class="charts">')
        for key, chart_title, unit, is_share in MEASURES:
            if key.startswith("cost_per_size") and not per:
                continue
            parts.append(_chart(chart_title, key, unit, is_share, trends, colours))
        parts.append("</div>")
        unplaced = [m for m in trends["marks"] if m["wave"] is None]
        if unplaced:
            names = ", ".join(sorted({f"{m['expectation']} ({m['kind']})" for m in unplaced}))
            parts.append(f'<p class="note">Not on the axis yet (no wave holds the commit): {escape(names)}</p>')
    parts.append("</body></html>")
    return "\n".join(parts)
