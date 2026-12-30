#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多平台 AI 用量统计：一份脚本统计本机所有 AI 编码工具的 token 与花费。

设计思路
    少数平台用精确解析器：WorkBuddy 能拿到服务端返回的真实扣费积分，
    Codex CLI 需要按 last_token_usage 增量累加，两者字段独特、值得专门适配。
    其余平台一律走通用解析器：在日志 JSON 里自动寻找形似 usage 的对象，
    不依赖具体工具名。所以 Claude Code / Gemini CLI / Qwen Code / OpenCode /
    Crush / Goose 等只要日志里有 token 字段，无需改代码即可统计。

用法
    python usage_stats.py                     # 交互菜单（终端里直接运行）
    python usage_stats.py --days 7            # 近 7 日汇总表
    python usage_stats.py --days 30           # 近 30 日
    python usage_stats.py --date today        # 今日各模型分布
    python usage_stats.py --by-source         # 按平台对比
    python usage_stats.py --price             # 区间模型价格与命中率（默认近 30 日）
    python usage_stats.py --scan              # 数据源诊断（推荐首次运行）
    python usage_stats.py --json              # 机器可读
    python usage_stats.py --interactive       # 表后循环下钻（回车看今日，x 退出）
    python usage_stats.py --only workbuddy,codex
    python usage_stats.py --full              # 强制重算所选日期并更新缓存，不做 mtime 预筛
    python usage_stats.py --no-cache          # 本次不使用按天持久缓存
    python usage_stats.py --dumate-credits    # 联网补取百度搭子的官方资源点（积分）

口径
    积分  取 providerData.rawUsage.credit（服务端返回的单次调用实扣值，
          已按峰谷折扣计算，直接累加，不可再乘 0.5）。WorkBuddy 默认有积分；
          百度搭子的资源点需加 --dumate-credits 联网获取，默认只统计 token。
    峰谷  周一至周五 09:00-12:00、14:00-18:00 为原价；其余时段（含周末）5 折。
          判定统一按 --tz 指定的时区（默认 UTC+8）。
    金额  按 deepseek-v4.1-flash 牌价折算（元/百万 token）：
          输入未命中 2.0、输出 8.0、缓存命中 0.04、缓存写入 1.25×输入；
          高峰系数 1.0、非高峰 0.5。这是横向可比用的统一基准，非实际扣费。

依赖
    Python 3.8+ 标准库，无需安装任何包。默认不联网；仅 --dumate-credits 会请求
    百度搭子官方接口，且只发往其本机登录的同一域名。
