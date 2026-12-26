# -*- coding: utf-8 -*-
"""交付前自检：日报完整性 + 差异注入 + 链接正确性 + 定时任务配置。"""
import argparse
import csv
import html
import json
import pathlib
import re
import sys

parser = argparse.ArgumentParser(description="检查已生成的日报")
parser.add_argument("--project", type=pathlib.Path, default=pathlib.Path(__file__).resolve().parents[1])
base = parser.parse_args().project.resolve()
sys.path.insert(0, str(base / "vendor"))
sys.path.insert(0, str(base / "scripts"))
from bs4 import BeautifulSoup  # noqa: E402
import run_daily as rd  # noqa: E402

try:
    snapshot, blacklist, watchlist = rd.list_state.inspect_lists(base / "data")
    ann = rd.list_state.read_document(base / "data" / "annotations.json", {"repos": {}})
    notes_doc = rd.list_state.read_document(base / "data" / "community_notes.json", None)
except (OSError, rd.list_state.StateError) as exc:
    print("FAIL  名单或注解无法读取：%s" % exc)
    raise SystemExit(1)

h = (base / "data" / "latest.html").read_text(encoding="utf-8")

def _section(text, period):
    marker = '<section class="sec" id="%s">' % period
    start = text.find(marker)
    return text[start:text.find("</section>", start)] if start != -1 else ""


def _boards(text):
    """只取三个榜单板块，避免混入拓展发现卡片。"""
    return "".join(_section(text, p) for p in ("daily", "weekly", "monthly"))


board_html = _boards(h)

checks = []
checks.append(("日报含差异区块", 'id="diff"' in h))
checks.append(("差异区块在正文之前", h.find("<main>") < h.find('id="diff"') < h.find("<footer>")))
checks.append(("无「待补注解」占位", "还没写人话介绍" not in h))
checks.append(("无「待补标签」", "待补标签" not in h))
links = re.findall(r'<a class="repo" href="([^"]+)"', board_html)
raw_peek = json.loads((base / "data" / "last_raw.json").read_text(encoding="utf-8"))
blocked_keys = {k.lower() for k in blacklist["repos"]}
watch_list = set(watchlist["repos"])
hidden_keys = blocked_keys | {k.lower() for k in watch_list}
all_keys = ["%s/%s" % (r["owner"], r["name"])
            for p in raw_peek["periods"].values() for r in p["repos"]]
# 已关注的项目不再出现在榜单/拓展模块里，统一挪到末尾的「关注项目动态」
shown_keys = [k for k in all_keys if k.lower() not in hidden_keys]
expected_cards = len(shown_keys)
checks.append(("卡片数 = %d（屏蔽或关注 %d 个榜位）"
               % (expected_cards, len(all_keys) - expected_cards),
               len(links) == expected_cards))
checks.append(("每张卡片都有圆形 × 按钮", board_html.count('class="blk"') == expected_cards))
checks.append(("无 trending 前缀错误链接", not any(u.startswith("https://github.com/trending/") for u in links)))
board_urls_ok = True
for period in ("daily", "weekly", "monthly"):
    rows = raw_peek["periods"][period]["repos"]
    expected = ["https://github.com/%s/%s" % (r["owner"], r["name"]) for r in rows
                if r["owner"] + "/" + r["name"] in shown_keys]
    actual = re.findall(r'<a class="repo" href="([^"]+)"', _section(h, period))
    board_urls_ok &= sorted(actual) == sorted(expected)
checks.append(("各榜链接与可见仓库根路径逐一对应", board_urls_ok))
checks.append(("无模板占位符残留", not re.search(r"\{\{[A-Z_]+\}\}", h)))

raw = raw_peek
if not isinstance(ann.get("repos"), dict):
    print("FAIL  annotations.json 缺少有效的 repos 对象")
    raise SystemExit(1)
