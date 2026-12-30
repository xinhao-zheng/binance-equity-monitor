"""Portfolio equity, positions and drawdown · 组合净值、仓位与回撤。"""

from colorsys import hls_to_rgb
from functools import cache
from io import BytesIO
from pathlib import Path
from zlib import crc32

import numpy as np
from matplotlib import font_manager, rc_context
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from matplotlib.ticker import FormatStrFormatter
from PIL import Image

from . import HOUR, LOCAL
from .report import WINDOWS, Report, drawdown, next_sample, unit_curve

FONTS = Path(__file__).with_name("fonts")
BG, GRID, TEXT, WHITE = "#191A19", "#464947", "#CFD2D1", "#F1F0EA"
LONG, SHORT, EMPTY = "#7db2a7", "#b57f93", "#424b56"
ACCOUNT_ALPHA, MARKET_ALPHA, LABEL_ALPHA = 0.70, 0.40, 0.84
ACCOUNTS = ("#9ed8ff", "#e9c6fc", "#9ee1bb", "#f3bdc9", "#9fdee0", "#ced59d", "#b5c5f7", "#eec5a3")
MARKETS = {
    "QQQ": "#60a2d8",
    "SPY": "#c88197",
    "BTC": "#d58e58",
    "ETH": "#a397d0",
    "BNB": "#bfab57",
}
HEIGHTS = (3, 1, 1, 1, 1, 1, 3)


@cache
def _fonts():
    names = []
    for path in [
        FONTS / "Inter.ttf",
        FONTS / "JetBrainsMono.ttf",
        Path("C:/Windows/Fonts/NotoSansSC-VF.ttf"),
        Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
        Path("C:/Windows/Fonts/msyh.ttc"),
        Path("/System/Library/Fonts/PingFang.ttc"),
    ]:
        if path.is_file():
            font_manager.fontManager.addfont(path)
            names.append(font_manager.FontProperties(fname=path).get_name())
            if len(names) == 3:
                break
    return names + ["DejaVu Sans"]


def _style():
    return {
        "font.family": _fonts(),
        "axes.unicode_minus": False,
        "axes.edgecolor": GRID,
        "axes.facecolor": "#1E201F",
        "axes.titlecolor": WHITE,
        "axes.labelcolor": TEXT,
        "figure.facecolor": BG,
        "text.color": TEXT,
        "xtick.color": TEXT,
        "ytick.color": TEXT,
        "legend.facecolor": BG,
        "legend.edgecolor": GRID,
    }


def _time(slots):
    return np.asarray(slots, dtype="datetime64[ms]") + np.timedelta64(LOCAL.utcoffset(None), "ms")


def _timeline(values, minutes, breaks=None, *, bar_ms=None, legacy_end=0):
    times = []
    for t in sorted(values):
        if times:
            if bar_ms:
                expected = times[-1] + (HOUR if times[-1] < legacy_end else bar_ms)
            elif breaks is not None:
                expected = breaks.get(t, t)
            else:
                expected = next_sample(times[-1], minutes)
            if expected < t:
                times.append(expected)  # One gap breaks the line.
        times.append(t)
    return times, _time(times)


def _values(times, series):
    return np.array([series.get(t, np.nan) for t in times], dtype=float)


def _plot(ax, x, y, **kwargs):
    # Isolated observations have no line segment to draw.
    mask = np.isfinite(y)
    alone = mask & ~np.r_[False, mask[:-1]] & ~np.r_[mask[1:], False]
    if alone.any():
        kwargs.update(marker="o", markersize=3, markevery=np.flatnonzero(alone).tolist())
    return ax.plot(x, y, **kwargs)[0]


def _legend(ax, handles=None, colors=None, *, columns=1, framealpha=0.94):
    handles = handles if handles is not None else ax.get_legend_handles_labels()[0]
    legend = ax.legend(
        handles=handles, loc="upper left", frameon=True, ncol=columns, framealpha=framealpha
    )
    legend.get_frame().set_linewidth(0.8)
    if colors is None:
        colors = [line.get_color() for line in handles]
    for label, color, handle in zip(legend.get_texts(), colors, handles, strict=True):
        label.set_color(color)
        if handle.get_alpha() is not None:
            label.set_alpha(LABEL_ALPHA)


def _annotate(ax, x, y, line):
    """Offsets are in points. Omit the last value if the close is missing."""
    if np.isfinite(y).sum() < 2:
        return
    high, low = np.nanargmax(y), np.nanargmin(y)
    box = {"boxstyle": "round,pad=0.18", "facecolor": BG, "edgecolor": "none", "alpha": 0.76}

    def mark(index, text, dx, dy):
        ax.annotate(
            text,
            xy=(x[index], y[index]),
            xytext=(dx, dy),
            textcoords="offset points",
            ha="left",
            va="bottom" if dy > 0 else "top",
            color=line.get_color(),
            alpha=1 if line.get_color() == WHITE else (LABEL_ALPHA if index == -1 else 0.74),
            bbox=box,
            zorder=line.get_zorder() + (3 if index == -1 else 1.5),
        )

    if np.isfinite(y[-1]):
        mark(-1, f"last:{y[-1]:.1f}%", 5, -5)
    mark(high, f"max:{y[high]:.1f}%", 5, 5)
    mark(low, f"min:{y[low]:.1f}%", 5, -5)
    if np.isfinite(y[-1]):
        dd = ((1 + y[-1] / 100) / (1 + y[high] / 100) - 1) * 100
        mark(-1, f"({dd:.1f}%)", 50, -5)


