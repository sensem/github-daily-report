#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把采集到的 GitHub Trending 数据 + 注解 + 名单 + 差异，渲染成一份说人话的 HTML 日报。

用法:
    python3 build_report.py \
        --context render_context.json \
        --annotations annotations.json \
        --template assets/report_template.html \
        --out report.html

render_context.json 由 run_daily.py 生成，结构：
    {
      "date": "2026-11-23",
      "snap": { ...抓取结果，日榜 repo 里带 star_3d... },
      "added":  {"daily": ["owner/name", ...], ...},   # 本次新进榜（含重回）
      "first_time": ["owner/name", ...],               # 历史上从未出现过
      "stats": {"owner/name": {"daily": 3, "weekly": 9, "monthly": 8}},
      "blacklist": ["owner/name", ...],
      "watchlist": {"owner/name": {"note": "...", "changes": "...", ...}},
      "watch_facts": {"owner/name": {...}},
      "diff_html": "<section class=\\"sec\\" id=\\"diff\\">...</section>"
    }

annotations.json 结构（由 Agent 每次运行前填写）:
    {
      "summary": {"lead": "...", "daily": "...", "weekly": "...", "monthly": "..."},
      "repos": {"owner/name": {"intro": "一句话", "tags": ["a", "b"]}}
    }

本文件是上游版本的分支（github-daily/render/），已按本地需求改动：
1) 卡片版式：项目名独占第一行，语言标签与按钮在第二行的 card-sub 里；
2) 日榜卡片支持 star_3d，渲染「近N日 +X」而不是 GitHub 的当日数字；
3) intro / takeaway / lead 统一做 HTML 转义；
4) 整个页面一次渲染完成：卡片排序、黑名单折叠、关注动态、差异区块、名单同步区块
   都在这里出，调用方不再做 HTML 字符串拼接。