keys = {f'{r["owner"]}/{r["name"]}' for p in raw["periods"].values() for r in p["repos"]}
ann_by_key = {k.lower(): v for k, v in ann["repos"].items()}
uncovered = [k for k in keys if not (ann_by_key.get(k.lower()) or {}).get("intro")]
checks.append(("全部仓库都有 intro", not uncovered))
tag_bad = [k for k in keys if len((ann_by_key.get(k.lower()) or {}).get("tags") or []) != 2]
checks.append(("每个仓库恰好 2 个标签", not tag_bad))

banned = ["赋能", "助力", "一站式", "生态", "闭环", "解决方案", "降本增效", "开启新时代"]
texts = [(ann_by_key.get(k.lower()) or {}).get("intro") or "" for k in keys]
checks.append(("intro 无禁用营销词", not any(b in t for b in banned for t in texts)))
checks.append(("intro 无感叹号", not any("！" in t or "!" in t for t in texts)))
checks.append(("intro 无「它是一款」模板腔", not any("它是一款" in t for t in texts)))
long_ones = [t for t in texts if len(t) > 80]
checks.append(("intro 均为一句话（<=80 字）", not long_ones))

# 历史统计：CSV + 卡片上的「上榜 日/周/月」小字 + 新进榜/重回榜标记
state_file = base / "data" / "diff" / "latest.json"
state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {"diff": {}}

# 从原始批次独立复算，不依赖生成器的按天归并或首次判定。
cur_date = raw_peek["fetched_at"][:10]
current_at = rd.watch_tracking.parse_time(raw_peek["fetched_at"])
status_path = base / "data" / "run_status.json"
status = json.loads(status_path.read_text(encoding="utf-8")) if status_path.exists() else {}
excluded = set(status.get("excluded_batches", []))
periods = ("daily", "weekly", "monthly")
appearances = {}
prior_keys = set()
archives = list((base / "data" / "snapshots").glob("*.json"))
for path in archives + [base / "data" / "last_raw.json"]:
    batch = json.loads(path.read_text(encoding="utf-8-sig"))
    if rd.validate_snapshot(batch) or batch["fetched_at"] in excluded:
        continue
    stamp = rd.watch_tracking.parse_time(batch["fetched_at"])
    if stamp > current_at:
        continue
    for p in periods:
        for repo in batch["periods"][p]["repos"]:
            key = (repo["owner"] + "/" + repo["name"]).lower()
            appearances.setdefault(key, {name: set() for name in periods})[p].add(batch["fetched_at"][:10])
            if stamp < current_at:
                prior_keys.add(key)
stats = {}
for key, dates in appearances.items():
    days = set().union(*dates.values())
    counts = {p: len(dates[p]) for p in periods}
    stats[key] = dict(counts, total=sum(counts.values()), first=min(days), last=max(days))
expected_new = set()
added_entries = first_entries = back_entries = 0
has_previous = bool(state.get("prev_at"))
visible_diff = (state.get("diff") or {}) if has_previous else {}
for v in visible_diff.values():
    expected_new.update(k for k in v.get("added") or []
                        if k.lower() not in prior_keys and k.lower() not in blocked_keys)
    for k in v.get("added") or []:
        # 只统计真正会渲染出来的：黑名单和已关注的卡片都不显示，也就没有徽标
        if k.lower() in hidden_keys:
            continue
        added_entries += 1
        if k.lower() in prior_keys:
            back_entries += 1
        else:
            first_entries += 1
csv_path = base / "data" / "stats.csv"
checks.append(("统计表存在且行数 = %d" % len(stats), csv_path.exists()))
csv_rows = []
header = None
if csv_path.exists():
    with csv_path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        header, csv_rows = reader.fieldnames, list(reader)
checks.append(("CSV 行数 = 仓库数", len(csv_rows) == len(stats)))
checks.append(("CSV 表头完整", header == [
    "仓库", "日榜次数", "周榜次数", "月榜次数", "合计",
    "首见日期", "最近日期", "语言", "链接", "已屏蔽"]))
