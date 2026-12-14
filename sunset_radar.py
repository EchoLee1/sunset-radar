#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
落日雷达 / sunset_radar.py
------------------------------------------------------------
按机位 + 当天云层结构，判断是否值得去拍落日，并推送到微信。

设计原则
1. 零第三方依赖，只用标准库（urllib / json / math）。
2. 落日时刻用 NOAA 太阳位置算法本地计算，不依赖任何接口。
3. 天气只用 Open-Meteo 的三层云量（低/中/高云），能区分"有云可染色"
   和"低云封天挡光"——这是普通天气预报做不到的。
4. 地形遮蔽：滇池东岸向西是西山，太阳实际比天文日落更早消失。
   每个机位配一个 horizon_deg（地平线高度角），可自行校准。
5. 推送通道可切换，默认 console。填好 token 后可走微信。

用法
  python sunset_radar.py                      # 自动判断时段，按 config 推送
  python sunset_radar.py --dry-run             # 只打印，不推送
  python sunset_radar.py --slot preview        # 报明天（头天晚上跑）
  python sunset_radar.py --slot confirm        # 报今天（当天下午跑）
  python sunset_radar.py --view dounan         # 换机位
  python sunset_radar.py --date 2026-12-20     # 指定日期
  python sunset_radar.py --push test           # 测试推送通道
  python sunset_radar.py --report              # 看最近历史评分
