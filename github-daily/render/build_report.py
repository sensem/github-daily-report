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
import re
import sys
from datetime import datetime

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

def _period_span(r, period_label, period_key=""):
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
        title = ' title="今天首次进榜，暂无基线，显示 GitHub 当日数据"'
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
    ann = annotations.get("repos", {}).get(key, {})
    intro = _clean_multi(ann.get("intro", "")) if ann else ""
    tags = ann.get("tags", []) if ann else []
    intro_html = (_esc(intro) if intro
                  else "<span class='missing'>（这条还没写人话介绍，待补）</span>")
    tags = tags or ["待补标签"]
    tags_html = "".join(f'<span class="tag">{_esc(t)}</span>' for t in tags[:2])

    badges = ""
    if key in added:
        badges += BADGE_NEW if key in first_time else BADGE_BACK
    if key in watched:
        badges += BADGE_WATCH

    lang = _esc(r.get("lang") or "—")
    repo_label = f"{_esc(r['owner'])}<span class=\"slash\">/</span>{_esc(r['name'])}"
    stat_html = _stat_span(stats[key]) if key in stats else ""

    return f"""
            <li class="card">
              <div class="card-head"><a class="repo" href="{_esc(r['url'])}" target="_blank" rel="noopener">{repo_label}</a></div>
              <div class="card-sub">{badges}<span class="lang">{lang}</span><span class="sub-gap"></span>{_watch_button(key)}{_block_button(key)}</div>
              <p class="intro">{intro_html}</p>
              <div class="tags">{tags_html}</div>
              <div class="meta">
                {_period_span(r, period_label, period_key)}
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
        '<li><a href="https://github.com/%s" target="_blank" rel="noopener">%s</a></li>'
        % (_esc(k), _esc(k)) for k in keys)
    return ('<details class="blocked"><summary>已屏蔽 %d 个仓库（点击展开，可在对话里解除）</summary>'
            '<ul>%s</ul></details>' % (len(keys), items))


_MD_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def _release_excerpt(f, limit=3):
    """从版本说明里挑可读要点，作为没写人工说明时的兜底。只认这个窗口内发布的新版本。"""
    rel = f.get("release") or {}
    body = (rel.get("body") or "").strip()
    if not body:
        return []
    window_start = f.get("last_seen") or f.get("commits_since") or ""
    rel_at = (rel.get("at") or "")[:10]
    if window_start and rel_at and rel_at < window_start:
        return []
    out = []
    for raw in body.splitlines():
        line = raw.strip()
        if not line or line.startswith(("|", ">", "#", "<", "![", "---")):
            continue
        if not line.startswith(("* ", "- ")):
            continue
        text = _MD_LINK.sub(r"\1", line[2:].strip())
        text = re.sub(r"https?://\S+", "", text)
        text = re.sub(r"\s*by @[\w-]+.*$", "", text)
        text = re.sub(r"[*_`]", "", text).strip(" .-")
        if len(text) < 8 or len(text) > 150:
            continue
        if text.lower().startswith(("buy me", "follow ", "请我喝", "welcome")):
            continue
        out.append(text)
        if len(out) >= limit:
            break
    return out


def _watch_html(facts, watchlist, today, annotations):
    if not facts:
        return ""
    ann = (annotations or {}).get("repos", {})
    repos_cfg = (watchlist or {}).get("repos", {})
    items = []
    for repo, f in facts.items():
        chips = []
        if f.get("last_seen"):
            chips.append("上次上榜 %s（%d 天前）" % (f["last_seen"], f.get("gap") or 0))
        else:
            chips.append("首次上榜")
        if isinstance(f.get("star_delta"), int):
            chips.append("星 %+d" % f["star_delta"])
        if f.get("commits") is not None:
            span = ("自 %s " % f["commits_since"]) if f.get("commits_since") else ""
            chips.append("%s提交 %s 次"
                         % (span, "100+" if f["commits"] >= 100 else f["commits"]))
        if f.get("pushed_at"):
            chips.append("最近推送 %s" % f["pushed_at"][:10])
        rel = f.get("release") or {}
        if rel.get("tag"):
            chips.append("最新版本 %s（%s）" % (rel["tag"], (rel.get("at") or "")[:10]))
        if f.get("archived"):
            chips.append("仓库已归档")
        if f.get("api_error"):
            chips.append("更新详情获取失败")

        entry = repos_cfg.get(repo) or {}
        note = entry.get("note") or ""
        note_date = entry.get("note_date") or ""
        if note:
            advice = _esc(note)
            if today and note_date != today:
                advice += ("<span style='color:#8a6d1f;font-size:12px'>（写于 %s，今日未复核）</span>"
                           % _esc(note_date or "更早"))
        else:
            advice = "<i style='color:#8a6d1f'>建议待补：说明这段时间有哪些重大更新、值不值得看</i>"

        changes = entry.get("changes") or ""
        block = ""
        if changes:
            block = "<p class='changes'><b>这段时间更新：</b>%s</p>" % _esc(changes)
        else:
            excerpt = _release_excerpt(f)
            if excerpt:
                block = ("<p class='changes'><b>这段时间更新（版本说明摘录）：</b>"
                         "<span class='ex'>%s</span></p>" % _esc("；".join(excerpt)))

        what = ((ann.get(repo) or {}).get("intro") or "").strip() or (f.get("description") or "").strip()
        if len(what) > 140:
            what = what[:138].rstrip() + "…"
        what_html = ("<p class='what'><b>是什么：</b>%s</p>" % _esc(what)) if what else ""

        items.append(
            '<li><a href="https://github.com/%s" target="_blank" rel="noopener">%s</a>'
            '<span class="chips">%s</span>%s'
            '<p class="advice"><b>建议：</b>%s</p>%s</li>'
            % (_esc(repo), _esc(repo), _esc(" · ".join(chips)), what_html, advice, block))
    return ('<div class="watch"><div class="wh">关注项目动态 · %d 个'
            '（这段时间有没有值得注意的更新）</div><ul>%s</ul></div>'
            % (len(facts), "".join(items)))


# --------------------------------------------------------------------------
# 板块
# --------------------------------------------------------------------------

def build_section(repos, annotations, period_key, label, added, first_time,
                  blacklist, watched, stats, watch_facts, watchlist, today):
    cards, blocked, section_keys = [], [], set()
    for r in repos:
        key = f"{r['owner']}/{r['name']}"
        section_keys.add(key)
        if key in blacklist:
            if key not in blocked:
                blocked.append(key)
            continue
        card = build_card(r, annotations, label, period_key, added, first_time, watched, stats)
        order = 0 if key in first_time else (1 if key in added else 2)
        cards.append((order, card))
    cards.sort(key=lambda t: t[0])      # 稳定排序：组内保持原名榜名次

    watch_html = ""
    if watch_facts:
        mine = {k: v for k, v in watch_facts.items() if k in section_keys}
        watch_html = _watch_html(mine, watchlist, today, annotations)

    takeaway = annotations.get("summary", {}).get(period_key, "")
    take_html = f"<p class='takeaway'>{_esc(_clean_multi(takeaway))}</p>" if takeaway else ""

    return f"""
      <section class="sec" id="{period_key}">
        <div class="sec-head">
          <h2>{label}热门 <span class="count">{len(repos)} 个</span></h2>
        </div>
        {take_html}
        <ul class="grid">
{chr(10).join(c for _o, c in cards)}
            </ul>
        {watch_html}
        {_blocked_html(blocked) if blocked else ""}
      </section>
    """


def build_sync_block(blacklist, watchlist, day):
    """页脚后面的「名单同步」区块：嵌入当前名单 + 一键复制，用于跨设备对齐。"""
    lists = {
        "date": day,
        "blacklist": sorted((blacklist or {}).get("repos", {})),
        "watch": sorted((watchlist or {}).get("repos", {})),
    }
    payload = json.dumps(lists, ensure_ascii=False).replace("</", "<\\/")
    return (
        '<script id="gd-lists">window.__GD_LISTS__ = ' + payload + ';</script>'
        '<div class="sync" id="gd-sync">'
        '<div class="sync-h">名单同步 · 跨设备</div>'
        '<p class="sync-p" id="gd-sync-info">正在统计当前名单…</p>'
        '<button type="button" class="sync-btn" id="gd-sync-btn">一键复制同步</button>'
        '<span class="sync-tip">复制后粘贴到对话，我按清单在另一台设备/另一份日报上对齐</span>'
        '</div>'
    )


def main():
    ap = argparse.ArgumentParser(description="渲染 GitHub Trending 日报")
    ap.add_argument("--context", required=True, help="run_daily 生成的渲染上下文")
    ap.add_argument("--annotations", required=True)
    ap.add_argument("--template", required=True)
    ap.add_argument("--out", required=True)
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
    stats = ctx.get("stats") or {}
    watchlist = ctx.get("watchlist") or {}
    watch_facts = ctx.get("watch_facts") or {}
    watched = set((watchlist or {}).get("repos", {}))

    sections = []
    for key in ORDER:
        if key not in periods:
            continue
        p = periods[key]
        sections.append(build_section(
            p.get("repos", []), annotations, key, p.get("label", key),
            set(added_by.get(key) or []), first_time, blacklist, watched,
            stats, watch_facts, watchlist, day))

    lead = annotations.get("summary", {}).get("lead", "")
    lead_html = f"<p class='lead'>{_esc(_clean_multi(lead))}</p>" if lead else ""

    fetched = snap.get("fetched_at", "")
    try:
        report_date = datetime.fromisoformat(fetched).strftime("%Y年%m月%d日")
    except Exception:
        report_date = datetime.now().strftime("%Y年%m月%d日")

    total = sum(len(periods[k].get("repos", [])) for k in periods)

    fills = {
        "{{REPORT_DATE}}": report_date,
        "{{FETCHED_AT}}": _esc(fetched),
        "{{LEAD}}": lead_html,
        "{{SECTIONS}}": "\n".join(sections),
        "{{TOTAL_REPOS}}": str(total),
        "{{DIFF}}": ctx.get("diff_html") or "",
        "{{SYNC_BLOCK}}": build_sync_block(
            {"repos": {k: 1 for k in blacklist}}, watchlist, day),
    }
    out = template
    for k, v in fills.items():
        out = out.replace(k, v)

    with open(args.out, "w", encoding="utf-8") as f:
        f.write(out)
    print(f"已生成 {args.out}（{total} 个仓库）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
