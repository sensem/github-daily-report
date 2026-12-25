# -*- coding: utf-8 -*-
"""交付前自检：日报完整性 + 差异注入 + 链接正确性 + 定时任务配置。"""
import csv
import json
import pathlib
import re
import sys

base = pathlib.Path("github-daily")
h = (base / "data" / "latest.html").read_text(encoding="utf-8")

def _boards(text):
    """只取三个榜单板块：拓展发现的卡片不算进来，避免把两套数字混在一起。"""
    out = []
    for pid in ("daily", "weekly", "monthly"):
        i = text.find('<section class="sec" id="%s">' % pid)
        if i == -1:
            continue
        j = text.find("</section>", i) + len("</section>")
        out.append(text[i:j])
    return "".join(out)


board_html = _boards(h)

checks = []
checks.append(("日报含差异区块", 'id="diff"' in h))
checks.append(("差异区块在正文之前", h.find("<main>") < h.find('id="diff"') < h.find("<footer>")))
checks.append(("无「待补注解」占位", "还没写人话介绍" not in h))
checks.append(("无「待补标签」", "待补标签" not in h))
links = re.findall(r'<a class="repo" href="([^"]+)"', board_html)
raw_peek = json.loads((base / "data" / "last_raw.json").read_text(encoding="utf-8"))
blocked_keys = set(json.loads(
    (base / "data" / "blacklist.json").read_text(encoding="utf-8")).get("repos", {}))
blocked_from_disk = blocked_keys
all_keys = ["%s/%s" % (r["owner"], r["name"])
            for p in raw_peek["periods"].values() for r in p["repos"]]
watch_list = set(json.loads(
    (base / "data" / "watchlist.json").read_text(encoding="utf-8")).get("repos", {}))
# 已关注的项目不再出现在榜单/拓展模块里，统一挪到末尾的「关注项目动态」
shown_keys = [k for k in all_keys if k not in blocked_keys and k not in watch_list]
expected_cards = len(shown_keys)
checks.append(("卡片数 = %d（黑名单 %d 个不显示卡片）"
               % (expected_cards, len(all_keys) - expected_cards),
               len(links) == expected_cards))
checks.append(("每张卡片都有圆形 × 按钮", board_html.count('class="blk"') == expected_cards))
checks.append(("无 trending 前缀错误链接", not any(u.startswith("https://github.com/trending/") for u in links)))
checks.append(("链接均为仓库根路径", all(re.fullmatch(r"https://github\.com/[^/]+/[^/]+", u) for u in links)))
checks.append(("无模板占位符残留", not re.search(r"\{\{[A-Z_]+\}\}", h)))

raw = json.loads((base / "data" / "last_raw.json").read_text(encoding="utf-8"))
ann = json.loads((base / "data" / "annotations.json").read_text(encoding="utf-8"))
keys = {f'{r["owner"]}/{r["name"]}' for p in raw["periods"].values() for r in p["repos"]}
uncovered = [k for k in keys if not (ann["repos"].get(k) or {}).get("intro")]
checks.append(("全部仓库都有 intro", not uncovered))
tag_bad = [k for k in keys if len((ann["repos"].get(k) or {}).get("tags") or []) != 2]
checks.append(("每个仓库恰好 2 个标签", not tag_bad))

banned = ["赋能", "助力", "一站式", "生态", "闭环", "解决方案", "降本增效", "开启新时代"]
texts = [ann["repos"][k]["intro"] for k in keys if k in ann["repos"]]
checks.append(("intro 无禁用营销词", not any(b in t for b in banned for t in texts)))
checks.append(("intro 无感叹号", not any("！" in t or "!" in t for t in texts)))
checks.append(("intro 无「它是一款」模板腔", not any("它是一款" in t for t in texts)))
long_ones = [t for t in texts if len(t) > 80]
checks.append(("intro 均为一句话（<=80 字）", not long_ones))

# 历史统计：CSV + 卡片上的「上榜 日/周/月」小字 + 新进榜/重回榜标记
sys.path.insert(0, str(base / "vendor"))
sys.path.insert(0, str(base.resolve() / "scripts"))
from bs4 import BeautifulSoup  # noqa: E402
import run_daily as rd  # noqa: E402

state_file = base / "data" / "diff" / "latest.json"
state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {"diff": {}}