"""

import argparse
import collections
import datetime
import glob
import json
import os
import sqlite3
import sys
import time
import unicodedata

VERSION = '1.4.0'
WEEK = ['一', '二', '三', '四', '五', '六', '日']

# 按天持久缓存：历史日期复用，当天每次刷新；--full 可强制重算所选日期
DAILY_CACHE_PATH = os.path.join(os.path.expanduser('~'), '.cache', 'ai_usage_stats_daily.json')
DAILY_CACHE_VERSION = 2

# 百度搭子客户端数据目录与资源点缓存（Windows）
DUMATE_DIR = os.path.join(os.path.expanduser('~'), 'AppData', 'Roaming', 'qianfan-desktop-app')
DUMATE_CR_CACHE = os.path.join(os.path.expanduser('~'), '.cache', 'dumate_points_daily.json')

# deepseek-v4.1-flash 牌价（元 / 百万 token），作为统一折算基准
IN_P = 2.0
OUT_P = 8.0
HIT_P = 0.04
WRITE_MULT = 1.25

DEFAULT_TZ = 8.0
CREDIT_YUAN = 60.0 / 7000   # 7000 积分 = 60 元

COLS = (12, 4, 14, 8, 7, 10, 8, 8, 12)
COLS_M = (26, 14, 10, 9, 8)
COLS_S = (18, 30, 8, 9, 12, 18)
COLS_P = (26, 12, 12, 12, 9, 14, 8)

# 同一命中率下的每百万 token 积分基准（实测值）；未列出的模型按区间实际积分/Token 回退
PRICE_PER_MILLION = {
    'deepseek-v4.1-flash': 2.91,
    'minimax-m4': 17.09,
    'step-5': 21.27,
    'glm-5.4': 44.76,
}
PRICE_BASE_MODEL = 'deepseek-v4.1-flash'
# 价格视图只统计两个 WorkBuddy 版本（有真实扣费积分），其余平台不计入
PRICE_SOURCE_IDS = ('workbuddy', 'workbuddy_ai')

# 通用解析器识别的字段（按优先级）
USAGE_IN = ('input_tokens', 'prompt_tokens', 'inputTokens', 'promptTokens')
USAGE_OUT = ('output_tokens', 'completion_tokens', 'outputTokens', 'completionTokens')
USAGE_HIT = ('cache_read_input_tokens', 'prompt_cache_hit_tokens', 'cached_input_tokens',
             'cacheReadTokens', 'promptCacheHitTokens', 'cached_tokens')
USAGE_WRT = ('cache_creation_input_tokens', 'cache_write_input_tokens',
             'cacheWriteTokens', 'prompt_cache_write_tokens')
USAGE_TOT = ('total_tokens', 'totalTokens')
USAGE_ALL = USAGE_IN + USAGE_OUT + USAGE_HIT + USAGE_WRT + USAGE_TOT
# Anthropic 系：input_tokens 不含缓存，需要相加
ANTHROPIC_KEYS = ('cache_read_input_tokens', 'cache_creation_input_tokens')

TS_KEYS = ('timestamp', 'created_at', 'createdAt', 'createTime', 'create_time',
           'time', 'ts', 'date', 'startTime', 'start_time')
ID_KEYS = ('requestId', 'request_id', 'id', 'uuid')


# ---------------------------------------------------------------- 终端样式

class C:
    R = '\033[0m'
    B = '\033[1m'
    D = '\033[2m'
    CY = '\033[36m'
    GR = '\033[32m'
    YE = '\033[33m'
    RD = '\033[31m'


def enable_ansi():
    if os.name == 'nt':
        try:
            os.system('')
        except Exception:
            pass


def has_ansi():
    if os.environ.get('NO_COLOR'):
        return False
    return sys.stdout.isatty()


def c(txt, code):
    return code + txt + C.R if has_ansi() else txt


# ---------------------------------------------------------------- 格式化工具

def dwidth(s):
    w = 0
    for ch in str(s):
        w += 2 if unicodedata.east_asian_width(ch) in ('W', 'F') else 1
    return w


def pad(s, width, right=True):
    s = str(s)
    gap = width - dwidth(s)
    if gap <= 0:
        return s
    return (' ' * gap + s) if right else (s + ' ' * gap)


def fmt(n):
    if n >= 1e8:
        return "%.2f 亿" % (n / 1e8)
    if n >= 1e4:
        return "{:,.1f} 万".format(n / 1e4)
    if n == 0:
        return "—"
    return "{:,}".format(n)


def pct(a, b):
    return "%.1f%%" % (a / b * 100) if b else "—"


def gnum(d, *keys):
    for k in keys:
        v = d.get(k)
        if isinstance(v, (int, float)):
            return int(v)
    return 0


# ---------------------------------------------------------------- 时间

def parse_ts(v):
    """把各种时间表示统一成 float 时间戳。"""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        if v > 1e12:
            return v / 1000.0
        if v > 1e9:
            return float(v)
        return None
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        for f in ('%Y-%m-%dT%H:%M:%S.%fZ', '%Y-%m-%dT%H:%M:%SZ'):
            try:
                return datetime.datetime.strptime(s, f).replace(
                    tzinfo=datetime.timezone.utc).timestamp()
            except Exception:
                pass
        for f in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S.%f', '%Y-%m-%dT%H:%M:%S',
                  '%Y-%m-%d %H:%M:%S.%f'):
            try:
                return datetime.datetime.strptime(s, f).replace(
                    tzinfo=datetime.timezone.utc).timestamp()
            except Exception:
                pass
        try:
            return float(s) / 1000.0
        except Exception:
            return None
    return None


def to_dt(ts, tz):
    """UTC 时间戳 → 指定时区的 naive datetime（避开 utcfromtimestamp 弃用告警）。"""
    utc = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).replace(tzinfo=None)
    return utc + datetime.timedelta(hours=tz)


def is_peak(dt):
    return dt.weekday() < 5 and ((9 <= dt.hour < 12) or (14 <= dt.hour < 18))


def rec_ts(o):
    """从一条记录里找时间戳。"""
    for k in TS_KEYS:
        if k in o:
            t = parse_ts(o.get(k))
            if t:
                return t
    return None


# ---------------------------------------------------------------- 聚合骨架

def blank_seg():
    return {'tok': 0, 'inp': 0, 'out': 0, 'hit': 0, 'wrt': 0, 'cr': 0.0, 'n': 0}


def blank_day():
    return {'tok': 0, 'turns': 0, 'sess': set(), 'cr': 0.0, 'inp': 0, 'hit': 0,
            'models': collections.Counter(), 'mcredit': collections.Counter(),
            'mhit': collections.Counter(), 'minp': collections.Counter(),
            'mout': collections.Counter(),
            'pk': blank_seg(), 'op': blank_seg()}


def acc(day, d, dt, tok, inp, hit, out, wrt, cr, mdl, sid):
    """把一次调用累加进当日的总账与峰谷分段。"""
    r = day[d]
    seg = r['pk'] if is_peak(dt) else r['op']
    r['tok'] += tok
    r['turns'] += 1
    r['sess'].add(sid)
    r['cr'] += cr
    r['inp'] += inp
    r['hit'] += hit
    seg['tok'] += tok
    seg['n'] += 1
    seg['cr'] += cr
    seg['inp'] += inp
    seg['hit'] += hit
    seg['wrt'] += wrt
    seg['out'] += out
    r['models'][mdl] += tok
    r['mcredit'][mdl] += cr
    r['minp'][mdl] += inp
    r['mhit'][mdl] += hit
    r['mout'][mdl] += out


# ---------------------------------------------------------------- 按天缓存

def _encode_day(row):
    """单日聚合转 JSON；None 表示已扫描但当天无记录。"""
    if row is None:
        return None
    out = {}
    for key, value in row.items():
        if key == 'sess':
            out[key] = sorted(value)
        elif key in ('models', 'mcredit', 'mhit', 'minp', 'mout'):
            out[key] = [[k, v] for k, v in value.items()]
        else:
            out[key] = value
    return out


def _decode_day(saved):
    if saved is None:
        return None
    row = blank_day()
    for key, value in saved.items():
        if key == 'sess':
            row[key] = set(value)
        elif key in ('models', 'mcredit', 'mhit', 'minp', 'mout'):
            row[key] = collections.Counter({k: v for k, v in value})
        else:
            row[key] = value
    return row


def load_daily_cache(tz):
    """读取缓存；时区或版本不一致时整体重建。"""
    empty = {'version': DAILY_CACHE_VERSION, 'tz': tz, 'sources': {}}
    try:
        with open(DAILY_CACHE_PATH, encoding='utf-8') as fh:
            cache = json.load(fh)
        if (cache.get('version') != DAILY_CACHE_VERSION
                or cache.get('tz') != tz
                or not isinstance(cache.get('sources'), dict)):
            return empty
        return cache
    except FileNotFoundError:
        return empty
    except Exception:
        return empty


def save_daily_cache(cache):
    try:
        os.makedirs(os.path.dirname(DAILY_CACHE_PATH), exist_ok=True)
        tmp_path = DAILY_CACHE_PATH + '.tmp'
        with open(tmp_path, 'w', encoding='utf-8') as fh:
            json.dump(cache, fh, ensure_ascii=False, separators=(',', ':'))
        os.replace(tmp_path, DAILY_CACHE_PATH)
    except Exception:
        pass


def _source_cache(cache, source, tz, dumate_credits):
    """路径或资源点开关变化时，只废弃该平台的缓存。"""
    entry = cache['sources'].get(source['id'])
    meta = {'root': source['root']}
    if source.get('kind') == 'dumate':
        meta['dumate_credits'] = bool(dumate_credits)
    if (not isinstance(entry, dict) or entry.get('meta') != meta
            or not isinstance(entry.get('days'), dict)):
        entry = {'meta': meta, 'days': {}}
        cache['sources'][source['id']] = entry
    return entry


# ---------------------------------------------------------------- 文件遍历

def iter_files(root, cutoff=None):
    """列出目录下的 .jsonl / .json。cutoff 为 mtime 下界，用于跳过老旧文件。"""
    out = []
    for dp, _, fns in os.walk(root):
        for fn in fns:
            low = fn.lower()
            if not (low.endswith('.jsonl') or low.endswith('.json')):
                continue
            fp = os.path.join(dp, fn)
            if cutoff is not None:
                try:
                    if os.path.getmtime(fp) < cutoff:
                        continue
                except OSError:
                    continue
            out.append(fp)
    out.sort()
    return out


# ---------------------------------------------------------------- 精确解析器

def collect_workbuddy(root, tz, cutoff=None, allowed_dates=None):
    """WorkBuddy：providerData.rawUsage（含 credit 实扣积分）。"""
    day = collections.defaultdict(blank_day)
    files = iter_files(root, cutoff)
    for fp in files:
        try:
            fh = open(fp, encoding='utf-8', errors='ignore')
        except Exception:
            continue
        sid = os.path.splitext(os.path.basename(fp))[0]
        with fh:
            for line in fh:
                if 'providerData' not in line:
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                pd = o.get('providerData')
                if not isinstance(pd, dict):
                    continue
                ru = pd.get('rawUsage') or {}
                u = pd.get('usage') or {}
                tt = ru.get('total_tokens') or u.get('totalTokens')
                if not tt:
                    continue
                ts = parse_ts(o.get('timestamp'))
                if not ts:
                    continue
                cr = ru.get('credit')
                if cr is None:
                    cr = pd.get('credit')
                cr = float(cr) if isinstance(cr, (int, float)) else 0.0
                inp = gnum(ru, 'prompt_tokens', 'inputTokens', 'promptTokens')
                hit = gnum(ru, 'prompt_cache_hit_tokens', 'cacheReadTokens',
                           'promptCacheHitTokens')
                out = gnum(ru, 'completion_tokens', 'outputTokens', 'completionTokens')
                wrt = gnum(ru, 'cache_creation_input_tokens', 'cacheWriteTokens',
                           'prompt_cache_write_tokens')
                mdl = (pd.get('model') or pd.get('requestModelId')
                       or pd.get('requestModelName') or 'unknown')
                dt = to_dt(ts, tz)
                d = dt.strftime('%Y-%m-%d')
                if allowed_dates is not None and d not in allowed_dates:
                    continue
                acc(day, d, dt, int(tt), inp, hit, out, wrt, cr, mdl, sid)
    return day, len(files)


def collect_codex(root, tz, cutoff=None, allowed_dates=None):
    """Codex CLI：token_count 事件按 last_token_usage 增量累加。"""
    day = collections.defaultdict(blank_day)
    if not root or not os.path.isdir(root):
        return day, 0
    files = iter_files(root, cutoff)
    for fp in files:
        try:
            fh = open(fp, encoding='utf-8', errors='ignore')
        except Exception:
            continue
        sid = os.path.splitext(os.path.basename(fp))[0]
        with fh:
            for line in fh:
                if 'token_count' not in line:
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                p = o.get('payload') or {}
                if p.get('type') != 'token_count':
                    continue
                lu = (p.get('info') or {}).get('last_token_usage') or {}
                if not lu:
                    continue
                ts = parse_ts(o.get('timestamp'))
                if not ts:
                    continue
                inp = int(lu.get('input_tokens') or 0)
                hit = int(lu.get('cached_input_tokens') or 0)
                out = (int(lu.get('output_tokens') or 0)
                       + int(lu.get('reasoning_output_tokens') or 0))
                wrt = int(lu.get('cache_write_input_tokens') or 0)
                tok = int(lu.get('total_tokens') or 0) or (inp + out)
                mdl = lu.get('model') or 'codex'
                dt = to_dt(ts, tz)
                d = dt.strftime('%Y-%m-%d')
                if allowed_dates is not None and d not in allowed_dates:
                    continue
                acc(day, d, dt, tok, inp, hit, out, wrt, 0.0, mdl, sid)
    return day, len(files)


# ---------------------------------------------------------------- 通用解析器

# ---------------------------------------------------------------- 百度搭子（DuMate）

# 纯标准库 AES-256-GCM：只用于本地解密 auth.json 里的登录 cookie，供 --dumate-credits 调官方资源点接口
_AES_SBOX = [
    0x63,0x7c,0x77,0x7b,0xf2,0x6b,0x6f,0xc5,0x30,0x01,0x67,0x2b,0xfe,0xd7,0xab,0x76,
    0xca,0x82,0xc9,0x7d,0xfa,0x59,0x47,0xf0,0xad,0xd4,0xa2,0xaf,0x9c,0xa4,0x72,0xc0,
    0xb7,0xfd,0x93,0x26,0x36,0x3f,0xf7,0xcc,0x34,0xa5,0xe5,0xf1,0x71,0xd8,0x31,0x15,
    0x04,0xc7,0x23,0xc3,0x18,0x96,0x05,0x9a,0x07,0x12,0x80,0xe2,0xeb,0x27,0xb2,0x75,
    0x09,0x83,0x2c,0x1a,0x1b,0x6e,0x5a,0xa0,0x52,0x3b,0xd6,0xb3,0x29,0xe3,0x2f,0x84,
    0x53,0xd1,0x00,0xed,0x20,0xfc,0xb1,0x5b,0x6a,0xcb,0xbe,0x39,0x4a,0x4c,0x58,0xcf,
    0xd0,0xef,0xaa,0xfb,0x43,0x4d,0x33,0x85,0x45,0xf9,0x02,0x7f,0x50,0x3c,0x9f,0xa8,
    0x51,0xa3,0x40,0x8f,0x92,0x9d,0x38,0xf5,0xbc,0xb6,0xda,0x21,0x10,0xff,0xf3,0xd2,
    0xcd,0x0c,0x13,0xec,0x5f,0x97,0x44,0x17,0xc4,0xa7,0x7e,0x3d,0x64,0x5d,0x19,0x73,
    0x60,0x81,0x4f,0xdc,0x22,0x2a,0x90,0x88,0x46,0xee,0xb8,0x14,0xde,0x5e,0x0b,0xdb,
    0xe0,0x32,0x3a,0x0a,0x49,0x06,0x24,0x5c,0xc2,0xd3,0xac,0x62,0x91,0x95,0xe4,0x79,
    0xe7,0xc8,0x37,0x6d,0x8d,0xd5,0x4e,0xa9,0x6c,0x56,0xf4,0xea,0x65,0x7a,0xae,0x08,
    0xba,0x78,0x25,0x2e,0x1c,0xa6,0xb4,0xc6,0xe8,0xdd,0x74,0x1f,0x4b,0xbd,0x8b,0x8a,
    0x70,0x3e,0xb5,0x66,0x48,0x03,0xf6,0x0e,0x61,0x35,0x57,0xb9,0x86,0xc1,0x1d,0x9e,
    0xe1,0xf8,0x98,0x11,0x69,0xd9,0x8e,0x94,0x9b,0x1e,0x87,0xe9,0xce,0x55,0x28,0xdf,
    0x8c,0xa1,0x89,0x0d,0xbf,0xe6,0x42,0x68,0x41,0x99,0x2d,0x0f,0xb0,0x54,0xbb,0x16,
]
_AES_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1b, 0x36)


def _xt(a):
    a <<= 1
    return (a ^ 0x1b) & 0xff if a & 0x100 else a


def _aes_rks(k):
    w = [list(k[i:i + 4]) for i in range(0, 32, 4)]
    for i in range(8, 60):
        t = list(w[i - 1])
        if i % 8 == 0:
            t = [_AES_SBOX[t[1]] ^ _AES_RCON[i // 8 - 1], _AES_SBOX[t[2]],
                 _AES_SBOX[t[3]], _AES_SBOX[t[0]]]
        elif i % 8 == 4:
            t = [_AES_SBOX[b] for b in t]
        w.append([w[i - 8][j] ^ t[j] for j in range(4)])
    return [sum(w[4 * r:4 * r + 4], []) for r in range(15)]


def _aes_block(block, rks):
    st = [block[i] ^ rks[0][i] for i in range(16)]
    for rnd in range(1, 15):
        st = [_AES_SBOX[b] for b in st]
        st = [st[0], st[5], st[10], st[15], st[4], st[9], st[14], st[3],
              st[8], st[13], st[2], st[7], st[12], st[1], st[6], st[11]]
        if rnd != 14:
            cols = []
            for c in range(4):
                a0, a1, a2, a3 = st[4 * c:4 * c + 4]
                t = a0 ^ a1 ^ a2 ^ a3
                cols.extend([a0 ^ t ^ _xt(a0 ^ a1), a1 ^ t ^ _xt(a1 ^ a2),
                             a2 ^ t ^ _xt(a2 ^ a3), a3 ^ t ^ _xt(a3 ^ a0)])
            st = cols
        st = [st[i] ^ rks[rnd][i] for i in range(16)]
    return bytes(st)


def _aesgcm_decrypt(key, iv, tag, ct):
    import struct
    rks = _aes_rks(key)
    h = int.from_bytes(_aes_block(b'\x00' * 16, rks), 'big')
    R = 0xe1000000000000000000000000000000

    def mul(x, y):
        z, v = 0, x
        for i in range(128):
            if (y >> (127 - i)) & 1:
                z ^= v
            v = (v >> 1) ^ R if (v & 1) else (v >> 1)
        return z

    data = ct + b'\x00' * ((16 - len(ct) % 16) % 16) + struct.pack('>QQ', 0, len(ct) * 8)
    y = 0
    for i in range(0, len(data), 16):
        y = mul(y ^ int.from_bytes(data[i:i + 16], 'big'), h)
    j0 = iv + b'\x00\x00\x00\x01'
    s_tag = bytes(a ^ b for a, b in zip(y.to_bytes(16, 'big'), _aes_block(j0, rks)))
    if s_tag != tag:
        raise ValueError('gcm tag mismatch')
    out = bytearray()
    j0n = int.from_bytes(j0, 'big')
    for i in range(0, len(ct), 16):
        ks = _aes_block((j0n + 1 + i // 16).to_bytes(16, 'big'), rks)
        out.extend(a ^ b for a, b in zip(ct[i:i + 16], ks))
    return bytes(out)


def _dumate_official_daily(root, date_strs, tz):
    """调官方 credits/usage/analysis 接口，返回 {date: (total_cr, {modelId: (name, cr)})}。
    只在 --dumate-credits 时调用；cookie 读不到或网络不通时返回已缓存的部分。"""
    import base64
    import urllib.request
    import concurrent.futures
    cache = {}
    try:
        with open(DUMATE_CR_CACHE, encoding='utf-8') as f:
            cache = json.load(f)
    except Exception:
        pass

    today = today_in(tz)
    todo = [d for d in sorted(set(date_strs))
            if d not in cache or d >= (today - datetime.timedelta(days=1)).strftime('%Y-%m-%d')]
    if not todo:
        return {d: (v['total'], v['models']) for d, v in cache.items() if d in set(date_strs)}

    try:
        with open(os.path.join(root, 'auth.json'), encoding='utf-8') as f:
            auth = json.load(f)
        with open(os.path.join(root, '.cookie-key'), 'rb') as f:
            key = f.read()
        raw = base64.b64decode(auth['cookies'])
        plain = _aesgcm_decrypt(key, raw[:12], raw[12:28], raw[28:]).decode('utf-8')
        cookies = json.loads(plain)
        base = (auth.get('enterpriseApiBaseUrl') or 'https://neu.dumate.cn').rstrip('/')
        host = base.split('://', 1)[-1].split('/')[0]
        hdr = '; '.join('%s=%s' % (c['name'], c['value']) for c in cookies
                        if host == c.get('domain', '').lstrip('.')
                        or host.endswith('.' + c.get('domain', '').lstrip('.')))
    except Exception:
        return {d: (v['total'], v['models']) for d, v in cache.items() if d in set(date_strs)}
    if not hdr:
        return {d: (v['total'], v['models']) for d, v in cache.items() if d in set(date_strs)}

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _fetch_one(d):
        dt0 = datetime.datetime.strptime(d, '%Y-%m-%d')
        s = int(dt0.timestamp())
        e = s + 86399
        url = ('%s/api/dumate-enterprise/app/credits/usage/analysis?startAt=%d&endAt=%d'
               % (base, s, e))
        req = urllib.request.Request(url, headers={
            'Cookie': hdr, 'Accept': 'application/json', 'User-Agent': 'Mozilla/5.0'})
        with opener.open(req, timeout=10) as resp:
            obj = json.loads(resp.read().decode('utf-8'))
        ms = {}
        for m in obj.get('models') or []:
            ms[m.get('modelId') or m.get('modelName') or 'unknown'] = (
                m.get('modelName') or m.get('modelId') or 'unknown', float(m.get('credits') or 0))
        return d, {'total': float(obj.get('totalCredits') or 0), 'models': ms,
                   'ts': int(datetime.datetime.now().timestamp())}

    def fetch(d):
        try:
            return _fetch_one(d)
        except Exception:
            return d, None      # 单日超时 / 断网按无数据处理，不拖垮整次统计

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(todo))) as ex:
        for d, val in ex.map(fetch, todo):
            if val is not None:
                cache[d] = val
    try:
        os.makedirs(os.path.dirname(DUMATE_CR_CACHE), exist_ok=True)
        with open(DUMATE_CR_CACHE, 'w', encoding='utf-8') as f:
            json.dump(cache, f)
    except Exception:
        pass
    return {d: (v['total'], v['models']) for d, v in cache.items() if d in set(date_strs)}


def _dumate_label(mkey, is_gui, omods):
    """本地 modelKey 对应到官方模型名；对不上时直接用 modelKey。"""
    if is_gui:
        for mid, (mname, _c) in omods.items():
            if 'qwen' in mid.lower():
                return '搭子·' + mname
    if mkey in omods:
        return '搭子·' + omods[mkey][0]
    for mid, (mname, _c) in omods.items():
        if mid.lower().startswith(mkey.lower().split('-')[0]):
            return '搭子·' + mname
    return '搭子·' + mkey


def collect_dumate(root, tz, cutoff=None, credits=False, allowed_dates=None):
    """百度搭子：token 取本地 opencode.db 里 assistant 消息的 tokens 字段；
    资源点（积分）仅在 credits=True 时调官方按天接口，否则只统计 token。"""
    day = collections.defaultdict(blank_day)
    dbs = sorted(glob.glob(os.path.join(
        root, 'qianfan_desk_xdg', '*', 'data', 'opencode', 'opencode.db')))
    rows = []
    for db in dbs:
        try:
            con = sqlite3.connect('file:' + db.replace('\\', '/') + '?mode=ro', uri=True)
            cur = con.execute('SELECT session_id, data FROM message WHERE time_deleted IS NULL')
            for sid, djson in cur:
                try:
                    o = json.loads(djson)
                except Exception:
                    continue
                if o.get('role') != 'assistant':
                    continue
                t = o.get('tokens') or {}
                c = t.get('cache') or {}
                inp0 = int(t.get('input') or 0)
                hit = int(c.get('read') or 0)
                wrt = int(c.get('write') or 0)
                out = int(t.get('output') or 0)      # output 已含 reasoning
                tt = int(t.get('total') or (inp0 + hit + out))
                if tt <= 0:
                    continue
                ts = parse_ts((o.get('time') or {}).get('created'))
                if not ts:
                    continue
                mkey = (o.get('modelSelection') or {}).get('modelKey') or o.get('modelID') or 'unknown'
                is_gui = (o.get('modelID') == 'model-gui-use')
                rows.append((ts, sid or '', tt, inp0 + hit, out, hit, wrt, mkey, is_gui))
            con.close()
        except Exception:
            continue

    by_day = collections.defaultdict(list)
    for r in rows:
        d = to_dt(r[0], tz).strftime('%Y-%m-%d')
        if allowed_dates is not None and d not in allowed_dates:
            continue
        by_day[d].append(r)
    need_dates = set(by_day)
    if credits:
        if allowed_dates is None:
            t = today_in(tz)
            need_dates |= {(t - datetime.timedelta(days=i)).strftime('%Y-%m-%d') for i in range(7)}
        else:
            need_dates |= set(allowed_dates)
        official = _dumate_official_daily(root, need_dates, tz)
    else:
        official = {}

    for d, day_rows in by_day.items():
        omods = (official.get(d) or (0.0, {}))[1]
        for ts, sid, tt, inp, out, hit, wrt, mkey, is_gui in day_rows:
            label = _dumate_label(mkey, is_gui, omods)
            acc(day, d, to_dt(ts, tz), tt, inp, hit, out, wrt, 0.0, label, 'dm:' + sid)
        r = day[d]
        for mid, (mname, cr) in omods.items():
            label = '搭子·' + mname
            r['models'][label] += 0      # 纯服务端扣费的模型也出现在下钻里
            r['cr'] += cr
            r['mcredit'][label] += cr
    # 只有服务端扣费、本地没有会话的日期也要出现
    if credits:
        for d, (tot_cr, omods) in official.items():
            if d in day:
                continue
            r = day[d]
            for mid, (mname, cr) in omods.items():
                label = '搭子·' + mname
                r['models'][label] += 0
                r['cr'] += cr
                r['mcredit'][label] += cr
    for k in list(day.keys()):
        if day[k]['tok'] == 0 and day[k]['cr'] == 0:
            del day[k]
    return day, len(dbs)


def _extract_usage(obj):
    """在任意 JSON 结构里找最像 usage 的对象，返回 (usage, model, uid)。"""
    best = None   # (score, depth, usage, model)
    stack = [(obj, 0, None)]
    while stack:
        node, depth, model = stack.pop()
        if depth > 8:
            continue
        if isinstance(node, dict):
            m = node.get('model') or node.get('modelName')
            if isinstance(m, str) and m:
                model = m
            score = 0
            for k in USAGE_ALL:
                if isinstance(node.get(k), (int, float)):
                    score += 1
            has_out = any(k in node for k in USAGE_OUT)
            has_in = any(k in node for k in USAGE_IN)
            has_tot = any(k in node for k in USAGE_TOT)
            # 纯 total 的配置项不算；必须能看出是输入/输出结构
            if score and (has_out or (has_tot and has_in)):
                if best is None or score > best[0] or (score == best[0] and depth < best[1]):
                    best = (score, depth, node, model)
            for v in node.values():
                if isinstance(v, (dict, list)):
                    stack.append((v, depth + 1, model))
        elif isinstance(node, list):
            for v in node:
                if isinstance(v, (dict, list)):
                    stack.append((v, depth + 1, model))
    if not best:
        return None, None, None
    usage = best[2]
    uid = None
    msg = obj.get('message') if isinstance(obj, dict) else None
    if isinstance(msg, dict):
        for k in ID_KEYS:
            if isinstance(msg.get(k), str):
                uid = msg[k]
                break
    if not uid and isinstance(obj, dict):
        for k in ID_KEYS:
            if isinstance(obj.get(k), str):
                uid = obj[k]
                break
    return usage, best[3] or 'unknown', uid


def _usage_nums(u):
    """把 usage 字典归一化为 (tok, inp, hit, out, wrt)。"""
    base_in = gnum(u, *USAGE_IN)
    hit = gnum(u, *USAGE_HIT)
    wrt = gnum(u, *USAGE_WRT)
    out = gnum(u, *USAGE_OUT)
    tot = gnum(u, *USAGE_TOT)
    anthropic = any(k in u for k in ANTHROPIC_KEYS)
    if anthropic:
        inp = base_in + hit + wrt
    else:
        inp = base_in
    if not inp and tot:
        inp = max(0, tot - out)
    tok = tot or (inp + out)
    return tok, inp, hit, out, wrt


def collect_generic(root, tz, cutoff=None, allowed_dates=None):
    """通用解析器：不认工具名，只认 JSON 里的 usage 结构。"""
    day = collections.defaultdict(blank_day)
    if not root or not os.path.isdir(root):
        return day, 0
    files = iter_files(root, cutoff)
    seen = set()

    def one(obj, sid, idx):
        if not isinstance(obj, dict):
            return
        uso, mdl, uid = _extract_usage(obj)
        if not uso:
            return
        ts = rec_ts(obj)
        if not ts:
            return
        key = (sid, uid) if uid else (sid, idx)
        if key in seen:
            return
        seen.add(key)
        tok, inp, hit, out, wrt = _usage_nums(uso)
        if tok <= 0:
            return
        dt = to_dt(ts, tz)
        d = dt.strftime('%Y-%m-%d')
        if allowed_dates is not None and d not in allowed_dates:
            return
        acc(day, d, dt, tok, inp, hit, out, wrt, 0.0, mdl, sid)

    for fp in files:
        sid = os.path.splitext(os.path.basename(fp))[0]
        if fp.lower().endswith('.json'):
            try:
                with open(fp, encoding='utf-8', errors='ignore') as fh:
                    blob = json.load(fh)
            except Exception:
                continue
            items = blob if isinstance(blob, list) else [blob]
            for i, it in enumerate(items):
                one(it, sid, i)
            continue
        try:
            fh = open(fp, encoding='utf-8', errors='ignore')
        except Exception:
            continue
        with fh:
            for i, line in enumerate(fh):
                if 'token' not in line and 'usage' not in line:
                    continue
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                one(o, sid, i)
    return day, len(files)


# ---------------------------------------------------------------- 数据源登记

SOURCES = [
    {'id': 'workbuddy', 'name': 'WorkBuddy', 'kind': 'workbuddy',
     'path': '~/.workbuddy/projects', 'billing': '积分制 · 真实扣费'},
    {'id': 'workbuddy_ai', 'name': 'WorkBuddy-ai', 'kind': 'workbuddy',
     'path': '~/.workbuddy-ai/projects', 'billing': '积分制 · 真实扣费'},
    {'id': 'codex', 'name': 'Codex CLI', 'kind': 'codex',
     'path': '~/.codex/sessions', 'billing': '订阅制 · 不扣积分'},
    {'id': 'dumate', 'name': '百度搭子', 'kind': 'dumate',
     'path': '~/AppData/Roaming/qianfan-desktop-app',
     'billing': '资源点 · 加 --dumate-credits 联网获取'},
    {'id': 'claude', 'name': 'Claude Code', 'kind': 'generic',
     'path': '~/.claude/projects', 'billing': '订阅制'},
    {'id': 'qoderwork', 'name': 'QoderWork', 'kind': 'generic',
     'path': '~/.qoderworkcn/projects', 'billing': '订阅制'},
    {'id': 'qoder', 'name': 'Qoder', 'kind': 'generic',
     'path': '~/.qoder/projects', 'billing': '订阅制'},
    {'id': 'gemini', 'name': 'Gemini CLI', 'kind': 'generic',
     'path': '~/.gemini/tmp', 'billing': '免费额度'},
    {'id': 'qwen', 'name': 'Qwen Code', 'kind': 'generic',
     'path': '~/.qwen/tmp', 'billing': '免费额度'},
    {'id': 'opencode', 'name': 'OpenCode', 'kind': 'generic',
     'path': '~/.local/share/opencode/storage', 'billing': '按量'},
    {'id': 'crush', 'name': 'Crush', 'kind': 'generic',
     'path': '~/.local/share/crush', 'billing': '按量'},
    {'id': 'goose', 'name': 'Goose', 'kind': 'generic',
     'path': '~/.local/share/goose/sessions', 'billing': '按量'},
    {'id': 'aider', 'name': 'Aider', 'kind': 'generic',
     'path': '~/.aider', 'billing': '按量'},
]

PARSERS = {'workbuddy': collect_workbuddy,
           'codex': collect_codex,
           'dumate': collect_dumate,
           'generic': collect_generic}


def load_config(path=None):
    """读取 ~/.ai-usage-stats.json 里的路径覆盖，缺省返回空。"""
    p = path or os.path.expanduser('~/.ai-usage-stats.json')
    try:
        with open(p, encoding='utf-8') as fh:
            cfg = json.load(fh)
        paths = cfg.get('paths') or {}
        return paths if isinstance(paths, dict) else {}
    except Exception:
        return {}


def detect(paths, skip):
    """探测各平台数据源，补上 root / ok / files。"""
    out = []
    for s in SOURCES:
        if s['id'] in skip:
            continue
        root = os.path.expanduser(paths.get(s['id']) or s['path'])
        s2 = dict(s)
        s2['root'] = root
        s2['ok'] = os.path.isdir(root)
        if s['kind'] == 'dumate':
            s2['files'] = len(glob.glob(os.path.join(
                root, 'qianfan_desk_xdg', '*', 'data', 'opencode', 'opencode.db'))) if s2['ok'] else 0
        else:
            s2['files'] = len(iter_files(root)) if s2['ok'] else 0
        out.append(s2)
    return out


def load_all(sources, tz, cutoff=None, dumate_credits=False, allowed_dates=None,
             daily_cache=None, force=False):
    """加载所选日期；有持久缓存时，每个平台只重算当天和缺失日期。"""
    data = {}
    for s in sources:
        if not s['ok']:
            data[s['id']] = collections.defaultdict(blank_day)
            continue
        entry = _source_cache(daily_cache, s, tz, dumate_credits) if daily_cache is not None else None
        needed = set(allowed_dates or ()) if allowed_dates is not None else None
        if entry is not None and needed is None:
            entry = None
        if entry is not None:
            today_str = today_in(tz).strftime('%Y-%m-%d')
            needed = {d for d in needed
                      if force or d == today_str or d not in entry['days']}
            if not needed:
                day = collections.defaultdict(blank_day)
                for d in allowed_dates:
                    row = _decode_day(entry['days'].get(d))
                    if row is not None:
                        day[d] = row
                data[s['id']] = day
                continue
            source_cutoff = cutoff
            if source_cutoff is not None:
                oldest = datetime.datetime.strptime(min(needed), '%Y-%m-%d').date()
                span = max(3, (today_in(tz) - oldest).days + 3)
                source_cutoff = time.time() - span * 86400
        else:
            source_cutoff = cutoff

        if s['kind'] == 'dumate':
            collected = collect_dumate(s['root'], tz, source_cutoff, dumate_credits,
                                       allowed_dates=needed)[0]
        else:
            collected = PARSERS[s['kind']](s['root'], tz, source_cutoff,
                                           allowed_dates=needed)[0]
        if entry is None:
            data[s['id']] = collected
            continue
        for d in needed:
            entry['days'][d] = _encode_day(collected.get(d))
        day = collections.defaultdict(blank_day)
        for d in allowed_dates:
            row = _decode_day(entry['days'].get(d))
            if row is not None:
                day[d] = row
        data[s['id']] = day
    if daily_cache is not None:
        save_daily_cache(daily_cache)
    return data


def merge(data, ids=None):
    """合并多个平台的日账（token/命中率相加；积分来自 WorkBuddy，以及开了
    --dumate-credits 的百度搭子）。"""
    out = collections.defaultdict(blank_day)
    for k, days in data.items():
        if ids and k not in ids:
            continue
        for d, r in days.items():
            o = out[d]
            o['tok'] += r['tok']
            o['turns'] += r['turns']
            o['sess'] |= r['sess']
            o['cr'] += r['cr']
            o['inp'] += r['inp']
            o['hit'] += r['hit']
            o['models'].update(r['models'])
            o['mcredit'].update(r['mcredit'])
            o['mhit'].update(r['mhit'])
            o['minp'].update(r['minp'])
            o['mout'].update(r.get('mout') or {})
            for seg in ('pk', 'op'):
                for k2 in ('tok', 'inp', 'out', 'hit', 'wrt', 'cr', 'n'):
                    o[seg][k2] += r[seg][k2]
    return out


# ---------------------------------------------------------------- 计费

def seg_cost(s, pf):
    inp, out, hit, wrt = s['inp'], s['out'], s['hit'], s['wrt']
    hit = min(hit, inp)
    wrt = min(wrt, max(0, inp - hit))
    miss = max(0, inp - hit - wrt)
    return (hit * HIT_P + wrt * WRITE_MULT * IN_P + miss * IN_P + out * OUT_P) * pf / 1e6


def day_cost(r):
    return seg_cost(r['pk'], 1.0) + seg_cost(r['op'], 0.5)


# ---------------------------------------------------------------- 报表

def today_in(tz):
    return to_dt(datetime.datetime.now(datetime.timezone.utc).timestamp(), tz).date()


def date_list(days, tz):
    t = today_in(tz)
    return [(t - datetime.timedelta(days=i)).strftime('%Y-%m-%d') for i in range(days)], t


def normalize_date(q, today):
    q = q.strip()
    if q.lower() == 'today':
        return today.strftime('%Y-%m-%d')
    if len(q) == 4 and q.isdigit():
        return '%s-%s-%s' % (today.year, q[:2], q[2:])
    return q


def valid_date(d):
    try:
        datetime.datetime.strptime(d, '%Y-%m-%d')
        return True
    except Exception:
        return False


def build_rows(merged, days):
    rows = []
    for d in reversed(days):
        r = merged.get(d)
        if not r or not r['tok']:
            rows.append({'date': d, 'empty': True})
            continue
        rows.append({
            'date': d,
            'empty': False,
            'weekday': WEEK[datetime.datetime.strptime(d, '%Y-%m-%d').weekday()],
            'tokens': r['tok'],
            'turns': r['turns'],
            'sessions': len(r['sess']),
            'credit': r['cr'],
            'op_credit': r['op']['cr'],
            'idle_share': r['op']['tok'] / r['tok'] if r['tok'] else 0.0,
            'hit': r['hit'],
            'inp': r['inp'],
            'hit_rate': (r['hit'] / r['inp']) if r['inp'] else None,
            'cost': day_cost(r),
        })
    return rows


def print_table(rows, title=None):
    print(title or ("近 %d 日 token 用量" % len(rows)))
    print("=" * 83)
    print(pad("日期", COLS[0], False) + pad("周", COLS[1], False) + pad("Token", COLS[2])
          + pad("轮次", COLS[3]) + pad("会话", COLS[4]) + pad("积分", COLS[5])
          + pad("闲时%", COLS[6]) + pad("命中率", COLS[7]) + pad("预估金额", COLS[8]))
    for r in rows:
        if r['empty']:
            print(pad(r['date'], COLS[0], False) + pad("—", COLS[1], False) + pad("—", COLS[2])
                  + pad(0, COLS[3]) + pad(0, COLS[4]) + pad("—", COLS[5])
                  + pad("—", COLS[6]) + pad("—", COLS[7]) + pad("—", COLS[8]))
            continue
        print(pad(r['date'], COLS[0], False) + pad(r['weekday'], COLS[1], False)
              + pad(fmt(r['tokens']), COLS[2]) + pad(r['turns'], COLS[3])
              + pad(r['sessions'], COLS[4]) + pad("%.1f" % r['credit'], COLS[5])
              + pad("%.0f%%" % (r['idle_share'] * 100), COLS[6])
              + pad("%.1f%%" % (r['hit_rate'] * 100) if r['hit_rate'] is not None else "—", COLS[7])
              + pad("¥%.2f" % r['cost'], COLS[8]))
    tot_tok = sum(r.get('tokens', 0) for r in rows)
    tot_cr = sum(r.get('credit', 0.0) for r in rows)
    tot_cost = sum(r.get('cost', 0.0) for r in rows)
    tot_hit = sum(r.get('hit', 0) for r in rows)
    tot_inp = sum(r.get('inp', 0) for r in rows)
    op_cr = sum(r.get('op_credit', 0.0) for r in rows)
    print("-" * 83)
    print(pad("近 %d 天合计" % len(rows), COLS[0] + COLS[1], False) + pad(fmt(tot_tok), COLS[2])
          + pad("", COLS[3]) + pad("", COLS[4]) + pad("%.1f" % tot_cr, COLS[5])
          + pad("", COLS[6]) + pad(pct(tot_hit, tot_inp), COLS[7])
          + pad("¥%.2f" % tot_cost, COLS[8]))
    print("  非高峰实扣 %.1f 分（原价 %.1f 分，因 5 折省下 %.1f 分）"
          % (op_cr, op_cr * 2, op_cr))
    print("  积分折合约 ¥%.2f（按 7000 积分/月 = 60 元）" % (tot_cr * CREDIT_YUAN))


def print_models(merged, d):
    r = merged.get(d)
    if not r or not r['tok']:
        print("\n【%s】无数据" % d)
        return
    total = r['tok']
    print("\n【%s 各模型用量】" % d)
    print(pad("模型", COLS_M[0], False) + pad("Token", COLS_M[1]) + pad("积分", COLS_M[2])
          + pad("命中率", COLS_M[3]) + pad("占比", COLS_M[4]))
    for m, v in r['models'].most_common():
        cr = r['mcredit'].get(m, 0.0)
        print(pad(m, COLS_M[0], False) + pad(fmt(v), COLS_M[1])
              + pad(("%.1f" % cr) if cr else "不扣", COLS_M[2])
              + pad(pct(r['mhit'].get(m, 0), r['minp'].get(m, 0)), COLS_M[3])
              + pad(pct(v, total), COLS_M[4]))
    print(pad("合计", COLS_M[0], False) + pad(fmt(total), COLS_M[1])
          + pad("%.1f" % r['cr'], COLS_M[2]) + pad(pct(r['hit'], r['inp']), COLS_M[3]))
    print("  其中高峰 %.1f 分（原价）/ 非高峰 %.1f 分（已 5 折实扣，原价 %.1f 分）"
          % (r['pk']['cr'], r['op']['cr'], r['op']['cr'] * 2))


def price_rows(merged, days):
    """按所选日期区间汇总各模型：命中、未命中、输出、命中率与同命中率单价。"""
    stats = collections.defaultdict(
        lambda: {'tok': 0, 'cr': 0.0, 'hit': 0, 'inp': 0, 'out': 0})
    for d in days:
        r = merged.get(d)
        if not r:
            continue
        for m, tok in r['models'].items():
            s = stats[m]
            s['tok'] += tok
            s['cr'] += r['mcredit'].get(m, 0.0)
            s['hit'] += r['mhit'].get(m, 0)
            s['inp'] += r['minp'].get(m, 0)
            s['out'] += (r.get('mout') or {}).get(m, 0)
    base = PRICE_PER_MILLION[PRICE_BASE_MODEL]
    rows = []
    tot_hit = tot_inp = 0
    for m, s in stats.items():
        hit, inp = s['hit'], s['inp']
        miss = max(0, inp - hit)
        tot_hit += hit
        tot_inp += inp
        unit = PRICE_PER_MILLION.get(str(m).lower())
        if unit is None and s['tok'] and s['cr']:
            unit = s['cr'] / s['tok'] * 1e6
        rows.append({
            'model': m,
            'hit': hit,
            'miss': miss,
            'out': s['out'],
            'hit_rate': (hit / inp) if inp else None,
            'unit': unit,
            'ratio': (unit / base) if unit is not None else None,
        })
    rows.sort(key=lambda x: (x['unit'] if x['unit'] is not None else float('inf'),
                             str(x['model'])))
    return rows, pct(tot_hit, tot_inp)


def print_price(data, days):
    """区间模型价格与命中率：只统计 WorkBuddy 与 WorkBuddy-ai 两个版本。"""
    merged = merge(data, PRICE_SOURCE_IDS)
    rows, hit_rate = price_rows(merged, days)
    lo, hi = min(days), max(days)
    print("\n【区间模型价格与命中率 · %s ~ %s】" % (lo, hi))
    print(pad("模型", COLS_P[0], False) + pad("命中(万)", COLS_P[1])
          + pad("未命中(万)", COLS_P[2]) + pad("输出(万)", COLS_P[3])
          + pad("命中率", COLS_P[4]) + pad("分/百万", COLS_P[5]) + pad("倍率", COLS_P[6]))
    for r in rows:
        print(pad(r['model'], COLS_P[0], False)
              + pad("%.2f" % (r['hit'] / 1e4), COLS_P[1])
              + pad("%.2f" % (r['miss'] / 1e4), COLS_P[2])
              + pad("%.2f" % (r['out'] / 1e4), COLS_P[3])
              + pad(pct(r['hit'], r['hit'] + r['miss']), COLS_P[4])
              + pad("%.2f" % r['unit'] if r['unit'] is not None else "—", COLS_P[5])
              + pad("%.1f" % r['ratio'] if r['ratio'] is not None else "—", COLS_P[6]))
    print("-" * sum(COLS_P))
    print("  区间整体命中率 %s；分/百万为同一命中率下的积分单价，倍率以 %s 为 1.0。"
          % (hit_rate, PRICE_BASE_MODEL))
    print("  仅统计 WorkBuddy 与 WorkBuddy-ai；未列入基准表的模型按区间实际积分/Token 回退。")


def print_by_source(data, sources, days):
    """按平台对比（近 N 日）。未检测到的平台在末尾汇总一行。"""
    print("\n【按平台对比 · 近 %d 日】" % len(days))
    W = (16, 14, 8, 10, 9, 11)
    print(pad("平台", W[0], False) + pad("Token", W[1]) + pad("占比", W[2])
          + pad("积分", W[3]) + pad("命中率", W[4]) + pad("估算金额", W[5]))
    lo, hi = min(days), max(days)
    rows = []
    missing = []
    for s in sources:
        if not s['ok']:
            missing.append(s['name'])
            continue
        dmap = data.get(s['id'], {})
        tok = cr = hit = inp = 0
        cost = 0.0
        for d, r in dmap.items():
            if not (lo <= d <= hi):
                continue
            tok += r['tok']
            cr += r['cr']
            hit += r['hit']
            inp += r['inp']
            cost += day_cost(r)
        rows.append((s, tok, cr, hit, inp, cost))
    total_tok = sum(r[1] for r in rows) or 0
    for s, tok, cr, hit, inp, cost in rows:
        if not tok:
            print(pad(s['name'], W[0], False) + pad("无记录", W[1]) + pad("—", W[2])
                  + pad("—", W[3]) + pad("—", W[4]) + pad("—", W[5]))
            continue
        print(pad(s['name'], W[0], False) + pad(fmt(tok), W[1])
              + pad(pct(tok, total_tok), W[2]) + pad(("%.1f" % cr) if cr else "不扣", W[3])
              + pad(pct(hit, inp), W[4]) + pad("¥%.2f" % cost, W[5]))
    print("-" * sum(W))
    print(pad("合计", W[0], False) + pad(fmt(total_tok), W[1]) + pad("100%", W[2])
          + pad("%.1f" % sum(r[2] for r in rows), W[3])
          + pad(pct(sum(r[3] for r in rows), sum(r[4] for r in rows)), W[4])
          + pad("¥%.2f" % sum(r[5] for r in rows), W[5]))
    if missing:
        print("  未检测到：%s" % "、".join(missing))


def print_scan(sources, data):
    """数据源诊断：路径、文件数、可解析记录数、token。"""
    print("\n【数据源诊断】")
    print(pad("平台", COLS_S[0], False) + pad("路径", COLS_S[1], False) + " "
          + pad("文件", COLS_S[2]) + pad("记录", COLS_S[3])
          + pad("Token", COLS_S[4]) + "  " + pad("状态", COLS_S[5], False))
    for s in sources:
        dmap = data.get(s['id'], {})
        tok = sum(r['tok'] for r in dmap.values())
        rec = sum(r['turns'] for r in dmap.values())
        path = s['root'].replace(os.path.expanduser('~'), '~')
        if dwidth(path) > 32:
            path = path[:14] + '…' + path[-16:]
        if not s['ok']:
            state = "未检测到"
        elif not rec:
            state = "无用量记录"
        else:
            state = "正常"
        print(pad(s['name'], COLS_S[0], False) + pad(path, COLS_S[1], False) + " "
              + pad(s['files'] if s['ok'] else "—", COLS_S[2])
              + pad(rec if s['ok'] else "—", COLS_S[3])
              + pad(fmt(tok), COLS_S[4]) + "  " + pad(state, COLS_S[5], False))
    print("\n  “无用量记录”= 目录存在但日志里没有 token 字段（该工具不记录用量），属正常。")
    print("  新增平台：在该文件 SOURCES 里加一行 id/name/path，kind 用 generic 即可。")


def emit_json(data, days, sources, tz):
    merged = merge(data)
    rows = build_rows(merged, days)
    out = {
        'version': VERSION,
        'generated_at': datetime.datetime.now().isoformat(timespec='seconds'),
        'tz_offset': tz,
        'sources': [{'id': s['id'], 'name': s['name'], 'detected': s['ok'],
                     'files': s['files'], 'billing': s['billing']} for s in sources],
        'daily': rows,
        'models': [],
    }
    for d in sorted(merged):
        r = merged[d]
        for m, v in r['models'].items():
            out['models'].append({
                'date': d, 'model': m, 'tokens': v,
                'credit': round(r['mcredit'].get(m, 0.0), 2),
                'output': (r.get('mout') or {}).get(m, 0),
                'hit_rate': round(r['mhit'].get(m, 0) / r['minp'][m], 4)
                if r['minp'].get(m) else None,
            })
    print(json.dumps(out, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------- 菜单

def banner():
    line = "=" * 58
    print()
    print(c("  " + line, C.CY))
    print(c("   ", C.CY) + c("AI Token / 积分用量统计  v%s" % VERSION, C.B))
    print(c("  " + line, C.CY))


def menu(sources, data, tz):
    while True:
        banner()
        print(c("  数据源", C.B))
        for s in sources:
            if s['ok']:
                rec = sum(r['turns'] for r in data.get(s['id'], {}).values())
                if rec:
                    print("   %s %-13s %s" % (c("●", C.GR), s['name'],
                                              c("%d 个文件 · %d 条记录" % (s['files'], rec), C.D)))
                else:
                    print("   %s %-13s %s" % (c("◐", C.YE), s['name'],
                                              c("%d 个文件 · 无用量记录" % s['files'], C.D)))
            else:
                print("   %s %-13s %s" % (c("○", C.D), s['name'], c("未检测到", C.D)))
        print(c("  " + "-" * 56, C.D))
        print("   1. 近 7 日汇总        2. 近 30 日汇总")
        print("   3. 今日模型分布        4. 按平台对比")
        print("   5. 查询指定日期        6. 导出 JSON")
        print("   7. 数据源诊断          8. 区间模型价格与命中率（近 30 日）")
        print("   0. 退出")
        try:
            ch = input(c("\n  请选择 > ", C.YE)).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if ch == '0':
            return
        elif ch in ('1', '2'):
            n = 7 if ch == '1' else 30
            days, _ = date_list(n, tz)
            print_table(build_rows(merge(data), days))
        elif ch == '3':
            days, _ = date_list(1, tz)
            print_models(merge(data), days[0])
        elif ch == '4':
            days, _ = date_list(7, tz)
            print_by_source(data, sources, days)
        elif ch == '5':
            q = input("  日期（today / 1023 / 2025-03-13）> ").strip()
            _, t = date_list(1, tz)
            print_models(merge(data), normalize_date(q, t))
        elif ch == '6':
            days, _ = date_list(7, tz)
            path = os.path.join(os.getcwd(), 'ai-usage-%s.json'
                                % datetime.datetime.now().strftime('%Y%m%d-%H%M%S'))
            merged = merge(data)
            rec = {'version': VERSION,
                   'generated_at': datetime.datetime.now().isoformat(timespec='seconds'),
                   'daily': build_rows(merged, days)}
            with open(path, 'w', encoding='utf-8') as fh:
                json.dump(rec, fh, ensure_ascii=False, indent=2)
            print("  已导出: %s" % path)
        elif ch == '7':
            print_scan(sources, data)
        elif ch == '8':
            days30, _ = date_list(30, tz)
            print_price(data, days30)
        else:
            print("  无效选项。")


# ---------------------------------------------------------------- 入口

def main():
    ap = argparse.ArgumentParser(
        description="多平台 AI 用量统计（WorkBuddy / Codex / 百度搭子 / Claude Code / 通用）")
    ap.add_argument('--days', type=int, default=None,
                    help='汇总天数，默认 7；配合 --price 时默认 30')
    ap.add_argument('--date', help='指定日模型分布：today / 1023 / 2025-03-13')
    ap.add_argument('--by-source', action='store_true', help='按平台对比')
    ap.add_argument('--price', action='store_true',
                    help='区间模型价格与命中率（命中/未命中/输出/分每百万/倍率），默认近 30 日')
    ap.add_argument('--scan', action='store_true', help='数据源诊断')
    ap.add_argument('--json', action='store_true', help='输出 JSON')
    ap.add_argument('--interactive', action='store_true', help='循环下钻（回车看今日，x 退出）')
    ap.add_argument('--menu', action='store_true', help='强制进入交互菜单')
    ap.add_argument('--full', action='store_true', help='强制重算所选日期并更新缓存，不做 mtime 预筛')
    ap.add_argument('--no-cache', action='store_true', help='本次不读取、不写入按天持久缓存')
    ap.add_argument('--only', help='只统计指定平台，逗号分隔')
    ap.add_argument('--exclude', help='排除指定平台，逗号分隔')
    ap.add_argument('--config', help='配置文件路径，默认 ~/.ai-usage-stats.json')
    ap.add_argument('--projects', help='WorkBuddy 日志目录')
    ap.add_argument('--projects-ai', help='WorkBuddy-ai（国际版）日志目录')
    ap.add_argument('--codex', help='Codex CLI 会话目录')
    ap.add_argument('--dumate', help='百度搭子客户端数据目录')
    ap.add_argument('--dumate-credits', action='store_true',
                    help='联网补取百度搭子的官方资源点（需本机已登录；默认关闭，不联网）')
    ap.add_argument('--claude', help='Claude Code 日志目录')
    ap.add_argument('--tz', type=float, default=DEFAULT_TZ, help='峰谷判定时区，默认 8')
    args = ap.parse_args()

    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except Exception:
        pass
    enable_ansi()

    paths = load_config(args.config)
    for k, v in (('workbuddy', args.projects), ('workbuddy_ai', args.projects_ai),
                 ('codex', args.codex), ('dumate', args.dumate), ('claude', args.claude)):
        if v:
            paths[k] = v

    skip = set()
    if args.exclude:
        skip.update(x.strip() for x in args.exclude.split(',') if x.strip())
    if args.only:
        want = set(x.strip() for x in args.only.split(',') if x.strip())
        skip.update(s['id'] for s in SOURCES if s['id'] not in want)

    to_menu = args.menu or (len(sys.argv) == 1 and sys.stdin.isatty()
                            and sys.stdout.isatty())
    if args.price and not to_menu:
        # 价格视图只看两个 WorkBuddy 版本，其余平台不必扫描
        skip.update(s['id'] for s in SOURCES if s['id'] not in PRICE_SOURCE_IDS)

    sources = detect(paths, skip)

    span = args.days if args.days else (30 if args.price else 7)
    if to_menu:
        span = max(span, 30)     # 菜单里要看近 30 日与价格视图
    days, today = date_list(span, args.tz)
    requested_dates = set(days)
    target_date = None
    if args.date:
        target_date = normalize_date(args.date, today)
        if valid_date(target_date):
            requested_dates.add(target_date)

    if args.scan:
        # 诊断需要看全部历史记录，不使用按天缓存
        data = load_all(sources, args.tz, None, args.dumate_credits)
    else:
        cutoff = None
        if not args.full:
            oldest = datetime.datetime.strptime(min(requested_dates), '%Y-%m-%d').date()
            cutoff = time.time() - max(3, (today - oldest).days + 3) * 86400
        cache = None if args.no_cache else load_daily_cache(args.tz)
        data = load_all(sources, args.tz, cutoff, args.dumate_credits,
                        allowed_dates=requested_dates, daily_cache=cache, force=args.full)

    if args.menu:
        menu(sources, data, args.tz)
        return 0

    if args.scan:
        print_scan(sources, data)
        return 0

    if args.date:
        print_models(merge(data), target_date)
        return 0

    if args.by_source:
        print_by_source(data, sources, days)
        return 0

    if args.price:
        print_price(data, days)
        return 0

    if args.json:
        emit_json(data, days, sources, args.tz)
        return 0

    if to_menu:
        menu(sources, data, args.tz)
        return 0

    print_table(build_rows(merge(data), days))

    if args.interactive:
        print("\n按回车看模型分布，点 x 退出")
        merged = merge(data)
        while True:
            try:
                q = input("> ").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if q.lower() == 'x':
                break
            if not q:
                print_models(merged, days[0])
                continue
            print_models(merged, normalize_date(q, today))
    return 0


if __name__ == '__main__':
    sys.exit(main())
