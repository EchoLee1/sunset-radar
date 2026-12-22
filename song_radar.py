#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
选题雷达 / song_radar.py
------------------------------------------------------------
每天从人工候选池里挑出 5 首翻唱备选，按角色分组，推送到微信。

核心原则（按实际运营需求定，不是按数据好看定）
1. 热度不参与剔除，只参与分组。一个从不唱热歌的账号，算法活跃度和
   品牌方的"跟热点能力"评价都会掉，所以热歌必须有位置。
2. 匹配度看的是"离她 9 首已验证爆款有多近"，不是全网排名。
   冷门但极贴声线的歌，照样能当主攻。
3. 算法只负责排序和分组，最终唱哪首由人定。

三档角色
  引流款 ×2 —— 正在爆，风格六成合就够，用来蹭流量、保活跃、给品牌方看
  主攻款 ×2 —— 上升期 + 高匹配，内容支柱，最可能出爆款
  试验款 ×1 —— 低粉爆款或风格边缘，低成本试新方向

用法
  python song_radar.py                  # 按 config 推送
  python song_radar.py --dry-run        # 只打印
  python song_radar.py --top 5          # 推几首
  python song_radar.py --list-tags      # 看可用标签词表
"""

import argparse
import json
import os
import re
import sys
import urllib.parse
import urllib.request
import datetime as dt
import math

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)

from sunset_radar import push, load_config, TZ  # 复用已有的推送与配置

ANCHORS_PATH = os.path.join(BASE, "anchors.json")
CANDIDATES_PATH = os.path.join(BASE, "candidates.txt")
DB_PATH = os.path.join(BASE, "songs_db.json")
HISTORY_PATH = os.path.join(BASE, "song_history.jsonl")


# ----------------------------------------------------------------------
# 词表与打分
# ----------------------------------------------------------------------
def clamp(x, lo=0.0, hi=100.0):
    return max(lo, min(hi, x))


def load_anchors():
    with open(ANCHORS_PATH, "r", encoding="utf-8") as f:
        raw = json.load(f)

    counts, total = {}, 0
    for a in raw["anchors"]:
        total += 1
        for t in a["tags"]:
            counts[t] = counts.get(t, 0) + 1
    weights = {t: c / total for t, c in counts.items()}

    # 用权重最高的 3 个标签之和做归一化基准。
    # 取 4 个会导致只填 3 个标签的歌永远上不了 80 分——那是信息不足，不是风格不合。
    base = sum(sorted(weights.values(), reverse=True)[:3]) or 1.0
    penalty = {k: v for k, v in raw.get("penalty", {}).items() if not k.startswith("_")}
    return raw["vocabulary"], weights, base, penalty, total


def fit_score(tags, weights, base, penalty):
    """风格匹配分：与锚点标签画像的重合度，减去冲突标签。无标签返回 None。"""
    if not tags:
        return None
    hit = sum(weights.get(t, 0.0) for t in tags)
    score = 100.0 * min(hit, base) / base
    for t, p in penalty.items():
        if t in tags:
            score -= p
    return clamp(score)


HEAT_RULES = [
    (("刷屏", "都在唱", "上热门", "爆了", "全网", "追着唱", "挑战", "同款",
      "对口型", "流量好", "流量不错", "数据好", "爆火", "火了"), 90),
    (("变多", "开始火", "刚火", "上升", "刷到好几次", "突然多", "这几天", "最近"), 76),
    (("一直", "平稳", "老歌", "常青", "常年"), 52),
    (("少人", "冷门", "没什么人", "没人唱"), 26),
]
HEAT_OVERRIDE = {"高": 90.0, "中": 60.0, "低": 28.0}


def heat_score(tags, note):
    """
    支持两种写法：
      模糊  —— 备注里出现"对口型/流量好"等词，脚本自己认
      精确  —— 备注里写「热度:高」，直接生效，推荐用这个
    """
    text = (note or "") + " " + " ".join(tags or [])
    m = re.search(r"热度\s*[:：=]\s*(高|中|低)", text)
    if m:
        return HEAT_OVERRIDE[m.group(1)]
    for words, val in HEAT_RULES:
        if any(w in text for w in words):
            return float(val)
    return 55.0  # 未说明时按中性处理，而不是当成没热度


def play_score(tags, db_entry):
    """可唱性：优先读曲库的人工标注，否则按标签估。"""
    if db_entry and isinstance(db_entry.get("play"), (int, float)):
        return float(db_entry["play"])
    if not tags:
        return 55.0
    s = 65.0
    if "慢速" in tags or "中速" in tags:
        s += 15
    if "高音" in tags:
        s -= 30
    if "说唱" in tags or "快速" in tags:
        s -= 25
    if "女声向" in tags:
        s += 10
    return clamp(s)


def comp_score(note):
    """竞争友好度：大号唱遍了的减分，只有小号在唱的加分。"""
    text = note or ""
    m = re.search(r"竞争\s*[:：=]\s*(大|小)", text)
    if m:
        return 32.0 if m.group(1) == "大" else 88.0
    if any(w in text for w in ("低粉", "小号", "没人唱", "少人")):
        return 88.0
    if any(w in text for w in ("大号", "百万", "大V", "几十万")):
        return 32.0
    return 55.0


def judge(s):
    """把四个分数翻译成一句人话，替用户做一步推理。"""
    bits = []
    fit = s["fit"] or 0
    if fit >= 80:
        bits.append("风格高度贴合")
    elif fit >= 60:
        bits.append("风格接近")
    elif fit >= 40:
        bits.append("风格一般")
    else:
        bits.append("风格不合")

    h = s["heat"]
    if s.get("growth") is None and s.get("fit_guess"):
        bits.append("榜单靠前" if h >= 80 else ("榜单中游" if h >= 55 else "榜单靠后"))
    elif h >= 80:
        bits.append("正在起量")
    elif h >= 65:
        bits.append("有一定热度")
    elif h >= 45:
        bits.append("热度信号弱")
    else:
        bits.append("几乎没热度")

    if s["play"] < 55:
        bits.append("音域有风险")
    if s["comp"] >= 80:
        bits.append("竞争小")
    elif s["comp"] < 20:
        bits.append("大号唱遍了")
    return "，".join(bits)


def total_score(fit, heat, play, comp):
    return round(0.40 * fit + 0.30 * heat + 0.20 * play + 0.10 * comp, 1)


# ----------------------------------------------------------------------
# 候选池解析
# ----------------------------------------------------------------------
TAG_ALIAS = {
    "女声": "女声向",
    "治愈系": "治愈",
    "民歌": "民谣",
    "民谣风": "民谣",
    "怀旧风": "怀旧",
    "儿歌": "童年",
    "慢歌": "慢速",
    "快歌": "快速",
    "伤感": "抒情",
    "男声": "",
}


def parse_candidates(vocab):
    if not os.path.exists(CANDIDATES_PATH):
        return []

    out = []
    with open(CANDIDATES_PATH, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            parts = [p.strip() for p in line.split("|")]
            name = parts[0]
            if not name:
                continue
            singer = parts[1] if len(parts) > 1 else ""
            tags, note = [], ""
            if len(parts) > 2:
                third = parts[2]
                pieces = [
                    TAG_ALIAS.get(p.strip(), p.strip())
                    for p in third.replace("，", ",").replace("、", ",").split(",")
                ]
                pieces = [p for p in pieces if p]
                if any(p in vocab for p in pieces):
                    tags = [p for p in pieces if p in vocab]
                    unknown = [p for p in pieces if p not in vocab]
                    if unknown:
                        note = " ".join(unknown)
                else:
                    note = third
            if len(parts) > 3:
                note = (note + " " + parts[3]).strip()
            out.append({"name": name, "singer": singer, "tags": tags, "note": note})
    return out


def load_prev_counts():
    """统计每首歌历史上被推荐过几次，用于自动降权，避免老候选长期占位。"""
    counts = {}
    if not os.path.exists(HISTORY_PATH):
        return counts
    try:
        with open(HISTORY_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                for item in rec.get("picked", []):
                    n = item.get("name")
                    if n:
                        counts[n] = counts.get(n, 0) + 1
    except Exception:
        pass
    return counts


def load_db():
    if not os.path.exists(DB_PATH):
        return {}
    try:
        with open(DB_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


# ----------------------------------------------------------------------
# 分组
# ----------------------------------------------------------------------
def label_role(s):
    """按歌曲自身特征描述用途，不做名额硬分配。"""
    fit, heat = s["fit"] or 0, s["heat"]
    if fit >= 70:
        return "主攻"
    if heat >= 75:
        return "引流"
    if heat < 45 and fit >= 50:
        return "试验"
    return "备用"


def assign_roles(songs, top_n=5):
    """
    按综合分排序取前 N，另设一个热歌保底席位：
    即使最热的那首综合分不够，也顶掉榜尾让它上榜，保证账号不断热点。
    """
    pool = sorted(songs, key=lambda s: s["total"], reverse=True)
    picked = [dict(s) for s in pool[:top_n]]

    if len(picked) == top_n:
        names = {p["name"] for p in picked}
        hottest = max(songs, key=lambda s: (s["heat"], s["total"]))
        if hottest["heat"] >= 75 and hottest["name"] not in names:
            picked[-1] = dict(hottest)

    for p in picked:
        p["role"] = label_role(p)
    if picked and picked[0]["role"] == "主攻":
        picked[0]["role"] = "首推"
    order = {"首推": 0, "主攻": 1, "引流": 2, "试验": 3, "备用": 4}
    picked.sort(key=lambda s: (order.get(s["role"], 9), -s["total"]))
    return picked


# ----------------------------------------------------------------------
# 渲染
# ----------------------------------------------------------------------
ROLE_HINT = {
    "引流": "蹭热度用，别当主打",
    "主攻": "主力，建议排本周第一条",
    "试验": "低成本试方向，成了再加码",
    "备用": "顺手备着，不必专程安排",
    "首推": "这周第一条就它",
}

NUM = "①②③④⑤⑥⑦⑧⑨⑩"


def render(songs, total_cands, missing_tags, warnings=None):
    active = [s for s in songs if s.get("role")]
    head = f"**选题雷达 · 今日 {len(active)} 首**"
    if total_cands > len(active):
        head += f" · 从 {total_cands} 首里选出"
    blocks = [head]

    for w in (warnings or []):
        blocks.append(w)

    for i, s in enumerate(songs):
        mark = NUM[i] if i < len(NUM) else f"{i + 1}."
        prefix = "自填 · " if s.get("manual") else ""
        title = f"{mark} {s['role']} · {prefix}{s['name']}"
        if s["singer"]:
            title += f"（{s['singer']}）"
        blocks.append(f"**{title}**  {s['total']:.0f}分")

        bits = []
        if s.get("fit_unknown"):
            bits.append("匹配 待标注")
        else:
            bits.append(f"匹配 {s['fit']:.0f}")
        if s.get("era"):
            bits.append(s["era"])
        if s.get("is_new"):
            bits.append("新进榜")
        if s.get("users") is not None:
            bits.append(f"使用 {int(s['users']):,}")
        if s.get("growth") is not None:
            g = s["growth"]
            bits.append(f"日均{g:+.0f}" if abs(g) >= 1 else "日均~0")
            if s.get("users"):
                bits.append(f"增速{g / s['users'] * 100:.1f}%/天")
        if s.get("topic_n"):
            extra = f"（近3天{s['topic_n3']}条）" if s.get("topic_n3") else ""
            bits.append(f"近10天翻唱{s['topic_n']}条{extra}")
        if s.get("peers_n"):
            bits.append(f"{s['peers_n']}个博主唱过")
        if s.get("peer_likes_max"):
            mx = s["peer_likes_max"]
            bits.append(f"最高赞{mx/10000:.1f}万" if mx >= 10000 else f"最高赞{mx}")
        if s.get("peer_last"):
            bits.append(f"最近{s['peer_last'][5:]}")
        if s.get("topic_likes_max"):
            mx = s["topic_likes_max"]
            bits.append(f"单条最高赞{mx/10000:.1f}万" if mx >= 10000 else f"单条最高赞{mx}")
        if s.get("prev"):
            bits.append(f"已推{s['prev']}次")
        blocks.append(" ｜ ".join(bits))

        hint = ROLE_HINT.get(s["role"], "")
        if s["role"] == "引流":
            if (s["fit"] or 0) >= 78 and s["heat"] >= 75:
                hint = "既热又贴，优先唱"
            elif (s["fit"] or 0) >= 55:
                hint = "蹭热度用，别当主打"
            else:
                hint = "只缺口播量就唱，别投入太多制作"
        elif s["role"] == "首推":
            hint = "这周第一条就它"
        elif s["role"] == "主攻":
            f = s["fit"] or 0
            if f >= 60:
                hint = "可当本周主力"
            else:
                hint = "这批里最好的，但风格不算贴，谨慎排第一"

        if s.get("author_fans") is not None:
            tag = "低粉高赞 · " if s.get("lowfan") else ""
            blocks.append(
                f"{tag}作者 {int(s['author_fans']):,} 粉 ｜ 该条 {int(s.get('best_likes', 0)):,} 赞"
                f" ｜ 赞粉比 {s.get('lowfan_ratio', 0):.2f}")

        tail = f"{judge(s)}，{hint}"
        if s.get("why"):
            tail = f"「{s['why']}」{tail}"
        blocks.append(tail)

    if missing_tags:
        blocks.append(f"待补标签 {missing_tags} 首，补了匹配分才准")

    return "\n\n".join(blocks)


# ----------------------------------------------------------------------
# 抖音数据源（DataXAPI）
# ----------------------------------------------------------------------
DX_BASE = "https://api.dataxapi.com/v1"
SNAP_PATH = os.path.join(BASE, "music_snapshots.json")
CHART_PATH = os.path.join(BASE, "chart_daily.json")
ACC_PATH = os.path.join(BASE, "account_snapshots.json")

# 歌名里出现这些字，大概率是怀旧/自然/情感类，贴近她的声线。
# 很粗，但作为第一层过滤够用，最终由人拍板。
FIT_WORDS = ("花 月 雨 雪 风 云 山 海 天 星 光 秋 春 冬 夏 夜 灯 路 桥 河 湖 树 叶 "
             "故 旧 前 那 时 岁 月 人 间 远 方 归 家 乡 童 老 念 想 等 别 离 梦 唱").split()
BAD_WORDS = ("Remix remix 电音 DJ dj 说唱 Rap rap 摇滚 燃 蹦 嗨 舞 "
             "剪辑版 加速 降速 抖音热歌").split()

# 这些直接整首剔除：没有演唱部分，翻唱用不了
DROP_WORDS = ("演奏", "伴奏", "纯音乐", "器乐", "钢琴", "古筝", "二胡", "笛子", "口琴",
              "小提琴", "大提琴", "指弹", "纯享", "无人声", "无词", "消音",
              "卡拉OK", "卡拉ok", "KTV", "ktv", "铃声", "轻音乐", "BGM", "bgm")


def name_hint(name):
    """只用歌名猜风格，命中正面意象字多则高。返回 0-100。"""
    s = name or ""
    hit = min(3, sum(1 for w in FIT_WORDS if w in s))  # 封顶，否则长标题必然满分
    score = 35.0 + hit * 15.0
    if any(w in s for w in BAD_WORDS):
        score *= 0.45
    return score


def dx_get(path, params, key, timeout=40):
    url = DX_BASE + path + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + key})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = json.loads(r.read().decode("utf-8"))
    if raw.get("code") != "ok":
        raise RuntimeError(
            f"{path} -> {raw.get('code')}: {raw.get('message_zh') or raw.get('message')}"
        )
    return raw


def chart_new_flags(ids, today):
    """昨天榜上没有、今天出现的歌 = 正在冒头，比存量排名更早一步。"""
    hist = {}
    if os.path.exists(CHART_PATH):
        try:
            with open(CHART_PATH, "r", encoding="utf-8") as f:
                hist = json.load(f)
        except Exception:
            hist = {}
    prev_dates = [d for d in sorted(hist) if d < today]
    if not prev_dates:
        new = set()  # 没有基线，不能把全榜都算成新进榜
    else:
        new = set(ids) - set(hist[prev_dates[-1]])
    hist[today] = list(ids)
    keep = sorted(hist)[-60:]
    hist = {k: hist[k] for k in keep}
    with open(CHART_PATH, "w", encoding="utf-8") as f:
        json.dump(hist, f, ensure_ascii=False)
    return new


def load_snaps():
    if not os.path.exists(SNAP_PATH):
        return {}
    try:
        with open(SNAP_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_snaps(snaps, today, table):
    snaps[today] = table
    keep = sorted(snaps)[-60:]
    snaps = {k: snaps[k] for k in keep}
    with open(SNAP_PATH, "w", encoding="utf-8") as f:
        json.dump(snaps, f, ensure_ascii=False, indent=0)
    return snaps


def growth_of(snaps, today, sid, users):
    """跟最近一个有记录的历史日期比，算平均每天新增使用人数。"""
    if users is None:
        return None
    dates = [d for d in sorted(snaps) if d < today and str(sid) in snaps[d]]
    if not dates:
        return None
    d0 = dates[-1]
    try:
        days = (dt.date.fromisoformat(today) - dt.date.fromisoformat(d0)).days
    except Exception:
        return None
    if days <= 0:
        return None
    return (users - snaps[d0][str(sid)]) / days


def fetch_douyin(key, max_songs=20, verbose=True):
    """拉音乐榜 → 按歌名粗筛 → 逐首查使用人数 → 和快照比算增速。"""
    chart = dx_get("/douyin/trends/list", {"board": "music", "view": "full"}, key)
    items = (chart.get("data") or {}).get("items") or []
    total_heat = [it.get("heat") or 0 for it in items] or [1]
    hmax = max(total_heat) or 1
    today0 = dt.datetime.now(TZ).date().isoformat()
    new_ids = chart_new_flags([str(it.get("id")) for it in items], today0)
    if verbose:
        print(f"[音乐榜] 取到 {len(items)} 首，其中新进榜 {len(new_ids)} 首")

    before = len(items)
    def _is_inst(it):
        blob = (it.get("name") or "") + (it.get("ext") or {}).get("artist", "")
        return any(w in blob for w in DROP_WORDS)

    items = [it for it in items if not _is_inst(it)]
    if verbose and before != len(items):
        print(f"[过滤] 剔掉 {before - len(items)} 首演奏/伴奏/纯音乐")

    ranked = sorted(items, key=lambda it: (name_hint(it.get("name")), it.get("heat") or 0),
                    reverse=True)
    picked = ranked[:max_songs]

    today = dt.datetime.now(TZ).date().isoformat()
    snaps = load_snaps()
    table, songs = {}, []

    for it in picked:
        sid = str(it.get("id") or "")
        if not sid:
            continue
        name = it.get("name") or ""
        users, dur = None, None
        try:
            m = dx_get("/douyin/music/get", {"id": sid, "view": "compact"}, key)
            mi = (m.get("data") or {}).get("item") or {}
            users = mi.get("users")
            dur = mi.get("duration")
        except Exception as e:
            if verbose:
                print("  [详情失败]", name, e)
        if users is not None:
            table[sid] = users
        songs.append({
            "id": sid,
            "name": name,
            "artist": (it.get("ext") or {}).get("artist") or "",
            "heat": it.get("heat") or 0,
            "heat_norm": 100.0 * (it.get("heat") or 0) / hmax,
            "users": users,
            "duration": dur,
            "growth": growth_of(snaps, today, sid, users),
            "hint": name_hint(name),
            "is_new": sid in new_ids,
        })

    save_snaps(snaps, today, table)
    return songs


def sec_uid_of(ident):
    if "/user/" in ident:
        return ident.split("/user/")[-1].split("?")[0].strip()
    return ident


def fetch_videos(key, ident, view="standard"):
    d = dx_get("/douyin/users/videos/list", {"id": sec_uid_of(ident), "view": view}, key)
    return (d.get("data") or {}).get("items") or []


def videos_brief(key, ident, days=30):
    """近 N 天作品表现：条数、平均赞、最高赞那条的标题。"""
    try:
        items = fetch_videos(key, ident)
    except Exception as e:
        return f"作品明细取不到（{e}）"
    if not items:
        return ""
    cutoff = dt.datetime.now(TZ) - dt.timedelta(days=days)
    recent = []
    for it in items:
        ts = it.get("published_at") or ""
        try:
            t = dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except Exception:
            continue
        if t >= cutoff:
            recent.append(it)
    if not recent:
        return f"近 {days} 天没有新作品"
    likes = [(it.get("metrics") or {}).get("likes") or 0 for it in recent]
    top = max(recent, key=lambda it: (it.get("metrics") or {}).get("likes") or 0)
    top_like = (top.get("metrics") or {}).get("likes") or 0
    top_title = (top.get("title") or top.get("text") or "").replace("\n", " ")[:18]
    return (f"近{days}天 {len(recent)} 条 ｜ 均赞 {sum(likes) // len(likes):,} ｜ "
            f"最高《{top_title}》{top_like:,}")


def fetch_account(key, ident):
    """查自己的账号：粉丝数、作品数、总获赞。ident 可以是主页链接或 sec_uid。"""
    params = {"view": "full"}
    if ident.startswith("http") or "douyin.com" in ident:
        params["url"] = ident
    else:
        params["id"] = ident
    d = dx_get("/douyin/users/get", params, key)
    it = (d.get("data") or {}).get("item") or {}
    m = it.get("metrics") or {}
    ext = it.get("ext") or {}
    return {
        "name": it.get("name") or "",
        "followers": m.get("followers", it.get("followers")),
        "posts": m.get("posts", it.get("posts")),
        "likes": ext.get("likes", it.get("likes")),
    }


def account_report(key, ident, today):
    """存当天快照，并和最近一次历史比出增量。"""
    cur = fetch_account(key, ident)
    snaps = {}
    if os.path.exists(ACC_PATH):
        try:
            with open(ACC_PATH, "r", encoding="utf-8") as f:
                snaps = json.load(f)
        except Exception:
            snaps = {}
    snaps[today] = cur
    keep = sorted(snaps)[-90:]
    snaps = {k: snaps[k] for k in keep}
    with open(ACC_PATH, "w", encoding="utf-8") as f:
        json.dump(snaps, f, ensure_ascii=False, indent=0)

    prev_dates = [d for d in sorted(snaps) if d < today]
    line = ""
    if cur.get("followers") is not None:
        line = f"**{cur['name']}** {cur['followers']:,} 粉"
        if cur.get("posts"):
            line += f" ｜ 作品 {cur['posts']}"
        if prev_dates:
            d0 = prev_dates[-1]
            try:
                days = (dt.date.fromisoformat(today) - dt.date.fromisoformat(d0)).days
                df = cur["followers"] - snaps[d0]["followers"]
                if days > 0:
                    line += f" ｜ {days}日 {df:+,}（日均 {df / days:+.0f}）"
            except Exception:
                pass
    return line


TOPIC_NOISE = set(("翻唱 清唱 无声卡翻唱 无声卡清唱 无声卡清唱挑战 音乐现场 现场 完整版 "
                   "合唱 接力 挑战 变装 打拳变装 好听 推荐 热门 cover Cover COVER 音乐 "
                   "kpop Kpop 霉霉 日常 分享 抖音 唱歌 女声 男声 原声 片段 户外唱歌 "
                   "医生日常 原相机 腿精 反差 真人真唱 唱歌给你听 翻唱歌曲 热门歌曲 "
                   "爱音乐爱唱歌 零帧起手 平板支撑唱歌挑战 原视频 素人 无声卡 真唱 "
                   "好歌分享官 好歌分享 每日推荐 宝藏歌曲 歌单推荐 热门音乐 音乐推荐 "
                   "新歌推荐 翻唱达人 唱见 原唱 合唱版 完整版 清唱版").split())

# 句尾这些赘词去掉后才是歌名，例如「当你翻唱」→「当你」
TAG_SUFFIX = ("翻唱挑战", "清唱挑战", "翻唱", "清唱", "歌曲", "版本")


def clean_tag(t):
    t = (t or "").strip().lstrip("#")
    if t.startswith("歌曲") and len(t) > 2:
        t = t[2:]
    for suf in TAG_SUFFIX:
        if t.endswith(suf) and len(t) > len(suf) + 1:
            t = t[: -len(suf)]
            break
    return t.strip()


def fetch_topic_songs(key, topic_ids, pages=3, days=10, verbose=True):
    """
    从话题页抓高赞视频，把每条视频的话题标签当成"歌名"候选，按出现次数聚合。
    抖音的话题标签里通常就含歌名（#北京欢迎你 #下个路口见），比解析视频标题靠谱。
    """
    agg = {}
    for tid in topic_ids:
        cursor = None
        for _ in range(pages):
            params = {"id": tid, "sort": "latest", "view": "standard"}
            if cursor:
                params["cursor"] = cursor
            d = dx_get("/douyin/hashtags/videos/list", params, key)
            data = d.get("data") or {}
            items = data.get("items") or []
            cutoff = dt.datetime.now(TZ) - dt.timedelta(days=days)
            for it in items:
                ts = it.get("published_at") or ""
                try:
                    if dt.datetime.fromisoformat(ts.replace("Z", "+00:00")) < cutoff:
                        continue
                except Exception:
                    pass
                likes = (it.get("metrics") or {}).get("likes") or 0
                author = (it.get("author") or {}).get("name") or ""
                for tag in (it.get("hashtags") or []):
                    if (tag or "").strip().lstrip("#") in TOPIC_NOISE:
                        continue
                    t = clean_tag(tag)
                    if not t or t in TOPIC_NOISE or t == author:
                        continue
                    if any(w in t for w in ("抖音", "活动", "挑战", "计划", "大赛", "玩法", "企划")):
                        continue
                    if not (2 <= len(t) <= 12):
                        continue
                    if re.fullmatch(r"[A-Za-z0-9_.\- ]{1,14}", t):
                        continue
                    a = agg.setdefault(t, {"name": t, "n": 0, "likes": 0, "n3": 0,
                                            "max_likes": 0, "best": None})
                    a["n"] += 1
                    a["likes"] += likes
                    if likes > a["max_likes"]:
                        a["max_likes"] = likes
                        au = it.get("author") or {}
                        a["best"] = {"likes": likes, "author_id": au.get("id"),
                                     "author": au.get("name") or ""}
                    try:
                        if dt.datetime.fromisoformat(ts.replace("Z", "+00:00")) >= dt.datetime.now(TZ) - dt.timedelta(days=3):
                            a["n3"] += 1
                    except Exception:
                        pass
            page = data.get("page") or {}
            cursor = page.get("next_cursor")
            if not cursor or not page.get("has_more"):
                break
        if verbose:
            print(f"[话题 {tid}] 累计标签 {len(agg)} 个")
    out = [v for v in agg.values() if v["n"] >= 2]
    out.sort(key=lambda v: (v["n"], v["likes"]), reverse=True)
    return out


AUTHOR_CACHE_PATH = os.path.join(BASE, "author_fans.json")


def load_author_cache():
    if not os.path.exists(AUTHOR_CACHE_PATH):
        return {}
    try:
        with open(AUTHOR_CACHE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_author_cache(cache):
    with open(AUTHOR_CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False)


def enrich_lowfan(key, songs, max_lookups=15):
    """对入选歌曲，补查其最高赞翻唱视频作者的粉丝数，判断是否低粉高赞。"""
    cache = load_author_cache()
    used = 0
    changed = False
    for s in songs:
        b = s.get("topic_best")
        if not b or not b.get("author_id"):
            continue
        aid = b["author_id"]
        fans = cache.get(aid)
        if fans is None and used < max_lookups:
            used += 1
            try:
                d = dx_get("/douyin/users/get", {"id": aid, "view": "compact"}, key)
                it = (d.get("data") or {}).get("item") or {}
                fans = (it.get("metrics") or {}).get("followers")
                if fans is None:
                    fans = it.get("followers")
                cache[aid] = fans
                changed = True
            except Exception as e:
                print("[作者粉丝查询失败]", e)
                continue
        if fans:
            s["author_fans"] = fans
            s["best_likes"] = b.get("likes") or 0
            s["best_author"] = b.get("author") or ""
            s["lowfan_ratio"] = round((b.get("likes") or 0) / max(fans, 1), 2)
            s["lowfan"] = bool(fans <= 50000 and (b.get("likes") or 0) >= 10000)
    if changed:
        save_author_cache(cache)
    return used


LLM_CACHE_PATH = os.path.join(BASE, "llm_scores.json")
DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"

LLM_SYSTEM = (
    "你是抖音翻唱博主的选题顾问。博主是治愈系女声，27万粉，擅长都市民谣、怀旧抒情，"
    "以吉他或钢琴伴奏为主，慢速或中速。她的爆款是《遗憾》《鲁冰花》《岁月里的花》"
    "《如果有来生》《道别是一件难事》。她不会粤语。"
    "评估每首歌适不适合她翻唱，给 fit 分（0-100 整数）："
    "85-100 高度贴合（民谣/抒情/怀旧/治愈，温柔女声，慢中速）；"
    "60-84 接近（流行抒情、独立民谣）；"
    "40-59 一般；"
    "0-39 不贴合（说唱、摇滚、电音、快歌、网络伤感口水歌、民族风、儿歌、DJ版）。"
    "粤语歌 fit 上限 45 且在 why 里写“粤语”。"
    "只输出 JSON 数组，不要任何解释。每项格式："
    '{"name":"歌名","fit":整数,"genre":"不超过6字的曲风","era":"新歌/近年/经典老歌",'
    '"lang":"zh 或 cantonese 或 other","why":"不超过14字的理由"}'
)


def load_llm_cache():
    if not os.path.exists(LLM_CACHE_PATH):
        return {}
    try:
        with open(LLM_CACHE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_llm_cache(cache):
    with open(LLM_CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(cache, f, ensure_ascii=False, indent=0)


def llm_judge(songs, api_key, model="deepseek-chat", batch=20, hint="", cache_suffix=""):
    """让大模型逐首判断适不适合她翻唱；结果缓存，避免每天重复付费。
    hint 追加在评分标准后面（例如账号近期爆款方向）；cache_suffix 防止不同口径互相污染。"""
    cache = load_llm_cache()
    sys_msg = LLM_SYSTEM + (("\n" + hint) if hint else "")

    def _ck(nm):
        return nm + cache_suffix

    todo = [s for s in songs if _ck(s["name"]) not in cache]
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        payload = {
            "model": model,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": sys_msg},
                {"role": "user", "content": json.dumps(
                    [{"name": s["name"], "artist": s.get("singer", "")} for s in chunk],
                    ensure_ascii=False)},
            ],
        }
        req = urllib.request.Request(
            DEEPSEEK_URL,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + api_key},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=90) as r:
            data = json.loads(r.read().decode("utf-8"))
        text = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
        text = text.strip().strip("`")
        if text.startswith("json"):
            text = text[4:].strip()
        a, b = text.find("["), text.rfind("]")
        items = json.loads(text[a:b + 1]) if a >= 0 and b > a else []
        for it in items:
            nm = (it.get("name") or "").strip()
            if nm:
                cache[_ck(nm)] = {
                    "fit": float(it.get("fit", 50)),
                    "genre": it.get("genre", ""),
                    "era": it.get("era", ""),
                    "lang": it.get("lang", "zh"),
                    "why": it.get("why", ""),
                }
        save_llm_cache(cache)

    for s in songs:
        c = cache.get(_ck(s["name"]))
        if c and c.get("fit") is not None:
            s["fit"] = round(clamp(float(c["fit"])), 1)
            s["fit_guess"] = False
            s["why"] = c.get("why", "")
            s["genre"] = c.get("genre", "")
            s["era"] = c.get("era", "")
            s["lang"] = c.get("lang", "zh")
    return songs


def apply_llm(songs, api_key, hint="", cache_suffix=""):
    llm_judge(songs, api_key, hint=hint, cache_suffix=cache_suffix)
    for s in songs:
        s["total"] = round(
            total_score(s["fit"], s["heat"], s["play"], s["comp"]) - s.get("sat", 0.0), 1)
    return songs


def douyin_songs(key, max_songs=20, topic_ids=None, topic_pages=3):
    """把抖音数据转成打分模型认识的结构。"""
    raw = fetch_douyin(key, max_songs)
    if topic_ids:
        seen = {(r["name"] or "").strip() for r in raw}
        for t in fetch_topic_songs(key, topic_ids, topic_pages):
            if t["name"] in seen:
                continue
            raw.append({
                "id": None, "name": t["name"], "artist": "",
                "heat": t["likes"] // max(1, t["n"]),
                "heat_norm": min(100.0, 40.0 + t["n"] * 15.0),
                "users": None, "duration": None, "growth": None,
                "hint": name_hint(t["name"]), "topic_n": t["n"],
                "topic_n3": t.get("n3", 0), "topic_likes_max": t.get("max_likes", 0),
                "topic_best": t.get("best"),
            })
    out = []
    for r in raw:
        users = r["users"] or 0
        g = r["growth"]
        # 使用人数越多，说明大号已经唱遍，竞争越大
        comp = clamp(100.0 - 16.0 * math.log10(users + 1)) if users else 55.0
        # 增速优先，没有历史时退回榜单热度
        if g is None:
            heat = r["heat_norm"]
        else:
            heat = clamp(45.0 + 10.0 * math.log10(1.0 + g)) if g > 0 else clamp(40.0 + g)
            heat = min(heat, 92.0)
        if r.get("is_new"):
            heat = clamp(heat + 12)
        s = {
            "is_new": r.get("is_new"),
            "name": r["name"],
            "singer": r["artist"],
            "tags": [],
            "note": "",
            "fit": round(r["hint"], 1),
            "fit_guess": True,
            "fit_unknown": False,
            "heat": round(heat, 1),
            "play": 60.0,
            "comp": round(comp, 1),
            "users": r["users"],
            "growth": g,
            "duration": r["duration"],
            "topic_n": r.get("topic_n"),
            "topic_n3": r.get("topic_n3", 0),
            "topic_likes_max": r.get("topic_likes_max", 0),
            "topic_best": r.get("topic_best"),
        }
        # 饱和惩罚：使用人数超过 30 万的歌，想靠翻唱出头基本没位置
        sat = 0.0
        if users:
            lg = math.log10(users)
            if lg > 5.5:
                sat = min(22.0, (lg - 5.5) * 22.0)
        s["sat"] = round(sat, 1)
        s["total"] = round(
            total_score(s["fit"], s["heat"], s["play"], s["comp"]) - sat, 1)
        s["prev"] = 0
        out.append(s)
    llm_key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
    if llm_key:
        try:
            apply_llm(out, llm_key)
        except Exception as e:
            print("[大模型打分失败]", e)
    cfg = load_config()
    black = {x.strip() for x in (cfg.get("blacklist") or []) if x.strip()}
    junk_prefix = ("歌曲", "音乐", "热门", "翻唱", "伴奏")
    out = [s for s in out
           if s["name"] not in black
           and not (s["name"].startswith(junk_prefix) and len(s["name"]) > 2)]
    out.sort(key=lambda s: s["total"], reverse=True)
    return out

PEER_CACHE_PATH = os.path.join(BASE, "peer_song_cache.json")
PEER_PROFILE_PATH = os.path.join(BASE, "peer_profiles.json")

PEER_EXTRACT_SYSTEM = (
    "你是歌曲信息提取器。输入是一批抖音翻唱视频的文案和话题标签，JSON 数组，每项有 i 和 text。"
    "请判断每条视频翻唱的是哪首歌。返回 JSON 数组 [{\"i\":0,\"song\":\"歌名\"}]；"
    "判断不出的（纯伴奏、片段、非翻唱）song 填空字符串。只输出 JSON，不要解释。"
)


def load_peer_cache():
    if not os.path.exists(PEER_CACHE_PATH):
        return {}
    try:
        with open(PEER_CACHE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_peer_cache(c):
    with open(PEER_CACHE_PATH, "w", encoding="utf-8") as f:
        json.dump(c, f, ensure_ascii=False)


def llm_extract_songs(api_key, videos, model="deepseek-chat", batch=30):
    """从标题+话题里让大模型提取歌名，结果按视频缓存。"""
    cache = load_peer_cache()
    todo = [v for v in videos if v["key"] not in cache]
    for i in range(0, len(todo), batch):
        chunk = todo[i:i + batch]
        payload = {
            "model": model, "temperature": 0,
            "messages": [
                {"role": "system", "content": PEER_EXTRACT_SYSTEM},
                {"role": "user", "content": json.dumps(
                    [{"i": j, "text": c["text"]} for j, c in enumerate(chunk)],
                    ensure_ascii=False)},
            ],
        }
        req = urllib.request.Request(
            DEEPSEEK_URL, data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + api_key}, method="POST")
        with urllib.request.urlopen(req, timeout=90) as r:
            data = json.loads(r.read().decode("utf-8"))
        txt = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
        txt = txt.strip().strip("`")
        if txt.startswith("json"):
            txt = txt[4:].strip()
        a, b = txt.find("["), txt.rfind("]")
        arr = json.loads(txt[a:b + 1]) if a >= 0 and b > a else []
        if not arr:
            continue  # 返回解析失败：不要把这批视频缓存成“非歌曲”，下次还会重试
        got = {}
        for it in arr:
            j = it.get("i")
            if isinstance(j, int) and 0 <= j < len(chunk):
                got[j] = (it.get("song") or "").strip()
        for j, c in enumerate(chunk):
            cache[c["key"]] = got.get(j, "")
        save_peer_cache(cache)
    return cache



ARTIST_NAMES = {
    "林俊杰", "王菲", "张靓颖", "孙燕姿", "蔡琴", "许飞", "邓紫棋", "赵雷",
    "周杰伦", "陈奕迅", "李荣浩", "毛不易", "薛之谦", "梁静茹", "刘若英",
    "张惠妹", "莫文蔚", "田馥甄", "陶喆", "王力宏", "五月天", "朴树", "许巍",
    "许嵩", "孙楠", "张学友", "刘德华", "周深", "单依纯", "张碧晨", "郁可唯",
}


def heuristic_song(tags):
    """没有大模型时的兜底：从话题标签里挑第一个不像噪音的词当歌名。"""
    for raw in tags or []:
        if (raw or "").strip() in TOPIC_NOISE:
            continue
        t = clean_tag(raw)
        if not t or t in TOPIC_NOISE:
            continue
        if not (2 <= len(t) <= 12):
            continue
        if re.fullmatch(r"[A-Za-z0-9_.\- ]{1,14}", t):
            continue
        if any(w in t for w in ("翻唱", "清唱", "弹唱", "计划", "挑战", "新歌", "现场")):
            continue
        if t in ARTIST_NAMES:
            continue
        return t
    return ""


def peer_songs(dx_key, links, llm_key, max_videos=25):
    """抓对标博主作品 → 提取歌名 → 按歌聚合。"""
    profiles = {}
    if os.path.exists(PEER_PROFILE_PATH):
        try:
            with open(PEER_PROFILE_PATH, "r", encoding="utf-8") as f:
                profiles = json.load(f)
        except Exception:
            profiles = {}

    videos = []
    for i, link in enumerate(links):
        try:
            sid = sec_uid_of(link)
            if sid not in profiles or not profiles[sid].get("name"):
                prof = dx_get("/douyin/users/get", {"id": sid, "view": "compact"}, dx_key)
                it0 = (prof.get("data") or {}).get("item") or {}
                profiles[sid] = {"name": it0.get("name") or f"博主{i + 1}",
                                 "followers": (it0.get("metrics") or {}).get("followers") or 0}
            uname = profiles[sid]["name"]
            items = fetch_videos(dx_key, link)
        except Exception as e:
            print("[博主抓取失败]", e)
            continue
        for v in items[:max_videos]:
            title = (v.get("title") or v.get("text") or "").strip()
            tags = " ".join(v.get("hashtags") or [])
            key = f"{uname}|{title[:50]}|{str(v.get('published_at'))[:10]}"
            videos.append({
                "key": key, "text": (title + " " + tags)[:300], "author": uname,
                "followers": (profiles.get(sid) or {}).get("followers") or 0,
                "tags": v.get("hashtags") or [],
                "likes": (v.get("metrics") or {}).get("likes") or 0,
                "date": str(v.get("published_at") or "")[:10],
                "pinned": bool(v.get("is_pinned")),
            })
    try:
        with open(PEER_PROFILE_PATH, "w", encoding="utf-8") as f:
            json.dump(profiles, f, ensure_ascii=False)
    except Exception:
        pass
    authors = {v["author"] for v in videos}
    print(f"[对标] {len(authors)} 个博主，共 {len(videos)} 条作品")

    if llm_key:
        song_map = llm_extract_songs(llm_key, videos)
    else:
        song_map = {v["key"]: heuristic_song(v.get("tags")) for v in videos}
    agg = {}
    for v in videos:
        nm = (song_map.get(v["key"]) or "").strip()
        if not nm or len(nm) > 12 or nm in ARTIST_NAMES:
            continue
        a = agg.setdefault(nm, {"name": nm, "authors": set(), "n": 0,
                                "max_likes": 0, "max_author": "", "max_date": "",
                                "last": "", "last_author": "", "last_likes": 0,
                                "ratio": 0.0, "lf_author": "", "lf_followers": 0,
                                "lf_likes": 0, "lf_date": "", "vids": []})
        a["authors"].add(v["author"])
        a["n"] += 1
        a["vids"].append({"date": v["date"], "likes": v["likes"],
                          "author": v["author"], "pinned": v.get("pinned", False),
                          "followers": v.get("followers") or 0})
        if v["likes"] > a["max_likes"]:
            a["max_likes"] = v["likes"]
            a["max_author"] = v["author"]
            a["max_date"] = v["date"]

    today = dt.datetime.now(TZ).date()

    def _age_days(d):
        try:
            return (today - dt.date.fromisoformat(str(d)[:10])).days
        except Exception:
            return 9999

    for a in agg.values():
        mx = a.get("max_likes") or 0
        # 门槛 = 最高赞 1%，但封顶 5000（防止爆款把门槛拉到几十万）、保底 1000。
        floor = min(5000.0, max(1000.0, mx * 0.01))
        def _big_low_vid(x):
            f = x.get("followers") or 0
            return f >= BIG_FANS and (x["likes"] / max(1, f)) < BIG_MIN_RATIO

        cand = [x for x in a.get("vids", [])
                if (not x["pinned"]) and x["date"] and x["likes"] >= floor
                and not _big_low_vid(x)]
        if cand:
            best = max(cand, key=lambda x: (x["date"], x["likes"]))
            a["last"] = best["date"]
            a["last_author"] = best["author"]
            a["last_likes"] = best["likes"]
        else:
            a["last"] = ""
            a["last_author"] = ""
            a["last_likes"] = 0

        # 低粉高赞只认“近期”：非置顶、过赞门槛、且发布在近 3 个自然日内（含今天）。
        # 超过窗口的不再用来撑低粉高赞分（旧视频的赞粉比不代表“现在正在起量”）。
        recent = [x for x in cand if is_fresh_days(_age_days(x["date"]))]
        best_r = 0.0
        for x in recent:
            fow = x.get("followers") or 0
            if fow <= 0:
                continue
            rt = x["likes"] / fow
            if rt > best_r:
                best_r = rt
                a["ratio"] = rt
                a["lf_author"] = x["author"]
                a["lf_followers"] = fow
                a["lf_likes"] = x["likes"]
                a["lf_date"] = x["date"]
        if best_r <= 0:
            a["ratio"] = 0.0
            a["lf_author"] = ""
            a["lf_followers"] = 0
            a["lf_likes"] = 0
            a["lf_date"] = ""

    out = []
    for a in agg.values():
        pn = len(a["authors"])
        s2 = dict(name=a["name"], singer="", tags=[], note="",
                  fit=55.0, fit_guess=True, fit_unknown=False,
                  heat=clamp(45.0 + 14.0 * (pn - 1)), play=60.0, comp=55.0,
                  users=None, growth=None, prev=0, sat=0.0,
                  peers_n=pn, peer_likes_max=a["max_likes"],
                  peer_max_author=a.get("max_author", ""),
                  peer_max_date=a.get("max_date", ""),
                  peer_last=a["last"], peer_videos=a["n"],
                  peer_last_author=a.get("last_author", ""),
                  peer_last_likes=a.get("last_likes", 0),
                  lowfan_ratio=(round(a["ratio"], 4) if a.get("lf_followers") else None), lowfan_author=a["lf_author"],
                  lowfan_followers=a["lf_followers"], lowfan_likes=a["lf_likes"],
                  lowfan_date=a.get("lf_date", ""), lowfan=a["ratio"] >= 5)
        s2["big_low"] = bool(a["lf_followers"] >= BIG_FANS
                             and a["ratio"] < BIG_MIN_RATIO)
        s2["total"] = round(total_score(s2["fit"], s2["heat"], s2["play"], s2["comp"]), 1)
        if pn >= 2:
            out.append(s2)
    out.sort(key=lambda x: (x["total"], x["peers_n"]), reverse=True)
    return out




def days_since(date_str, today=None):
    try:
        d0 = dt.date.fromisoformat(str(date_str)[:10])
        today = today or dt.datetime.now(TZ).date()
        return max(0, (today - d0).days)
    except Exception:
        return 999


FRESH_DAYS = 3  # 时间满分与“近期”窗口：含今天在内共 3 个自然日（今天 12-22 只认 12-20/21/22）


def is_fresh_days(days):
    """窗口判断按“含发布当天与今天”：12-22 看 12-19 算第 4 天，不算 3 天内。"""
    return days is not None and days < FRESH_DAYS


def time_score_of(days):
    """时间分：按含头含尾的自然日跨度算；3 天内（最早 T-2）满分，第 4 天起逐档衰减。"""
    span = days + 1  # 12-22 看 12-19：span=4
    if span <= FRESH_DAYS:
        return 100.0
    if span <= 5:
        return 55.0
    if span <= 7:
        return 35.0
    if span <= 10:
        return 20.0
    return 10.0


def lowfan_score_of(ratio, followers=0, likes=0):
    """低粉高赞：赞粉比越高越好；但粉丝量越大越不说明“歌自己跑出来了”，要打折。"""
    if ratio is None:
        return 45.0  # 近 3 个自然日没有样本，给中性分
    if ratio <= 0:
        return 35.0
    if ratio >= 10:
        sc = 100.0
    elif ratio >= 5:
        sc = 85.0
    elif ratio >= 2:
        sc = 70.0
    elif ratio >= 1:
        sc = 55.0
    else:
        sc = 35.0
    if followers:
        if followers >= 2000000:
            sc *= 0.55
        elif followers >= 1000000:
            sc *= 0.70
        elif followers >= 500000:
            sc *= 0.85
        elif followers <= 100000:
            sc *= 1.10
            if likes >= 5000:
                sc = max(sc, 65.0)
    return clamp(round(sc, 1))


W_TIME, W_FIT, W_LOWFAN, W_CONSENSUS = 0.40, 0.25, 0.30, 0.05

# 大号硬门槛：粉丝 >= 100 万 且 赞粉比 < 0.05 -> 认定为“号带的不是歌带的”，不进 A 榜
BIG_FANS = 1_000_000
BIG_MIN_RATIO = 0.02


def rescore_peers(songs):
    """对标榜综合分 = 时间 40% + 适配 25% + 低粉高赞 30% + 共同翻唱 5%。"""
    today = dt.datetime.now(TZ).date()
    for s in songs:
        d = days_since(s.get("peer_last"), today)
        s["time_days"] = d
        s["time_score"] = time_score_of(d)
        s["lowfan_score"] = lowfan_score_of(s.get("lowfan_ratio"),
                                            s.get("lowfan_followers") or 0,
                                            s.get("lowfan_likes") or 0)
        s["consensus"] = clamp(40.0 + 20.0 * (s.get("peers_n", 1) - 1))
        s["total"] = round(W_TIME * s["time_score"] + W_FIT * s["fit"]
                           + W_LOWFAN * s["lowfan_score"] + W_CONSENSUS * s["consensus"], 1)
    songs.sort(key=lambda x: x["total"], reverse=True)
    return songs



def _profile_call(api_key, obs_txt, strict_need=0, existing=None):
    base_sys = ("你是抖音翻唱选题顾问。下面是这位博主近10天点赞最高的3首作品。"
                "请逐首判断风格（年代、题材、传唱度），再归纳共同画像；"
                "如果这3首风格不同，搜索关键词要覆盖不同方向，不能只围绕其中一首。"
                "请给出 5 个用于抖音搜索同类歌曲的中文关键词："
                "每个必须是抖音上真实有人搜的短词（2-4 个汉字，像话题标签），"
                "必须从这 3 首作品各自的曲风/题材里提炼成能扩散到同类的方向词，"
                "不要直接写这 3 首歌的歌名（她已经唱过，会被排除），"
                "不要用翻唱、音乐、热歌这类通用大词凑数；"
                "不要写描述句，不要并列组合，不要带年代或题材说明。"
                "输出 JSON：{\"styles\":[\"曲风1\",\"曲风2\"],"
                "\"keywords\":[\"词1\",\"词2\",\"词3\",\"词4\",\"词5\"],\"summary\":\"不超过24字\"}")
    if strict_need > 0:
        base_sys += ("上一次给的不够，必须再补 " + str(strict_need) + " 个新词，"
                     "不能与已有词重复：" + "、".join(existing or []))
    payload = {"model": "deepseek-chat", "temperature": 0,
               "messages": [{"role": "system", "content": base_sys},
                            {"role": "user", "content": "近10天点赞最高的3首：" + obs_txt}]}
    req = urllib.request.Request(
        DEEPSEEK_URL, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + api_key},
        method="POST")
    with urllib.request.urlopen(req, timeout=90) as r:
        data = json.loads(r.read().decode("utf-8"))
    txt = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip().strip("`")
    if txt.startswith("json"):
        txt = txt[4:].strip()
    a, b = txt.find("{"), txt.rfind("}")
    try:
        return json.loads(txt[a:b + 1]) if a >= 0 and b > a else {}
    except Exception:
        return {}


GENERIC_KWS = {"翻唱", "音乐", "歌曲", "热歌", "热门", "抖音", "热榜", "歌单", "背景音乐", "热门歌曲"}


def _clean_kws(obj, kws, ban=None):
    """接受 2-4 字关键词；ban=她已唱过的歌名（搜了也会被排除，直接不要）。"""
    ban = ban or set()
    for k in (obj.get("keywords") or []):
        kk = re.sub(r"[\s#_\-、，,/]+", "", str(k or ""))
        if (2 <= len(kk) <= 4 and kk not in kws and kk not in GENERIC_KWS and kk not in ban
                and re.fullmatch(r"[\u4e00-\u9fa5A-Za-z]+", kk)):
            kws.append(kk)
        if len(kws) >= 5:
            break
    if len(kws) < 5:
        for st in (obj.get("styles") or []):
            kk = re.sub(r"[^\u4e00-\u9fa5A-Za-z]", "", str(st or ""))[:4]
            if len(kk) >= 2 and kk not in kws and kk not in GENERIC_KWS and kk not in ban:
                kws.append(kk)
            if len(kws) >= 5:
                break
    return kws


def llm_style_profile(api_key, obs, ban=None):
    """从她最近作品的表现里提炼风格画像 + 固定 5 个搜索关键词（不足会追问补足）。"""
    if not api_key or not obs:
        return {"keywords": [], "styles": [], "summary": ""}
    ban = {str(o.get("song") or "").strip() for o in obs if o.get("song")} | set(ban or ())
    obs_txt = "；".join(f"{o['song']} {o['likes']}赞({o.get('date','')})" for o in obs)
    obj = _profile_call(api_key, obs_txt)
    kws = _clean_kws(obj, [], ban)
    tries = 0
    while len(kws) < 5 and tries < 2:
        tries += 1
        obj2 = _profile_call(api_key, obs_txt, strict_need=5 - len(kws), existing=kws)
        kws = _clean_kws(obj2, kws, ban)
    return {"keywords": kws[:5], "styles": obj.get("styles") or [],
            "summary": obj.get("summary", "")}


B_QUERY_SUFFIX = "翻唱"


def b_candidates(dx_key, llm_key, obs, exclude, max_kw=5, ban=None):
    """B 榜：按账号近期画像搜同类歌（关键词+翻唱），独立于 A 榜候选。
    exclude=她已唱过/已在 A 榜的歌名（不进候选）；ban=生成关键词时也禁用的歌名。"""
    prof = llm_style_profile(llm_key, obs, ban)
    kws = list(prof.get("keywords") or [])[:max_kw]
    prof["keywords"] = kws
    prof["diag"] = {"hits": 0, "songs": 0}
    if not kws:
        return prof, []
    vids, seen, hits = [], set(), 0
    for kw in kws:
        try:
            d = dx_get("/douyin/index/videos/search",
                       {"keyword": kw + B_QUERY_SUFFIX, "view": "standard"}, dx_key)
        except Exception as e:
            print("[B榜搜索失败]", kw, e)
            continue
        for it in (d.get("data") or {}).get("items") or []:
            txt = (it.get("text") or "").strip()
            vid = str(it.get("id") or "")
            if not vid or vid in seen:
                continue
            seen.add(vid)
            hits += 1
            vids.append({"key": f"kw|{vid}", "text": txt[:300],
                         "author": (it.get("author") or {}).get("name") or "",
                         "likes": (it.get("metrics") or {}).get("likes") or 0,
                         "tags": [], "kw": kw})
    prof["diag"] = {"hits": hits, "songs": 0}
    if not vids:
        return prof, []
    smap = llm_extract_songs(llm_key, vids) if llm_key else {v["key"]: heuristic_song(v.get("tags")) for v in vids}
    agg = {}
    for v in vids:
        nm = (smap.get(v["key"]) or "").strip()
        if not nm or len(nm) > 12 or nm in ARTIST_NAMES or nm in exclude:
            continue
        a = agg.setdefault(nm, {"name": nm, "n": 0, "max_likes": 0})
        a["n"] += 1
        a["max_likes"] = max(a["max_likes"], v["likes"])
    prof["diag"]["songs"] = len(agg)
    out = []
    for a in agg.values():
        s2 = dict(name=a["name"], singer="", tags=[], note="", fit=55.0, fit_guess=True,
                  fit_unknown=False, heat=60.0, play=60.0, comp=55.0, users=None,
                  growth=None, prev=0, sat=0.0, self_n=a["n"], self_likes_max=a["max_likes"])
        s2["total"] = round(total_score(s2["fit"], s2["heat"], s2["play"], s2["comp"]), 1)
        out.append(s2)
    out.sort(key=lambda x: (x["self_n"], x["self_likes_max"]), reverse=True)
    return prof, out


def all_self_songs(dx_key, account_link, llm_key, max_pages=16):
    """翻完她主页全部作品（增量：整页视频都提过名就停），返回她唱过的歌名集合。
    歌名用 llm_extract_songs 提取，缓存在 peer_song_cache.json 的 self| 键下。"""
    sid = sec_uid_of(account_link)
    cache = load_peer_cache()
    todo, cursor, pages, scans = [], None, 0, 0
    while pages < max_pages:
        params = {"id": sid, "view": "standard"}
        if cursor:
            params["cursor"] = cursor
        d = dx_get("/douyin/users/videos/list", params, dx_key)
        data = d.get("data") or {}
        items = data.get("items") or []
        pages += 1
        page_new = 0
        for v in items:
            title = (v.get("title") or v.get("text") or "").strip()
            k = f"self|{title[:50]}|{str(v.get('published_at'))[:10]}"
            if k in cache:
                continue
            page_new += 1
            todo.append({
                "key": k,
                "text": (title + " " + " ".join(v.get("hashtags") or []))[:300],
                "author": "", "likes": (v.get("metrics") or {}).get("likes") or 0,
                "date": str(v.get("published_at") or "")[:10],
                "tags": v.get("hashtags") or [],
            })
        scans += len(items)
        page = d.get("page") if isinstance(d.get("page"), dict) else (data.get("page") or {})
        cursor = page.get("next_cursor")
        if not cursor or not page.get("has_more") or page_new == 0:
            break
    if todo and llm_key:
        llm_extract_songs(llm_key, todo)
        cache = load_peer_cache()
    sung = {v for k, v in cache.items()
            if k.startswith("self|") and v and v not in ARTIST_NAMES}
    print(f"[曲库] 她唱过的歌 {len(sung)} 首（本次翻 {pages} 页 / {scans} 条视频，"
          f"新提取 {len(todo)} 条）")
    return sung


def recent_obs(dx_key, account_link, llm_key, n=10, days=10, top=3):
    """取她近 days 天内点赞最高的 top 首歌（不足 top 时退回最近 n 条里取）。"""
    items = fetch_videos(dx_key, account_link)
    items.sort(key=lambda x: str(x.get("published_at") or ""), reverse=True)
    today = dt.datetime.now(TZ).date()
    recent = []
    for v in items:
        d = str(v.get("published_at") or "")[:10]
        try:
            if (today - dt.date.fromisoformat(d)).days <= days:
                recent.append(v)
        except Exception:
            pass
    pool = recent if len(recent) >= top else items[:n]

    vids = []
    for v in pool:
        title = (v.get("title") or v.get("text") or "").strip()
        tags = " ".join(v.get("hashtags") or [])
        k = f"self|{title[:50]}|{str(v.get('published_at'))[:10]}"
        vids.append({"key": k, "text": (title + " " + tags)[:300], "author": "",
                     "likes": (v.get("metrics") or {}).get("likes") or 0,
                     "date": str(v.get("published_at") or "")[:10],
                     "tags": v.get("hashtags") or []})
    if llm_key:
        smap = llm_extract_songs(llm_key, vids)
    else:
        smap = {v["key"]: heuristic_song(v.get("tags")) for v in vids}
    rows = []
    for v in vids:
        nm = (smap.get(v["key"]) or "").strip()
        if nm and nm not in ARTIST_NAMES:
            rows.append({"song": nm, "likes": v["likes"], "date": v["date"]})
    rows.sort(key=lambda r: r["likes"], reverse=True)
    return rows[:top]


def allocate_quota(obs, n=5):
    """按点赞数给 3 个基准方向分名额：每个方向至少 1 首，剩余按点赞比例分配。"""
    m = len(obs)
    if m == 0:
        return []
    if m >= n:
        return [1] * n
    base = [1] * m
    rem = n - m
    # 权重用点赞数的平方根：避免一首爆款把 5 个名额几乎全吃掉
    w = [math.sqrt(max(1, o.get("likes") or 0)) for o in obs]
    total = sum(w)
    quota = [x / total * rem for x in w]
    floors = [int(q) for q in quota]
    for i in range(m):
        base[i] += floors[i]
    left = rem - sum(floors)
    order = sorted(range(m), key=lambda i: quota[i] - floors[i], reverse=True)
    for i in order[:left]:
        base[i] += 1
    return base


def _ask_pick(api_key, anchor, k, cands, used):
    names = [c["name"] for c in cands if c["name"] not in used][:60]
    if not names or k <= 0:
        return []
    sys_msg = ("你是抖音翻唱选题顾问。给定一首基准歌（博主近期高赞作品），从候选里挑 "
               f"{k} 首最适合承接它风格的歌。要求：优先大众熟悉、传唱度高的歌；"
               "太小众、太冷门、网络口水歌、民族风男声合唱这类不要选。只输出 JSON 数组，每项 "
               "{\"name\":\"歌名\",\"score\":0-100整数,\"why\":\"不超过16字，说明承接这首基准歌的哪一点\"}。"
               "歌名必须原样取自候选列表。")
    user_msg = (f"基准歌：《{anchor['song']}》 {anchor['likes']} 赞。"
                f"从候选里挑 {k} 首承接这个风格的歌：{json.dumps(names, ensure_ascii=False)}")
    payload = {"model": "deepseek-chat", "temperature": 0,
               "messages": [{"role": "system", "content": sys_msg},
                            {"role": "user", "content": user_msg}]}
    req = urllib.request.Request(
        DEEPSEEK_URL, data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + api_key},
        method="POST")
    with urllib.request.urlopen(req, timeout=90) as r:
        data = json.loads(r.read().decode("utf-8"))
    txt = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip().strip("`")
    if txt.startswith("json"):
        txt = txt[4:].strip()
    a, b = txt.find("["), txt.rfind("]")
    arr = json.loads(txt[a:b + 1]) if a >= 0 and b > a else []
    byname = {c["name"]: c for c in cands}
    out = []
    for it in arr:
        nm = (it.get("name") or "").strip()
        c = byname.get(nm)
        if not c or nm in used or any(x["name"] == nm for x in out):
            continue
        t = dict(c)
        t["self_score"] = int(it.get("score", 0))
        t["self_why"] = it.get("why", "")
        out.append(t)
    return out[:k]


def llm_self_pick(api_key, obs, cands, n=5):
    """按 3 首基准歌点赞比例分配名额，逐个方向挑（每个方向至少 1 首）。"""
    if not cands:
        return []
    quotas = allocate_quota(obs, n) if obs else [n]
    picked, used = [], set()
    if not api_key or not obs:
        for c in cands[:n]:
            t = dict(c)
            t["self_score"] = round(t.get("fit", 50), 1)
            t["self_why"] = ""
            t["self_anchor"] = ""
            picked.append(t)
        return picked[:n]
    for anchor, k in zip(obs, quotas):
        got = _ask_pick(api_key, anchor, k, cands, used)
        for it in got:
            it["self_anchor"] = anchor["song"]
            it["self_anchor_likes"] = anchor["likes"]
            picked.append(it)
            used.add(it["name"])
    if len(picked) < n:
        for c in sorted(cands, key=lambda x: -(x.get("fit") or 0)):
            if len(picked) >= n:
                break
            if c["name"] in used:
                continue
            t = dict(c)
            t["self_score"] = round(t.get("fit", 50), 1)
            t["self_why"] = ""
            t["self_anchor"] = ""
            picked.append(t)
            used.add(t["name"])
    return picked[:n]


def _song_block(i, s, selfmode=False):
    mark = NUM[i] if i < len(NUM) else f"{i + 1}."
    head = f"**{mark} {s['name']}**  {s.get('total', 0):.0f}分"
    if selfmode:
        head = f"**{mark} {s['name']}**  自选 {s.get('self_score', 0)}分"
    bits = [f"匹配 {s['fit']:.0f}"]
    if selfmode:
        if s.get("self_anchor"):
            bits.append(f"承接《{s['self_anchor']}》")
        if s.get("self_why"):
            bits.append(f"理由：{s['self_why']}")
    else:
        ds = s.get("peer_last") or ""
        if ds:
            lk = s.get("peer_last_likes") or 0
            lkt = f"{lk/10000:.1f}万" if lk >= 10000 else str(lk)
            ev = f"{ds[5:]} {s.get('peer_last_author', '')} {lkt}赞"
        else:
            ev = "无有量近期"
        bits.append(f"时间 {s['time_score']:.0f}（{ev}）")
        bits.append(f"低粉高赞 {s['lowfan_score']:.0f}")
        bits.append(f"{s.get('peers_n', 0)}个博主唱过")
        if s.get("peer_likes_max"):
            mx = s["peer_likes_max"]
            bits.append(f"最高赞{mx/10000:.1f}万" if mx >= 10000 else f"最高赞{mx}")
    blocks = [head, " ｜ ".join(bits)]
    if not selfmode:
        parts = []
        if s.get("lowfan_followers"):
            parts.append(
                f"近期低粉高赞 · {s.get('lowfan_author', '')} {int(s['lowfan_followers']):,} 粉 ｜ "
                f"该条 {int(s.get('lowfan_likes', 0)):,} 赞 ｜ 赞粉比 "
                + (f"{s.get('lowfan_ratio', 0):.2f}" if (s.get('lowfan_ratio') or 0) >= 1
                   else f"{s.get('lowfan_ratio', 0):.4f}")
                + (f" ｜ 发{s.get('lowfan_date', '')[5:]}" if s.get("lowfan_date") else ""))
        else:
            parts.append("近期无低粉高赞样本")
        if s.get("peer_likes_max"):
            parts.append(
                f"历史最高赞(仅参考) · {s.get('peer_max_author', '')} "
                f"{int(s['peer_likes_max']):,} 赞")
        blocks.append(" ｜ ".join(parts))
    if s.get("why"):
        blocks.append(f"「{s['why']}」")
    return blocks


def render_mix(peer_top, self_picks, warns, manual=None):
    blocks = [f"**选题雷达 · 今日 {len(peer_top) + len(self_picks)} 首**"]
    blocks += warns
    blocks.append(f"**A · 对标博主榜（{len(peer_top)} 首）**")
    for i, s in enumerate(peer_top):
        blocks += _song_block(i, s)
    blocks.append(f"**B · 账号自身推荐（{len(self_picks)} 首）**")
    for i, s in enumerate(self_picks):
        blocks += _song_block(i, s, selfmode=True)
    if manual:
        blocks.append("**C · 你自填的（不占 A/B 名额）**")
        for i, s in enumerate(manual):
            mark = NUM[i] if i < len(NUM) else f"{i + 1}."
            blocks.append(f"**{mark} {s['name']}**  匹配 {s.get('fit', 0):.0f}")
            tail = s.get("why") or ""
            if s.get("manual_verdict"):
                tail = (tail + "，" if tail else "") + s["manual_verdict"]
            if tail:
                blocks.append(tail)
    return "\n\n".join(blocks)


def render_raw(songs, top_n=10):
    """B 方案：不打分、不排名，只把两路原始证据摆出来，由人挑。"""
    topic = [s for s in songs if s.get("topic_n")]
    chart = [s for s in songs if s.get("users") is not None]
    topic.sort(key=lambda s: (s["topic_n"], s["heat"]), reverse=True)
    chart.sort(key=lambda s: s["users"], reverse=True)

    blocks = [f"**选题雷达 · 候选池（人工筛，共 {len(songs)} 首）**"]
    blocks.append("这版不打分，只把证据摆出来。哪首对路由你判断。")

    if topic:
        blocks.append("**话题页反复出现**")
        for i, s in enumerate(topic[:top_n // 2 + 2]):
            mark = NUM[i] if i < len(NUM) else str(i + 1)
            line = f"{mark} {s['name']}"
            if s.get("singer"):
                line += f"（{s['singer']}）"
            blocks.append(f"{line} · {s['topic_n']} 条")

    if chart:
        blocks.append("**音乐榜使用量最大**")
        for i, s in enumerate(chart[:top_n // 2 + 2]):
            mark = NUM[i] if i < len(NUM) else str(i + 1)
            line = f"{mark} {s['name']}"
            if s.get("singer"):
                line += f"（{s['singer']}）"
            extra = f"使用 {int(s['users']):,}"
            if s.get("growth") is not None:
                extra += f" · 日均{s['growth']:+.0f}"
            blocks.append(f"{line} · {extra}")

    blocks.append("看到不对的告诉我歌名，我加进黑名单")
    return "\n\n".join(blocks)


# ----------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------
def run(args):
    vocab, weights, base, penalty, anchor_n = load_anchors()
    db = load_db()

    if args.source == "peers":
        cfg = load_config()
        key = (os.environ.get("DATAXAPI_KEY") or "").strip() or cfg.get("dataxapi_key", "")
        links = cfg.get("peers") or []
        if not links:
            raise SystemExit("config.json 里没有 peers")
        llm_key = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
        songs = peer_songs(key, links, llm_key)
        if not songs:
            raise SystemExit("对标博主没有提取到歌名（检查 DeepSeek key）")
        try:
            apply_llm(songs, llm_key)
        except Exception as e:
            print("[大模型打分失败]", e)
        dropped = [x for x in songs if x.get("big_low")]
        for x in dropped:
            print(f"[剔除] {x['name']} | {x.get('lowfan_author', '')} "
                  f"{int(x.get('lowfan_followers') or 0):,}粉 | 赞粉比 {x.get('lowfan_ratio')}")
        songs = [x for x in songs if not x.get("big_low")]
        if dropped:
            print(f"[过滤] 大号且赞粉比<{BIG_MIN_RATIO} 剔除 {len(dropped)} 首")
        rescore_peers(songs)

        # A 榜：先在近 3 个自然日内有量视频的歌里按综合分取，满 7 首才用更旧的补
        fresh = [x for x in songs if is_fresh_days(x.get("time_days"))]
        stale = [x for x in songs if not is_fresh_days(x.get("time_days"))]
        peer_top = (fresh + stale)[:7]
        acc = cfg.get("douyin_account", "")
        obs = []
        if acc:
            try:
                obs = recent_obs(key, acc, llm_key)
            except Exception as e:
                print("[自身作品读取失败]", e)
        sung = set()
        if acc:
            try:
                sung = all_self_songs(key, acc, llm_key)
            except Exception as e:
                print("[曲库读取失败]", e)
        exclude_names = ({s["name"] for s in peer_top} | {o["song"] for o in obs} | sung)
        prof, b_cands = b_candidates(key, llm_key, obs, exclude_names, ban=sung)
        b_relaxed = False
        if b_cands:
            obs_txt = "、".join(f"《{o['song']}》{o['likes']:,}赞" for o in obs)
            hint = ("本次是 B 榜专项评估（补充背景，优先于上面的通用分档）："
                    f"该博主近10天点赞最高的3首是 {obs_txt}，她近期跑出来的方向就是这些。"
                    "凡与这 3 首同题材、同气质的歌——包括儿歌、童谣、亲子、怀旧儿歌——"
                    "fit 给 78-95；不要因为是儿歌/童谣就压到 70 以下。")
            try:
                apply_llm(b_cands, llm_key, hint=hint, cache_suffix="|B")
            except Exception as e:
                print("[大模型打分失败]", e)
            bad_why = ("口水", "土味", "洗脑", "网络神曲", "低俗", "俗气", "口水歌")

            def _b_ok(x, floor):
                return (x.get("fit", 0) >= floor
                        and not any(w in (x.get("why") or "") for w in bad_why))

            good = [x for x in b_cands if _b_ok(x, 70)]
            if not good:
                good = [x for x in b_cands if _b_ok(x, 60)]
                b_relaxed = bool(good)
        else:
            good = []
        self_picks = llm_self_pick(llm_key, obs, good, 5) if good else []

        # C 区：candidates.txt 里用户自己填的歌
        manual_rows = parse_candidates(vocab)
        manual = []
        if manual_rows:
            have = {s["name"] for s in peer_top} | {s["name"] for s in self_picks}
            for r in manual_rows:
                if r["name"] in have:
                    continue
                f = fit_score(r["tags"], weights, base, penalty) if r["tags"] else 55.0
                m = dict(name=r["name"], singer=r["singer"], tags=r["tags"], note=r["note"],
                         fit=round(f if f is not None else 55.0, 1),
                         fit_guess=not bool(r["tags"]), fit_unknown=False,
                         heat=heat_score(r["tags"], r["note"]), play=60.0, comp=55.0,
                         users=None, growth=None, prev=0, manual=True, sat=0.0)
                m["total"] = round(total_score(m["fit"], m["heat"], m["play"], m["comp"]), 1)
                manual.append(m)
            if manual and llm_key:
                try:
                    apply_llm(manual, llm_key)
                except Exception as e:
                    print("[大模型打分失败]", e)
            for m in manual:
                f = m.get("fit", 55)
                m["manual_verdict"] = ("高度贴合，可以直接安排" if f >= 80 else
                                       "贴合，可当主力" if f >= 65 else
                                       "风格一般，唱可以但别当主打" if f >= 45 else
                                       "偏离她的风格，建议放弃")

        today_d = dt.datetime.now(TZ).date()
        earliest = (today_d - dt.timedelta(days=FRESH_DAYS - 1)).strftime("%m-%d")
        warns = [f"对标 {len(links)} 个博主，{len(songs)} 首被 ≥2 人唱过；"
                 f"A分 = 时间{W_TIME:.0%} + 匹配{W_FIT:.0%} + 低粉高赞{W_LOWFAN:.0%} + 共唱{W_CONSENSUS:.0%}",
                 "时间只算非置顶、赞≥最高赞1%的视频（封顶5000、保底1000）",
                 f"时间满分只认近{FRESH_DAYS}个自然日（今天 {today_d.strftime('%m-%d')}，"
                 f"最早 {earliest} 发布）内的有量视频；更早的逐档降分，低粉高赞同窗口",
                 f"大号(≥{BIG_FANS // 10000}万粉)且赞粉比<{BIG_MIN_RATIO} 直接不进 A 榜"]
        if len(fresh) < len(peer_top):
            warns.append(f"{earliest} 起有量视频的只有 {len(fresh)} 首，"
                         f"A 榜补入 {len(peer_top) - len(fresh)} 首更旧的（时间分已降档）")
        diag = prof.get("diag") or {}
        if len(self_picks) < 5:
            tail = (f"；{len(prof.get('keywords') or [])} 词搜出 {diag.get('hits', 0)} 条、"
                    f"提取到 {diag.get('songs', 0)} 首") if prof.get("keywords") else ""
            warns.append(f"B榜只出了 {len(self_picks)} 首（候选不足{tail}）")
        elif b_relaxed:
            warns.append("B榜没有 ≥70 分的歌，已把门槛降到 60 补位")
        if prof.get("summary"):
            st = "／".join(prof.get("styles") or [])
            warns.append(f"B榜画像：{prof['summary']}"
                         + (f"（方向：{st}）" if st else "")
                         + f"（{len(prof.get('keywords') or [])}词+「{B_QUERY_SUFFIX}」搜再合并："
                         + " / ".join(prof.get("keywords") or [])
                         + f"；命中 {diag.get('hits', 0)} 条→{diag.get('songs', 0)} 首）")
        if acc:
            try:
                line = account_report(key, acc, dt.datetime.now(TZ).date().isoformat())
                if line:
                    warns.append("账号 " + line)
                if obs:
                    lst = " · ".join(f"《{o['song']}》{o['likes']:,}赞" for o in obs)
                    warns.append(f"近10天最高赞 {len(obs)} 首：{lst}")
            except Exception as e:
                print("[账号查询失败]", e)

        title = f"选题雷达｜对标 {peer_top[0]['name']} 等 {len(peer_top) + len(self_picks)} 首"
        if manual:
            warns.append(f"candidates.txt 里另有 {len(manual)} 首自填，见 C 区")
        body = render_mix(peer_top, self_picks, warns, manual)
        return finish(args, title, body, peer_top + self_picks, len(songs), 0)

    if args.source == "douyin":
        cfg = load_config()
        key = (os.environ.get("DATAXAPI_KEY") or "").strip() or cfg.get("dataxapi_key", "")
        if not key:
            raise SystemExit("缺少 DATAXAPI_KEY（环境变量或 config.json 的 dataxapi_key）")
        songs = douyin_songs(key, args.max_songs,
                             cfg.get("topic_ids") or [], args.topic_pages)
        if not songs:
            raise SystemExit("抖音接口没有返回可用数据")
        # 把 candidates.txt 里用户自己填的歌并进候选池
        manual_rows = parse_candidates(vocab)
        have = {x["name"] for x in songs}
        added = 0
        for r in manual_rows:
            if r["name"] in have:
                continue
            f = fit_score(r["tags"], weights, base, penalty) if r["tags"] else 55.0
            s1 = dict(name=r["name"], singer=r["singer"], tags=r["tags"], note=r["note"],
                      fit=round(f if f is not None else 55.0, 1),
                      fit_guess=not bool(r["tags"]), fit_unknown=False,
                      heat=heat_score(r["tags"], r["note"]), play=60.0, comp=55.0,
                      users=None, growth=None, prev=0, manual=True, sat=0.0)
            s1["total"] = round(
                total_score(s1["fit"], s1["heat"], s1["play"], s1["comp"]), 1)
            songs.append(s1)
            have.add(r["name"])
            added += 1
        if added:
            llm_key2 = (os.environ.get("DEEPSEEK_API_KEY") or "").strip()
            if llm_key2:
                try:
                    apply_llm(songs, llm_key2)
                except Exception as e:
                    print("[大模型打分失败]", e)
        if args.raw:
            body = render_raw(songs, args.top)
            title = f"选题雷达｜候选 {len(songs)} 首待筛"
            return finish(args, title, body, [], len(songs), 0)
        picked = assign_roles(songs, args.top)
        try:
            used = enrich_lowfan(key, picked)
            if used:
                print(f"[低粉高赞] 补查作者粉丝 {used} 次")
        except Exception as e:
            print("[低粉高赞失败]", e)
        llm_on = any(s.get("why") for s in songs)
        if llm_on:
            tip = "匹配分由 DeepSeek 按她的风格判定，理由附在每首下面"
        else:
            tip = "大模型未生效，匹配分仍是歌名关键词估的，仅供参考"
        warns = [f"音乐榜 + 话题页共 {len(songs)} 首候选，{tip}"]
        acc = cfg.get("douyin_account", "")
        if acc:
            now = dt.datetime.now(TZ)
            try:
                line = account_report(key, acc, now.date().isoformat())
                if line:
                    warns.append("账号 " + line)
                if now.weekday() == 0:  # 每周一附一次作品复盘
                    brief = videos_brief(key, acc)
                    if brief:
                        warns.append("作品 " + brief)
            except Exception as e:
                print("[账号查询失败]", e)
        title = f"选题雷达｜{picked[0]['name']} 等 {len(picked)} 首"
        body = render(picked, len(songs), 0, warns)
        return finish(args, title, body, picked, len(songs), 0)

    rows = parse_candidates(vocab)

    if not rows:
        title = "选题雷达｜候选池空的"
        body = (
            "**今天没有候选**\n\n"
            "在仓库的 `candidates.txt` 里按这个格式加几行：\n\n"
            "`歌名 | 歌手 | 标签 | 备注`\n\n"
            f"标签从这 {len(vocab)} 个词里选：{'、'.join(vocab[:12])}…\n\n"
            "备注随手写，比如「刷到好几次」「大号都在唱」「低粉爆款」"
        )
        return finish(args, title, body, [], 0, 0)

    songs, missing = [], []
    prev_counts = load_prev_counts()
    for r in rows:
        entry = db.get(r["name"], {})
        tags = r["tags"] or entry.get("tags", [])
        fit = fit_score(tags, weights, base, penalty)
        unknown = fit is None
        if unknown:
            missing.append(r["name"])
            fit = 55.0  # 待标注时给中性分，不冤枉也不抬高
        s = dict(r)
        s["fit_unknown"] = unknown
        s["tags"] = tags
        s["fit"] = round(fit, 1)
        s["heat"] = heat_score(tags, r["note"])
        s["play"] = play_score(tags, entry)
        s["comp"] = comp_score(r["note"])
        base_total = total_score(s["fit"], s["heat"], s["play"], s["comp"])
        # 推过的歌自动降权，保证候选池不清空也能轮换出新面孔
        s["prev"] = prev_counts.get(r["name"], 0)
        s["base_total"] = base_total
        s["total"] = round(base_total - min(24.0, 8.0 * s["prev"]), 1)
        songs.append(s)

    picked = assign_roles(songs, args.top)
    title = f"选题雷达｜{picked[0]['name']}" if picked else "选题雷达"
    if len(picked) > 1:
        title = f"选题雷达｜{picked[0]['name']} 等 {len(picked)} 首"

    warns = []
    if len(songs) <= args.top:
        warns.append(
            f"候选只有 {len(songs)} 首，全部保留、没做筛选——"
            f"多填到 {args.top + 2} 首以上，它才开始帮你淘汰"
        )
    if picked and max((p["fit"] or 0) for p in picked) < 55:
        warns.append("这批整体不贴她的声线，建议补几首民谣/治愈向的")

    body = render(picked, len(songs), len(missing), warns)
    return finish(args, title, body, picked, len(songs), len(missing))


def finish(args, title, body, picked, total_cands, missing):
    if args.dry_run:
        print(f"[推送标题] {title}\n")
        print(body)
        print("\n" + "-" * 52 + "\n[dry-run] 未推送")
        return

    cfg = load_config()
    sent = push(args.push, cfg, title, body)

    record = {
        "logged_at": dt.datetime.now(TZ).strftime("%Y-%m-%d %H:%M"),
        "candidates": total_cands,
        "picked": [
            {"name": s.get("name", ""),
             "role": s.get("role", "自选" if "self_score" in s else "对标"),
             "total": s.get("total", 0), "fit": s.get("fit", 0)}
            for s in picked
        ],
        "channel": sent,
    }
    try:
        with open(HISTORY_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as e:
        print("[历史写入失败]", e)

    if sent == "failed":
        raise SystemExit("[!] 推送失败，检查 SERVERCHAN_KEY")


def main():
    ap = argparse.ArgumentParser(description="选题雷达：从候选池挑 5 首翻唱备选")
    ap.add_argument("--top", type=int, default=5, help="推几首，默认 5")
    ap.add_argument("--source", default="manual", choices=["manual", "douyin", "peers"],
                    help="manual=读 candidates.txt；douyin=自动拉抖音音乐榜")
    ap.add_argument("--max-songs", type=int, default=20,
                    help="抖音模式下最多查几首的使用人数，每首 $0.002")
    ap.add_argument("--raw", action="store_true",
                    help="不打分只列候选，人工筛")
    ap.add_argument("--topic-pages", type=int, default=3,
                    help="每个话题翻几页，每页 10 条、$0.002")
    ap.add_argument("--push", help="推送通道，默认读 config.json")
    ap.add_argument("--dry-run", action="store_true", help="只打印不推送")
    ap.add_argument("--list-tags", action="store_true", help="打印可用标签词表")
    args = ap.parse_args()

    if args.list_tags:
        vocab, weights, base, penalty, n = load_anchors()
        print(f"锚点 {n} 首，标签词表：")
        for i in range(0, len(vocab), 6):
            print("  " + "  ".join(vocab[i:i + 6]))
        print("\n标签权重（越高越代表她的风格内核）：")
        for t, w in sorted(weights.items(), key=lambda x: -x[1]):
            print(f"  {t:<8}{w:.2f}")
        return

    run(args)


if __name__ == "__main__":
    main()