expected_counts = {k: tuple(str(s[p]) for p in (*periods, "total", "first", "last"))
                   for k, s in stats.items()}
actual_counts = {(r.get("仓库") or "").lower(): tuple(r.get(p) for p in
                 ("日榜次数", "周榜次数", "月榜次数", "合计", "首见日期", "最近日期")) for r in csv_rows}
checks.append(("CSV 计数与快照一致", actual_counts == expected_counts))

# 卡片版式：第一行只有项目名，第二行是徽标 / 语言 / 按钮
cards_html = re.findall(r'<li class="card">.*?</li>', board_html, re.S)
layout_bad = 0
for card in cards_html:
    mhead = re.search(r'<div class="card-head">(.*?)</div>', card, re.S)
    msub = re.search(r'<div class="card-sub">(.*?)</div>', card, re.S)
    if not mhead or not msub:
        layout_bad += 1
        continue
    if not re.fullmatch(r'\s*<a class="repo".*?</a>\s*', mhead.group(1), re.S):
        layout_bad += 1
    sub = msub.group(1)
    if sub.count('class="wt"') != 1 or sub.count('class="blk"') != 1:
        layout_bad += 1
checks.append(("项目名独占一行、徽标/语言/按钮在第二行", layout_bad == 0))

badged = h.count(">新进榜</span>") + h.count(">重回榜</span>")
back_badged = h.count(">重回榜</span>")
checks.append(("进榜标记总数 = %d（按板块计）" % added_entries, badged == added_entries))
checks.append(("新进榜 %d / 重回榜 %d（按板块计）" % (first_entries, back_entries),
               badged - back_badged == first_entries and back_badged == back_entries
               and set(state.get("first_time") or []) == expected_new))

cards_html = re.findall(r'<li class="card">.*?</li>', board_html, re.S)
stat_bad = 0
for card in cards_html:
    mk = re.search(r'<a class="repo" href="https://github\.com/([^"/]+)/([^"]+)"', card)
    ms = re.search(r'上榜 <b[^>]*>日(\d+) · 周(\d+) · 月(\d+)</b>', card)
    if not mk or not ms:
        stat_bad += 1
        continue
    key = "%s/%s" % (mk.group(1), mk.group(2))
    s = stats.get(key.lower())
    if not s or (int(ms.group(1)), int(ms.group(2)), int(ms.group(3))) != \
            (s["daily"], s["weekly"], s["monthly"]):
        stat_bad += 1
checks.append(("每张卡片显示累计上榜次数且数值正确", stat_bad == 0))


# 排序：新进榜 -> 重回榜 -> 其余（组内保持名次）
order_ok = True
for period in ("daily", "weekly", "monthly"):
    ranks = []
    for card in re.findall(r'<li class="card">.*?</li>', _section(h, period), re.S):
        if ">新进榜</span>" in card:
            ranks.append(0)
        elif ">重回榜</span>" in card:
            ranks.append(1)
        else:
            ranks.append(2)
    if ranks != sorted(ranks):
        order_ok = False
checks.append(("各板块新进榜/重回榜已置前", order_ok))

# 日榜卡片的期星口径：有历史基线时用「近N日」，不再是 GitHub 的「今日 +N」
daily_sec = _section(h, "daily")
daily_cards = re.findall(r'<li class="card">.*?</li>', daily_sec, re.S)
recent_ok = True
for card in daily_cards:
    link = re.search(r'<a class="repo" href="https://github\.com/([^"]+)"', card)
    span = re.search(r'<span class="period-up" title="([^"]+)">(.*?)</span>', card, re.S)
    if not link or not span:
        recent_ok = False
        break
    title, label = span.groups()
    first = link.group(1) in expected_new
    if title.startswith("对比 "):
        recent_ok &= not first and "近" in label
    else:
        recent_ok &= "今日" in label and title.startswith("今天首次进榜" if first else "缺少可比的星数基线")