"""

import argparse
import html
import json
import os
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from watch_tracking import current_changes, is_verified

ORDER = ["daily", "weekly", "monthly"]

PERIOD_ICON = ('<svg viewBox="0 0 16 16" class="ic" aria-hidden="true"><path d="M8 .25a.75.75 0 0 1 '
               '.673.418l1.882 3.815 4.21.612a.75.75 0 0 1 .416 1.279l-3.046 2.97.719 4.192a.751.751 '
               '0 0 1-1.088.791L8 12.347l-3.766 1.98a.75.75 0 0 1-1.088-.79l.72-4.194L.818 6.374a.75.75 '
               '0 0 1 .416-1.28l4.21-.611L7.327.668A.75.75 0 0 1 8 .25Z"/></svg>')

STAR_ICON = ('<svg viewBox="0 0 16 16" class="ic" aria-hidden="true"><path d="M8 1.5a.75.75 0 0 1 .75.75V2'
             'h4.75a.75.75 0 0 1 .75.75v7a.75.75 0 0 1-.75.75h-1.5v2.25a.75.75 0 0 1-.75.75h-7a.75.75 0 '
             '0 1-.75-.75V7H2.75a.75.75 0 0 1-.75-.75v-4A.75.75 0 0 1 2.75 1.5H8Zm.75 1.5H3.5v4h5.25v-4Z'
             'm-5.25 7h5.25v2.25h-5.25v-2.25Z"/></svg>')

FORK_ICON = ('<svg viewBox="0 0 16 16" class="ic" aria-hidden="true"><path d="M5 3.25a.75.75 0 1 1-1.5 0 '
             '.75.75 0 0 1 1.5 0Zm0 4a.75.75 0 1 1-1.5 0 .75.75 0 0 1 1.5 0Zm-.75 3.25a.75.75 0 1 0 '
             '0-1.5.75.75 0 0 0 0 1.5Zm3.75 1.75a.75.75 0 1 0 0-1.5.75.75 0 0 0 0 1.5Zm1.5-5.5a.75.75 '
             '0 1 1-1.5 0 .75.75 0 0 1 1.5 0ZM5 10.75a.75.75 0 1 0 0-1.5.75.75 0 0 0 0 1.5Zm6.75.25a'
             '.75.75 0 1 0 0-1.5.75.75 0 0 0 0 1.5Zm-3-9.75a.75.75 0 1 0 0-1.5.75.75 0 0 0 0 1.5Z"/>'
             '</svg>')

BADGE_NEW = ('<span style="flex:none;font-size:11px;font-weight:600;color:#0f6b5f;'
             'background:#dff0e8;border:1px solid #a9d3c3;border-radius:20px;'
             'padding:1px 8px;white-space:nowrap">新进榜</span>')
BADGE_BACK = ('<span style="flex:none;font-size:11px;font-weight:600;color:#8a6d1f;'
              'background:#fbf1d9;border:1px solid #e3cd97;border-radius:20px;'
              'padding:1px 8px;white-space:nowrap">重回榜</span>')
BADGE_WATCH = ('<span style="flex:none;font-size:11px;font-weight:600;color:#2f4a6d;'
               'background:#e8eefa;border:1px solid #c3d2ec;border-radius:20px;'
               'padding:1px 8px;white-space:nowrap">已关注</span>')


def _esc(s):
    return html.escape(str(s if s is not None else ""))


def _fmt(n):
    """12345 -> '12,345'"""
    if n is None:
        return "—"
    return f"{int(n):,}"


def _clean_multi(s):
    return re.sub(r"\s+", " ", s or "").strip()


# --------------------------------------------------------------------------
# 卡片
# --------------------------------------------------------------------------

def _period_span(r, period_label, period_key="", first=False):
    """星数怎么显示：日榜优先用 star_3d（近N日快照差），其余用 GitHub 的窗口数字。"""
    st = r.get("star_3d") or {}
    delta = st.get("delta")
    if isinstance(delta, int):
        window = st.get("window") or 3
        label = "近%d日" % window
        title = _esc("对比 %s 的快照（%d 天前）" % (st.get("base") or "—", window))
        return ('<span class="period-up" title="%s">%s%s +%s</span>'
                % (title, PERIOD_ICON, label, _fmt(delta)))
    stars = _fmt(r.get("period_stars"))
    title = ""
    if period_key == "daily":
        reason = "今天首次进榜，暂无基线" if first else "缺少可比的星数基线"
        title = f' title="{reason}，显示 GitHub 当日数据"'
    return '<span class="period-up"%s>%s%s +%s</span>' % (title, PERIOD_ICON, period_label, stars)


def _stat_span(s):
    return ('<span class="dim" style="color:#6b675f">上榜 '
            '<b style="color:#0f6b5f">日%d · 周%d · 月%d</b></span>'
            % (s.get("daily", 0), s.get("weekly", 0), s.get("monthly", 0)))


def _watch_button(key):
    return ('<button class="wt" type="button" data-repo="%s" '
            'title="加入关注名单：下次上榜时给出更新说明">☆</button>'
            % _esc(key))


def _block_button(key):
    return ('<button class="blk" type="button" data-repo="%s" title="不想再看到它，加入黑名单">×</button>'
            % _esc(key))


def build_card(r, annotations, period_label, period_key, added, first_time,
               watched, stats):
    key = f"{r['owner']}/{r['name']}"
    ann = annotations.get("repos", {}).get(key.lower(), {})
    intro = _clean_multi(ann.get("intro", "")) if ann else ""
    tags = ann.get("tags", []) if ann else []
    intro_html = (_esc(intro) if intro
                  else "<span class='missing'>（这条还没写人话介绍，待补）</span>")
    tags = tags or ["待补标签"]
    tags_html = "".join(f'<span class="tag">{_esc(t)}</span>' for t in tags[:2])

    badges = ""
    if key in added:
        badges += BADGE_NEW if key in first_time else BADGE_BACK

    lang = _esc(r.get("lang") or "—")
    repo_label = f"{_esc(r['owner'])}<span class=\"slash\">/</span>{_esc(r['name'])}"
    stat_html = _stat_span(stats[key.lower()]) if key.lower() in stats else ""

    return f"""
            <li class="card">
              <div class="card-head"><a class="repo" href="{_esc(r['url'])}" target="_blank" rel="noopener">{repo_label}</a></div>
              <div class="card-sub">{badges}<span class="lang">{lang}</span><span class="sub-gap"></span>{_watch_button(key)}{_block_button(key)}</div>
              <p class="intro">{intro_html}</p>
              <div class="tags">{tags_html}</div>
              <div class="meta">
                {_period_span(r, period_label, period_key, first=key in first_time)}
                <span class="dim">{STAR_ICON}{_fmt(r.get("total_stars"))} 星</span>
                <span class="dim">{FORK_ICON}{_fmt(r.get("forks"))} 分支</span>
                {stat_html}
              </div>
            </li>
            """


# --------------------------------------------------------------------------
# 已屏蔽列表 / 关注动态
# --------------------------------------------------------------------------

def _blocked_html(keys):
    items = "".join(
        '<li><span class="blocked-name"><a href="https://github.com/%s" target="_blank" '
        'rel="noopener">%s</a></span>'
        '<button type="button" class="row-act" data-action="watch" data-repo="%s" '
        'title="解除屏蔽并转为关注（原备注若保留则恢复）">转为关注</button>'
        '<button type="button" class="row-act" data-action="unblock" data-repo="%s" '
        'title="解除屏蔽，恢复普通卡片">解除</button></li>'
        % (_esc(k), _esc(k), _esc(k), _esc(k)) for k in keys)
    return ('<details class="blocked"><summary>已屏蔽 %d 个仓库（点击展开，可在对话里解除）</summary>'
            '<ul>%s</ul></details>' % (len(keys), items))


_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def _release_excerpt(f, limit=3):
    """从版本说明里挑可读要点，作为没写人工说明时的兜底。

    只认本次核实成功、且确实是上次之后的新版本；安装步骤、使用教程、感谢名单
    不是“更新了什么”，不得拿来充数。
    """
    ev = f.get("evidence") or {}
    if not (ev.get("verified") and ev.get("release_new") and not ev.get("first_baseline")):
        return []
    rel = f.get("release") or {}
    body = (rel.get("body") or "").strip()
    if not body:
        return []
    skip_section = False
    skip_words = ("install", "setup", "getting started", "quick start", "how to use",
                  "usage", "requirements", "license", "contributing", "thanks", "credits",
                  "安装", "快速开始", "使用说明", "如何使用", "贡献", "致谢", "许可证")
    install_line = re.compile(
        r"^(?:npm|pnpm|yarn|pip|pipx|uv|brew|docker|git|go|cargo|composer|gem|conda|mamba)\s+"
        r"(?:install|add|run|clone|get|build|exec|i)\b|^(?:download|安装|升级|clone)\b", re.I)
    out = []
    for raw in body.splitlines():
        line = raw.strip()
        if line.startswith("#"):
            heading = re.sub(r"[#*_`]+", " ", line).strip().lower()
            skip_section = any(word in heading for word in skip_words)
            continue
        if not line or line.startswith(("|", ">", "<", "![", "---")):
            continue
        if not line.startswith(("* ", "- ")):
            continue
        if skip_section:
            continue
        text = _MD_LINK.sub(r"\1", line[2:].strip())
        text = re.sub(r"https?://\S+", "", text)
        text = re.sub(r"\s*by @[\w-]+.*$", "", text)
        text = re.sub(r"[*_`]", "", text).strip(" .-")
        if len(text) < 8 or len(text) > 150:
            continue
        low = text.lower()
        if low.startswith(("buy me", "follow ", "请我喝", "welcome")) or install_line.search(text):
            continue
        out.append(text)
        if len(out) >= limit:
            break
    return out


def _watch_html(facts, watchlist, today, annotations, appearances=None,
                board_keys=None):
    if not facts:
        return ""
    ann = (annotations or {}).get("repos", {})
    repos_cfg = (watchlist or {}).get("repos", {})
    items = []
    for repo, f in facts.items():
        ev = f.get("evidence") or {}
        verified = is_verified(f)
        chips = []
        last_board = f.get("last_board_seen") or f.get("last_seen")
        if last_board:
            chips.append("上次上三榜 %s（%d 天前）" % (last_board, f.get("gap") or 0))
        elif board_keys is not None and repo not in board_keys:
            chips.append("还没上过三榜")
        else:
            chips.append("首次上榜")
        last_app = f.get("last_appeared")
        if last_app and last_app != last_board:
            chips.append("上次出现 %s" % last_app)
        if isinstance(f.get("star_delta"), int):
            chips.append("星 %+d" % f["star_delta"])
        if verified and f.get("commits") is not None:
            span = ("自 %s " % f["commits_since"]) if f.get("commits_since") else ""
            if f.get("baseline_source") == "first_observation":
                span = "自首次观测 %s " % f["baseline_at"]
            chips.append("%s提交 %s 次" % (span, f["commits"]))
            until = f.get("commits_until_at")
            if until and until != f.get("checked_at"):
                chips.append("提交核实至 %s" % until)
        elif f.get("commit_cursor") and not f["commit_cursor"].get("complete"):
            chips.append("待续查第 %d 页" % f["commit_cursor"]["next_page"])
        if verified and f.get("pushed_at"):
            chips.append("最近推送 %s" % f["pushed_at"][:10])
        rel = f.get("release") or {}
        if rel.get("tag") and ev.get("release_status", "ok") == "ok":
            if ev.get("release_new"):
                chips.append("新版本 %s（%s）" % (rel["tag"], (rel.get("at") or "")[:10]))
            else:
                chips.append("最新版本 %s（%s）" % (rel["tag"], (rel.get("at") or "")[:10]))
        if f.get("archived"):
            chips.append("仓库已归档")
        if f.get("api_error") or not verified:
            chips.append("本次未核实")
        elif f.get("last_success_check_date"):
            chips.append("上次核实 %s" % f["last_success_check_date"])

        mods = (appearances or {}).get(repo) or []
        mod_html = ('<div class="mods">出现在：%s</div>'
                    % "".join('<span class="mod">%s</span>' % _esc(m) for m in mods)) \
            if mods else ""

        entry = repos_cfg.get(repo) or {}
        note = entry.get("note") or ""
        note_date = entry.get("note_date") or ""
        if note:
            advice = _esc(note)
            if today and note_date != today:
                advice += ("<span style='color:#8a6d1f;font-size:12px'>（写于 %s，非本期核实）</span>"
                           % _esc(note_date or "更早"))
            elif not verified:
                advice += ("<span style='color:#8a6d1f;font-size:12px'>（本次更新事实未核实）</span>")
        else:
            advice = "<i style='color:#8a6d1f'>建议待补：说明这段时间有哪些重大更新、值不值得看</i>"

        changes = entry.get("changes") or ""
        block = ""
        if current_changes(entry, f, today):
            block = "<p class='changes'><b>这段时间更新：</b>%s</p>" % _esc(changes)
        else:
            excerpt = _release_excerpt(f)
            if excerpt:
                block = ("<p class='changes'><b>这段时间更新（版本说明摘录）：</b>"
                         "<span class='ex'>%s</span></p>" % _esc("；".join(excerpt)))

        summary = ev.get("summary") or ""
        if not summary and not verified:
            summary = "本次更新事实未核实，不能判断有没有变化。"
        evidence_html = ""
        if summary:
            cls = "evidence ok" if verified else "evidence unverified"
            evidence_html = "<p class='%s'><b>核实：</b>%s</p>" % (cls, _esc(summary))

        what = ((ann.get(repo.lower()) or {}).get("intro") or "").strip() or (f.get("description") or "").strip()
        if len(what) > 140:
            what = what[:138].rstrip() + "…"
        what_html = ("<p class='what'><b>是什么：</b>%s</p>" % _esc(what)) if what else ""
        action = ('<button type="button" class="blk watch-block" data-action="block" '
                  'data-repo="%s" title="从关注转为屏蔽（保留原备注，可撤销）">×</button>'
                  % _esc(repo))

        items.append(
            '<li><div class="watch-title"><a href="https://github.com/%s" target="_blank" '
            'rel="noopener">%s</a>%s<span class="chips">%s</span></div>%s'
            '%s<p class="advice"><b>建议：</b>%s</p>%s%s</li>'
            % (_esc(repo), _esc(repo), action, _esc(" · ".join(chips)),
               mod_html, what_html, advice, evidence_html, block))
    return ('<div class="watch"><div class="wh">%d 个关注项目今天有出现'
            '（只讲有证据的变化；未核实和往期说明会明确标出）</div><ul>%s</ul></div>'
            % (len(facts), "".join(items)))


# --------------------------------------------------------------------------
# 板块
# --------------------------------------------------------------------------

def build_section(repos, annotations, period_key, label, added, first_time,
                  blacklist, watched, stats, watch_facts, watchlist, today,
                  display_counts=None):
    cards, blocked = [], []
    blacklist = {k.lower() for k in blacklist}
    watched = {k.lower() for k in watched}
    watched_out = 0
    for r in repos:
        key = f"{r['owner']}/{r['name']}"
        if key.lower() in blacklist:
            if key not in blocked:
                blocked.append(key)
            continue
        if key.lower() in watched:
            watched_out += 1          # 已关注的统一挪到末尾的「关注项目动态」
            continue
        card = build_card(r, annotations, label, period_key, added, first_time, watched, stats)
        order = 0 if key in first_time else (1 if key in added else 2)
        cards.append((order, card))
    cards.sort(key=lambda t: t[0])      # 稳定排序：组内保持原名榜名次

    takeaway = annotations.get("summary", {}).get(period_key, "")
    take_html = f"<p class='takeaway'>{_esc(_clean_multi(takeaway))}</p>" if takeaway else ""
    extra = (' <span class="count">另有 %d 个已关注 → <a href="#watch">见末尾</a></span>'
             % watched_out if watched_out else "")
    zero_html = ""
    if not cards:
        raw_n = len(repos)
        blocked_n, watched_n = len(blocked), watched_out
        remaining_n = raw_n - blocked_n - watched_n
        if raw_n and remaining_n == 0 and (blocked_n or watched_n):
            jump = ""
            if watched_n:
                jump += ' · <a href="#watch">跳到关注动态</a>'
            zero_html = (
                '<div class="zero-state" data-zero-reason="filtered">'
                '<b>%s已全部处理</b>'
                '<span>原榜 %d 个，已屏蔽 %d 个，已关注 %d 个，剩余 0 个。</span>'
                '<span>这是名单过滤后的正常结果，原始榜单与历史统计照常保留。'
                '查看已屏蔽名称%s</span></div>'
                % (_esc(label), raw_n, blocked_n, watched_n, jump))

    return f"""
      <section class="sec" id="{period_key}">
        <div class="sec-head">
          <h2>{label}热门 <span class="count">{len(cards)} 个</span>{extra}</h2>
        </div>
        {take_html}
        {zero_html}
        <ul class="grid">
{chr(10).join(c for _o, c in cards)}
            </ul>
        {_blocked_html(blocked) if blocked else ""}
      </section>
    """


def _meta_join(parts):
    return " · ".join(p for p in parts if p)


def _disc_card(item, tag, watched, ann, zh=""):
    """拓展发现里的一张豆腐块卡片：与三榜同版式，优先显示中文注解。"""
    key = item.get("key") or ""
    title = item.get("repo") or item.get("title") or ""
    url = item.get("url") or "#"
    badges = '<span class="dtag">%s</span>' % _esc(tag)
    if key:
        buttons = _watch_button(key) + _block_button(key)
    elif url.startswith("http"):
        # 外链条目：没有仓库可记，只能从本页隐藏（写 muted_links.json）
        buttons = ('<button class="blk" data-url="%s" title="隐藏这条">×</button>'
                   % _esc(url))
    else:
        buttons = ""

    entry = (ann or {}).get(key.lower()) or {}
    intro = _clean_multi(entry.get("intro") or "")
    if not intro and zh:
        intro = _clean_multi(zh)
    tags = entry.get("tags") or []
    if intro:
        intro_html = _esc(intro)
        tags_html = "".join('<span class="tag">%s</span>' % _esc(t) for t in tags[:2])
    elif key:
        # 仓库卡片还没写注解时先退回原始描述，并标出来，避免读者以为是中文说明
        fallback = _clean_multi(item.get("desc") or "")
        intro_html = (_esc(fallback) + ' <span class="en">（原文，待补中文）</span>'
                      if fallback else '<span class="missing">（待补中文说明）</span>')
        tags_html = ""
    else:
        # 社区条目（HN / Lobsters / PH）是英文标题，本来就没有中文注解
        intro_html = _esc(_clean_multi(item.get("desc") or ""))
        tags_html = ""

    meta = item.get("_meta") or ""
    meta_html = ('<div class="meta"><span class="dim">%s</span></div>' % _esc(meta)) if meta else ""
    tags_block = ('<div class="tags">%s</div>' % tags_html) if tags_html else ""

    return f"""
              <li class="card">
                <div class="card-head"><a class="repo" href="{_esc(url)}" target="_blank" rel="noopener">{_esc(title)}</a></div>
                <div class="card-sub">{badges}<span class="sub-gap"></span>{buttons}</div>
                <p class="intro">{intro_html}</p>
                {tags_block}
                {meta_html}
              </li>
            """


def _disc_module(title, sub, items, tag, watched, ann, empty_text, notes=None):
    notes = notes or {}
    cards = "".join(_disc_card(it, tag, watched, ann, notes.get(it.get("url") or "")) for it in items)
    body = (f'<ul class="grid">{cards}</ul>' if cards
            else '<p class="empty">%s</p>' % _esc(empty_text))
    return ('<div class="disc"><div class="dh">%s<span class="dsub">%s</span></div>%s</div>'
            % (_esc(title), _esc(sub), body))


def _appearances(ctx):
    """关注项目今天出现在哪几个模块里：三榜 + 七个拓展模块。"""
    if "appearances" in ctx:
        return ctx["appearances"]
    snap = ctx.get("snap") or {}
    disc = (ctx.get("discover") or {}).get("modules") or {}
    out = {}
    for pid, label in (("daily", "日榜"), ("weekly", "周榜"), ("monthly", "月榜")):
        for r in (snap.get("periods", {}).get(pid) or {}).get("repos", []):
            out.setdefault("%s/%s" % (r["owner"], r["name"]), []).append(label)
    for mid, label in (("new_repos", "新项目速报"), ("help_wanted", "求贡献榜"),
                       ("pypi", "PyPI"), ("npm", "npm"), ("hn", "HN"), ("lobsters", "Lobsters"),
                       ("producthunt", "Product Hunt"), ("hellogithub", "HelloGitHub")):
        for it in (disc.get(mid) or {}).get("items") or []:
            key = it.get("key")
            if key:
                out.setdefault(key, []).append(label)
    # 被关注项目不占拓展卡片，但它在候选阶段命中的来源也要显示。
    for key, labels in ((ctx.get("discover") or {}).get("watch_sources") or {}).items():
        for label in labels or []:
            if label not in out.setdefault(key, []):
                out[key].append(label)
    return out


def build_watch_section(facts, watchlist, today, annotations, appearances):
    """末尾统一的「关注项目动态」：列表形式，并标出它今天出现在哪几个模块。"""
    if not facts:
        return ""
    cfg = (watchlist or {}).get("repos", {})

    def sortkey(k):
        # 只有“本期核实到变化 + 本期写的说明”排第一组；核实无变化第二；
        # 未核实第三。旧 changes / 过日期说明不能继续占据置前位置。
        entry = cfg.get(k) or {}
        fact = facts.get(k) or {}
        verified = is_verified(fact)
        group = 0 if current_changes(entry, fact, today) else (1 if verified else 2)
        return (group, -len(appearances.get(k) or []), k)

    ordered = sorted(facts, key=sortkey)
    mine = {k: facts[k] for k in ordered}
    board_keys = {k for k, mods in appearances.items()
                  if any(m in ("日榜", "周榜", "月榜") for m in mods)}
    body = _watch_html(mine, watchlist, today, annotations, appearances, board_keys)
    return ('<section class="sec" id="watch">'
            '<div class="sec-head"><h2>关注项目动态 <span class="count">%d 个</span></h2></div>'
            '%s</section>' % (len(facts), body))


def build_discover(discover, watchlist=None, blacklist=None, annotations=None,
                   community_notes=None, muted=None):
    """拓展发现：星数榜单之外的 8 个信息源。

    已关注的条目不再出现在模块里（统一挪到末尾的「关注项目动态」），
    所以模块里剩下的就是「还没关注、值得看一眼」的东西。
    """
    if not discover:
        return ""
    mods = discover.get("modules") or {}
    if discover.get("ok") is False and not mods:
        return ('<section class="sec" id="discover">'
                '<div class="sec-head"><h2>拓展发现 <span class="count">本次未取得</span></h2></div>'
                '<p class="empty" data-discover-status="failed">'
                '拓展发现本次未取得（%s）；没有沿用旧缓存，三榜不受影响。</p></section>'
                % _esc(discover.get("error") or "接口失败"))
    watched = {k.lower() for k in (watchlist or {}).get("repos", {})}
    blocked = {k.lower() for k in (blacklist or ())}
    ann = (annotations or {}).get("repos", {})
    notes = community_notes or {}
    muted_set = set(muted or ())

    def prep(name):
        m = mods.get(name) or {}
        items = (m.get("items") or []) if m.get("ok") else []
        m["_had_items"] = bool(items) or m.get("_had_items", False)
        out = []
        for it in items:
            key = it.get("key")
            # 黑名单：刚在页面点掉的，缓存里还在，渲染时再过滤一次
            if key and (key.lower() in blocked or key.lower() in watched):
                continue
            if it.get("url") in muted_set:
                continue
            out.append(it)
        return m, out

    def _empty_mod(m):
        if not m.get("ok"):
            return "暂时取不到（%s）" % (m.get("error") or "无数据")
        if m.get("_had_items") or m.get("filtered"):
            return "今天的条目都已屏蔽或已关注"
        return "今天没有符合条件的条目"

    blocks = []

    m, items = prep("new_repos")
    for it in items:
        it["_meta"] = _meta_join([("%s ★" % _fmt(it.get("stars"))),
                                  it.get("lang") or "",
                                  "建于 %s" % it.get("created", "")])
    blocks.append(_disc_module("新项目速报", "近 30 天新建 · 500 星以上",
                               items, "新项目", watched, ann,
                               _empty_mod(m)))

    m, items = prep("help_wanted")
    for it in items:
        it["_meta"] = _meta_join([("%s ★" % _fmt(it.get("stars"))),
                                  "open issues %s" % _fmt(it.get("issues")),
                                  it.get("lang") or ""])
    blocks.append(_disc_module("求贡献榜", "help-wanted issue 多 · 1000 星以上",
                               items, "求贡献", watched, ann,
                               _empty_mod(m)))

    m, items = prep("pypi")
    for it in items:
        week = it.get("week")
        it["_meta"] = _meta_join([("周下载 %s" % _fmt(week)) if isinstance(week, int) else "周下载取不到",
                                  "%s ★" % _fmt(it.get("stars"))])
    if not m.get("ok"):
        empty = _empty_mod(m)
    elif m.get("_had_items") or m.get("filtered"):
        empty = "今天的条目都已屏蔽或已关注"
    elif not m.get("py_repos"):
        empty = "今天榜上没有 Python 项目"
    else:
        empty = ("今日榜上 %s 个 Python 项目，没有一个能在 PyPI 核实到归属"
                 % m.get("py_repos", 0))
    blocks.append(_disc_module("PyPI 下载量", "星数 vs 真实安装量",
                               items, "PyPI", watched, ann, empty))

    # ③b npm 下载量
    m, items = prep("npm")
    for it in items:
        week = it.get("week")
        it["_meta"] = _meta_join([("周下载 %s" % _fmt(week)) if isinstance(week, int) else "周下载取不到",
                                  "%s ★" % _fmt(it.get("stars"))])
    if not m.get("ok"):
        empty = _empty_mod(m)
    elif m.get("_had_items") or m.get("filtered"):
        empty = "今天的条目都已屏蔽或已关注"
    elif not m.get("js_repos"):
        empty = "今天榜上没有 JS/TS 项目"
    else:
        empty = ("今日榜上 %s 个 JS/TS 项目，没有一个能在 npm 核实到归属"
                 % m.get("js_repos", 0))
    blocks.append(_disc_module("npm 下载量", "星数 vs 真实安装量",
                               items, "npm", watched, ann, empty))

    m, items = prep("hn")
    for it in items:
        it["_meta"] = _meta_join(["%s 分" % it.get("points", 0),
                                  "%s 条评论" % it.get("comments", 0)])
    blocks.append(_disc_module("Hacker News · Show HN", "近 3 天 · 60 分以上",
                               items, "HN", watched, ann,
                               _empty_mod(m), notes))

    m, items = prep("lobsters")
    for it in items:
        it["_meta"] = _meta_join(["%s 分" % it.get("score", 0),
                                  "%s 评论" % it.get("comments", 0)])
    blocks.append(_disc_module("Lobsters · 热门", "技术向 · 按分数",
                               items, "Lobsters", watched, ann,
                               _empty_mod(m), notes))

    m, items = prep("producthunt")
    for it in items:
        it["_meta"] = "新品"
    blocks.append(_disc_module("Product Hunt · 新品", "官方 Atom feed",
                               items, "PH", watched, ann,
                               _empty_mod(m), notes))

    m, items = prep("hellogithub")
    for it in items:
        it["_meta"] = it.get("title") or ""
    blocks.append(_disc_module("HelloGitHub · 精选", "中文编辑推荐",
                               items, "HelloGitHub", watched, ann,
                               _empty_mod(m)))

    ok = sum(1 for v in mods.values() if v.get("ok"))
    return ('<section class="sec" id="discover">'
            '<div class="sec-head"><h2>拓展发现 <span class="count">%d / %d 个模块</span></h2></div>'
            '<div class="disc-grid">%s</div></section>'
            % (ok, len(blocks), "".join(blocks)))


def build_sync_block(blacklist, watchlist, day, revision=0, states=None, conflicts=None,
                     server_port=8765, instance="", history_id=None):
    """仅嵌入实例、版本标识和计数，完整名单仅在同源交互页按需获取。"""
    lists = {
        "date": day, "revision": int(revision or 0), "history_id": history_id,
        "watch_count": len((watchlist or {}).get("repos", {})),
        "block_count": len((blacklist or {}).get("repos", {})),
        "server_port": int(server_port or 8765), "instance": instance,
    }
    payload = json.dumps(lists, ensure_ascii=False).replace("</", "<\\/")
    conflict_html = ""
    if conflicts:
        conflict_html = ('<div class="gd-conflict">有 %d 个旧名单冲突，请用 --list-conflicts 查看。</div>'
                         % len(conflicts))
    return (
        '<script id="gd-lists">window.__GD_LISTS__ = ' + payload + ';</script>'
        '<div class="gd-status" id="gd-status" role="status" aria-live="polite">'
        '<span id="gd-status-text">已加载名单 r%d；点击后的写入结果会显示在这里。</span>'
        '<span class="gd-status-actions">'
        '<button type="button" class="gd-mini" id="gd-rebuild" hidden>离线重绘</button>'
        '<button type="button" class="gd-mini" id="gd-flush" hidden>确认写入待同步操作</button>'
        '<button type="button" class="gd-mini" id="gd-copy-pending" hidden>复制待同步命令</button>'
        '<button type="button" class="gd-mini gd-quiet" id="gd-discard" hidden>丢弃待同步</button>'
        '</span></div>' % int(revision or 0)
        + conflict_html +
        '<div class="sync" id="gd-sync">'
        '<div class="sync-h">名单同步 · 跨设备</div>'
        '<p class="sync-p" id="gd-sync-info">正在统计当前名单…</p>'
        '<button type="button" class="sync-btn" id="gd-sync-btn">复制完整名单</button>'
        '<span class="sync-tip">仅在本机交互页复制已保存的名单，不含备注。导入前请先 --sync-preview；增量同步使用 --sync-base。</span>'
        '<div id="gd-unsaved" role="alert" hidden>'
        '<p>以下操作未暂存。离开前请复制命令，执行前先核对本机名单。</p>'
        '<pre id="gd-unsaved-text"></pre>'
        '<button type="button" class="gd-mini" id="gd-copy-unsaved">复制未暂存命令</button></div>'
        '<details id="gd-muted" hidden><summary>管理已隐藏的外链</summary>'
        '<p class="sync-p" id="gd-muted-info" role="status"></p>'
        '<ul id="gd-muted-list"></ul></details>'
        '</div>'
    )


def share_report(snap):
    """正向白名单构建可分享文件，仅使用三榜公开字段，不读取名单和注解。"""
    date = _esc(snap["fetched_at"][:10])
    parts = [f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>GitHub 趋势日报 · {date} · 分享版</title>
<style>body{{font:16px/1.65 system-ui,sans-serif;margin:2em auto;padding:0 1.25em;
max-width:850px;color:#183e40;overflow-wrap:anywhere}}a{{color:#06695f;font-weight:bold}}
small{{display:block;color:#537278}}li{{padding:10px 0;border-bottom:1px solid #dde6e4}}
p{{margin:3px 0}}h2{{margin-top:1.6em}}</style></head><body>
<header>GitHub Trending · {date} · 分享版<h1>GitHub 趋势日报</h1></header>"""]
    for period, title in zip(ORDER, ("今日热门", "本周热门", "本月热门")):
        parts.append("<h2>%s</h2><ol>" % title)
        for row in snap["periods"][period]["repos"]:
            key = _esc(row["owner"] + "/" + row["name"])
            parts.append('<li><a href="https://github.com/%s" rel="noreferrer">%s</a>'
                         '<small>%s · %s 星</small><p>%s</p></li>' %
                         (key, key, _esc(row.get("lang") or "—"), _fmt(row.get("total_stars")),
                          _esc(row.get("description") or "")))
        parts.append("</ol>")
    return "".join(parts) + "</body></html>"