def _equity(ax, x, net, dd, flow, equity, title, *, dd_alpha):
    buy = (flow > 0) & (flow > equity * 0.1 / 365)
    sell = flow < 0
    ax.scatter(x[buy], net[buy], marker="+", color=LONG, label="add", s=100, zorder=4)
    ax.scatter(x[sell], net[sell], marker="x", color=SHORT, label="reduce", s=100, zorder=4)
    line = _plot(ax, x, net, color=WHITE, zorder=3)
    _annotate(ax, x, net, line)
    ax.set_title(title, fontfamily="JetBrains Mono")
    ax.yaxis.set_major_formatter(FormatStrFormatter("%.2f%%"))
    right = ax.twinx()
    # Drawdown behind the curves preserves their colors.
    right.set_zorder(ax.get_zorder() - 1)
    ax.patch.set_visible(False)
    right.patch.set_visible(True)
    right.fill_between(x, dd, 0, color="#aeb3ba", alpha=dd_alpha, zorder=0)
    right.set_ylabel("dd2here (%)")
    right.yaxis.set_major_formatter(FormatStrFormatter("%.2f%%"))
    return line


def _account_color(index):
    if index < len(ACCOUNTS):
        return ACCOUNTS[index]
    # Keep additional accounts brighter than the benchmarks.
    return hls_to_rgb(((index - len(ACCOUNTS)) * 137.5 + 320) % 360 / 360, 0.77, 0.46)


def _comparison(ax, x, y, label, color, *, market=False):
    alpha = MARKET_ALPHA if market else ACCOUNT_ALPHA
    line = _plot(ax, x, y, color=color, label=label, alpha=alpha, zorder=2 if market else 2.5)
    _annotate(ax, x, y, line)
    return line


def _market_color(source):
    """Bind color to the underlying across aliases, venues and display order."""
    asset = source.split(":")[-1].removesuffix("USDT")
    if asset in ("QQQB", "SPYB"):
        asset = asset[:-1]
    if asset in MARKETS:
        return MARKETS[asset]
    return hls_to_rgb(crc32(asset.encode()) % 360 / 360, 0.51, 0.20)


def _markets(ax, r):
    start = r.market_start
    for label, prices in r.prices.items():
        color = _market_color(r.markets.get(label, label))
        if not prices:
            yield Line2D([], [], color=color, alpha=MARKET_ALPHA, label=f"{label} (N/A)")
            continue
        stamps = prices.keys() | {r.close}
        times, x = _timeline(stamps, (0,), bar_ms=r.bar_ms, legacy_end=r.legacy_end)
        if times[0] > start:
            label += "*"
        y = (_values(times, prices) / prices[times[0]] - 1) * 100
        yield _comparison(ax, x, y, label, color, market=True)


def _dots(ax, line):
    """Space dots in pixels so the pattern stays constant across windows."""
    points = ax.transData.transform(line.get_xydata())
    if not np.isfinite(points[:, 1]).any():
        return
    left, bottom, width, height = ax.bbox.bounds
    xs = np.arange(left + 3, left + width, 7)
    ys = np.arange(bottom + 3, bottom + height, 7)
    top = np.interp(xs, points[:, 0], points[:, 1], left=np.nan, right=np.nan)
    distance = top[None, :] - ys[:, None]
    row, col = np.nonzero(distance > 3)
    if len(row):
        coords = ax.transData.inverted().transform(np.column_stack([xs[col], ys[row]]))
        ax.set_autoscaley_on(False)
        ax.scatter(
            *coords.T,
            s=2.75,
            lw=0,
            c=WHITE,
            alpha=0.63 * np.exp(-distance[row, col] / 114),
            zorder=1.6,
            clip_on=True,
        )


def _title(r, net, dd, adjusted):
    interval = f"last {r.days} days" if r.days else "All days"
    label = f"equity-curve({interval})"
    if r.partial:
        label += " [partial]"
        if r.start == r.end:
            return label + "  [transfers pending]"
    if np.isfinite(net).sum() < 2:
        return label + "  [first observation]" if r.start == r.end else label + "  [insufficient data]"
    current = f"{dd[-1]:.2f}%" if np.isfinite(dd[-1]) else "—"
    title = f"{label} dd2here: {current} eq_max: {np.nanmax(net):.2f}%"
    return title if adjusted else title + "  [unadjusted]"