checks.append(("日榜卡片显示近N日新增（含基线标注）", recent_ok))
checks.append(("周榜/月榜仍保持 GitHub 的周月口径",
               all('class="card"' not in _section(h, period) or label in _section(h, period)
                   for period, label in (("weekly", "本周 +"), ("monthly", "本月 +")))))

disc_path = base / "data" / "discover.json"
ctx_path = base / "data" / "render_context.json"
if ctx_path.exists():
    # R2 之后 discover.json 是原始候选池；真正选定并展示的条目在 render_context 里。
    disc = (json.loads(ctx_path.read_text(encoding="utf-8")).get("discover") or {})
elif disc_path.exists():
    disc = json.loads(disc_path.read_text(encoding="utf-8"))
else:
    disc = None

# 关注名单有可能今天完全没有命中。独立用原榜和本批入选来源核对事实与页面。
watched = watch_list
sources = {key.lower() for key in all_keys}
sources.update(k.lower() for k in (disc or {}).get("watch_sources") or {})
sources.update(it["key"].lower() for mod in ((disc or {}).get("modules") or {}).values()
               for it in mod.get("items") or [] if it.get("key"))
expected_watch = {key for key in watched if key.lower() in sources}
wfacts_path = base / "data" / "watch_facts.json"
wfacts = (json.loads(wfacts_path.read_text(encoding="utf-8")).get("repos") or {}
          if wfacts_path.exists() else {})
wsec = _section(h, "watch")
checks.append(("每张卡片都有 ☆ 关注按钮", board_html.count('class="wt"') == expected_cards))
if watched:
    checks.append(("已关注的项目已移出榜单卡片", ">已关注</span>" not in board_html))
    checks.append(("关注动态仅在命中时统一在末尾", h.count('id="watch"') == int(bool(expected_watch))
                   and (not expected_watch or h.find('id="watch"') > h.find('id="discover"'))
                   and h.count('<div class="watch">') == int(bool(expected_watch))))
    targets = re.findall(r'<div class="watch-title"><a href="https://github\.com/([^"]+)"', wsec)
    checks.append(("关注区块列出今天出现的 %d 个关注项目" % len(expected_watch),
                   set(wfacts) == expected_watch and sorted(targets) == sorted(expected_watch)
                   and wsec.count("<li>") == len(expected_watch)))
    checks.append(("关注条目标出出现于哪些模块", wsec.count('class="mods"') == len(expected_watch)))
    notes = {k: (v or {}).get("note") for k, v in watchlist.get("repos", {}).items()}
    missing_notes = [k for k in watched if k in wfacts and not notes.get(k)]
    checks.append(("关注项目的建议说明已填写", not missing_notes))
    # 逐仓核对手写说明。HTML 解析器已解码实体，建议、其他仓库与版本摘录均不能代替正文。
    expected_changes = {key: entry["changes"].strip() for key, entry in watchlist["repos"].items()
                        if key in wfacts and rd.watch_tracking.current_changes(entry, wfacts[key], cur_date)}
    actual_changes = []
    for row in BeautifulSoup(wsec, "html.parser").select("li"):
        link = row.select_one(".watch-title a")
        key = (link.get("href") or "").removeprefix("https://github.com/") if link else ""
        for paragraph in row.select("p.changes"):
            if not paragraph.select_one(".ex"):
                actual_changes.append((key, paragraph.get_text().removeprefix("这段时间更新：").strip()))
    checks.append(("关注项目的更新说明已渲染（%d 条）" % len(expected_changes),
                   sorted(actual_changes) == sorted(expected_changes.items())))
    checks.append(("更新说明对应本批已核实的事实", all(
        wfacts.get(key, {}).get("date") == cur_date and wfacts[key].get("batch_id") == raw_peek["fetched_at"]
        and rd.watch_tracking.is_verified(wfacts[key]) for key, _ in actual_changes)))
    # 每条关注动态都要有一句「是什么」，避免只看名字想不起来
    ann_intro = {k: (v or {}).get("intro") for k, v in ann["repos"].items()}
    watch_li = re.findall(r"<div class=\"watch\">.*?</ul>", h, re.S)
    missing_what = []
    for block in watch_li:
        for li in re.findall(r"<li>(.*?)</li>", block, re.S):
            m = re.search(r'github\.com/([^"]+)"', li)
            key = m.group(1) if m else ""
            if ann_intro.get(key) and "<b>是什么：</b>" not in li:
                missing_what.append(key)
    checks.append(("关注项目都带一句「是什么」说明", not missing_what))