def validate_delivery(ctx, path):
    """提交前读取本批临时文件。只检查交付结构，不要求首轮已补齐中文注解。"""
    from bs4 import BeautifulSoup

    html_text = path.read_text(encoding="utf-8")
    snap = ctx["snap"]
    stamp = snap["fetched_at"]
    day = stamp[:10]
    if (ctx["batch_id"] != stamp or ctx["date"] != day or path.name != day + ".html"
            or not html_text.rstrip().endswith("</html>")):
        raise ValueError("日报批次、日期或页面结尾不完整")
    doc = BeautifulSoup(html_text, "html.parser")
    footer = doc.select("footer")
    if (len(footer) != 1 or stamp not in footer[0].get_text()
            or len(doc.select('[id="diff"]')) != 1 or ctx["diff_html"] not in html_text):
        raise ValueError("日报抓取时间或差异区块与本批不一致")
    for script in ("gd-lists", "daily-ext-js", "gd-image"):
        if len(doc.select('script[id="%s"]' % script)) != 1:
            raise ValueError("交互脚本缺失或重复 " + script)
    marker = re.search(r'window\.__GD_LISTS__ = (\{.*?\});</script>', html_text)
    info = json.loads(marker.group(1)) if marker else {}
    blocked = {k.lower() for k in ctx["blacklist"]}
    watched = {k.lower() for k in ctx["watchlist"]["repos"]}
    if (info.get("revision") != ctx["list_revision"] or info.get("date") != day
            or info.get("history_id") != ctx.get("list_history_id")
            or info.get("instance") != ctx["instance"] or info.get("watch_count") != len(watched)
            or info.get("block_count") != len(blocked)):
        raise ValueError("交互页与本批名单不一致")

    for period in ORDER:
        sections = doc.select('section[id="%s"]' % period)
        if len(sections) != 1:
            raise ValueError("缺少或重复榜单 " + period)
        section = sections[0]
        keys = [row["owner"] + "/" + row["name"] for row in snap["periods"][period]["repos"]]
        visible = [key for key in keys if key.lower() not in blocked | watched]
        actual = [a.get("href") for a in section.select("a.repo")]
        empty = section.select('[data-zero-reason="filtered"]')
        if (not keys or len(visible) != ctx["display_counts"][period]["remaining"]
                or len(section.select("li.card")) != len(visible)
                or sorted(actual) != sorted("https://github.com/" + key for key in visible)
                or len(empty) != int(not visible)):
            raise ValueError("榜单卡片、仓库链接或全过滤提示不完整 " + period)

    share = (path.parent.parent / "share" / path.name).read_text(encoding="utf-8")
    if (share != share_report(snap)
            or re.search(r"<(?:script|button|iframe|form)\b|__GD_LISTS__", share, re.I)):
        raise ValueError("分享版与原始三榜不一致或含有交互内容")