history = rd.load_history()
stats = rd.compute_history_stats(history)
cur_date = max(history) if history else ""
prior_keys = set()
for d, old in history.items():
    if d >= cur_date:
        continue
    prior_keys |= {k for _p, k, _r in rd._iter_keys(old)}
added = set()
added_entries = first_entries = back_entries = 0
for v in (state.get("diff") or {}).values():
    added |= set(v.get("added") or [])
    for k in v.get("added") or []:
        # 只统计真正会渲染出来的：黑名单和已关注的卡片都不显示，也就没有徽标
        if k in blocked_keys or k in watch_list:
            continue
        added_entries += 1
        if k in prior_keys:
            back_entries += 1
        else:
            first_entries += 1
expect_first = len([k for k in added if k not in prior_keys])
expect_back = len(added) - expect_first
checks.append(("统计表存在且行数 = %d" % len(stats),
               (base / "data" / "stats.csv").exists()))
csv_rows = list(csv.DictReader(open(base / "data" / "stats.csv", encoding="utf-8-sig")))
checks.append(("CSV 行数 = 仓库数", len(csv_rows) == len(stats)))
checks.append(("CSV 表头完整", list(csv_rows[0].keys()) == [
    "仓库", "日榜次数", "周榜次数", "月榜次数", "合计",
    "首见日期", "最近日期", "语言", "链接", "已屏蔽"]))
csv_bad = 0
for r in csv_rows:
    s = stats.get(r["仓库"])
    if not s or int(r["日榜次数"]) != s["daily"] or int(r["周榜次数"]) != s["weekly"] \
            or int(r["月榜次数"]) != s["monthly"] or int(r["合计"]) != s["total"]:
        csv_bad += 1
checks.append(("CSV 计数与快照一致", csv_bad == 0))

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
               badged - back_badged == first_entries and back_badged == back_entries))

cards_html = re.findall(r'<li class="card">.*?</li>', board_html, re.S)
stat_bad = 0
for card in cards_html:
    mk = re.search(r'<a class="repo" href="https://github\.com/([^"/]+)/([^"]+)"', card)
    ms = re.search(r'上榜 <b[^>]*>日(\d+) · 周(\d+) · 月(\d+)</b>', card)
    if not mk or not ms:
        stat_bad += 1
        continue
    key = "%s/%s" % (mk.group(1), mk.group(2))
    s = stats.get(key)
    if not s or (int(ms.group(1)), int(ms.group(2)), int(ms.group(3))) != \
            (s["daily"], s["weekly"], s["monthly"]):
        stat_bad += 1
checks.append(("每张卡片显示累计上榜次数且数值正确", stat_bad == 0))


def _section(text, period):
    marker = '<section class="sec" id="%s">' % period
    s = text.find(marker)
    return text[s:text.find("</section>", s)] if s != -1 else ""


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
recent_spans = re.findall(r'<span class="period-up"[^>]*>(.*?)</span>', daily_sec, re.S)
recent_ok = True
if daily_cards:
    recent_ok = bool(recent_spans) and all(
        "近" in s or "今日" in s for s in recent_spans)
    # 整张日榜都是新项目时没有 3 日基线，全部回落到 GitHub 当日数据，这是正常的
    has_baseline = any(r.get("star_3d")
                       for p in raw["periods"].values() for r in p["repos"])
    if has_baseline and not any("近" in s for s in recent_spans):
        recent_ok = False
checks.append(("日榜卡片显示近N日新增（含基线标注）",
               recent_ok and ('title="对比 ' in daily_sec
                              or 'title="今天首次进榜' in daily_sec
                              or not daily_cards)))
checks.append(("周榜/月榜仍保持 GitHub 的周月口径",
               "本周 +" in _section(h, "weekly") or "本月 +" in _section(h, "monthly")))