"""

import argparse
import datetime as dt
import json
import math
import os
import sys
import urllib.parse
import urllib.request

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# 中国大陆无夏令时，固定 UTC+8 与 Asia/Shanghai 完全等价；
# Windows 自带 Python 常缺 tzdata，因此不使用 zoneinfo。
TZ = dt.timezone(dt.timedelta(hours=8), "Asia/Shanghai")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
HISTORY_PATH = os.path.join(BASE_DIR, "history.jsonl")

OPEN_METEO = "https://api.open-meteo.com/v1/forecast"

HOURLY_VARS = [
    "temperature_2m",
    "relative_humidity_2m",
    "dew_point_2m",
    "precipitation",
    "precipitation_probability",
    "cloud_cover",
    "cloud_cover_low",
    "cloud_cover_mid",
    "cloud_cover_high",
    "visibility",
    "wind_speed_10m",
    "wind_direction_10m",
]


# ----------------------------------------------------------------------
# 配置
# ----------------------------------------------------------------------
def load_config():
    if not os.path.exists(CONFIG_PATH):
        cfg = default_config()
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        print("[初始化] 已生成默认 config.json，请按需修改 webhook / token。")
        return cfg
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def default_config():
    return {
        "view": "laoyuhe",
        "viewpoints": {
            "laoyuhe": {
                "name": "捞鱼河湿地公园",
                "lat": 24.8190,
                "lon": 102.7710,
                "horizon_deg": 1.6,
                "note": "向西隔滇池望西山，山脊约 1.6°，太阳比天文日落早约 8 分钟落下",
            },
            "dounan": {
                "name": "斗南湿地公园",
                "lat": 24.8943,
                "lon": 102.7689,
                "horizon_deg": 1.9,
                "note": "距西山略远但山脊更高，遮蔽约 1.9°",
            },
        },
        "reserve_minutes": 10,
        "push": {
            "channel": "console",
            "pushplus_token": "",
            "serverchan_key": "",
            "wecom_webhook": "",
            "bark_url": "",
        },
    }


# ----------------------------------------------------------------------
# 太阳位置（NOAA 简化算法）
# ----------------------------------------------------------------------
def solar_alt_az(t, lat, lon):
    """返回 (高度角, 方位角) 单位度；方位角自正北顺时针。"""
    doy = t.timetuple().tm_yday
    hour = t.hour + t.minute / 60.0 + t.second / 3600.0
    g = 2 * math.pi / 365.0 * (doy - 1 + (hour - 12) / 24.0)  # 已是弧度，勿再套 radians()

    eqtime = 229.18 * (
        0.000075
        + 0.001868 * math.cos(g)
        - 0.032077 * math.sin(g)
        - 0.014615 * math.cos(2 * g)
        - 0.040849 * math.sin(2 * g)
    )
    decl = (
        0.006918
        - 0.399912 * math.cos(g)
        + 0.070257 * math.sin(g)
        - 0.006758 * math.cos(2 * g)
        + 0.000907 * math.sin(2 * g)
        - 0.002697 * math.cos(3 * g)
        + 0.00148 * math.sin(3 * g)
    )

    tst = hour * 60.0 + eqtime + 4.0 * lon - 60.0 * 8.0  # 固定按 UTC+8
    ha = math.radians(tst / 4.0 - 180.0)

    latr = math.radians(lat)
    cosz = math.sin(latr) * math.sin(decl) + math.cos(latr) * math.cos(decl) * math.cos(ha)
    cosz = max(-1.0, min(1.0, cosz))
    alt = 90.0 - math.degrees(math.acos(cosz))

    az = math.degrees(
        math.atan2(
            math.sin(ha),
            math.cos(ha) * math.sin(latr) - math.tan(decl) * math.cos(latr),
        )
    ) + 180.0
    return alt, az % 360.0


def find_evening_crossing(date, lat, lon, target_alt):
    """找当天傍晚高度角下降到 target_alt 的时刻（本地时间）。"""
    start = dt.datetime.combine(date, dt.time(12, 0), TZ)
    prev_t, prev_a = None, None
    for i in range(0, 10 * 60):  # 12:00 -> 22:00，每分钟一步
        t = start + dt.timedelta(minutes=i)
        a = solar_alt_az(t, lat, lon)[0]
        if prev_a is not None and prev_a >= target_alt > a:
            if prev_a == a:
                return t
            frac = (prev_a - target_alt) / (prev_a - a)
            return prev_t + dt.timedelta(seconds=(t - prev_t).total_seconds() * frac)
        prev_t, prev_a = t, a
    return None


# ----------------------------------------------------------------------
# 天气数据
# ----------------------------------------------------------------------
def fetch_forecast(lat, lon, days=3):
    params = {
        "latitude": round(lat, 4),
        "longitude": round(lon, 4),
        "hourly": ",".join(HOURLY_VARS),
        "daily": "sunrise,sunset",
        "timezone": "Asia/Shanghai",
        "wind_speed_unit": "ms",
        "forecast_days": str(days),
        "models": "best_match",
    }
    url = OPEN_METEO + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "sunset-radar/1.0"})
    with urllib.request.urlopen(req, timeout=40) as r:
        raw = json.loads(r.read().decode("utf-8"))

    if "hourly" not in raw:
        raise RuntimeError("天气接口返回异常: " + json.dumps(raw)[:300])

    h = raw["hourly"]
    times = [dt.datetime.fromisoformat(s).replace(tzinfo=TZ) for s in h["time"]]
    series = {}
    for k in HOURLY_VARS:
        series[k] = h.get(k, [None] * len(times))
    return times, series, raw


def sample_at(times, values, t):
    """在整点序列上做线性插值，避免整点与日落时刻错位 30 分钟。"""
    if not times:
        return None
    if t <= times[0]:
        return values[0]
    if t >= times[-1]:
        return values[-1]
    for i in range(len(times) - 1):
        if times[i] <= t <= times[i + 1]:
            a, b = values[i], values[i + 1]
            if a is None:
                return b
            if b is None:
                return a
            span = (times[i + 1] - times[i]).total_seconds()
            ratio = (t - times[i]).total_seconds() / span if span else 0
            return a + (b - a) * ratio
    return None


# ----------------------------------------------------------------------
# 评分模型
# ----------------------------------------------------------------------
def clamp(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


def trapezoid(x, lo, hi, soft=25.0):
    """在 [lo, hi] 内为 1，向两侧线性衰减到 0。"""
    if x is None:
        return 0.5
    if lo <= x <= hi:
        return 1.0
    if x < lo:
        return clamp((x - (lo - soft)) / soft)
    return clamp(((hi + soft) - x) / soft)


def compute_score(env, horizon_deg):
    """
    两个物理因子相乘：
      light   —— 有没有直射光能照到云上（低云遮挡 × 通透度 × 降水）
      canvas  —— 有没有云可以被染色（中云/高云云幕）
    晴天无云也得 35 分（干净的落日，但不是火烧云）。
    """
    low = env["low"] if env["low"] is not None else 50.0
    mid = env["mid"] if env["mid"] is not None else 50.0
    high = env["high"] if env["high"] is not None else 0.0

    # 1) 低云遮挡：35% 以下不挡光，80% 以上基本封死
    light_low = 1.0 - clamp((low - 35.0) / 45.0)

    # 1b) 中云接近满覆盖时透光率大幅下降（厚云deck只剩散射光）
    if mid >= 80:
        light_low *= 1.0 - (mid - 80.0) / 20.0 * 0.45

    # 2) 云幕：中云最有效，高云略打折。
    #    中云甜区 35-75%（30% 以下不成幕）；高云甜区 15-70%。
    #    中云接近满覆盖时，光到不了高云层，高云不再构成有效幕布。
    mid_canvas = trapezoid(mid, 35, 75, 18)
    high_canvas = 0.75 * trapezoid(high, 20, 70, 14) * (1.0 - clamp((mid - 70) / 22.0))
    canvas = max(mid_canvas, high_canvas)

    # 3) 通透度：能见度 3km 以下算废，15km 以上满分
    vis = env["vis"] if env["vis"] is not None else 15000.0
    clarity = clamp((vis - 3000.0) / 12000.0)

    # 4) 降水：15% 以下不扣分，85% 以上视为废
    pop = env["pop"] if env["pop"] is not None else 0.0
    rain = 1.0 if pop <= 15 else clamp((85.0 - pop) / 70.0)
    if env["precip"] is not None and env["precip"] >= 0.5:
        rain *= 0.3

    # 5) 全灰天惩罚：中高云双双 >85%，变成均匀灰幕，光进不到上层
    if mid >= 85 and high >= 85:
        canvas = min(canvas, 0.15)
        light_low *= 0.75

    light = light_low * clarity * rain
    score = 100.0 * light * (0.30 + 0.70 * canvas ** 1.25)
    # 火烧云潜力要求云幕真正成型，用 1.5 次幂压低"薄云"的虚高
    fire = 100.0 * light * (canvas ** 1.5)

    parts = {
        "light_low": light_low,
        "canvas": canvas,
        "clarity": clarity,
        "rain": rain,
        "light": light,
        "fire": fire,
    }
    return round(score, 1), round(fire, 1), parts


def verdict(score, fire, mid=0.0, high=0.0):
    thick = mid >= 88 or (mid + high) >= 150  # 中高云接近铺满
    if score < 20:
        return "废天", "别去了，光进不来或通透度太差。"
    if thick:
        return "灰幕天", "中高云基本铺满，光到不了云底，颜色出不来，改天再看。"
    if score < 40:
        if (mid + high) < 35:
            return "干净落日", "天空干净，适合拍剪影、水面倒影、长曝。别指望火烧云。"
        return "云多寡淡", "有云但不成幕，颜色偏淡，顺路可以去，不必专程。"
    if score < 55:
        return "可以去", "云量配比一般，可能有薄彩，值得碰一次。"
    if score < 72:
        return "值得跑一趟", "云幕成形，有较大概率出现明显的晚霞染色。"
    return "重点日", "云层结构理想，按火烧云准备电池和机位。"


# ----------------------------------------------------------------------
# 时间线
# ----------------------------------------------------------------------
def build_timeline(date, lat, lon, horizon_deg):
    sunset = find_evening_crossing(date, lat, lon, -0.833)
    ridge = find_evening_crossing(date, lat, lon, horizon_deg)
    golden_start = find_evening_crossing(date, lat, lon, 6.0)
    blue_start = find_evening_crossing(date, lat, lon, -4.0)
    blue_end = find_evening_crossing(date, lat, lon, -6.0)
    alt, az = solar_alt_az(ridge or sunset, lat, lon)
    return {
        "sunset": sunset,
        "ridge": ridge,
        "golden_start": golden_start,
        "blue_start": blue_start,
        "blue_end": blue_end,
        "azimuth": az,
    }


def fmt(t, sep=":"):
    return t.strftime("%H" + sep + "%M") if t else "--:--"


# ----------------------------------------------------------------------
# 评级渲染
# ----------------------------------------------------------------------
def bar(v, width=10):
    n = int(round(clamp(v / 100.0) * width))
    return "#" * n + "." * (width - n)


def wind_dir(deg):
    if deg is None:
        return "?"
    names = ["北", "东北", "东", "东南", "南", "西南", "西", "西北"]
    return names[int((deg % 360) / 45.0 + 0.5) % 8]


def advice_from_parts(p, env):
    tips = []
    if p["canvas"] < 0.25:
        tips.append("云太少，主拍光比与倒影，别等火烧云")
    elif p["canvas"] > 0.7:
        tips.append("云幕够，重点守西方地平线是否露缝")
    if p["light_low"] < 0.6:
        tips.append("低云偏多，注意西边云底高度，可能要等缝隙")
    if p["clarity"] < 0.6:
        tips.append("通透度一般，长焦压缩会发灰，靠前景补层次")

    t = env.get("temp")
    dp = env.get("dew")
    rh = env.get("rh")
    if t is not None and dp is not None and (t - dp) < 2.5:
        tips.append("露点差不足 3℃，镜头易起雾，带擦镜布")
    elif rh is not None and rh > 90:
        tips.append("湿度超 90%，注意镜头结露")

    ws = env.get("wind")
    if ws is not None and ws >= 6:
        tips.append("风速偏大，长曝要压稳脚架")
    return "；".join(tips) if tips else "条件平稳，按常规准备即可。"


def render(meta, tl, env, score, fire, parts, slot):
    """
    微信卡片渲染注意事项：
    1. 单换行会被合并成空格，所以每块只写一行，块之间空一行。
    2. 不用 ASCII 进度条（###...），在窄卡片里很丑，改用数字。
    3. 标题独立成立，正文只放决策所需。
    """
    tag, _ = verdict(score, fire, env["mid"], env["high"])
    name = meta["name"]
    weekday = "一二三四五六日"[tl["sunset"].weekday()]
    arrive = tl["golden_start"] - dt.timedelta(minutes=meta.get("reserve_minutes", 10))

    short = name.replace("湿地公园", "").replace("国家", "")
    title = f"落日雷达｜{short} 评分{score:.0f} {tag}｜{fmt(arrive)}到场"

    az = tl["azimuth"]
    slot_txt = "明日预判" if slot == "preview" else "今日确认"

    blocks = [
        f"**{tl['sunset'].strftime('%m/%d')} 周{weekday} · {score:.0f}/100 · {tag}** · {slot_txt}",
        f"落山 **{fmt(tl['ridge'])}** ｜ 到场 **{fmt(arrive)}**",
        f"落点 {az:.0f}° ｜ 蓝调 {fmt(tl['blue_start'])}–{fmt(tl['blue_end'])}",
        f"低云 {env['low']:.0f}% ｜ 中云 {env['mid']:.0f}% ｜ 高云 {env['high']:.0f}%",
        f"能见度 {env['vis'] / 1000:.0f}km ｜ 降水 {env['pop']:.0f}% ｜ "
        f"{wind_dir(env['wdir'])}风 {env['wind']:.1f}m/s",
        advice_from_parts(parts, env),
    ]
    return title, "\n\n".join(blocks)


# ----------------------------------------------------------------------
# 推送
# ----------------------------------------------------------------------
def post_json(url, payload, headers=None):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    h = {"Content-Type": "application/json", "User-Agent": "sunset-radar/1.0"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, data=data, headers=h, method="POST")
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def _cred(p, key, env_name):
    """优先读环境变量，便于在 GitHub Actions 里用 Secrets，避免 token 进代码。"""
    v = (os.environ.get(env_name) or "").strip()
    return v or p.get(key, "")


def push(channel, cfg, title, content):
    p = cfg.get("push", {})
    channel = channel or os.environ.get("PUSH_CHANNEL", "") or p.get("channel", "console")

    if channel == "console":
        print(content)
        return "console"

    try:
        if channel == "pushplus":
            token = _cred(p, "pushplus_token", "PUSHPLUS_TOKEN")
            if not token:
                raise RuntimeError("缺少 pushplus token（config.json 或环境变量 PUSHPLUS_TOKEN）")
            out = post_json(
                "https://www.pushplus.plus/send",
                {"token": token, "title": title, "content": content, "template": "markdown"},
            )
            print("[pushplus]", out)
            if json.loads(out).get("code") != 200:
                raise RuntimeError("PushPlus 拒绝了这次推送")

        elif channel == "serverchan":
            key = _cred(p, "serverchan_key", "SERVERCHAN_KEY")
            if not key:
                raise RuntimeError("缺少 SERVERCHAN_KEY（GitHub Secret 或环境变量）")
            if not key.startswith("SCT"):
                raise RuntimeError(
                    "SendKey 应以 SCT 开头，那是 Server酱 Turbo。"
                    "sctp 开头的是 Server酱³，接口地址不同，本脚本不支持"
                )
            body = urllib.parse.urlencode({"title": title, "desp": content}).encode()
            req = urllib.request.Request(
                f"https://sctapi.ftqq.com/{key}.send",
                data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=30) as r:
                out = r.read().decode("utf-8", "replace")
            print("[serverchan]", out)
            if json.loads(out).get("code") != 0:
                raise RuntimeError("Server酱拒绝了这次推送")

        elif channel == "wecom":
            url = _cred(p, "wecom_webhook", "WECOM_WEBHOOK")
            if not url:
                raise RuntimeError("缺少 wecom webhook（config.json 或环境变量 WECOM_WEBHOOK）")
            out = post_json(
                url, {"msgtype": "markdown", "markdown": {"content": f"**{title}**\n{content}"}}
            )
            print("[wecom]", out)

        elif channel == "bark":
            base = _cred(p, "bark_url", "BARK_URL").rstrip("/")
            if not base:
                raise RuntimeError("缺少 bark url（config.json 或环境变量 BARK_URL）")
            url = f"{base}/{urllib.parse.quote(title)}/{urllib.parse.quote(content)}"
            with urllib.request.urlopen(url, timeout=30) as r:
                print("[bark]", r.read().decode("utf-8", "replace"))

        else:
            raise RuntimeError(f"未知推送通道: {channel}")

        return channel

    except Exception as e:
        print(f"[推送失败] {channel}: {e}\n--- 以下为未送达内容 ---\n{content}")
        return "failed"


# ----------------------------------------------------------------------
# 历史记录
# ----------------------------------------------------------------------
def log_history(record):
    try:
        with open(HISTORY_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception as e:
        print("[历史写入失败]", e)


def show_report(days=14):
    if not os.path.exists(HISTORY_PATH):
        print("还没有历史记录。")
        return
    rows = []
    with open(HISTORY_PATH, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except Exception:
                    pass
    rows = rows[-days * 3:]
    print(f"{'记录时间':<17}{'目标日':<12}{'机位':<10}{'评分':>6}{'火烧云':>7}  判定")
    for r in rows:
        print(
            f"{r.get('logged_at',''):<17}{r.get('date',''):<12}"
            f"{r.get('view_name',''):<10}{r.get('score',0):>6}"
            f"{r.get('fire',0):>7}  {r.get('verdict','')}"
        )


# ----------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------
def run(args):
    cfg = load_config()
    view_key = args.view or cfg.get("view", "laoyuhe")
    vps = cfg.get("viewpoints", {})
    if view_key not in vps:
        raise SystemExit(f"机位 '{view_key}' 不在 config.json 中，可选：{list(vps)}")
    meta = dict(vps[view_key])
    meta["reserve_minutes"] = cfg.get("reserve_minutes", 10)

    if args.horizon is not None:
        meta["horizon_deg"] = args.horizon

    now = dt.datetime.now(TZ)
    slot = args.slot
    if slot == "auto":
        slot = "confirm" if 13 <= now.hour < 19 else "preview"

    if args.date:
        target = dt.date.fromisoformat(args.date)
    elif slot == "confirm":
        target = now.date()
    else:
        target = now.date() + dt.timedelta(days=1)

    lat, lon = meta["lat"], meta["lon"]
    tl = build_timeline(target, lat, lon, meta["horizon_deg"])
    if not tl["sunset"] or not tl["ridge"]:
        raise SystemExit("无法计算落日时刻，请检查经纬度。")

    times, series, raw = fetch_forecast(lat, lon, days=3)

    key_t = tl["ridge"]
    env = {
        "low": sample_at(times, series["cloud_cover_low"], key_t),
        "mid": sample_at(times, series["cloud_cover_mid"], key_t),
        "high": sample_at(times, series["cloud_cover_high"], key_t),
        "vis": sample_at(times, series["visibility"], key_t),
        "pop": sample_at(times, series["precipitation_probability"], key_t),
        "precip": sample_at(times, series["precipitation"], key_t),
        "rh": sample_at(times, series["relative_humidity_2m"], key_t),
        "temp": sample_at(times, series["temperature_2m"], key_t),
        "dew": sample_at(times, series["dew_point_2m"], key_t),
        "wind": sample_at(times, series["wind_speed_10m"], key_t),
        "wdir": sample_at(times, series["wind_direction_10m"], key_t),
    }
    for k, dflt in (("low", 50), ("mid", 50), ("high", 0), ("vis", 15000),
                    ("pop", 0), ("precip", 0), ("rh", 60), ("temp", 15),
                    ("dew", 5), ("wind", 2), ("wdir", 180)):
        if env[k] is None:
            env[k] = float(dflt)

    score, fire, parts = compute_score(env, meta["horizon_deg"])
    title, content = render(meta, tl, env, score, fire, parts, slot)

    if args.json:
        print(json.dumps({
            "view": view_key, "date": str(target), "slot": slot,
            "score": score, "fire": fire, "verdict": verdict(score, fire, env["mid"], env["high"])[0],
            "timeline": {k: (v.isoformat() if hasattr(v, "isoformat") else v)
                         for k, v in tl.items()},
            "env": env, "parts": parts,
        }, ensure_ascii=False, indent=2))
        return

    sent = "dry-run"
    if args.dry_run:
        print(f"[推送标题] {title}\n")
        print(content)
        print("\n" + "-" * 52)
        print(f"[dry-run] 通道={args.push or cfg.get('push',{}).get('channel')}，未推送")
    else:
        sent = push(args.push, cfg, title, content)

    log_history({
        "logged_at": now.strftime("%Y-%m-%d %H:%M"),
        "date": str(target),
        "slot": slot,
        "view": view_key,
        "view_name": meta["name"],
        "score": score,
        "fire": fire,
        "verdict": verdict(score, fire, env["mid"], env["high"])[0],
        "channel": sent,
        "low": env["low"], "mid": env["mid"], "high": env["high"],
        "vis_km": round(env["vis"] / 1000, 1),
        "pop": env["pop"],
    })

    # 推送失败必须让外层知道，否则 GitHub Actions 会显示绿勾造成误判
    if sent == "failed":
        raise SystemExit("[!] 推送失败：请检查 token 是否正确、是否已关注对应公众号")


def main():
    ap = argparse.ArgumentParser(description="落日雷达：按云层结构判断是否值得去拍落日")
    ap.add_argument("--view", help="机位 key（见 config.json）")
    ap.add_argument("--slot", default="auto", choices=["auto", "preview", "confirm"],
                    help="preview=报明天，confirm=报今天")
    ap.add_argument("--date", help="指定日期 YYYY-MM-DD")
    ap.add_argument("--horizon", type=float, help="覆盖地形遮蔽角（度）")
    ap.add_argument("--push", help="推送通道：console/pushplus/serverchan/wecom/bark/test")
    ap.add_argument("--dry-run", action="store_true", help="只打印不推送")
    ap.add_argument("--json", action="store_true", help="输出原始 JSON")
    ap.add_argument("--report", action="store_true", help="查看最近历史评分")
    args = ap.parse_args()

    if args.report:
        show_report()
        return

    if args.push == "test":
        cfg = load_config()
        ch = cfg.get("push", {}).get("channel", "console")
        ch = ch if ch != "console" else "pushplus"
        push(ch, cfg, "落日雷达 测试消息", "推送通道已连通。明天起会按时提醒你。")
        return

    run(args)


if __name__ == "__main__":
    main()