def main():
    ap = argparse.ArgumentParser(description="渲染 GitHub Trending 日报")
    ap.add_argument("--context", required=True, help="run_daily 生成的渲染上下文")
    ap.add_argument("--annotations", required=True)
    ap.add_argument("--template", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--share", help="只含原始三榜的静态分享版")
    args = ap.parse_args()

    ctx = json.load(open(args.context, encoding="utf-8"))
    annotations = json.load(open(args.annotations, encoding="utf-8"))
    template = open(args.template, encoding="utf-8").read()

    snap = ctx.get("snap") or {}
    periods = snap.get("periods") or {}
    day = ctx.get("date") or ""
    added_by = ctx.get("added") or {}
    first_time = set(ctx.get("first_time") or [])
    blacklist = set(ctx.get("blacklist") or [])
    stats = {k.lower(): v for k, v in (ctx.get("stats") or {}).items()}
    annotations["repos"] = {k.lower(): v for k, v in annotations.get("repos", {}).items()}
    watchlist = ctx.get("watchlist") or {}
    watch_facts = ctx.get("watch_facts") or {}
    watched = set((watchlist or {}).get("repos", {}))

    sections = []
    counts_by_period = ctx.get("display_counts") or {}
    for key in ORDER:
        if key not in periods:
            continue
        p = periods[key]
        sections.append(build_section(
            p.get("repos", []), annotations, key, p.get("label", key),
            set(added_by.get(key) or []), first_time, blacklist, watched,
            stats, watch_facts, watchlist, day, counts_by_period.get(key)))

    lead = annotations.get("summary", {}).get("lead", "")
    lead_html = f"<p class='lead'>{_esc(_clean_multi(lead))}</p>" if lead else ""

    fetched = snap.get("fetched_at", "")
    try:
        report_date = datetime.fromisoformat(fetched).strftime("%Y年%m月%d日")
    except Exception:
        report_date = datetime.now().strftime("%Y年%m月%d日")

    total = sum(len(periods[k].get("repos", [])) for k in periods)

    unique = len({(repo["owner"].lower(), repo["name"].lower())
                  for p in periods.values() for repo in p["repos"]})
    fills = {
        "{{REPORT_DATE}}": report_date,
        "{{FETCHED_AT}}": _esc(fetched),
        "{{LEAD}}": lead_html,
        "{{SECTIONS}}": "\n".join(sections),
        "{{DISCOVER}}": build_discover(ctx.get("discover"), watchlist, ctx.get("blacklist"), annotations,
                                ctx.get("community_notes"), ctx.get("muted_links")),
        "{{WATCH}}": build_watch_section(watch_facts, watchlist, day, annotations,
                                        _appearances(ctx)),
        "{{TOTAL_REPOS}}": str(unique),
        "{{TOTAL_SLOTS}}": str(total),
        "{{DIFF}}": ctx.get("diff_html") or "",
        "{{SYNC_BLOCK}}": build_sync_block(
            {"repos": {k: 1 for k in blacklist}}, watchlist, day,
            revision=ctx.get("list_revision", 0),
            history_id=ctx.get("list_history_id"),
            states=ctx.get("list_states") or {},
            conflicts=ctx.get("list_conflicts") or [],
            server_port=ctx.get("server_port") or 8765, instance=ctx.get("instance", "")),
    }
    # 只展开模板自身的占位符，外部正文中形似 {{WATCH}} 的文本保持原样。
    token = re.compile(r"\{\{[A-Z_]+\}\}")
    slots = token.findall(template)
    invalid = [key for key in fills if slots.count(key) != (2 if key == "{{REPORT_DATE}}" else 1)]
    if invalid or set(slots) - set(fills):
        raise ValueError("模板占位符缺失、重复或未知 " + ", ".join(sorted(set(invalid) | (set(slots) - set(fills)))))
    out = token.sub(lambda match: fills[match.group()], template)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".%s." % out_path.name, suffix=".tmp",
                               dir=str(out_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(out)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, out_path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    if args.share:
        dest = Path(args.share)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(share_report(snap), encoding="utf-8")
    print(f"已生成 {args.out}（{total} 个榜位，{unique} 个仓库）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