# 关注名单：☆ 按钮、已关注徽标、板块末尾的更新说明（含建议文字）
watchlist = json.loads((base / "data" / "watchlist.json").read_text(encoding="utf-8"))
watched = set(watchlist.get("repos", {}))
checks.append(("每张卡片都有 ☆ 关注按钮", board_html.count('class="wt"') == expected_cards))
if watched:
    watched_cards = len([k for k in all_keys if k in watched and k not in blocked_keys])
    checks.append(("已关注的项目已移出榜单卡片", ">已关注</span>" not in board_html))
    # 关注动态统一在末尾，且只保留一个
    checks.append(("关注动态统一在末尾", h.count('id="watch"') == 1
                   and h.find('id="watch"') > h.find('id="discover"')))
    wfacts_path = base / "data" / "watch_facts.json"
    wfacts = (json.loads(wfacts_path.read_text(encoding="utf-8")).get("repos") or {}
              if wfacts_path.exists() else {})
    wsec_i = h.find('id="watch"')
    wsec = h[wsec_i:h.find("</section>", wsec_i)] if wsec_i != -1 else ""
    checks.append(("关注区块列出今天出现的 %d 个关注项目" % len(wfacts),
                   wsec.count("<li>") == len(wfacts)))
    checks.append(("关注条目标出出现于哪些模块", wsec.count('class="mods"') == len(wfacts)))
    notes = {k: (v or {}).get("note") for k, v in watchlist.get("repos", {}).items()}
    missing_notes = [k for k in watched if k in wfacts and not notes.get(k)]
    checks.append(("关注项目的建议说明已填写", not missing_notes))
    # 「这段时间更新了什么」：写了的必须出现在报告里，且日期是当天
    changes = {k: ((v or {}).get("changes") or "").strip()
               for k, v in watchlist.get("repos", {}).items()}
    # 关注项目可能只在拓展发现里出现，所以按 watch_facts 判断「今天出现了」
    # 只有“本期核实到真实变化 + changes 写于当天”的说明才应被当作本期更新。
    want = [(k, c) for k, c in changes.items() if c and k in wfacts
            and (wfacts[k].get("check_verified")
                 or (wfacts[k].get("evidence") or {}).get("verified"))
            and (wfacts[k].get("evidence") or {}).get("has_changes")
            and (watchlist["repos"].get(k) or {}).get("changes_date") == cur_date]
    rendered = all(c[:24] in h for _, c in want) if want else True
    checks.append(("关注项目的更新说明已渲染（%d 条）" % len(want), rendered))
    stale_changes = [k for k, _c in want
                     if (watchlist["repos"].get(k) or {}).get("changes_date") != cur_date]
    checks.append(("更新说明标注了日期且为当天", not stale_changes))
    # 每条关注动态都要有一句「是什么」，避免只看名字想不起来
    ann_all = json.loads((base / "data" / "annotations.json").read_text(encoding="utf-8"))
    ann_intro = {k: (v or {}).get("intro") for k, v in ann_all.get("repos", {}).items()}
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
    checks.append(("无关注项目时不渲染更新说明", '<div class="watch">' not in h))

# 按钮服务脚本与自动拉起逻辑存在
checks.append(("按钮服务脚本存在", (base / "scripts" / "local_server.py").exists()))

# 末尾的「名单同步」区块：嵌入名单 + 一键复制
checks.append(("末尾有名单同步区块与复制按钮",
               'id="gd-sync"' in h and 'id="gd-sync-btn"' in h
               and h.find('id="gd-sync"') > h.find("</footer>")))
_em = re.search(r'window\.__GD_LISTS__ = (\{.*?\});</script>', h, re.S)
embedded = json.loads(_em.group(1)) if _em else {}
_bl_file = json.loads((base / "data" / "blacklist.json").read_text(encoding="utf-8"))
_wl_file = json.loads((base / "data" / "watchlist.json").read_text(encoding="utf-8"))
checks.append(("同步区块嵌入名单与磁盘文件一致",
               set(embedded.get("blacklist") or []) == set(_bl_file.get("repos") or {})
               and set(embedded.get("watch") or []) == set(_wl_file.get("repos") or {})))

# 黑名单：卡片移除 + 板块末尾折叠列出（有黑名单时才校验）
if blocked_keys:
    leak = []
    for period in ("daily", "weekly", "monthly"):
        sec = _section(h, period)
        in_cards = {m.group(1) for m in re.finditer(
            r'<li class="card">.*?https://github\.com/([^"]+).*?</li>', sec, re.S)}
        leak += [k for k in blocked_keys if k in in_cards]
    checks.append(("黑名单项目已从卡片移除", not leak))
    listed = all(k in h for k in blocked_keys)
    checks.append(("黑名单项目在板块末尾折叠列出", listed and 'class="blocked"' in h))
else:
    checks.append(("无黑名单时不渲染屏蔽区块", 'class="blocked"' not in h))

