import os
import time
import math
import requests
from datetime import datetime, timezone, timedelta

# ================= 基础配置 =================
TOKEN = os.environ.get("PUSHPLUS_TOKEN", "")
RUN_MODE = (os.environ.get("RUN_MODE") or "").strip().lower()
if not RUN_MODE:
    if os.environ.get("TEST_MODE") == "1":
        RUN_MODE = "test"
    elif os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        RUN_MODE = "monitor"
    else:
        RUN_MODE = "auto"

TEST_MODE = RUN_MODE == "test"
INTERACTIVE_MONITOR = RUN_MODE == "monitor"  # 手机手动启动实盘时，推送启动/状态回执
TZ_CN = timezone(timedelta(hours=8))

KC_CODE = "sh588000"    # 科创50ETF
BANK_CODE = "sh512800"  # 银行ETF
WIND_CODE = "sh588170"  # 科创半导体ETF（风向标）

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Referer": "https://gu.qq.com/",
}

# 冷却锁记录（防止同一信号30分钟内刷屏）
cooldown = {}


def now_cn():
    return datetime.now(TZ_CN)


def push_wechat(title, content):
    if not TOKEN:
        print(f"[未配置Token] {title}\n{content}")
        return
    url = "http://www.pushplus.plus/send"
    payload = {
        "token": TOKEN,
        "title": title,
        "content": content,
        "template": "markdown"
    }
    try:
        r = requests.post(url, json=payload, timeout=10)
        print(f"[{now_cn().strftime('%H:%M:%S')}] 推送结果: {title} -> {r.json().get('msg')}")
    except Exception as e:
        print(f"推送失败: {e}")


def can_alert(key, minutes=30):
    now_ts = time.time()
    if now_ts - cooldown.get(key, 0) >= minutes * 60:
        cooldown[key] = now_ts
        return True
    return False


def get_realtime_quotes():
    """拉取腾讯实时行情（海外IP友好）"""
    url = f"https://qt.gtimg.cn/q={KC_CODE},{BANK_CODE},{WIND_CODE}"
    r = requests.get(url, headers=HTTP_HEADERS, timeout=8)
    r.raise_for_status()
    lines = r.text.strip().split("\n")
    res = {}
    for line in lines:
        if "=" not in line:
            continue
        code = line.split("=")[0].replace("v_", "")
        parts = line.split('"')[1].split("~")
        if len(parts) < 35:
            continue
        res[code] = {
            "name": parts[1],
            "price": float(parts[3]),
            "prev_close": float(parts[4]),
            "bid1": float(parts[9]) if parts[9] else 0.0,
            "ask1": float(parts[19]) if parts[19] else 0.0,
            "time_str": parts[30],  # YYYYMMDDHHMMSS
            "pct": float(parts[32])
        }
    return res