def _positions(axes, x, times, r):
    ratio, exposure, count, largest = axes

    def metric(name):
        return np.array([r.risk.get(t, {}).get(name, np.nan) for t in times])

    long, short = metric("long") / 100, metric("short") / 100
    empty = np.maximum(0, r.leverage_limit - long - short)
    ratio.stackplot(
        x,
        long,
        short,
        empty,
        labels=["Long", "Short", "Empty"],
        colors=[LONG, SHORT, EMPTY],
    )
    ratio.set_ylabel("Ratio")
    _legend(ratio, colors=[LONG, SHORT, TEXT])

    net = metric("net")
    exposure.fill_between(x, net.clip(min=0), 0, color=LONG, label="Long Exposure")
    exposure.fill_between(x, net.clip(max=0), 0, color=SHORT, label="Short Exposure")
    exposure.axhline(0, color=TEXT, linewidth=0.5)
    exposure.set_ylabel("Exposure (%)")
    exposure.yaxis.set_major_formatter(FormatStrFormatter("%.2f%%"))
    _legend(exposure, colors=[LONG, SHORT])

    for ax, key, scale, suffix, label in [
        (count, "count", 1, "Coins", "Count"),
        (largest, "max", 100, "Max", "Per-Coin Position (MAX)"),
    ]:
        for side, color in (("long", LONG), ("short", SHORT)):
            _plot(
                ax,
                x,
                metric(f"{side}_{key}") / scale,
                label=f"{side.title()} {suffix}",
                color=color,
                linewidth=2,
            )
        ax.set_ylabel(label)
        _legend(ax)


def draw_equity(r: Report):
    total = r.total
    times, x = _timeline(total, r.minutes, r.breaks)
    nav, adjusted = unit_curve(total, r.flows, changes=r.changes)
    net = (_values(times, nav) - 1) * 100
    dd = _values(times, drawdown(nav))
    equity = _values(times, total)
    flow = _values(times, r.flows)
    title = _title(r, net, dd, adjusted)
    proxy = Line2D([0], [0], color=WHITE, label=f"{r.portfolio}-Equity", linewidth=2)

    fig = Figure(figsize=(12, 18), dpi=100)
    FigureCanvasAgg(fig)
    axes = fig.subplots(7, 1, gridspec_kw={"height_ratios": list(HEIGHTS)})
    top, weights, bottom = axes[0], axes[5], axes[6]
    _equity(top, x, net, dd, flow, equity, title, dd_alpha=0.22)
    handles = [proxy]
    for i, (alias, balances) in enumerate(r.accounts.items()):
        color = _account_color(i)
        account_nav, account_adjusted = r.account_nav(alias)
        y = (_values(times, account_nav) - 1) * 100
        weight = np.divide(
            _values(times, balances), equity, out=np.full(len(times), np.nan), where=equity > 0
        )
        name = alias + (f"-{round(weight[-1] * 100, 4)}%" if np.isfinite(weight[-1]) else "")
        if not account_nav:
            name += " (N/A)"
        else:
            if min(account_nav) > r.start:
                name += "*"
            if not account_adjusted:
                name += " (raw)"
        handles.append(_comparison(top, x, y, name, color))
        _plot(weights, x, weight, label=alias, color=color, alpha=ACCOUNT_ALPHA, linewidth=2)
    handles.extend(_markets(top, r))
    columns = 2 if len(r.accounts) > 6 else 1
    _legend(top, handles, columns=columns, framealpha=0.78)
    _positions(axes[1:5], x, times, r)
    weights.set_ylabel("Strategy Position Ratio")
    _legend(weights, columns=columns)

    line = _equity(bottom, x, net, dd, flow, equity, title, dd_alpha=0.24)
    _legend(bottom, [proxy])
    for ax in axes[1:6]:
        ax.set_xlabel("Time")
    for ax in axes:
        alpha = 0.45 if ax is top else 0.42
        ax.grid(True, which="both", linestyle="--", linewidth=0.5, color=GRID, alpha=alpha, zorder=1)
        if len(times) == 1:
            ax.set_xlim(*_time([r.plot_start, r.end]))
    for ax in fig.axes:
        for tick in [*ax.get_xticklabels(), *ax.get_yticklabels()]:
            tick.set_fontfamily("JetBrains Mono")
    fig.tight_layout()
    _dots(bottom, line)
    return fig


def render(report: Report) -> bytes:
    with rc_context(_style()):
        fig = draw_equity(report)
        try:
            fig.canvas.draw()
            image = Image.fromarray(np.asarray(fig.canvas.buffer_rgba())[:, :, :3])
            out = BytesIO()
            image.save(out, "PNG")
            return out.getvalue()
        finally:
            fig.clear()


def render_set(report: Report) -> dict[str, bytes]:
    views = (report.window(days) for days in WINDOWS)
    return {view.name: render(view) for view in views}
