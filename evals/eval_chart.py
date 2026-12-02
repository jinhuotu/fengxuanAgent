"""用标准库为两批次生成可离线查看的 SVG。"""
from html import escape

CURRENT_COLOR = "#2457cb"
PREVIOUS_COLOR = "#9aa1ad"
WIDTH = 900
HEIGHT = 420
AXIS_X = 64
AXIS_TOP = 98
AXIS_BOTTOM = 350
AXIS_RIGHT = 875
TICKS = (0, 25, 50, 75, 100)
BAR_WIDTH = 38
BAR_OFFSET = 25
GROUP_WIDTH = 132
FIRST_GROUP = 132
COMPARISON_METRICS = (
    ("成功率", "A", "success_rate"), ("四步齐全率", "A", "four_step_rate"),
    ("标注率", "B", "annotation_rate"), ("精确率", "B", "precision"),
    ("资料利用率", "B", "utilization"), ("无越界率", "B", "no_violation_rate"),
)


# 做什么：将占比格式化为一致的文字标签
# 入参：零到一的比例或空值
# 返回：一位小数的百分比；无样本返回破折号
def format_percent(value):
    return "—" if value is None else f"{value:.1%}"


# 做什么：生成安全的居中文本 SVG 节点
# 入参：坐标、文字
# 返回：转义后的 SVG 文本
def svg_label(position_x, position_y, label):
    return f'<text x="{position_x}" y="{position_y}" text-anchor="middle">{escape(label)}</text>'


# 做什么：绘制百分比纵轴及辅助线
# 入参：无
# 返回：按显示顺序排列的 SVG 节点
def axis_nodes():
    nodes = []
    for tick in TICKS:
        position_y = AXIS_BOTTOM - (AXIS_BOTTOM - AXIS_TOP) * tick / TICKS[-1]
        nodes.append(f'<path d="M {AXIS_X} {position_y} H {AXIS_RIGHT}" stroke="#dddddd"/>')
        nodes.append(f'<text x="{AXIS_X - 8}" y="{position_y + 4}" text-anchor="end">{tick}%</text>')
    nodes.append(f'<path d="M {AXIS_X} {AXIS_TOP} V {AXIS_BOTTOM}" stroke="#999999"/>')
    return nodes


# 做什么：绘制一个占比和对应柱顶标签
# 入参：柱中心位置、比率、批次颜色
# 返回：SVG 节点；比例为空时只绘制破折号
def bar_nodes(center, value, color):
    if value is None:
        return [svg_label(center, AXIS_BOTTOM - 8, "—")]
    height = (AXIS_BOTTOM - AXIS_TOP) * value
    top = AXIS_BOTTOM - height
    return [f'<rect x="{center - BAR_WIDTH / 2}" y="{top}" width="{BAR_WIDTH}" height="{height}" fill="{color}"/>',
            svg_label(center, top - 7, format_percent(value))]


# 做什么：将同一指标的两批次并排画出
# 入参：当前批次与对比批次的汇总
# 返回：六组柱及横轴指标文字
def metric_nodes(current, previous):
    nodes = []
    for index, (label, section, key) in enumerate(COMPARISON_METRICS):
        center = FIRST_GROUP + index * GROUP_WIDTH
        nodes.extend(bar_nodes(center - BAR_OFFSET, current[section][key], CURRENT_COLOR))
        nodes.extend(bar_nodes(center + BAR_OFFSET, previous[section][key], PREVIOUS_COLOR))
        nodes.append(svg_label(center, AXIS_BOTTOM + 26, label))
    return nodes


# 做什么：生成有标题、图例、纵轴的 900×420 对比图
# 入参：两个批次名和各自的汇总
# 返回：完整 SVG 文本
def render_svg(batch, current, compare, previous):
    title = f"引用核对评测对比 · {batch} / {compare}"
    nodes = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{HEIGHT}" viewBox="0 0 {WIDTH} {HEIGHT}">',
        f"<title>{escape(title)}</title>",
        '<rect width="100%" height="100%" fill="white"/>',
        '<g font-family="sans-serif" font-size="12" fill="#252932">',
        f'<text x="{WIDTH / 2}" y="32" text-anchor="middle" font-size="20">{escape(title)}</text>',
        f'<rect x="210" y="49" width="14" height="14" fill="{CURRENT_COLOR}"/>',
        f'<text x="232" y="61">{escape(batch)}</text>',
        f'<rect x="500" y="49" width="14" height="14" fill="{PREVIOUS_COLOR}"/>',
        f'<text x="522" y="61">{escape(compare)}</text>',
    ]
    nodes.extend(axis_nodes())
    nodes.extend(metric_nodes(current, previous))
    nodes.extend(("</g>", "</svg>"))
    return "\n".join(nodes) + "\n"