else:
    checks.append(("无关注项目时不渲染更新说明", not wfacts and 'id="watch"' not in h
                   and '<div class="watch">' not in h))

# 按钮服务脚本与自动拉起逻辑存在
checks.append(("按钮服务脚本存在", (base / "scripts" / "local_server.py").exists()))

# 使用原榜公开字段重新构建分享版，防止引入名单过滤、个人注解或额外脚本。
sys.path.insert(0, str(base.resolve() / "render"))
from build_report import share_report  # noqa: E402

share_path = base / "data" / "share" / (raw_peek["fetched_at"][:10] + ".html")
share = share_path.read_text(encoding="utf-8") if share_path.is_file() else ""
allowed = ("owner", "name", "lang", "total_stars", "description")
public = {"fetched_at": raw_peek["fetched_at"], "periods": {}}
for period in ("daily", "weekly", "monthly"):
    rows = raw_peek["periods"][period]["repos"]
    public["periods"][period] = {"repos": [{k: row.get(k) for k in allowed} for row in rows]}
checks.append(("分享版仅由当日三榜公开字段生成", share == share_report(public)))
checks.append(("分享版无交互脚本、按钮、名单元数据或本机服务地址",
               bool(share) and not re.search(r"<(?:script|button|iframe|form)\b|__GD_LISTS__|http://127\.0\.0\.1:", share, re.I)))

# 归档仅带计数，具体名单必须从同源交互页获取
checks.append(("末尾有名单同步区块与复制按钮",
               'id="gd-sync"' in h and 'id="gd-sync-btn"' in h
               and h.find('id="gd-sync"') > h.find("</footer>")))
_em = re.search(r'window\.__GD_LISTS__ = (\{.*?\});</script>', h, re.S)
embedded = json.loads(_em.group(1)) if _em else {}
checks.append(("名单计数与磁盘一致，归档不含完整名单、凭证和外部脚本",
               embedded.get("block_count") == len(blocked_keys)
               and embedded.get("watch_count") == len(watch_list)
               and embedded.get("revision") == snapshot["revision"]
               and embedded.get("history_id") == snapshot["history_id"]
               and set(embedded) == {"date", "revision", "history_id", "block_count", "watch_count",
                                     "instance", "server_port"}
               and not re.search(r"<script[^>]+src=", h)))

# 黑名单：卡片移除 + 板块末尾折叠列出（有黑名单时才校验）
if blocked_keys:
    leak = []
    for period in ("daily", "weekly", "monthly"):
        sec = _section(h, period)
        in_cards = {m.group(1).lower() for m in re.finditer(
            r'<li class="card">.*?https://github\.com/([^"]+).*?</li>', sec, re.S)}
        leak += [k for k in blocked_keys if k in in_cards]
    checks.append(("黑名单项目已从卡片移除", not leak))
    listed = True
    for period in ("daily", "weekly", "monthly"):
        sec = _section(h, period)
        expected = {(r["owner"] + "/" + r["name"]).lower() for r in raw["periods"][period]["repos"]} & blocked_keys
        folded = re.findall(r'<details class="blocked">(.*?)</details>', sec, re.S)
        found = re.findall(r'data-action="unblock" data-repo="([^"]+)"', "".join(folded))
        listed &= (sorted(k.lower() for k in found) == sorted(expected) and len(folded) == int(bool(expected)))
    checks.append(("各榜折叠清单严格等于原榜与屏蔽名单交集", listed))