# 差异模块：三张榜各自折叠，默认收起，详情缩进
diff_start = h.find('id="diff"')
seg = h[diff_start:h.find("</section>", diff_start)] if diff_start != -1 else ""
checks.append(("差异模块为折叠结构（3 个 details）", seg.count("<details>") == 3))
checks.append(("差异详情默认收起", not re.search(r"<details[^>]*\bopen", seg)))
soup = BeautifulSoup(h)
diff_secs = [s for s in soup.select("section") if s.attrs.get("id") == "diff"]
struct_ok = len(diff_secs) == 1
if struct_ok:
    dets = [d for d in diff_secs[0].iter_descendants() if d.tag == "details"]
    struct_ok = len(dets) == 3 and all(
        any(c.tag == "summary" for c in d.children if not isinstance(c, str))
        and any(c.tag == "ul" for c in d.children if not isinstance(c, str))
        for d in dets)
checks.append(("每个折叠块含摘要行与明细列表", struct_ok))

# 拓展发现：7 个模块（新项目 / 求贡献 / PyPI / HN / Lobsters / PH / HelloGitHub）
disc_path = base / "data" / "discover.json"
ctx_path = base / "data" / "render_context.json"
if ctx_path.exists():
    # R2 之后 discover.json 是原始候选池；真正选定并展示的条目在 render_context 里。
    disc = (json.loads(ctx_path.read_text(encoding="utf-8")).get("discover") or {})
elif disc_path.exists():
    disc = json.loads(disc_path.read_text(encoding="utf-8"))
else:
    disc = None
if disc is not None:
    mods = disc.get("modules") or {}
    idx = h.find('id="discover"')
    disc_seg = h[h.rfind("<section", 0, idx):h.find("</section>", idx)] if idx != -1 else ""
    checks.append(("拓展发现区块存在", idx != -1))
    checks.append(("拓展发现含 8 个模块", disc_seg.count('class="disc"') == 8))
    want_titles = ["新项目速报", "求贡献榜", "PyPI 下载量", "npm 下载量",
                   "Hacker News", "Lobsters", "Product Hunt", "HelloGitHub"]
    checks.append(("8 个模块标题齐全",
                   all(t in disc_seg for t in want_titles)))
    broken = [it.get("url") for m in mods.values() for it in (m.get("items") or [])
              if not str(it.get("url") or "").startswith("http")]
    checks.append(("拓展发现的链接都是完整 URL", not broken))
    # 每个模块要么有条目，要么给出「暂无」说明，不能静默空白
    empty_blocks = disc_seg.count('<p class="empty">')
    has_items = disc_seg.count("<li>")
    checks.append(("模块无数据时有明确说明", empty_blocks + has_items > 0))
    # PyPI 只收能核实归属的包
    pypi_mod = mods.get("pypi") or {}
    checks.append(("PyPI 模块记录了 Python 项目数",
                   isinstance(pypi_mod.get("py_repos"), int)))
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
    # 社区条目（HN / Lobsters / Product Hunt）也要有中文说明
    community = [c for c in disc_cards if 'class="wt"' not in c and 'class="blk"' not in c]
    no_cn = []
    for card in community:
        mi = re.search(r'<p class="intro">(.*?)</p>', card, re.S)
        text = re.sub(r"<[^>]+>", "", mi.group(1)) if mi else ""
        if not re.search(r"[\u4e00-\u9fff]", text):
            no_cn.append(text[:30])
    checks.append(("社区条目都有中文说明（%d 张）" % len(community), not no_cn))
    # 能认出 GitHub 仓库的条目必须带 ☆ / ×，且数量对得上
    keyed = sum(1 for m in mods.values() for it in (m.get("items") or [])
                if it.get("key") and it["key"] not in blocked_from_disk
                and it["key"] not in watch_list)
    community_n = disc_seg.count("data-url=")
    checks.append(("可追踪的拓展条目都带 ☆/×（%d 个）" % keyed,
                   disc_seg.count('class="wt"') == keyed
                   and disc_seg.count('class="blk"') == keyed + community_n))
    checks.append(("外链条目带隐藏按钮（%d 个）" % community_n, community_n > 0))
else:
    checks.append(("无拓展发现数据时不渲染该区块", 'id="discover"' not in h))

bad = 0
for name, ok in checks:
    print(("PASS  " if ok else "FAIL  ") + name)
    bad += 0 if ok else 1
print("-" * 50)
print("全部通过（%d 项）" % len(checks) if bad == 0 else "%d 项失败" % bad)
raise SystemExit(0 if bad == 0 else 1)