def _fetch_daily_closes(today_str):
    """多源拉取 588000 日线收盘价（避开已触发腾讯 WAF 501 的 web.ifzq.gtimg.cn）"""
    sources = [
        ("ifzq", f"https://ifzq.gtimg.cn/appstock/app/fqkline/get?param={KC_CODE},day,,,65,qfq"),
        ("qq_proxy", f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get?param={KC_CODE},day,,,65,qfq"),
        ("sina", f"https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData?symbol={KC_CODE}&scale=240&ma=no&datalen=65"),
    ]
    last_err = None
    for name, url in sources:
        try:
            r = requests.get(url, headers=HTTP_HEADERS, timeout=10)
            r.raise_for_status()
            data = r.json()
            if name == "sina":
                hist = [float(x["close"]) for x in data if x["day"] < today_str]
            else:
                kdata = data["data"][KC_CODE].get("qfqday") or data["data"][KC_CODE].get("day")
                hist = [float(x[2]) for x in kdata if x[0] < today_str]
            if len(hist) >= 20:
                print(f"日线数据来源: {name}（{len(hist)} 条）")
                return hist
            last_err = ValueError(f"{name} 返回数据不足: {len(hist)}")
        except Exception as e:
            last_err = e
            print(f"日线接口 {name} 失败: {e}")
    raise last_err


def get_ma_status():
    """获取 588000 日线 MA20 / MA60 判断今日权限"""
    today_str = now_cn().strftime("%Y-%m-%d")
    # 剔除当天未收盘的K线，取截至昨日的真实收盘价
    hist = _fetch_daily_closes(today_str)
    last_close = hist[-1]
    ma20 = sum(hist[-20:]) / 20
    ma60 = sum(hist[-60:]) / 60 if len(hist) >= 60 else ma20

    if last_close > ma20:
        state = "多头/震荡(>MA20)"
        neg_thresh = -2.5
    elif last_close > ma60:
        state = "转弱警示(MA60~MA20)"
        neg_thresh = -3.5
    else:
        state = "破位熔断(<=MA60)"
        neg_thresh = -99.0  # 熔断禁止买入
    return last_close, ma20, ma60, state, neg_thresh


def _fetch_m30_bars():
    """多源拉取 588000 30分钟K线（返回 [(close, vol), ...]）"""
    sources = [
        ("ifzq", f"https://ifzq.gtimg.cn/appstock/app/kline/mkline?param={KC_CODE},m30,,30"),
        ("qq_proxy", f"https://proxy.finance.qq.com/ifzqgtimg/appstock/app/kline/mkline?param={KC_CODE},m30,,30"),
        ("sina", f"https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/CN_MarketData.getKLineData?symbol={KC_CODE}&scale=30&ma=no&datalen=30"),
    ]
    last_err = None
    for name, url in sources:
        try:
            r = requests.get(url, headers=HTTP_HEADERS, timeout=8)
            r.raise_for_status()
            data = r.json()
            if name == "sina":
                bars = [(float(b["close"]), float(b["volume"])) for b in data]
            else:
                raw = data["data"][KC_CODE]["m30"]
                bars = [(float(b[2]), float(b[5])) for b in raw]
            if len(bars) >= 20:
                return bars
            last_err = ValueError(f"{name} 30m数据不足: {len(bars)}")
        except Exception as e:
            last_err = e
            print(f"30m接口 {name} 失败: {e}")
    raise last_err


def get_30m_boll_and_vol():
    """获取 588000 30分钟 BOLL(20, 2) 与量能比"""
    bars = _fetch_m30_bars()
    closes = [b[0] for b in bars[-20:]]
    vols = [b[1] for b in bars[-6:]]

    mid = sum(closes) / len(closes)
    std = math.sqrt(sum((x - mid) ** 2 for x in closes) / len(closes))
    upper = mid + 2 * std
    lower = mid - 2 * std

    cur_vol = vols[-1]
    avg_vol5 = sum(vols[:-1]) / 5 if len(vols) >= 6 else cur_vol
    vol_ratio = cur_vol / avg_vol5 if avg_vol5 > 0 else 1.0
    return mid, upper, lower, vol_ratio


def with_retry(func, tries=5, wait=10):
    """网络接口重试，避免云端偶发抖动导致整轮监控崩溃"""
    for i in range(tries):
        try:
            return func()
        except Exception as e:
            print(f"{func.__name__} 第{i + 1}次失败: {e}")
            if i == tries - 1:
                raise
            time.sleep(wait)


def another_instance_running():
    """云端单实例锁：若已有更早启动的实盘监控任务在运行，本任务直接退出（防重复推送；忽略 test 快照任务）"""
    repo = os.environ.get("GITHUB_REPOSITORY")
    run_id = os.environ.get("GITHUB_RUN_ID")
    gh_token = os.environ.get("GITHUB_TOKEN")
    if not (repo and run_id and gh_token):
        return False
    try:
        url = f"https://api.github.com/repos/{repo}/actions/workflows/monitor.yml/runs?status=in_progress&per_page=50"
        headers = {"Authorization": f"Bearer {gh_token}", "Accept": "application/vnd.github+json"}
        runs = requests.get(url, headers=headers, timeout=10).json().get("workflow_runs", [])
        return any(
            r["id"] < int(run_id)
            and "(test)" not in (r.get("display_title") or r.get("name") or "")
            for r in runs
        )
    except Exception as e:
        print(f"单实例检查失败（继续运行）: {e}")
        return False


def run():
    t = now_cn()
    hm0 = t.strftime("%H:%M")

    if not TEST_MODE:
        # 只允许在 09:05~14:58 之间启动；GitHub 定时任务被严重延迟到盘前/盘后时直接退出
        if not ("09:05" <= hm0 <= "14:58"):
            print(f"[{hm0}] 不在可启动时段（09:05~14:58），退出。")
            if INTERACTIVE_MONITOR:
                push_wechat(
                    f"【哨兵未启动】当前 {hm0} 非盘中时段",
                    f"当前北京时间 `{hm0}` 不在可启动时段（`09:05~14:58`）。\n\n如需非盘中查看行情快照，请改选 `test` 模式。",
                )
            return
        if another_instance_running():
            print("已有监控实例在运行，本次退出。")
            if INTERACTIVE_MONITOR:
                push_wechat(
                    f"【哨兵运行中】无需重复启动 {hm0}",
                    "检测到云端已有实盘监控实例正在运行，本次触发已自动退出，不会重复推送。",
                )
            return

    last_close, ma20, ma60, state, neg_thresh = with_retry(get_ma_status)
    quotes = with_retry(get_realtime_quotes)
    kc, bk = quotes[KC_CODE], quotes[BANK_CODE]
    wd = quotes[WIND_CODE]

    # 测试模式：发一条行情快照立即退出
    if TEST_MODE:
        mid, upper, lower, vol_ratio = with_retry(get_30m_boll_and_vol)
        spread = kc["pct"] - bk["pct"]
        env_tag = "GitHub云端" if os.environ.get("GITHUB_ACTIONS") == "true" else "本地终端"
        msg = (
            f"**{env_tag}连接测试成功（{t.strftime('%H:%M:%S')}）！当前行情快照：**\n\n"
            f"- **均线状态**：{state}（昨收 `{last_close:.3f}` | MA20 `{ma20:.3f}` | MA60 `{ma60:.3f}`）\n"
            f"- **科创50 (`588000`)**：`{kc['price']:.3f}` (`{kc['pct']:+.2f}%`)\n"
            f"- **银行ETF (`512800`)**：`{bk['price']:.3f}` (`{bk['pct']:+.2f}%`)\n"
            f"- **风向标 (`588170`)**：`{wd['price']:.3f}` (`{wd['pct']:+.2f}%`)\n"
            f"- **实时剪刀差**：`{spread:+.2f}%`\n"
            f"- **30m BOLL**：中轨 `{mid:.3f}` | 上轨 `{upper:.3f}` | 量能比 `{vol_ratio:.1f}x`"
        )
        push_wechat(f"【V0.4 {env_tag}核验】连通成功 {t.strftime('%H:%M:%S')}", msg)
        return

    # 节假日跳过（9:35后若行情日期不是今天，说明休市）
    if t.strftime("%H:%M") >= "09:35" and not kc["time_str"].startswith(t.strftime("%Y%m%d")):
        print("今日A股休市，退出。")
        if INTERACTIVE_MONITOR:
            push_wechat(
                f"【今日休市】哨兵已退出 {hm0}",
                "检测到今日 A 股休市（行情日期非今日），哨兵已自动退出。",
            )
        return

    sent_morning = False
    sent_1430 = False
    sent_1445 = False

    print(f"哨兵启动（mode={RUN_MODE}）：{t.strftime('%Y-%m-%d %H:%M:%S')} | 状态：{state}")

    # 手机手动启动且当前不在 09:24~11:30（该时段紧接着就会发早盘权限），立刻给一条启动回执
    if INTERACTIVE_MONITOR and not ("09:24" <= hm0 <= "11:30"):
        spread = kc["pct"] - bk["pct"]
        msg = (
            f"- **启动时间**：`{t.strftime('%H:%M:%S')}`（将持续监控至 `15:02`）\n"
            f"- **今日状态**：**{state}**（昨收 `{last_close:.3f}` | MA20 `{ma20:.3f}` | MA60 `{ma60:.3f}`）\n"
            f"- **科创50 (`588000`)**：`{kc['price']:.3f}` (`{kc['pct']:+.2f}%`) | **银行 (`512800`)**：`{bk['price']:.3f}` (`{bk['pct']:+.2f}%`)\n"
            f"- **风向标 (`588170`)**：`{wd['price']:.3f}` (`{wd['pct']:+.2f}%`) | **实时剪刀差**：`{spread:+.2f}%`"
        )
        push_wechat(f"【哨兵已启动】{state} {hm0}", msg)

    while True:
        t = now_cn()
        hm = t.strftime("%H:%M")

        # 全天单进程：午休期间只空转等待，15:02 收盘后退出
        if hm >= "15:02":
            print(f"[{hm}] 今日监控结束。")
            break

        # 1. 09:25 早盘权限播报（若任务启动被延迟，上午盘内补发一次）
        if "09:24" <= hm <= "11:30" and not sent_morning:
            sent_morning = True
            tip = (
                "全功能开启（±2.5%）"
                if "多头" in state
                else ("快卖慢买（换科创门槛-3.5%）" if "转弱" in state else "彻底停手，严禁倒T与加仓！")
            )
            msg = (
                f"- **今日状态**：**{state}**\n"
                f"- **昨收 / MA20 / MA60**：`{last_close:.3f}` / `{ma20:.3f}` / `{ma60:.3f}`\n"
                f"- **操作权限**：{tip}"
            )
            push_wechat(f"【09:25 权限】{state}", msg)

        # 2. 盘中核心扫描（09:34-11:30 & 13:00-14:58，规避开盘前3分钟盘口毛刺）
        in_trade = ("09:34" <= hm <= "11:30") or ("13:00" <= hm <= "14:58")
        if in_trade:
            try:
                quotes = get_realtime_quotes()
                kc, bk = quotes[KC_CODE], quotes[BANK_CODE]
                wd = quotes[WIND_CODE]
                wd_line = f"- **风向标 (`588170`)**：`{wd['price']:.3f}` (`{wd['pct']:+.2f}%`)"
                if not kc["time_str"].startswith(t.strftime("%Y%m%d")):
                    print("检测到休市，退出。")
                    break

                spread = kc["pct"] - bk["pct"]
                # 熔断态不推送盘中交易信号，也不必频繁拉取 30m K线
                if "熔断" not in state:
                    mid, upper, lower, vol_ratio = get_30m_boll_and_vol()
                    vol_warn = (
                        f"\n- ⚠️ **放量急开口预警**：当前30m量能为均量 `{vol_ratio:.1f}x`，建议减半卖出或等10:00收线！"
                        if vol_ratio >= 1.8
                        else ""
                    )
                    # 信号 A：剪刀差 >= +2.5% -> 账本B（卖科创换银行）
                    if spread >= 2.5:
                        key = "spread_pos_ext" if spread >= 3.2 else "spread_pos"
                        if can_alert(key, 30):
                            msg = (
                                f"- **实时剪刀差**：**`{spread:+.2f}%`**（≥ +2.5%）\n"
                                f"- **科创50**：`{kc['price']:.3f}` (`{kc['pct']:+.2f}%`) | **银行**：`{bk['price']:.3f}` (`{bk['pct']:+.2f}%`)\n"
                                f"{wd_line}\n"
                                f"- **30m BOLL**：上轨 `{upper:.3f}` | 中轨 `{mid:.3f}`{vol_warn}\n"
                                f"- **动作建议**：**走账本B**，卖科创换银行，当日不再接回科创。"
                            )
                            push_wechat(f"【账本B 换银行】剪刀差 {spread:+.2f}%", msg)

                    # 信号 B：触及30m布林上轨 且 剪刀差 < +2.5% -> 账本A（同标的倒T）
                    elif kc["price"] >= upper and hm >= "09:45":
                        if can_alert("boll_upper", 30):
                            p1 = kc["price"] * 0.995
                            msg = (
                                f"- **触发位置**：科创50 `{kc['price']:.3f}` 触及 30m 上轨 `{upper:.3f}`\n"
                                f"- **实时剪刀差**：`{spread:+.2f}%`（未达换银行门槛）{vol_warn}\n"
                                f"{wd_line}（先看它是否出现斜率拐点 + macdfs 红柱缩短再扣扳机）\n"
                                f"- **动作建议（走账本A）**：\n"
                                f"  - **卖出**：整份卖出 **1,000–1,400 股**（不打 300 股碎单）\n"
                                f"  - **接回（一笔卖两笔接）**：① 稳心态接半仓（-0.5%）**`{p1:.3f}`**；② 博收益接半仓（30m中轨）**`{mid:.3f}`**\n"
                                f"  - **尾盘纪律**：若收盘前未给低于卖价的位置，坦然认一次卖飞，**绝不在 14:55 亏钱硬接**。"
                            )
                            push_wechat(f"【账本A 倒T】科创触上轨 {kc['price']:.3f}", msg)

                    # 信号 C：剪刀差 <= 负门槛 -> 账本B（卖银行换科创）
                    if spread <= neg_thresh:
                        if can_alert("spread_neg", 30):
                            msg = (
                                f"- **实时剪刀差**：**`{spread:+.2f}%`**（≤ {neg_thresh}%）\n"
                                f"- **科创50**：`{kc['price']:.3f}` (`{kc['pct']:+.2f}%`) | **银行**：`{bk['price']:.3f}` (`{bk['pct']:+.2f}%`)\n"
                                f"{wd_line}\n"
                                f"- **动作建议**：**走账本B**，可考虑卖银行低吸科创（注意银行仓位不低于30%红线）。"
                            )
                            push_wechat(f"【账本B 吸科创】剪刀差 {spread:+.2f}%", msg)

                # 3. 14:30 尾盘轮动兜底检查
                if "14:30" <= hm < "14:40" and not sent_1430:
                    sent_1430 = True
                    tick_gap = round((kc["ask1"] - kc["bid1"]) * 1000)
                    gap_note = "⚠️ 盘口价差 > 2跳，建议放弃兜底" if tick_gap > 2 else "正常（可交易）"
                    msg = (
                        f"- **实时剪刀差**：**`{spread:+.2f}%`**（当前权限：{state}）\n"
                        f"- **科创50**：`{kc['price']:.3f}` (`{kc['pct']:+.2f}%`) | **银行**：`{bk['price']:.3f}` (`{bk['pct']:+.2f}%`)\n"
                        f"{wd_line}\n"
                        f"- **买一/卖一价差**：{tick_gap} 跳（{gap_note}）\n"
                        f"- **提醒**：若今日未动过账本B且剪刀差达标，可在 14:40 前完成兜底换仓。"
                    )
                    push_wechat(f"【14:30 尾盘检查】剪刀差 {spread:+.2f}%", msg)

                # 4. 14:45 独立1000元正T强平提醒
                if "14:45" <= hm <= "14:58" and not sent_1445:
                    sent_1445 = True
                    msg = (
                        f"- **科创50现价**：`{kc['price']:.3f}` (`{kc['pct']:+.2f}%`)\n"
                        f"- **纪律检查**：若今日动用了独立 1,000 元机动仓做**正T**且尚未止盈，请按铁律在收盘前卖旧筹码闭环，绝不留成超额底仓！"
                    )
                    push_wechat("【14:45 纪律闹钟】检查日内正T闭环", msg)

            except Exception as e:
                print(f"[{hm}] 拉取异常: {e}")

        time.sleep(30)


if __name__ == "__main__":
    run()