else:
    checks.append(("无黑名单时不渲染屏蔽区块", 'class="blocked"' not in h))

# 差异模块：三张榜各自折叠，默认收起，详情缩进
diff_start = h.find('id="diff"')
seg = h[diff_start:h.find("</section>", diff_start)] if diff_start != -1 else ""
expected_details = 3 if has_previous else 0
checks.append(("差异模块符合本批基线（%d 个 details）" % expected_details,
               state.get("cur_at") == raw["fetched_at"] and "prev_at" in state
               and seg.count("<details>") == expected_details))
checks.append(("差异详情默认收起", not re.search(r"<details[^>]*\bopen", seg)))
soup = BeautifulSoup(h)
diff_secs = [s for s in soup.select("section") if s.attrs.get("id") == "diff"]
struct_ok = len(diff_secs) == 1
if struct_ok:
    dets = [d for d in diff_secs[0].iter_descendants() if d.tag == "details"]
    struct_ok = len(dets) == expected_details and all(
        any(c.tag == "summary" for c in d.children if not isinstance(c, str))
        and any(c.tag == "ul" for c in d.children if not isinstance(c, str))
        for d in dets)
if has_previous:
    checks.append(("每个折叠块含摘要行与明细列表", struct_ok))
else:
    checks.append(("首次运行明确说明对比基线", struct_ok and "首次运行，本次结果作为后续对比基线。" in seg))

# 拓展发现：按本批实际入选条目校验，区分有效空结果、来源失败和整体未取得。
disc_seg = _section(h, "discover")
if disc and disc.get("ok") is False and not disc.get("modules"):
    checks.append(("本批拓展未取得时明确降级，不沿用旧卡片",
                   'data-discover-status="failed"' in disc_seg and "本次未取得" in disc_seg
                   and 'class="card"' not in disc_seg and 'class="disc"' not in disc_seg))
elif disc is not None:
    mods = disc.get("modules") or {}
    names = rd.candidate_trial.ALL_MODULES
    blocks = disc_seg.split('<div class="disc">')[1:]
    checks.append(("拓展发现区块存在", bool(disc_seg)))
    checks.append(("拓展发现含 8 个模块", set(mods) == set(names) and len(blocks) == len(names)))
    want_titles = ["新项目速报", "求贡献榜", "PyPI 下载量", "npm 下载量",
                   "Hacker News", "Lobsters", "Product Hunt", "HelloGitHub"]
    checks.append(("8 个模块标题齐全", len(blocks) == len(want_titles)
                   and all(t in block for t, block in zip(want_titles, blocks))))
    expected = []
    module_ok = True
    for mid, block in zip(names, blocks):
        module = mods.get(mid) or {}
        rows = [it for it in (module.get("items") or []) if module.get("ok")
                and (it.get("key") or "").lower() not in hidden_keys]
        expected.extend(rows)
        urls = [html.unescape(url) for url in re.findall(r'<a class="repo" href="([^"]+)"', block)]
        empty = re.search(r'<p class="empty">([^<]+)</p>', block)
        module_ok &= (urls == [it.get("url") for it in rows] and bool(empty) == (not rows))
        if empty:
            module_ok &= empty.group(1).startswith("暂时取不到") == (not module.get("ok"))
    checks.append(("拓展发现的链接都是完整 URL", all(
        re.fullmatch(r'https?://[^/\s]+(?:/[^\s]*)?', str(it.get("url") or "")) for it in expected)))
    checks.append(("各模块条目与本批一致，空结果和失败均有明确说明", module_ok))
    pypi_mod = mods.get("pypi") or {}
    checks.append(("PyPI 成功时记录了 Python 项目数",
                   not pypi_mod.get("ok") or type(pypi_mod.get("py_repos")) is int))
    # 拓展发现也是豆腐块格式：card-head 单行项目名 + card-sub 第二行
    disc_cards = re.findall(r'<li class="card">.*?</li>', disc_seg, re.S)
    layout_bad = 0
    for card in disc_cards:
        mh = re.search(r'<div class="card-head">(.*?)</div>', card, re.S)
        ms = re.search(r'<div class="card-sub">(.*?)</div>', card, re.S)
        if not mh or not ms or not re.fullmatch(r'\s*<a class="repo".*?</a>\s*', mh.group(1), re.S):
            layout_bad += 1
    checks.append(("拓展发现卡片与三榜同版式（%d 张）" % len(disc_cards), layout_bad == 0))
    # 仓库类拓展卡片必须有中文说明（社区条目是英文原标题，不在此列）
    repo_cards = [c for c in disc_cards if 'class="wt"' in c and 'class="blk"' in c]
    no_cn = []
    for card in repo_cards:
        mi = re.search(r'<p class="intro">(.*?)</p>', card, re.S)
        text = mi.group(1) if mi else ""
        if not re.search(r"[\u4e00-\u9fff]", text) or "待补中文" in text:
            no_cn.append(text[:40])
    checks.append(("拓展仓库卡片都有中文说明（%d 张）" % len(repo_cards), not no_cn))
    # 能认出仓库的卡片要带 2 个标签
    tag_bad = 0
    for card in disc_cards:
        if 'class="dtag"' in card and "☆" not in card:
            continue
        tags = re.findall(r'<span class="tag">([^<]+)</span>', card)
        if len(tags) != 2:
            tag_bad += 1
    checks.append(("拓展仓库卡片都有 2 个标签", tag_bad == 0))
    # 新设备可以还没有社区注解文件。已有说明时按 URL 核对，防止串到另一条。
    community = [c for c in disc_cards if 'class="wt"' not in c]
    external_items = [it for it in expected if not it.get("key")]
    notes = (notes_doc or {}).get("items") or {}
    notes_ok = len(community) == len(external_items)
    for card, item in zip(community, external_items):
        if notes_doc is None:
            notes_ok &= bool(item.get("title")) and html.escape(item["title"]) in card
            continue
        intro = re.search(r'<p class="intro">(.*?)</p>', card, re.S)
        content = html.unescape(intro.group(1)) if intro else ""
        note = re.sub(r"\s+", " ", notes.get(item["url"]) or "").strip()
        notes_ok &= bool(re.search(r"[\u4e00-\u9fff]", content)) and content == note
    checks.append(("社区条目中文说明或首次展示的原标题正确（%d 张）" % len(community), notes_ok))
    # 能认出 GitHub 仓库的条目必须带 ☆ / ×，且数量对得上
    keyed = sum(bool(it.get("key")) for it in expected)
    external = [it.get("url") for it in external_items]
    buttons = [html.unescape(url) for url in re.findall(r'<button class="blk" data-url="([^"]+)"', disc_seg)]
    checks.append(("可追踪的拓展条目都带 ☆/×（%d 个）" % keyed,
                   len(disc_cards) == len(expected) and len(repo_cards) == keyed
                   and disc_seg.count('class="wt"') == keyed
                   and disc_seg.count('class="blk"') == keyed + len(external)))
    checks.append(("外链条目带对应的隐藏按钮（%d 个）" % len(external), buttons == external))
else:
    checks.append(("无拓展发现数据时不渲染该区块", 'id="discover"' not in h))

bad = 0
for name, ok in checks:
    print(("PASS  " if ok else "FAIL  ") + name)
    bad += 0 if ok else 1
print("-" * 50)
print("全部通过（%d 项）" % len(checks) if bad == 0 else "%d 项失败" % bad)
raise SystemExit(0 if bad == 0 else 1)
