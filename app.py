#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
车牌数据可视化服务

对 car_no 目录下的两块能力做 HTTP 封装，交给前端页面渲染成折线图 / 柱状图 / 饼图：

1. 摇号指标分析：抓取天津小客车指标配置公告数据（analyse.run）
   - 参数：起始页码、结束页码
   - 产出：按月的配置指标 / 有效申请数 / 中签数 / 中签率，以及按年度汇总

2. 号牌筛选统计：复用号段生成与好号筛选逻辑（car_NO）
   - 参数：各位号码取值区间、固定前缀、是否含 4、是否排除字母 O、连续号段起止
   - 产出：各分类（重复且对称 / 连续且对称 / 仅对称 / 仅重复）与特征（特殊 / 顺子 / 对称 / 重复）的数量与明细

启动:
    python app.py                     # 默认 127.0.0.1:8000
    python app.py --host 0.0.0.0 --port 8000

接口:
    GET  /                 前端页面
    GET  /api/health       健康检查
    POST /api/analyse      {"start": 1, "end": 5, "force": false}
    POST /api/plates       {"mode": "cartesian"|"range", ...}

官方号段录入（Tab④，人工录入 + 图片 OCR）：
    POST /api/tj12123/ocr        {"image": "data:image/png;base64,..."} → 识别结果与号段预览
    POST /api/tj12123/pool/parse {"text": "..."}                      → 解析预览（不写库）
    POST /api/tj12123/pool/import{"text": "..."}                      → 写入号段库
    POST /api/tj12123/pool/update{"segment": "...", "new_segment": "..."} → 修改一条号段
    POST /api/tj12123/pool/delete{"segment": "D850K0-D859K9"}         → 剔除一条号段

官方会话与回补（Tab④，用用户本人验证过的会话拉号段，不识别验证码）：
    GET  /api/tj12123/session                    → 会话状态（脱敏）
    POST /api/tj12123/session {"cookie": "..."}   → 保存授权会话（只存本机）
    POST /api/tj12123/session {"clear": true}    → 清除授权会话
    POST /api/tj12123/pool {"days": 365, "full": false} → 增量（从水位线往后拉）
    POST /api/tj12123/pool {"days": 365, "full": true}  → 回补（从 N 天前重新拉）
"""
import argparse
import itertools
import json
import math
import os
import random
import re
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import analyse  # noqa: E402  摇号指标抓取
import car_NO  # noqa: E402  号牌生成与好号筛选
import tj12123  # noqa: E402  12123 官方真实数据（规则 / 号段 / 投放时间）
from datetime import datetime, timedelta

STATIC_DIR = os.path.join(BASE_DIR, 'static')
CACHE_DIR = os.path.join(BASE_DIR, '.cache')
CACHE_FILE = os.path.join(CACHE_DIR, 'analyse.json')
MONTH_INDEX_FILE = os.path.join(CACHE_DIR, 'months.json')
# 月份索引缓存有效期（秒）：公告列表很少变，6 小时足够
MONTH_INDEX_TTL = 6 * 3600
_month_index_cache = {'data': None, 'ts': 0.0}

# 候选号牌上限，防止参数组合爆炸把服务拖死
DEFAULT_MAX_CANDIDATES = 500000
# 表格回显的最大条数
DEFAULT_LIMIT = 200
# 缓存版本，统计口径变化时递增，自动作废旧缓存
CACHE_VERSION = 2

_cache_lock = threading.Lock()
_mem_cache = {}


# ---------------------------------------------------------------- 缓存读写


def _load_disk_cache():
    try:
        with open(CACHE_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def _save_disk_cache(data):
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        tmp_file = CACHE_FILE + '.tmp'
        with open(tmp_file, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp_file, CACHE_FILE)
    except Exception as exc:
        print('[warn] 缓存写入失败: %s' % exc)


def get_month_index(force=False):
    """获取「年月 → 公告页」索引（只扫列表页，不抓 PDF）。

    返回:
        dict: {'months': ['2019-03', ...]（由旧到新）, 'page_of': {'2026-11': [1]}, 'scanned_pages': n}
    """
    with _cache_lock:
        cached = _month_index_cache['data']
        if not force and cached and time.time() - _month_index_cache['ts'] < MONTH_INDEX_TTL:
            return cached

    if not force:
        try:
            with open(MONTH_INDEX_FILE, 'r', encoding='utf-8') as f:
                disk = json.load(f)
            if disk.get('data') and time.time() - disk.get('ts', 0) < MONTH_INDEX_TTL:
                with _cache_lock:
                    _month_index_cache['data'] = disk['data']
                    _month_index_cache['ts'] = disk['ts']
                return disk['data']
        except Exception:
            pass

    data = analyse.scan_month_index()
    if not data.get('months'):
        # 扫描结果为空多半是站点临时不可用或网络抖动：空索引一旦进缓存，
        # 之后 6 小时所有月份都会「找不到对应页面」。保留原缓存，本次不落盘。
        print('[warn] 公告列表扫描结果为空，保留原索引缓存')
        with _cache_lock:
            if _month_index_cache['data'] and _month_index_cache['data'].get('months'):
                return _month_index_cache['data']
        try:
            with open(MONTH_INDEX_FILE, 'r', encoding='utf-8') as f:
                disk = json.load(f)
            if disk.get('data') and disk['data'].get('months'):
                return disk['data']
        except Exception:
            pass
        return data
    with _cache_lock:
        _month_index_cache['data'] = data
        _month_index_cache['ts'] = time.time()
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(MONTH_INDEX_FILE, 'w', encoding='utf-8') as f:
            json.dump({'data': data, 'ts': time.time()}, f, ensure_ascii=False)
    except Exception:
        pass
    return data


def _compute_count_ret(ret):
    """按年份汇总申请量/中签量/配置量"""
    count_ret = {}
    for year, months in ret.items():
        all_apply_no = all_succ_no = all_set_no = 0
        for month in sorted(months):
            item = months[month]
            all_apply_no += int(item.get('apply_no', 0) or 0)
            all_succ_no += int(item.get('succ_no', 0) or 0)
            all_set_no += int(item.get('set_no', 0) or 0)
        count_ret[year] = {
            'all_apply_no': all_apply_no,
            'all_succ_no': all_succ_no,
            'all_set_no': all_set_no,
        }
    return count_ret


def fetch_analyse_by_months(months, force=False):
    """按选定月份抓取摇号指标数据（只抓包含这些月份的公告页）"""
    wanted = sorted({str(m) for m in months if str(m)})
    if not wanted:
        raise ValueError('请至少选择一个月份')

    key = 'months:' + ','.join(wanted)
    with _cache_lock:
        if not force and key in _mem_cache:
            return _mem_cache[key]

    disk = _load_disk_cache()
    if not force and disk.get(key, {}).get('version') == CACHE_VERSION:
        with _cache_lock:
            _mem_cache[key] = disk[key]
        return disk[key]

    index = get_month_index(force)
    page_of = index.get('page_of', {})
    pages = set()
    missing = []
    for ym in wanted:
        hit = page_of.get(ym)
        if hit:
            pages.update(hit)
        else:
            missing.append(ym)
    if not pages:
        if not index.get('months'):
            raise ValueError('公告列表索引为空：站点可能临时不可用，请稍后点「刷新月份列表」重试')
        raise ValueError('所选月份在公告列表里找不到对应页面：%s' % '、'.join(missing))

    ret, _ = analyse.run_pages(sorted(pages))
    wanted_set = set(wanted)
    filtered = {}
    for year, month_map in ret.items():
        keep = {m: v for m, v in month_map.items() if '%s-%s' % (year, m) in wanted_set}
        if keep:
            filtered[year] = keep

    payload = {
        'version': CACHE_VERSION,
        'ret': filtered,
        'count_ret': _compute_count_ret(filtered),
        'months': wanted,
        'pages': sorted(pages),
        'missing': missing,
        'fetched_at': time.strftime('%Y-%m-%d %H:%M:%S'),
    }
    with _cache_lock:
        _mem_cache[key] = payload
    disk[key] = payload
    _save_disk_cache(disk)
    return payload


def fetch_analyse(start, end, force=False):
    """抓取摇号指标数据，带内存 + 磁盘缓存"""
    key = '%s-%s' % (start, end)
    with _cache_lock:
        if not force and key in _mem_cache:
            return _mem_cache[key]

    disk = _load_disk_cache()
    if not force and disk.get(key, {}).get('version') == CACHE_VERSION:
        with _cache_lock:
            _mem_cache[key] = disk[key]
        return disk[key]

    ret, count_ret = analyse.run(start, end)
    payload = {
        'version': CACHE_VERSION,
        'ret': ret,
        'count_ret': count_ret,
        'start': start,
        'end': end,
        'fetched_at': time.strftime('%Y-%m-%d %H:%M:%S'),
    }
    with _cache_lock:
        _mem_cache[key] = payload
    disk[key] = payload
    _save_disk_cache(disk)
    return payload


# ---------------------------------------------------------------- 号牌统计


def _parse_char_range(text, label):
    """把 '0' / '0-9' / 'A-Z' 解析成 (start, end)"""
    text = str(text or '').strip().upper()
    if not text:
        raise ValueError('%s不能为空' % label)
    if '-' in text:
        parts = text.split('-')
        if len(parts) != 2 or len(parts[0]) != 1 or len(parts[1]) != 1:
            raise ValueError('%s格式应为单字符或"起始-结束"，如 0、0-9、A-Z' % label)
        return parts[0], parts[1]
    if len(text) != 1:
        raise ValueError('%s必须是单个字符，如 0 或 A' % label)
    return text, text


def _build_positions(params):
    """把前端传来的各位参数转换成 run_point_range 需要的数组

    每一位支持:
        range:   '0' / '0-9' / 'A-Z'，取值为字符区间
        exclude: 需要剔除的字符，如 'O' / '4'
    """
    positions = params.get('positions') or []
    if not positions:
        raise ValueError('请至少配置一个号码位')

    arrays = []
    theoretical = 1
    for idx, item in enumerate(positions, 1):
        if not isinstance(item, dict):
            raise ValueError('第%d位参数格式错误' % idx)
        start, end = _parse_char_range(item.get('range'), '第%d位取值范围' % idx)
        if ord(start) > ord(end):
            raise ValueError('第%d位起始字符不能大于结束字符' % idx)

        exclude = ''.join(str(item.get('exclude') or '').split()).upper()
        exclude_chars = [ch for ch in exclude if start <= ch <= end]
        theoretical *= (ord(end) - ord(start) + 1) - len(exclude_chars)

        if exclude_chars:
            arrays.append([[start, end, exclude_chars]])
        else:
            arrays.append([[start, end]])
    return arrays, theoretical


def build_plate_stats(params):
    """按参数生成号牌并统计好号分类"""
    mode = str(params.get('mode') or 'cartesian')
    include_4 = bool(params.get('include_4', False))
    limit = int(params.get('limit') or DEFAULT_LIMIT)
    max_candidates = int(params.get('max_candidates') or DEFAULT_MAX_CANDIDATES)
    limit = max(1, min(limit, 5000))

    started = time.time()
    truncated = False
    theoretical = None

    if mode == 'range':
        start_plate = str(params.get('range_start') or '').strip().upper()
        end_plate = str(params.get('range_end') or '').strip().upper()
        if not start_plate or not end_plate:
            raise ValueError('请填写连续号段的起始与结束车牌')
        exclude_o = bool(params.get('exclude_o', True))
        plates = car_NO.run_start_end(start_plate, end_plate, exclude_letter_o=exclude_o)
    else:
        arrays, theoretical = _build_positions(params)
        prefix = str(params.get('prefix') or '').strip().upper()
        generator = car_NO.run_point_range(*arrays, include_4=include_4)
        if prefix:
            generator = (prefix + ''.join(combo) for combo in generator)
        truncated = theoretical > max_candidates
        generator = itertools.islice(generator, max_candidates)
        plates = generator

    result = car_NO.filter_like(plates)
    elapsed = round(time.time() - started, 3)

    level_data = result.get('level_data') or {}
    base_data = result.get('base_date') or {}

    def _pack(items):
        items = list(items or [])
        return {
            'count': len(items),
            'plates': items[:limit],
            'truncated': len(items) > limit,
        }

    level = {}
    for name, items in level_data.items():
        level[name] = _pack(items)

    base = {}
    for name, items in base_data.items():
        if isinstance(items, dict):
            base[name] = {key: _pack(value) for key, value in items.items()}
        else:
            base[name] = _pack(items)

    total_candidates = sum(item['count'] for item in level.values())

    return {
        'mode': mode,
        'elapsed': elapsed,
        'limit': limit,
        'truncated': truncated,
        'theoretical': theoretical if mode != 'range' else None,
        'total_candidates': total_candidates,
        'level': level,
        'base': base,
    }


# ------------------------------------------------- 12123 选号模拟（自编 / 随机）

# 字母位可用字符：字母表中剔除 I、O（与数字 1、0 混淆）
PLATE_LETTERS = 'ABCDEFGHJKLMNPQRSTUVWXYZ'
PLATE_DIGITS = '0123456789'
# 竞价发放占用号段：号牌后三位为 333/666/888/999，或含 33/66/88/99 的部分号码不能自编
BID_BLOCK_TAILS = ('33', '66', '88', '99')
# 内置兜底规则：只有在既没抓到官方文案、又没有真实号段时才用
# （值取自天津 12123 公开的自编规则：字母位不含 I/O、数字不能同时为 0、
#  后三位含 33/66/88/99 属竞价发放、投放满 7 天才进自编池）
# ---------------------------------------------------------------------------
# 12123 官方硬规则（各省市交管部门公开口径一致，不随地区变化）
#
#   「自编号牌不能编写 3 个一样的数字（连续或不连续都包含）」
#   「号牌中有 3 个相同数字的不能自编。如 "666" "888" "80808" 等」
#   「包含 3 个相同数字的号牌只可通过随机选号方式获取」
#
# 这条**不能**用「真实号段里有没有出现过」来推导：
# 号段里出现 3 个相同数字的号，是系统随机投放到号池的（所以只能随机选到），
# 你手工编它一定编不出来 —— 号段里出现过 ≠ 能自编。
# 把它按号段统计推导，会把「只能随机选到」的号误放进可自编池。
# ---------------------------------------------------------------------------
OFFICIAL_HARD_RULES = {
    'allow_repeat_run': False,   # 数字位里同一个数字出现 ≥3 次，一律不能自编
}

# 规则排除原因的稳定标记 —— 提示文案会变，但标记词不变，
# 统计「按规则排除了多少号」的地方靠它归类。
REPEAT_RUN_MARK = '3 个一样的数字'

DEFAULT_RULES = {
    'source': 'builtin',
    'positions': [],
    'constraints': {
        'allow_consecutive': True,    # 相邻数字位可以连号：真实号段里实测出现过
        'allow_repeat_run': False,    # 官方硬规则：不能编写 3 个一样的数字
        'allow_zero_head': False,     # 数字位不以 0 开头
        'allow_bid_tail': False,      # 末三位不含 33/66/88/99
        'forbid_all_zero': True,      # 数字部分不能同时为 0
        'bid_block_tails': list(BID_BLOCK_TAILS),
        'self_compile_open_days': 7,  # 投放满 7 天才进自编池
        'first_segment_open_immediately': True,
    },
}

# 号段格式模板：@ = 字母位，# = 数字位，其它字符为固定字符
PICK_TEMPLATE_PRESETS = {
    'A#####': '津A + 5 位数字（津A12345）',
    'A##@##': '津A + 2 位数字 + 字母 + 2 位数字（津A88L55）',
    'A###@#': '津A + 3 位数字 + 字母 + 1 位数字（津A123L5）',
    'A####@': '津A + 4 位数字 + 字母（津A1234L）',
    '@#####': '津 + 字母 + 5 位数字（津B12345）'
}
# 自编机会：总共 20 个，一组最多 5 个
PICK_GROUP_SIZE = 5
PICK_MAX_CHOICES = 20
# 随机池：5 批，每批 10 个
PICK_RANDOM_BATCHES = 5
PICK_RANDOM_PER_BATCH = 10


def open_date_of(release_date, open_days):
    """开放自编的日期 = 投放日 + 开放期（一般满 7 天才能自编，首次投放当天就开放）。

    界面上「不可选」的号要告诉用户还要等几天、具体哪天能编 —— 光给个天数不好安排。
    """
    if not release_date:
        return None
    try:
        base = datetime.strptime(str(release_date)[:10], '%Y-%m-%d')
    except (ValueError, TypeError):
        return None
    return (base + timedelta(days=int(open_days or 0))).strftime('%Y-%m-%d')


def normalize_template(text):
    """校验并归一化号段模板（号牌号码 = 首字母 + 5 位，共 6 位，不含“津”）"""
    tpl = str(text or '').strip().upper()
    if not tpl:
        raise ValueError('请选择或填写号段模板')
    if len(tpl) == 5:
        raise ValueError('号牌号码是 6 位（首字母 + 5 位），如 A##### 或 A##@##')
    if len(tpl) != 6:
        raise ValueError('模板必须是 6 位（首字母 + 5 位，不含“津”），如 A#####')
    for ch in tpl:
        if ch not in ('@', '#') and ch not in PLATE_LETTERS and ch not in PLATE_DIGITS:
            raise ValueError('模板含非法字符 %s：@ 表示字母位，# 表示数字位，其余为固定字符' % ch)
        if ch == '@':
            continue
    if '@' not in tpl and '#' not in tpl:
        raise ValueError('模板至少要有一位是 @ 或 #')
    return tpl


def template_char_sets(tpl):
    """模板每一位的可用字符集合"""
    sets = []
    for ch in tpl:
        if ch == '@':
            sets.append(PLATE_LETTERS)
        elif ch == '#':
            sets.append(PLATE_DIGITS)
        else:
            sets.append(ch)
    return sets


def expand_segment_range(text):
    """把号段写法展开成前缀列表（实现放在 tj12123：官方号段格式的唯一事实来源）。"""
    return tj12123.expand_segment_range(text)


# 号段公布列表解析：形如「津D700H0-709H9」「D88L55」
SEGMENT_TOKEN_RE = tj12123.SEGMENT_TOKEN_RE
DATE_RE = tj12123.DATE_RE


def parse_segment_list(text):
    """解析 12123 号段文本，返回统一的号段结构。

    支持三种来源：
      - 官方接口返回的 JSON（getTfhdList 响应体）
      - 官方页面复制的一行：「车管所市所 小型汽车 津D700H0-709H9 2026-11-05」
      - 纯号段行：「津D700H0-709H9」

    返回:
        list: normalize_segment_rows 结构的号段列表
    """
    return normalize_segment_rows(tj12123.parse_pool_text(text))


def normalize_segment_rows(rows):
    """把原始号段行归一成程序内部统一结构。

    12123「投放号段」原文形如 津D700H0-709H9：首字母是地区字母，后 5 位是号牌主体；
    区间表示这 5 位里哪几位在变（此处第 3 位、第 5 位，共 100 个可用号）。
    """
    segments = []
    today = datetime.now()
    for row in rows or []:
        raw = str(row.get('segment') or '').strip().upper()
        matched = SEGMENT_TOKEN_RE.search(raw)
        if not matched:
            continue
        first, start, end = matched.group(1), matched.group(2), matched.group(3)
        body_range = start + ('-' + end if end else '')
        try:
            prefixes = tj12123.expand_segment_range(body_range)
        except ValueError:
            continue
        release = row.get('release_date')
        segments.append({
            'first': first,
            'segment': raw,
            'body_start': start,
            'body_end': end or start,
            'is_range': bool(end),
            'release_date': release,
            'age_days': tj12123.days_between(release, today),
            'dept': row.get('dept') or '',
            'plate_type': row.get('plate_type') or '',
            'shape': tj12123.segment_shape(start),
            'count': len(prefixes),
        })
    return segments


def segment_shape(prefix, pattern_len=5):
    """由号段内容推断 5 位形态：数字位→#，字母位→@"""
    return tj12123.segment_shape(prefix)


# ---------------------------------------------------------------------------
# 12123 当前在投的号段形态
#
# 链路 A 的「组合格式」必须来自真实号段数据。12123 的逐位约束 —— 字母位能用哪些字母、
# 数字位能不能 0 开头、能不能连着 3 个相同 —— 都是按「在役形态」定的：
# 形态不对，约束就无从谈起，算出来的号在 12123 上压根不存在。
#
# 反例：天津现在 142 个在投号段全是「3数字+字母+1数字」（###@#），
# 拿「5位数字」（#####）去算，得到的 D12345 / D45678 全是虚构号，
# 而逐位约束还因为形态不匹配被静默回退成「全字母 / 全数字」，等于把规则整个关掉。
# ---------------------------------------------------------------------------
SHAPE_LABEL = {
    '###@#': '3数字 + 字母 + 1数字',
    '##@##': '2数字 + 字母 + 2数字',
    '#####': '5位数字',
    '####@': '4数字 + 字母',
    '@####': '字母 + 4数字',
}


def shape_label(shape):
    """把形态模板翻译成人话（'###@#' → '3数字 + 字母 + 1数字'）。"""
    shape = str(shape or '').strip().upper()
    if shape in SHAPE_LABEL:
        return SHAPE_LABEL[shape]
    parts = []
    i = 0
    while i < len(shape):
        j = i
        while j + 1 < len(shape) and shape[j + 1] == shape[i]:
            j += 1
        n = j - i + 1
        kind = {'#': '数字', '@': '字母'}.get(shape[i], shape[i])
        parts.append(('%d%s' % (n, kind)) if n > 1 else kind)
        i = j + 1
    return ' + '.join(parts)


def official_shapes():
    """本地官方号段库里收录的号段形态。

    返回 [{'shape': '###@#', 'label': '3数字 + 字母 + 1数字',
           'count': 142, 'types': ['小型汽车']}, ...]

    注意口径：这是「**号段库里收录的**」形态，不是 12123 全平台的形态。
    号段库是人工录入的持久数据（见 tj12123.load_pool_cached 的注释），
    覆盖范围就那么大 —— 目前只有天津、小型汽车、2026-09-24 ~ 2026-11-25。
    别的地区 / 别的号牌种类（大型汽车、新能源车）形态不同，录入后会自动出现在这里。
    号段库为空时返回空列表 —— 那时谁也不知道形态，不做拦截。
    """
    pool = tj12123.load_pool_cached() or {}
    rows = normalize_segment_rows(pool.get('segments') or [])
    buckets = {}
    for r in rows:
        item = buckets.setdefault(r['shape'], {'count': 0, 'types': set()})
        item['count'] += 1
        if r['plate_type']:
            item['types'].add(r['plate_type'])
    return [{'shape': s, 'label': shape_label(s), 'count': v['count'],
             'types': sorted(v['types'])}
            for s, v in sorted(buckets.items(), key=lambda kv: (-kv[1]['count'], kv[0]))]


def official_formats():
    """给前端用：在役形态清单 + 这份清单的覆盖范围（来源要说清楚，别让人误以为是全平台）。"""
    shapes = official_shapes()
    pool = tj12123.load_pool_cached() or {}
    rows = normalize_segment_rows(pool.get('segments') or [])
    dates = sorted(r['release_date'] for r in rows if r.get('release_date'))
    types = sorted(set(r['plate_type'] for r in rows if r['plate_type']))
    # 首字母下拉只列号段库里真实存在的：官方虚拟键盘的首字母也只给号池里有的
    firsts = sorted(set(r['first'] for r in rows if r.get('first')))
    return {
        'shapes': shapes,
        'first_letters': firsts,
        'coverage': {
            'segments': len(rows),
            'types': types,
            'date_from': dates[0] if dates else None,
            'date_to': dates[-1] if dates else None,
            'source': pool.get('source'),
            'fetched_at': pool.get('fetched_at'),
        },
    }


# ---------------------------------------------------------------------------
# 逐位联动查询
#
# 官方自编选号页的「虚拟键盘」就是逐位联动：填到第 N 位，第 N+1 位只显示
# 「在已公示号段里、前缀匹配当前输入」的字符。所以这里的候选集不是猜的、
# 也不是写死的常量，而是从已公示号段实时算出来的 —— 号段库一更新，联动跟着变。
# ---------------------------------------------------------------------------

# 前缀字典树缓存：号段集合不变就不重建（重建要展开 1.4 万个号，不便宜）
_LINKAGE_TREE_CACHE = {'key': None, 'tree': None}


def _linkage_segments(params):
    """取要联动的号段集合：优先用调用方给的，否则用本地官方号段库。"""
    raw = params.get('segments')
    if raw:
        return normalize_segment_rows(raw)
    pool = tj12123.load_pool_cached() or {}
    return normalize_segment_rows(pool.get('segments') or [])


def _linkage_tree(segments):
    """取（并缓存）前缀字典树。缓存键是号段集合指纹，号段库一变就自动重建。"""
    key = hash(tuple(sorted(
        (str(s.get('segment') or '').strip().upper(), str(s.get('release_date') or ''))
        for s in segments)))
    if _LINKAGE_TREE_CACHE['key'] != key:
        _LINKAGE_TREE_CACHE['key'] = key
        _LINKAGE_TREE_CACHE['tree'] = tj12123.build_prefix_tree(segments)
    return _LINKAGE_TREE_CACHE['tree']


def _partial_violation(partial_body, shape, constraints):
    """前缀级违规检查：只看前缀本身就能判定的规则。

    能判定的：数字位以 0 开头、相邻数字连号、数字位里同一数字出现 3 次。
    判不了的（要等填完）：末三位竞价尾号 —— 留到完整号牌再判。
    """
    if not constraints.get('allow_zero_head', False):
        digits = [ch for ch, t in zip(partial_body, shape) if t == '#']
        if digits and digits[0] == '0':
            return '数字位以 0 开头，12123 号段不投放这种号段'
    if not constraints.get('allow_consecutive', False):
        for i in range(len(partial_body) - 1):
            if shape[i] != '#' or shape[i + 1] != '#':
                continue
            if abs(int(partial_body[i]) - int(partial_body[i + 1])) == 1:
                return '数字位 %s%s 连号，12123 号段不会出现这种组合' % (
                    partial_body[i], partial_body[i + 1])
    if not constraints.get('allow_repeat_run', False):
        counts = {}
        for ch, t in zip(partial_body, shape):
            if t == '#':
                counts[ch] = counts.get(ch, 0) + 1
        for ch, n in counts.items():
            if n >= 3:
                return ('数字 %s 出现了 %d 个，自编号牌不能编写 3 个一样的数字'
                        '（连续或不连续都包含）' % (ch, n))
    return ''


def pick_next_chars(params):
    """逐位联动：给定首字母 + 已填前缀，返回下一位的可选字符。

    返回:
        dict: {
            'typed': 已输入内容（含首字母）,
            'first': 首字母,
            'shape': 形态（'###@#'）,
            'position': 下一位在完整号牌里的下标（0 起）,
            'alive': 当前前缀在已公示号段里还活着吗,
            'surviving': 当前前缀下还剩多少个真实号,
            'segments': 命中的号段,
            'candidates': [{'ch', 'count', 'legal', 'reason', 'plates'}],
            'prefix_reason': 前缀本身已经违规时的原因,
            'complete': 输入是否已经是一个完整号牌,
        }
    """
    segments = _linkage_segments(params)
    if not segments:
        raise ValueError('号段库是空的，没有已公示号段就算不出联动关系（先去 Tab④ 录入官方号段）')

    typed = str(params.get('typed') or '').strip().upper()
    first = str(params.get('first') or '').strip().upper()[:1]
    if typed and not first:
        first, typed = typed[0], typed[1:]
    if not first:
        raise ValueError('缺少首字母（例如 D）')
    if len(typed) > 5:
        raise ValueError('主体超过 5 位')

    tree = _linkage_tree(segments)
    rules = normalize_rules(get_rules_bundle())
    constraints = rules['constraints']

    node = tj12123.find_prefix_node(tree, first + typed)
    result = {
        'typed': first + typed,
        'first': first,
        'shape': None,
        'position': len(typed),
        'alive': node is not None,
        'surviving': 0,
        'segments': [],
        'candidates': [],
        'prefix_reason': '',
        'complete': False,
        'plate': '',
        'plate_reason': '',
        'coverage': {
            'segments': len(segments),
            'source': (tj12123.load_pool_cached() or {}).get('source'),
            'fetched_at': (tj12123.load_pool_cached() or {}).get('fetched_at'),
        },
    }
    if node is None:
        # 前缀在已公示号段里已经死了：官方虚拟键盘这一位会是空的
        result['alive'] = False
        return result

    shape = node.get('shape')
    result['shape'] = shape

    # 前缀本身违规的话，后面怎么填都不合法，直接说清楚
    if shape and typed:
        reason = _partial_violation(typed, shape, constraints)
        result['prefix_reason'] = reason

    if node['plates']:
        # 已经走到完整号牌了（首字母 + 5 位主体）
        result['complete'] = True
        result['surviving'] = len(node['plates'])
        result['segments'] = sorted(set(p['segment'] for p in node['plates']))
        first_plate = node['plates'][0]['plate']
        result['plate'] = first_plate
        tpl = first + (shape or tj12123.segment_shape(first_plate[1:]))
        ok, reason = check_plate_format(first_plate, tpl, rules)
        result['plate_reason'] = '' if ok else reason
        return result

    # 下一位的候选：就是字典树里这一层的子节点
    candidates = []
    for ch in sorted(node['children'].keys()):
        child = node['children'][ch]
        # 这一位填下去之后还剩多少个真实号（子树计数）
        count = child['count']
        reason = ''
        if shape:
            reason = _partial_violation(typed + ch, shape, constraints)
        samples = tj12123.collect_plates(child, 5)
        candidates.append({
            'ch': ch,
            'count': count,
            'legal': 0 if reason else count,
            'reason': reason,
            'plates': [p['plate'] for p in samples],
        })
    result['candidates'] = candidates
    result['surviving'] = sum(c['count'] for c in candidates)
    seg_set = set()
    for ch in node['children'].keys():
        for p in tj12123.collect_plates(node['children'][ch], 200):
            seg_set.add(p['segment'])
    result['segments'] = sorted(seg_set)
    return result


def segment_label(seg):
    """号段的统一标签（去掉地区字），用来和号段库里的记录对齐。"""
    first = str(seg.get('first') or '').strip().upper()
    body_start = str(seg.get('body_start') or '').strip().upper()
    body_end = str(seg.get('body_end') or '').strip().upper()
    label = first + body_start
    if seg.get('is_range') and body_end:
        label += '-' + body_end
    return label.replace('津', '')


def first_release_map():
    """各号牌种类的「首次投放日」+ 号段 → 号牌种类的对照表。

    官方规则：每种号牌种类首次投放的号段，自投放时间起就同时提供自编选号和随机选号，
    不用等 7 天；之后再新投放的号段才是满 7 日才进自编池。
    判定依据：本地号段库里每种号牌种类最早投放的那一天（同日投放的号段都算首次投放）。
    """
    cached = tj12123.load_pool_cached() or {}
    type_of = {}
    first_date = {}
    for row in cached.get('segments') or []:
        label = str(row.get('segment') or '').replace('津', '').strip().upper()
        ptype = str(row.get('plate_type') or '').strip()
        release = row.get('release_date')
        if not label:
            continue
        if ptype:
            type_of[label] = ptype
            if release and (ptype not in first_date or release < first_date[ptype]):
                first_date[ptype] = release
    return {'type_of': type_of, 'first_date': first_date}


def is_first_release(seg, info):
    """这个号段是不是该号牌种类的首次投放（首次投放当天就开放自编）。"""
    info = info or {}
    ptype = str(seg.get('plate_type') or '').strip()
    if not ptype:
        ptype = (info.get('type_of') or {}).get(segment_label(seg), '')
    release = seg.get('release_date')
    if not ptype or not release:
        return False
    return release == (info.get('first_date') or {}).get(ptype)


def infer_rules_from_segments(segments):
    """用真实投放的号段反推 12123 的逐位规则。

    统计真实号段里各类「本不该出现」的组合出现次数：出现 0 次 → 规则禁止；
    同时统计每一位真实出现过的字符，得到逐位可用字符集（字母位就是这样得出
    「I、O 不可用」这类限制的）。

    返回:
        dict: {'stat','rules','notes','positions','first_letter_chars','source'}
    """
    inferred = tj12123.infer_rules_from_segments(segments)
    return {
        'stat': inferred['evidence'],
        'rules': inferred['constraints'],
        'notes': inferred['notes'],
        'positions': inferred['positions'],
        'first_letter_chars': inferred['first_letter_chars'],
        'source': inferred['source'],
    }


def normalize_rules(rules):
    """把不同来源的规则归一成统一结构。

    支持三种输入：
      - tj12123.infer_rules_from_segments 的输出（逐位字符集 + 组合约束）
      - 旧版扁平 dict（{'allow_consecutive': ...}）
      - None → 内置兜底规则
    """
    if not rules:
        rules = DEFAULT_RULES
    constraints = dict(DEFAULT_RULES['constraints'])
    if 'constraints' in rules:
        constraints.update(rules.get('constraints') or {})
        positions = rules.get('positions') or []
        source = rules.get('source') or 'unknown'
    else:
        # 旧版扁平结构：只有开关，没有逐位字符集
        for key in ('allow_consecutive', 'allow_repeat_run', 'allow_zero_head', 'allow_bid_tail'):
            if key in rules:
                constraints[key] = bool(rules[key])
        positions = []
        source = rules.get('source') or 'legacy'
    # 官方硬规则不受数据来源影响：不管约束是从实证推的还是从接口传的，
    # 「3 个相同数字不能自编」永远生效
    constraints.update(OFFICIAL_HARD_RULES)
    return {'source': source, 'positions': positions, 'constraints': constraints}


def _position_char_map(normalized):
    """逐位可用字符表：body 下标 → {kind, chars}

    kind 来自真实号段的统计（比如津D 当前号段都是 '###@#'，第 4 位就是字母位）。
    注意：这个形态只描述「官方现在投放的号段形态」，不能拿来套别的模板，
    所以 check_plate_format 里会拿模板自身的位类型做交叉校验，形态不一致就回退默认字符集。
    """
    mapping = {}
    for entry in normalized.get('positions') or []:
        idx = entry.get('index')
        kind = entry.get('kind')
        chars = entry.get('chars') or ''
        if kind == 'letter':
            mapping[idx] = {'kind': 'letter',
                            'chars': ''.join(ch for ch in chars if ch.isalpha()) or PLATE_LETTERS}
        elif kind == 'digit':
            mapping[idx] = {'kind': 'digit', 'chars': PLATE_DIGITS}
        elif kind == 'mixed':
            mapping[idx] = {'kind': 'mixed',
                            'chars': ''.join(ch for ch in chars if ch.isalnum()) or (PLATE_LETTERS + PLATE_DIGITS)}
    return mapping


def _allowed_chars(position_chars, body_index, template_kind):
    """取某一位的可用字符：实证形态与模板一致才用实证字符集，否则用默认集。"""
    entry = position_chars.get(body_index)
    if not entry:
        return PLATE_LETTERS if template_kind == '@' else PLATE_DIGITS
    if template_kind == '@':
        # 模板要求字母位：只有实证也是字母位时才用实证字母集（否则回退默认）
        if entry['kind'] in ('letter', 'mixed'):
            letters = ''.join(ch for ch in entry['chars'] if ch.isalpha())
            return letters or PLATE_LETTERS
        return PLATE_LETTERS
    return PLATE_DIGITS


def check_plate_format(plate, tpl, rules=None, normalized=None, position_chars=None):
    """按模板 + 12123 真实规则校验一个号牌，返回 (是否合法, 原因)

    规则不是写死的常量，而是 tj12123 抓/算出来的：
      - 逐位字符集：真实投放数据里每一位出现过哪些字符（字母位最典型：I、O 不出现）
      - 组合约束：相邻连号 / 三连同 / 0 开头 / 竞价尾号，逐条可开关

    normalized / position_chars 可以由调用方预先算好再传进来：
    批量扫描几十万候选时，重复归一化规则会占掉一大半耗时。
    """
    plate = str(plate or '').strip().upper()
    if normalized is None:
        normalized = normalize_rules(rules)
    constraints = normalized['constraints']
    if position_chars is None:
        position_chars = _position_char_map(normalized)

    if not plate:
        return False, '号码为空'
    if len(plate) != len(tpl):
        return False, '位数不符，应为 %d 位' % len(tpl)
    for idx, (ch, t) in enumerate(zip(plate, tpl), 1):
        if t == '@':
            # body 第 idx-2 位对应 plate 第 idx 位（首字母占第 1 位）
            allowed = _allowed_chars(position_chars, idx - 2, '@')
            if ch not in allowed:
                return False, '第%d位是字母位，12123 真实号段里没出现过 %s（可用 %s）' % (
                    idx, ch, allowed)
        elif t == '#':
            if ch not in PLATE_DIGITS:
                return False, '第%d位是数字位，只能用 0-9' % idx
        elif ch != t:
            return False, '第%d位固定为 %s' % (idx, t)

    digits = [ch for ch, t in zip(plate, tpl) if t == '#']
    if constraints.get('forbid_all_zero', True) and digits and all(d == '0' for d in digits):
        return False, '数字部分不能同时为 0'
    if not constraints.get('allow_zero_head', False) and digits and digits[0] == '0':
        return False, '数字位以 0 开头，12123 号段不投放这种号段'
    if not constraints.get('allow_consecutive', False):
        # 只看「相邻两位都是数字位」的情况：字母位把数字隔开就不算连号
        for i in range(len(plate) - 1):
            if tpl[i] != '#' or tpl[i + 1] != '#':
                continue
            if abs(int(plate[i]) - int(plate[i + 1])) == 1:
                return False, '数字位 %s%s 连号，12123 号段不会出现这种组合' % (plate[i], plate[i + 1])
    if not constraints.get('allow_repeat_run', False):
        # 官方口径：数字位里同一个数字出现 3 次及以上就不能自编 —— 连续或不连续都算。
        # （"666" "888" "80808" 都编不出来，只能随机选到）
        digit_counts = {}
        for ch, t in zip(plate, tpl):
            if t == '#':
                digit_counts[ch] = digit_counts.get(ch, 0) + 1
        for ch, n in digit_counts.items():
            if n >= 3:
                return False, ('数字 %s 出现了 %d 个，自编号牌不能编写 3 个一样的数字'
                               '（连续或不连续都包含）' % (ch, n))
    tail = plate[-3:]
    if not constraints.get('allow_bid_tail', False):
        for pattern in constraints.get('bid_block_tails') or BID_BLOCK_TAILS:
            if pattern in tail:
                return False, '后三位 %s 含 %s，属竞价发放号段，不能自编' % (tail, pattern)
    return True, ''


# ---------------------------------------------------------------------------
# 好号评分：结构档位制（不再是多维度加权求和）
#
#   分数 = 主结构基准分 × 位置系数 × 数字位宽度系数
#          + 结构加成（每多命中一种结构 +2，封顶 6，并按主结构档位打折）
#   总分封顶 100
#
# 结构基准分、位置系数都放在 car_NO.py，依据是行业通行结论：
#   · 官方号牌分级：一级「铁支」= 四号全同（1111/6666/8888）
#     二级 = 两对相同或连续数字（6688/1122/5678）三级 = 幸运数字或谐音（1688/5200）
#   · 靓号行情：豹子是硬通货（京A88888 成交上千万），尾号双 8 只算入门级，
#     差近百倍 —— 所以「尾号」不单独占维度，尾号的价值由豹子/对子这些结构体现
#   · 尾部靓型溢价最高，「中段豹子、中段顺子溢价大打折扣」—— 所以位置必须参与打分
#
# 这样「8888」和「XX88」天然落在不同梯队，而不是被摊平成同维度上的高低两档。
#
# 【数字寓意系数已整层剔除】
# 原来还有一层「数字寓意系数」（8/6/9 更高、4/7 打折）和「吉祥密度加成」，
# 两者同源 —— 都是给单个数字打主观分，解释不了为什么 7000 比 7007 排前面。
# 剔除之后：
#   · 8888 与 4444 同分（同为四连豹子）；818 与 318 同分
#   · 排序只由「结构形态 + 位置 + 数字位宽度」决定，结果纯粹、可预期
#   · 彩蛋维度保留 —— 它匹配的是「520 / 168」这类整串谐音图案，属于结构而不是系数
# ---------------------------------------------------------------------------

# 好号品质（颜色）直接由分数决定：分数高低的顺序 = 行业里好号梯度的顺序。
#
# 分界点不是拍脑袋定的，而是刻意对齐 car_NO.STRUCT_BASE 的分组，
# 所以「这一档大概对应哪些结构」是可预期的：
#   顶级 = 四连 / 五连豹子（官方一级「铁支」）
#   极品 = 三连豹子 / 全顺子 / 顶级彩蛋
#   精品 = 连对子 / 整号回文 / 顶级谐音 / 四连顺 / 单对子
#   优秀 = 普通谐音 / 小回文 / 等差
#   良好 = 三位等差这类弱结构
#   普通 = 没形成任何结构
RARITY_BANDS = [
    (0,   28,  '普通', '#cbd5e1', '没形成任何靓号结构'),
    (28,  38,  '良好', '#34d399', '三位等差 / 三位对称 / 对称对子'),
    (38,  48,  '优秀', '#60a5fa', '单对子 / 伪对子 / 伪顺子 / 普通谐音'),
    (48,  64,  '精品', '#a78bfa', '连对子 / 隔位对 / 对称号 / 三连豹子 / 三连顺'),
    (64,  78,  '极品', '#f472b6', '四连顺 / 全顺子 / 伪四豹子 / 顶级彩蛋 / 五位回文'),
    (78,  101, '顶级', '#fbbf24', '四连 / 五连豹子，属于硬通货'),
]
RARITY_LEVELS = [{'min': lo, 'max': hi, 'name': name, 'color': color, 'desc': desc}
                 for lo, hi, name, color, desc in RARITY_BANDS]


def rarity_of(score):
    """按分数取品质档位（0~100 分 → 6 档）"""
    s = float(score or 0)
    level = RARITY_LEVELS[0]
    for lv in RARITY_LEVELS:
        if s >= lv['min']:
            level = lv
        else:
            break
    return level


def rarity_struct_hints(level):
    """这一档大致对应哪些结构 —— 按基准分落在该档区间自动取，和 STRUCT_BASE 保持同步。"""
    names = [k for k, v in car_NO.STRUCT_BASE.items()
             if level['min'] <= v < level['max']]
    return sorted(names, key=lambda k: -car_NO.STRUCT_BASE[k])


def plate_score(plate, template=None):
    """好号评分：结构档位制。

    car_NO.classify_by_template 返回 (tags, level, detail, hit_keys, extra)：
      - tags      命中的结构名（按得分从高到低），如 ['四连豹子', '对称号']
      - level     命中结构的维度组合名，如 '豹子+对称'（没有结构时为 '普通号'）
      - detail    各结构的得分明细（结构名 → 得分），另含 '结构加成'
      - hit_keys  命中的维度列表（对应 car_NO.FEATURE_ORDER）
      - extra     {'main': 主结构名, 'combo': 彩蛋组合名, 'total': 总分}
    """
    tags, level, detail, hit_keys, extra = car_NO.classify_by_template(plate, template or '')
    detail = detail or {}
    extra = extra or {}

    # 总分与明细都由 car_NO 算好，这里只做封顶和格式整理
    total = min(100.0, round(float(extra.get('total') or 0.0), 1))
    breakdown = dict(detail)

    # 品质直接由分数决定：分数排出来的顺序，就是行业里好号梯度的顺序
    rarity = rarity_of(total)
    hit = len(hit_keys)
    return {
        'score': total,
        'color': rarity['color'],
        'rarity': rarity['name'],
        'rarity_desc': rarity['desc'],
        'hit': hit,
        # hit_tags 存结构名，界面上直接显示「四连豹子」这种可读的梯度
        'hit_tags': tags,
        # main_struct 是主结构：决定这个号落在哪一梯（8888 vs XX88 就差在这里）
        'main_struct': extra.get('main'),
        'weak_tags': [],
        'combo': level,
        'combo_name': extra.get('combo_name') or extra.get('combo'),
        'tags': tags,
        'level': level,
        'breakdown': breakdown,
    }


# ---------------------------------------------------------------------------
# 期望价值：唯一的综合指标（0~100，越高越符合心理预期）
#
# 以前「期望成功率」和「期望价值」两个指标讲不清楚、也互相打架，
# 现在合成一个：期望价值 = 5 个因子加权，每个因子都归一化到 0~1。
#
#   1. 号码分数        40%  这个号本身有多好（分数 / 100）
#   2. 被占用可能性    22%  还剩多少（1 - 被占用可能性，越低越好）
#   3. 入池天数        16%  刚进自编池的号好号最全（天数越少越好）
#   4. 号段竞争热度    12%  号段里高分号越多，抢的人越多（用 1 − 高分号占比）
#   5. 号段内排名      10%  在同号段所有号里排得越靠前越值钱
#
# 还没开放自编的号直接记 0：现在根本编不了，谈期望没意义。
# ---------------------------------------------------------------------------
VALUE_WEIGHTS = {
    '号码分数': 40,
    '被占用可能性': 22,
    '入池天数': 16,
    '号段竞争热度': 12,
    '号段内排名': 10,
}

# 「高分号」的分数线：号段里分数 ≥ 这个值的号占比越高，说明这个号段抢的人越多
VALUE_HIGH_SCORE = 50


def value_freshness(pool_days):
    """入池天数 → 新鲜度（0~1）。刚进自编池的号好号最全，越往后被挑得越少。"""
    if pool_days is None:
        return 0.5
    days = max(0, int(pool_days))
    if days <= 2:
        return 1.00
    if days <= 6:
        return 0.88
    if days <= 13:
        return 0.72
    if days <= 29:
        return 0.52
    if days <= 59:
        return 0.32
    return 0.18


def expect_value(score, p_used, pool_days, in_pool=True, density=0.5, rank_pct=None):
    """把 5 个因子合成「期望价值」（0~100，越高越符合心理预期）。

    参数:
        score: 好号分（0~100）
        p_used: 被占用可能性（0~1），越低说明越不容易被抢走
        pool_days: 已进自编池的天数
        in_pool: 是否已开放自编（没开放的号现在编不了，「还能拿到」这一项记 0）
        density: 号段内「高分号」占比（0~1），用来衡量这个号段的竞争激烈程度
        rank_pct: 这个号在同号段里的排名分位（0=垫底，1=最好），没有真实号段时传 None
    """
    density = max(0.0, min(1.0, float(density or 0)))
    # 「还能拿到」= 1 - 被占用可能性；还没开放自编的号现在根本编不了，直接记 0
    available = max(0.0, min(1.0, 1.0 - float(p_used or 0))) if in_pool else 0.0
    raw = {
        '号码分数': max(0.0, min(1.0, float(score) / 100.0)),
        '被占用可能性': available,
        # 还没开放自编的号压根没进池，谈不上新鲜度：pool_days=0 会被算成满分 1.00，
        # 白送 16 分让「现在编不了的号」期望价值虚高，反超已经开放的老号段。
        '入池天数': value_freshness(pool_days) if in_pool else 0.0,
        '号段竞争热度': 1.0 - density,
        '号段内排名': 0.5 if rank_pct is None else max(0.0, min(1.0, float(rank_pct))),
    }
    notes = {
        '号码分数': '%.1f 分' % float(score),
        '被占用可能性': ('被占用 %.1f%%，还剩 %.1f%%' % ((1 - available) * 100, available * 100)
                        if in_pool else '还没开放自编，现在编不了'),
        '入池天数': ('已进池 %d 天' % max(0, int(pool_days or 0))) if in_pool
                    else '还没开放自编，不计新鲜度',
        '号段竞争热度': '号段里高分号占 %.1f%%' % (density * 100),
        '号段内排名': '同号段里排前 %.0f%%' % (raw['号段内排名'] * 100),
    }
    factors = []
    total = 0.0
    for name in VALUE_WEIGHTS:
        weight = VALUE_WEIGHTS[name]
        contrib = weight * raw[name]
        total += contrib
        factors.append({'name': name, 'weight': weight, 'raw': round(raw[name], 4),
                        'contrib': round(contrib, 2), 'note': notes[name]})
    total = max(0.0, min(100.0, total))
    return {
        'value': round(total, 2),
        'factors': factors,
        'note': '期望价值 %.1f（%s）' % (
            total, ' + '.join('%s %.1f' % (f['name'], f['contrib']) for f in factors)),
    }


def rank_percentile(sorted_scores, score):
    """这个分数在号段里排在什么位置（0 = 垫底，1 = 最好）。

    用中位排名处理同分：同分的算一半，避免一个号段里几百个同分号全挤在同一个位置上。
    """
    import bisect
    total = len(sorted_scores)
    if total <= 1:
        return 0.5
    low = bisect.bisect_left(sorted_scores, score)
    high = bisect.bisect_right(sorted_scores, score)
    return (low + (high - low) / 2.0) / total


def plate_heat(plate, template=None):
    """好号热度（0~1）：分数越高越热门、被提前选走的概率越大。"""
    info = plate_score(plate, template)
    return round(info['score'] / 100.0, 4), info['tags'], info['level']


def used_probability(heat, age_days, density=0.5, open_days=7):
    """号牌在自编池里「已被他人选走」的概率（启发式模型，非官方数据）。

    模型假设：
      - 号码越热门（好号分越高）越容易被提前选走
      - 号段投放满 open_days 天才进自编池；投放 10-15 天的号段竞争相对小，太老的号段好号已被挑光
      - 号段内好号越密集（density 0~1），竞争越激烈
    """
    if age_days is None:
        age_days = 12
    # open_days=0 表示「投放当天就开放」（首次投放的号段）
    open_days = max(0, int(open_days if open_days is not None else 7))
    if age_days < open_days:
        return 1.0
    if age_days <= 15:
        age_factor = 0.75
    elif age_days <= 30:
        age_factor = 1.0
    else:
        age_factor = 1.4
    base = 0.12
    density_factor = 0.6 + max(0.0, min(1.0, density)) * 0.9
    return min(0.98, 1 - (1 - base) * math.exp(-2.1 * heat * age_factor * density_factor))


def success_probability(score, age_days, density=0.5, rank=1, rules=None, total_chances=PICK_MAX_CHOICES,
                        normalized=None, light=False, open_days=None):
    """期望成功率：综合投放时间、好坏程度、是否被使用、意向顺序（启发式模型）。

    四个因素：
      1. 投放时间 age_days
         - 还没到自编开放日（官方规则：投放满 7 天）→ 现在根本编不了，成功率 0
         - 7~15 天：刚进自编池，好号还没被抢空 → 窗口系数 1.0
         - 16~30 天：好号被挑走一部分 → 0.88
         - 31~60 天：好号大概率已被选光 → 0.72
         - 60 天以上：热门号基本没戏 → 0.58
      2. 好坏程度 score（0~100）：越热越抢手，被选走的概率越高
      3. 是否被使用 p_used：号段内好号密度越高，竞争越激烈
      4. 意向顺序 rank：自编按第一意向逐条验证，排在越后面越可能用光机会

    返回:
        dict: {'p_success','p_used','p_available','available','factors','note'}

    normalized 可以由调用方预先归一化后传入（批量扫描时省掉重复计算）。
    light=True 时只返回概率、不构造 factors 与 note：
    扫描几十万候选时，字符串格式化占了相当大一块耗时，
    而完整说明只需要给最终留下的那批号码补上。
    """
    if normalized is None:
        normalized = normalize_rules(rules)
    constraints = normalized['constraints']
    # open_days 可以由调用方指定：首次投放的号段投放当天就开放，门槛是 0 天
    if open_days is None:
        open_days = int(constraints.get('self_compile_open_days', 7) or 7)
    open_days = max(0, int(open_days))
    heat = max(0.0, min(1.0, float(score) / 100.0))
    density = max(0.0, min(1.0, float(density or 0)))
    age_days = 12 if age_days is None else int(age_days)

    factors = []
    if age_days < open_days:
        if light:
            return {'p_success': 0.0, 'p_used': 1.0, 'p_available': 0.0, 'available': False}
        return {
            'p_success': 0.0,
            'p_used': 1.0,
            'p_available': 0.0,
            'available': False,
            'factors': [{'name': '投放时间', 'value': '%d 天' % age_days,
                         'note': '未满 %d 天，还在随机池，编不了' % open_days}],
            'note': '号段投放仅 %d 天，未满 %d 天，不能进自编池' % (age_days, open_days),
        }

    # 1) 投放时间窗口
    if age_days <= 15:
        window = 1.0
        window_note = '投放 %d 天，刚进自编池，竞争相对小' % age_days
    elif age_days <= 30:
        window = 0.88
        window_note = '投放 %d 天，好号已被挑走一部分' % age_days
    elif age_days <= 60:
        window = 0.72
        window_note = '投放 %d 天，热门号大概率已被选走' % age_days
    else:
        window = 0.58
        window_note = '投放 %d 天，属于老号段，热门号基本没戏' % age_days
    if not light:
        factors.append({'name': '投放时间', 'value': '%d 天' % age_days, 'note': window_note})

    # 2) 好坏程度 + 3) 密度 → 是否已被别人选走
    p_used = used_probability(heat, age_days, density, open_days)
    p_available = 1.0 - p_used
    if not light:
        factors.append({'name': '好坏程度', 'value': '%.1f 分（热度 %.0f%%）' % (float(score), heat * 100),
                        'note': '越热越抢手'})
        factors.append({'name': '号段好号密度', 'value': '%.0f%%' % (density * 100),
                        'note': '密度越高竞争越激烈'})

    # 4) 意向顺序：12123 是「按第一意向开始逐条验证，第一个可用即锁定」。
    #    想拿到第 k 个意向，前面 k-1 个必须都已被选走，所以顺序因子是连乘而不是线性衰减。
    rank = max(1, int(rank or 1))
    if rank > total_chances:
        order = 0.0
        order_note = '第 %d 意向超出 %d 次自编机会，根本轮不到' % (rank, total_chances)
    else:
        order = p_used ** (rank - 1)
        order_note = '第 %d 意向：需前面 %d 个意向都已被选走' % (rank, rank - 1)
    if not light:
        factors.append({'name': '意向顺序', 'value': '第 %d' % rank, 'note': order_note})

    p_success = max(0.0, min(1.0, p_available * window * order))
    out = {
        # 保留 6 位小数：意向顺序是连乘衰减，排在第 15 位以后概率会掉到 1e-5 以下，
        # 只留 4 位会被四舍五入成 0，界面上就成了「期望成功率为 0」的假象
        'p_success': round(p_success, 6),
        'p_used': round(p_used, 6),
        'p_available': round(p_available, 6),
        'available': True,
    }
    if light:
        return out
    note = '期望成功率 %.1f%%（已被选走风险 %.1f%%）' % (p_success * 100, p_used * 100)
    if rank > total_chances:
        note = '超出 %d 次自编机会，期望成功率 0%%' % total_chances
    out['factors'] = factors
    out['note'] = note
    return out


def get_rules_bundle(force=False):
    """拿到当前生效的 12123 规则。

    规则来自两处真实数据：
      1. 官方页面文案 → 投放满几天才进自编池、首次投放号段是否立即开放
      2. 真实投放的号段 → 每一位可用字符、相邻连号/三连同/0 开头/竞价尾号是否被允许
    没有真实号段时，退回内置兜底规则（并在 source 里标明）。
    """
    official = tj12123.fetch_official_rules(force=force)
    pool = tj12123.load_pool_cached()
    constraints = dict(DEFAULT_RULES['constraints'])
    constraints['self_compile_open_days'] = int(official.get('self_compile_open_days', 7) or 7)
    constraints['first_segment_open_immediately'] = bool(
        official.get('first_segment_open_immediately', True))

    positions = []
    notes = []
    evidence = {}
    source = 'official-page'
    if pool and pool.get('segments'):
        inferred = infer_rules_from_segments(pool['segments'])
        constraints.update(inferred['rules'])
        positions = inferred['positions']
        notes = inferred['notes']
        evidence = inferred['stat']
        source = 'official-pool+page'

    return {
        'source': source,
        'positions': positions,
        'constraints': constraints,
        # 实证依据一起给出去：界面上要能说清「这条规则凭什么这么定」
        'notes': notes,
        'evidence': evidence,
        'official_text': official.get('rule_text'),
        'official_url': official.get('source_url'),
        'official_fetched_at': official.get('fetched_at'),
        'pool_source': (pool or {}).get('source'),
        'pool_fetched_at': (pool or {}).get('fetched_at'),
        'pool_count': len((pool or {}).get('segments') or []),
    }


def analyze_segment(seg, rules, top=5):
    """分析一个真实号段：有多少可用号、多少好号组合、最好的几个是什么。

    seg 用 normalize_segment_rows 的结构（body_start/body_end/形状/投放时间）。
    """
    body = seg['body_start'] + ('-' + seg['body_end'] if seg.get('is_range') else '')
    prefixes = expand_segment_range(body)
    first = seg['first']
    tpl = first + seg['shape']

    good = []
    all_scores = []
    valid = 0
    for prefix in prefixes:
        plate = first + prefix
        ok, _reason = check_plate_format(plate, tpl, rules)
        if not ok:
            continue
        valid += 1
        info = plate_score(plate, tpl)
        all_scores.append(info['score'])
        if info['hit'] > 0:
            good.append({'plate': plate, 'info': info})

    density = (len(good) / valid) if valid else 0.0
    # 高分号占比：衡量号段竞争激烈程度（好号占比几乎恒在 80% 以上，区分度不够）
    high_ratio = (len([s for s in all_scores if s >= VALUE_HIGH_SCORE]) / len(all_scores)) if all_scores else 0.0
    ranked = sorted(good, key=lambda x: (-x['info']['score'], x['plate']))
    age_days = seg.get('age_days')
    # 入池天数与是否已开放自编：期望价值要用
    normalized = normalize_rules(rules)
    open_days = int(normalized['constraints'].get('self_compile_open_days', 7) or 7)
    seg_age = 12 if age_days is None else int(age_days)
    # 首次投放的号段自投放当天就开放自编，不用等 7 天
    first_release = is_first_release(seg, first_release_map())
    # 首次投放的号段投放当天就进自编池（门槛 0 天）；其余号段要满 open_days
    seg_open_days = 0 if first_release else open_days
    in_pool = seg_age >= seg_open_days
    pool_days = max(0, seg_age - seg_open_days)
    sorted_scores = sorted(all_scores)

    best = []
    for idx, item in enumerate(ranked[:top], 1):
        succ = success_probability(item['info']['score'], age_days, density, idx, rules,
                                    open_days=seg_open_days)
        value = expect_value(item['info']['score'], succ['p_used'], pool_days, in_pool,
                             high_ratio, rank_percentile(sorted_scores, item['info']['score']))
        best.append({
            'plate': item['plate'],
            'score': item['info']['score'],
            'rarity': item['info']['rarity'],
            'color': item['info']['color'],
            'hit': item['info']['hit'],
            'hit_tags': item['info']['hit_tags'],
            'combo': item['info']['combo'],
            'value': value['value'],
            'value_factors': value['factors'],
            'p_success': succ['p_success'],
            'p_used': succ['p_used'],
            'note': succ['note'],
        })

    best_success = best[0]['p_success'] if best else 0.0
    best_value = best[0]['value'] if best else 0.0
    return {
        'label': seg.get('segment') or (first + body),
        'first': first,
        'segment': seg.get('segment') or (first + body),
        'body_start': seg['body_start'],
        'body_end': seg['body_end'],
        'is_range': seg.get('is_range'),
        'shape': seg['shape'],
        'dept': seg.get('dept') or '',
        'plate_type': seg.get('plate_type') or '',
        'release_date': seg.get('release_date'),
        'age_days': age_days,
        'count': len(prefixes),
        'valid_count': valid,
        'good_count': len(good),
        'good_ratio': round(density * 100, 2),
        'density': round(density, 4),
        'best_success': round(best_success, 4),
        'best_value': round(best_value, 2),
        'best_plates': best,
    }


def analyze_segments(segments, rules, top=5):
    """分析一批号段，并按「最值得下手」排序。

    排序依据：期望价值优先，其次好号占比、号段内可用号数量。
    """
    items = [analyze_segment(seg, rules, top=top) for seg in segments]
    items.sort(key=lambda x: (-x['best_value'], -x['good_ratio'], -x['valid_count']))
    for rank, item in enumerate(items, 1):
        item['rank'] = rank
    return items


def import_segments(params):
    """解析 12123「号牌号段公布」列表：解析 → 反推规则 → 统计各号段的好号情况。

    text 为空时，直接用本地号段库里已录入的号段。
    """
    text = params.get('text') or ''
    if text.strip():
        segments = parse_segment_list(text)
        if not segments:
            raise ValueError('没解析出号段，请确认内容形如「津D850K0 ~ D859K9」')
    else:
        cached = tj12123.load_pool_cached()
        if not cached or not cached.get('segments'):
            raise ValueError('号段库是空的，请先录入官方号段')
        segments = normalize_segment_rows(cached['segments'])

    inferred = infer_rules_from_segments(segments)
    rules = {
        'source': 'pool-empirical',
        'positions': inferred['positions'],
        'constraints': dict(DEFAULT_RULES['constraints'], **inferred['rules']),
    }
    items = analyze_segments(segments, rules, top=int(params.get('top') or 5))
    return {
        'segments': items,
        'total_segments': len(items),
        'total_prefixes': sum(i['count'] for i in items),
        'rules': rules,
        'notes': inferred['notes'],
        'shapes': inferred['stat']['shapes'],
        'stat': inferred['stat'],
        'positions': inferred['positions'],
        'source': (tj12123.load_pool_cached() or {}).get('source') or 'manual',
    }


def build_pick_pool(params):
    """按号段（支持 _ 通配）计算可自编池：合规号全集 + 特征分布 + 期望成功率

    参数:
        first: 首字母（空 = 任意字母）
        patterns: 组合格式列表（首字母后的 5 位，如 ['##@##']；可多选）
        segment: 已公布号段（首字母之后的部分，_ 表示自由；空 = 整个空间）

    号段写法与 12123「号段公布」一致，_ 表示该位自由，例如 88___ 表示 88 固定、后三位任意。
    """
    first = str(params.get('first') or '').strip().upper()
    patterns = params.get('patterns')
    if isinstance(patterns, str):
        patterns = [patterns]
    if not patterns:
        patterns = [params.get('pattern') or '#####']
    patterns = [str(p).strip().upper() for p in patterns if str(p).strip()]
    segment = str(params.get('segment') or '').strip().upper()
    real_segments = params.get('segments') or []
    # 规则默认取真实数据（官方文案 + 真实号段实证），前端传了就用前端的
    rules = params.get('rules') or get_rules_bundle()
    # 规则归一化 + 逐位字符表只算一次：扫描几十万候选时重复算会吃掉一半以上耗时
    normalized_rules = normalize_rules(rules)
    position_chars = _position_char_map(normalized_rules)
    # 投放满几天才开放自编 —— 决定「入池时间」是哪天
    open_days = int(normalized_rules['constraints'].get('self_compile_open_days', 7) or 7)
    age_days = int(params.get('age_days') or 12)

    # 指定官方号段（如 D700H0-709H9）时，自动从官方号段库里取出那条，
    # 连带真实的投放日期一起用上 —— 这样算出来的成功率才有依据
    official_segment = str(params.get('official_segment') or '').strip().upper()
    if official_segment and not real_segments:
        # 链路 A 填了真实公布号段 → 直接用号段库里那一条来算：
        # 投放日期、入池天数、号段密度、逐位可用字符全都是真实值，
        # 而不是「整个空间」模式里的中性估计（否则同一个号在两条链路算出两个期望价值）。
        cached = tj12123.load_pool_cached()
        if cached and cached.get('segments'):
            wanted = official_segment.replace('津', '').upper()
            wfirst = wanted[:1] if wanted[:1].isalpha() else ''
            wbody = wanted[1:] if wfirst else wanted
            # 先按主体号段匹配（用户常常只填 700T0-709T9，首字母靠下拉选）：
            # 主体一致就是同一条号段 —— 首字母由号段本身决定，不能由用户另指定。
            candidates = []
            for row in normalize_segment_rows(cached['segments']):
                label = str(row.get('segment') or '').replace('津', '').upper()
                lfirst = label[:1] if label[:1].isalpha() else ''
                lbody = label[1:] if lfirst else label
                if lbody == wbody:
                    candidates.append((lfirst, row))
            if candidates:
                # 多个候选时优先取首字母一致的那个
                picked = None
                for lfirst, row in candidates:
                    if wfirst and lfirst == wfirst:
                        picked = row
                        break
                real_segments = [picked or candidates[0][1]]

    # ---- 枚举范围（scope）--------------------------------------------
    #
    # 天津官方口径（天津市公安局《"交管12123"——新车选号攻略》）：
    #   「自编号码时，为保持选号的公平公正，系统提供全部号池内可选号段，
    #     在选号过程中，可以任意输入号池内号牌，由系统最终确认是否可选。」
    #
    # 关键：号池外的号在官方虚拟键盘上根本打不出来
    #      （深圳交警原文：「字符不能选择的则代表不能自编或尚未投放」）。
    #      所以「不填号段」不是「形态全空间」，而是「天津号池里的全部组合」——
    #      否则算出来的号在 12123 上不存在（天津号池里没有 D131 段，D131A4 就编不出来）。
    #
    #   · official_pool       不填号段 → 天津号池全部号段（真实可自编）
    #   · published_segment   填了号段库里有的号段 → 那一段（真实可自编）
    #   · hypothetical        填了号段库里没有的号段 → 用户假设的号段（预判，未投放）
    scope = 'published_segment' if real_segments else (
        'hypothetical' if segment else 'official_pool')
    scope_reason = ''
    if scope == 'official_pool':
        cached = tj12123.load_pool_cached() or {}
        rows = normalize_segment_rows(cached.get('segments') or [])
        _dates = sorted(r['release_date'] for r in rows if r.get('release_date'))
        date_from = _dates[0] if _dates else ''
        date_to = _dates[-1] if _dates else ''
        official_set = set(x['shape'] for x in official_shapes())
        picked = []
        for row in rows:
            if first and row['first'] != first:
                continue
            if official_set and row['shape'] not in official_set:
                continue
            picked.append(row)
        if picked:
            real_segments = picked
        else:
            # 号池里没有这个首字母 —— 但**不能据此断定天津没有这个首字母**：
            # 历史号段不可查证，本地号段库只是已录入的一小段范围。
            # 所以这里退成「形态预判」：按该首字母 + 该形态算整个组合空间，
            # 并如实标注「已录入范围里没有，现在编不了」。
            scope = 'hypothetical'
            scope_reason = (
                '已录入号段范围（%s ~ %s）里没有首字母 %s 的号段 —— '
                '历史号段不可查证，不能据此断定天津没有这个首字母；'
                '以下是形态预判，现在编不了'
                % (date_from or '?', date_to or '?', first or '不限'))
    limit = max(1, min(int(params.get('limit') or 5000), 20000))
    max_scan = 500000
    # 筛选：只看带特征的号 + 最低命中类别数（0 = 不限）
    only_good = params.get('only_good', True)
    only_good = bool(only_good) if not isinstance(only_good, str) else only_good not in ('0', 'false', 'False', '')
    min_hit = max(0, int(params.get('min_hit') or 0))
    sort_by = str(params.get('sort_by') or 'score')

    excluded = {'bid_block': 0, 'all_zero': 0, 'consecutive': 0, 'zero_head': 0, 'repeat_run': 0, 'other': 0}
    out_of_pool_shapes = []
    pool = []
    coverage = []
    seg_summary = []          # 每个官方号段各自一行小结（批量算多段时用）
    used_age = age_days          # 实际生效的投放天数（真实号段优先）
    used_release = None          # 真实号段的投放日期
    seen_plates = set()
    space = 0
    truncated = False
    templates = []
    skipped = []
    prefixes = expand_segment_range(segment)
    budget = max_scan
    seg_density = {}

    # 「首次投放当天即可自编」要跨号段判定，所以整批只查一次号段库
    first_info = first_release_map()

    if real_segments:
        # 真实号段模式：直接按 12123 公布的号段生成，规则由真实数据反推
        for seg in real_segments:
            if 'body_start' in seg:
                # 统一结构：来自 12123 官方号段数据（带真实投放日期）
                first = seg['first']
                raw = seg['body_start'] + ('-' + seg['body_end'] if seg.get('is_range') else '')
            else:
                # 旧结构：手动粘贴的号段
                first = seg['first']
                raw = seg['start'] + ('-' + seg['end'] if seg.get('range') else '')
            seg_prefixes = expand_segment_range(raw)
            space += len(seg_prefixes)
            seg_age = seg.get('age_days')
            if seg_age is None:
                seg_age = age_days
            used_age = seg_age
            used_release = seg.get('release_date')
            seg_items = []
            for prefix in seg_prefixes:
                tpl = first + segment_shape(prefix)
                plate = first + prefix
                if plate in seen_plates:
                    continue
                seen_plates.add(plate)
                ok, reason = check_plate_format(plate, tpl, rules, normalized_rules, position_chars)
                if not ok:
                    if '竞价发放' in reason:
                        excluded['bid_block'] += 1
                    elif '不能同时为 0' in reason:
                        excluded['all_zero'] += 1
                    elif REPEAT_RUN_MARK in reason:
                        excluded['repeat_run'] += 1
                    elif '连号' in reason:
                        excluded['consecutive'] += 1
                    elif '以 0 开头' in reason:
                        excluded['zero_head'] += 1
                    else:
                        excluded['other'] += 1
                    continue
                info = plate_score(plate, tpl)
                seg_items.append({'plate': plate, 'info': info, 'tpl': tpl})
            density = (len([x for x in seg_items if x['info']['hit'] > 0]) / len(seg_items)) if seg_items else 0
            seg_density[first + raw] = density
            # 高分号占比：衡量这个号段的竞争激烈程度。
            # 这里不能用「好号占比」—— 几乎每个号都命中一两个特征，好号占比恒在 80% 以上，
            # 拿它当竞争度会永远贴着 0，失去区分度。
            high_ratio = (len([x for x in seg_items if x['info']['score'] >= VALUE_HIGH_SCORE]) / len(seg_items)) if seg_items else 0
            if tpl not in templates:
                templates.append(tpl)
            # 号段内排名分位：同一个号段里，这个号比多少号强
            seg_sorted_scores = sorted(x['info']['score'] for x in seg_items)
            # 首次投放的号段自投放当天就开放自编，不用等 7 天
            first_release = is_first_release(seg, first_info)
            # 首次投放的号段投放当天就进自编池（门槛 0 天）；其余号段要满 open_days
            seg_open_days = 0 if first_release else open_days
            seg_in_pool = int(seg_age or 0) >= seg_open_days
            seg_pool_days = max(0, int(seg_age or 0) - seg_open_days)
            for item in seg_items:
                info = item['info']
                score = info['score']
                p_used = used_probability(score / 100.0, seg_age, density, seg_open_days)
                succ = success_probability(score, seg_age, density, 1, rules, normalized=normalized_rules,
                                           light=True, open_days=seg_open_days)
                value = expect_value(score, p_used, seg_pool_days, seg_in_pool, high_ratio,
                                     rank_percentile(seg_sorted_scores, score))
                pool.append({
                    'plate': item['plate'],
                    'segment': first + raw,
                    'release_date': seg.get('release_date'),
                    # 入池天数 = 已过天数 − 开放天数：号码真正进自编池后已经待了几天。
                    # 0 天 = 刚满开放天数、今天才开放自编（能编，只是还没人抢）
                    'pool_days': seg_pool_days,
                    # 是否已开放自编：没满开放天数的号现在根本编不了，期望价值必然是 0
                    'in_pool': seg_in_pool,
                    # 距开放自编还差几天：还没满开放天数时给出确切天数，界面上标成「不可选」
                    'days_to_open': max(0, seg_open_days - int(seg_age or 0)),
                    # 具体哪天开放自编：界面上给不可选的号显示「N 天后可选（日期）」
                    'open_date': open_date_of(seg.get('release_date'), seg_open_days),
                    # 期望价值：唯一的综合指标（0~100，越高越符合心理预期）
                    'value': value['value'],
                    'value_factors': value['factors'],
                    'value_note': value['note'],
                    'p_success': succ['p_success'],
                    'success_note': succ.get('note', ''),
                    'score': score,
                    'color': info['color'],
                    'rarity': info['rarity'],
                    'rarity_desc': info['rarity_desc'],
                    'hit': info['hit'],
                    'hit_tags': info['hit_tags'],
                    'main_struct': info.get('main_struct'),
                    'weak_tags': info['weak_tags'],
                    'combo': info['combo'],
                    'combo_name': info.get('combo_name'),
                    'breakdown': info['breakdown'],
                    'heat': round(score / 100.0, 4),
                    'tags': info['tags'],
                    'level': info['level'],
                    'p_used': round(p_used, 6),
                    'p_hit': round(1 - p_used, 6),
                    'density': round(density, 3),
                    'age_days': seg_age,
                    # 是否在天津已公示号段里（真实分支的号本来就是从号段展开的）
                    'in_official_pool': True,
                })
            # 该号段的小结：批量算多个号段时，每个号段各占一行
            seg_best = max(seg_items, key=lambda x: x['info']['score']) if seg_items else None
            seg_summary.append({
                'segment': first + raw,
                'release_date': seg.get('release_date'),
                'age_days': seg_age,
                'space': len(seg_prefixes),
                'valid_count': len(seg_items),
                'good_count': len([x for x in seg_items if x['info']['hit'] > 0]),
                'best_plate': seg_best['plate'] if seg_best else None,
                'best_score': seg_best['info']['score'] if seg_best else None,
            })
    else:
      # 预判模式：这里枚举的是「假设这个号段按此形态投放」的组合空间，
      # 其中只有一部分已经在天津号池里 —— 号池外的号现在编不出来。
      # 建一棵前缀字典树，逐号判断它在不在号池内，界面上如实区分。
      _cached = tj12123.load_pool_cached() or {}
      pool_tree = tj12123.build_prefix_tree(
          normalize_segment_rows(_cached.get('segments') or []))
      if out_of_pool_shapes:
          scope_reason = (
              '形态 %s 不在已录入的当前在投形态里 —— '
              '算出来的是形态预判，这些号现在编不了'
              % '、'.join(shape_label(s) for s in out_of_pool_shapes))
      # 每种组合格式的扫描配额：总预算平均分，保证每种格式都有结果
      quota = max(1, max_scan // max(1, len(patterns)))
      # 形态必须是 12123 当前在投的形态。
      # 换成官方没在投的形态（比如天津的「5位数字」），算出来的号在 12123 上不存在，
      # 而且逐位约束会因为形态对不上而失效 —— 整条链路就白算了。
      official = official_shapes()
      official_set = set(x['shape'] for x in official)
      for pattern in patterns:
        if official_set and pattern not in official_set:
          # 已录入号段范围里没有这种形态 —— 不整条链路拒算，
          # 改成「形态预判」：算出来的号现在编不了，但形态本身不违规。
          # （已录入范围之外的历史 / 未来形态无法查证，不能说它不存在）
          out_of_pool_shapes.append(pattern)
          continue
        tpl = (first or '@') + pattern
        for prefix in (prefixes or ['']):
          fixed = []
          free = []
          conflict = ''
          # 首字母位：指定则固定，不指定则任意字母
          if first:
              fixed.append((0, first))
          else:
              free.append(0)
          if prefix:
              if len(prefix) != len(pattern):
                  raise ValueError('号段应为 %d 位（首字母之后），当前 %d 位' % (len(pattern), len(prefix)))
              for idx, (ch, t) in enumerate(zip(prefix, pattern), 2):
                  if ch == '_':
                      free.append(idx - 1)
                  elif t == '@':
                      if ch not in PLATE_LETTERS:
                          conflict = '号段 %s：第%d位是字母位，%s 不合法（不含 I、O）' % (prefix, idx, ch)
                          break
                      fixed.append((idx - 1, ch))
                  elif t == '#':
                      if ch not in PLATE_DIGITS:
                          conflict = '号段 %s：第%d位是数字位，%s 不合法' % (prefix, idx, ch)
                          break
                      fixed.append((idx - 1, ch))
                  else:
                      if ch != t:
                          conflict = '号段 %s：第%d位固定为 %s' % (prefix, idx, t)
                          break
              if conflict:
                  skipped.append({'pattern': pattern, 'reason': conflict})
                  continue
          else:
              # 号段留空 = 整个空间
              for pos, t in enumerate(pattern, 1):
                  if t in ('#', '@'):
                      free.append(pos)
                  else:
                      fixed.append((pos, t))

          free_sets = []
          for pos in free:
              free_sets.append(PLATE_LETTERS if tpl[pos] == '@' else PLATE_DIGITS)
          pattern_space = 1
          for s in free_sets:
              pattern_space *= len(s)
          space += pattern_space
          # 扫描配额按组合格式平均分配：让每种格式都参与计算，
          # 而不是把空间大的格式整条跳过（###@# 恰恰是官方主推形态）。
          # 配额内取前 N 个，界面会如实告知覆盖率。
          scan_count = min(pattern_space, quota)
          if scan_count < pattern_space:
              truncated = True
          if tpl not in templates:
              templates.append(tpl)

          combos = itertools.product(*free_sets) if free_sets else [()]
          if scan_count < pattern_space:
              combos = itertools.islice(combos, scan_count)
          scanned_here = 0
          for combo in combos:
              scanned_here += 1
              chars = [''] * len(tpl)
              for pos, ch in fixed:
                  chars[pos] = ch
              for pos, ch in zip(free, combo):
                  chars[pos] = ch
              plate = ''.join(chars)
              if plate in seen_plates:
                  continue
              seen_plates.add(plate)
              ok, reason = check_plate_format(plate, tpl, rules, normalized_rules, position_chars)
              if not ok:
                  if '竞价发放' in reason:
                      excluded['bid_block'] += 1
                  elif '不能同时为 0' in reason:
                      excluded['all_zero'] += 1
                  elif REPEAT_RUN_MARK in reason:
                      excluded['repeat_run'] += 1
                  elif '连号' in reason:
                      excluded['consecutive'] += 1
                  elif '以 0 开头' in reason:
                      excluded['zero_head'] += 1
                  else:
                      excluded['other'] += 1
                  continue
              info = plate_score(plate, tpl)
              score = info['score']
              p_used = used_probability(score / 100.0, age_days, 0.5, open_days)
              # 两条链路统一字段：这里没有具体官方号段，密度取中性值 0.5
              succ = success_probability(score, age_days, 0.5, 1, rules, normalized=normalized_rules, light=True)
              value = expect_value(score, p_used, max(0, age_days - open_days),
                                   age_days >= open_days, 0.5, None)
              pool.append({
                  'plate': plate,
                  # 两条链路统一字段：自定义模式没有官方号段，用用户填的号段约束做标签
                  'segment': (first or '') + (segment or ''),
                  'release_date': None,
                  # 自定义号段没有真实投放日期，入池天数按估算的投放天数折算
                  'pool_days': max(0, age_days - open_days),
                  'in_pool': age_days >= open_days,
                  # 距开放自编还差几天
                  'days_to_open': max(0, open_days - age_days),
                  # 自定义号段没有真实投放日期，给不出确切开放日期
                  'open_date': None,
                  'age_days': age_days,
                  # 期望价值：唯一的综合指标（0~100，越高越符合心理预期）
                  'value': value['value'],
                  'value_factors': value['factors'],
                  'value_note': value['note'],
                  'p_success': succ['p_success'],
                  'success_note': succ.get('note', ''),
                  'score': score,
                  'color': info['color'],
                  'rarity': info['rarity'],
                  'rarity_desc': info['rarity_desc'],
                  'hit': info['hit'],
                  'hit_tags': info['hit_tags'],
                  'main_struct': info.get('main_struct'),
                  'weak_tags': info['weak_tags'],
                  'combo': info['combo'],
                  'combo_name': info.get('combo_name'),
                  'breakdown': info['breakdown'],
                  'heat': round(score / 100.0, 4),
                  'tags': info['tags'],
                  'level': info['level'],
                  'p_used': round(p_used, 6),
                  'p_hit': round(1 - p_used, 6),
                  # 是否已经在天津已公示号段里：False = 号池外，现在编不出来
                  'in_official_pool': tj12123.find_prefix_node(pool_tree, plate) is not None,
              })
          coverage.append({
              'pattern': pattern,
              'space': pattern_space,
              'scanned': scanned_here,
              'full': scanned_here >= pattern_space,
          })

    if not pool and skipped:
        raise ValueError('没有可计算的组合：' + '；'.join(
            '%s → %s' % (s['pattern'], s['reason']) for s in skipped))

    distribution = {}
    level_distribution = {}
    struct_distribution = {}
    band_distribution = {}
    for item in pool:
        for tag in item['tags']:
            distribution[tag] = distribution.get(tag, 0) + 1
        level_distribution[item['level']] = level_distribution.get(item['level'], 0) + 1
        # 按主结构统计：这才是「号码落在哪一梯」的直方图
        if item.get('main_struct'):
            struct_distribution[item['main_struct']] = struct_distribution.get(item['main_struct'], 0) + 1
        band_distribution[item['rarity']] = band_distribution.get(item['rarity'], 0) + 1
    good_count = len([i for i in pool if i['hit'] > 0])
    avg_score = round(sum(i['score'] for i in pool) / len(pool), 1) if pool else 0
    max_score = max([i['score'] for i in pool]) if pool else 0

    # 按好号标准筛选
    filtered = [i for i in pool if (not only_good or i['hit'] > 0) and i['hit'] >= min_hit]
    # 排序：分数 / 期望价值 / 被占用可能性
    #   score → 分数高→低；value → 期望价值高→低；used → 被占用可能性低→高（越不容易被抢越靠前）
    # 没开放自编的号一律沉底：它们现在根本编不了，占着「意向」提交顺序没有意义
    if sort_by in ('value', 'p_value'):
        filtered.sort(key=lambda x: (not x.get('in_pool', True), -x.get('value', 0), -x['score'], x['plate']))
    elif sort_by in ('used', 'p_used'):
        filtered.sort(key=lambda x: (not x.get('in_pool', True), x.get('p_used', 0), -x.get('value', 0), x['plate']))
    else:
        filtered.sort(key=lambda x: (not x.get('in_pool', True), -x['score'], -x['hit'], x['plate']))

    # 排序结果就是提交顺序：第 1 意向优先级最高，按最终名次补一次名次与成功率
    # 只重算最终会返回的那批：名次靠后的本来就不会被返回，重算纯属浪费
    # 注意：期望价值本身跟名次无关（它衡量的是「这个号值不值得抢」），所以这里不重算 value
    shown = filtered[:limit]
    for idx, item in enumerate(shown, 1):
        succ = success_probability(item['score'], item.get('age_days'), item.get('density', 0.5),
                                   idx, rules, normalized=normalized_rules)
        item['rank'] = idx
        item['p_success'] = succ['p_success']
        item['success_note'] = succ['note']
        item['success_factors'] = succ['factors']

    return {
        'template': templates[0] if len(templates) == 1 else '+'.join(templates),
        'templates': templates,
        'first': first,
        'patterns': patterns,
        'segment': segment,
        'prefix_count': len(prefixes),
        'whole_space': scope == 'hypothetical',
        # 枚举范围：official_pool=天津号池全量 / published_segment=某一段 / hypothetical=预判
        'scope': scope,
        'scope_label': {'official_pool': '号池空间',
                        'published_segment': '号段空间',
                        'hypothetical': '模板空间'}.get(scope, '号段空间'),
        'scope_note': scope_reason or {
            'official_pool': '天津号池里已公示的号段 —— 官方虚拟键盘只给号池内的字符',
            'published_segment': '号段库里的真实号段（带真实投放日期与入池天数）',
            'hypothetical': '预判：假设该号段按此形态投放后能编的组合，'
                            '未投放前官方虚拟键盘上打不出来',
        }.get(scope, ''),
        # 结果里有多少个号确实在天津已公示号段里（= 现在真能编）
        'pool_in_count': len([i for i in pool if i.get('in_official_pool', True)]),
        # 一次算多个号段时，投放日期各不相同，概览里不再给单一值
        'age_days': used_age if len(seg_summary) <= 1 else None,
        'release_date': used_release if len(seg_summary) <= 1 else None,
        'segments_summary': seg_summary,
        'space': space,
        'valid_count': len(pool),
        'good_count': good_count,
        'good_ratio': round(good_count / len(pool) * 100, 2) if pool else 0,
        'matched_count': len(filtered),
        'avg_score': avg_score,
        'max_score': max_score,
        'excluded': excluded,
        'truncated': truncated,
        'skipped': skipped,
        'seg_density': seg_density,
        'real_segments': bool(real_segments),
        'rules_used': rules or None,
        'distribution': distribution,
        'level_distribution': level_distribution,
        'struct_distribution': struct_distribution,
        'band_distribution': band_distribution,
        'score_meta': {
            'struct_base': car_NO.STRUCT_BASE,
            'struct_dim': car_NO.STRUCT_DIM,
            'rarities': RARITY_LEVELS,
            'tiers': RARITY_LEVELS,
            'tier_structs': {lv['name']: rarity_struct_hints(lv) for lv in RARITY_LEVELS},
            'feature_names': car_NO.FEATURE_ORDER,
            'value_weights': VALUE_WEIGHTS,
            'formula': '分数 = 主结构基准分 × 位置系数 × 数字位宽度系数 + 结构加成（每多命中一个独立维度 +2，封顶 6，并按主结构档位打折），总分封顶 100',
            'position_rule': '位置系数：整号即结构 1.00 / 落在尾部 0.97 / 落在开头 0.95（号段固定前缀，人人都有）/ 落在中段 0.92',
            'value_formula': '期望价值 = Σ(因子权重×因子分)，5 个因子：号码分数 40 / 被占用可能性 22 / 入池天数 16 / 号段竞争热度 12 / 号段内排名 10',
            # 分界文案直接由 RARITY_BANDS 生成，以后调档位这里不会再漂移
            'color_rule': '品质 = 分数落在哪一档（' + ' / '.join(
                '%s %s~%s' % (lv['name'], lv['min'], 100 if lv['max'] > 100 else lv['max'])
                for lv in RARITY_LEVELS) + '）',
        },
        'coverage': coverage,
        'plates': shown,
        'returned': min(len(filtered), limit),
    }


def simulate_pick(params):
    """模拟 12123 自编选号的逐条验证过程"""
    tpl = normalize_template(params.get('template'))
    age_days = int(params.get('age_days') or 12)
    raw_candidates = params.get('candidates') or []
    if isinstance(raw_candidates, str):
        raw_candidates = [x for x in re.split(r'[\s,，、;；]+', raw_candidates) if x]
    candidates = [str(x).strip().upper() for x in raw_candidates if str(x).strip()]
    if not candidates:
        raise ValueError('请至少填写一个候选号码')
    if len(candidates) > PICK_MAX_CHOICES:
        raise ValueError('自编最多 %d 个号码，当前填了 %d 个' % (PICK_MAX_CHOICES, len(candidates)))

    seen = set()
    items = []
    hit_index = None
    for idx, plate in enumerate(candidates):
        group = idx // PICK_GROUP_SIZE + 1
        order = idx % PICK_GROUP_SIZE + 1
        ok, reason = check_plate_format(plate, tpl)
        info = plate_score(plate, tpl)
        item = {
            'index': idx + 1,
            'group': group,
            'order': order,
            'plate': plate,
            'score': info['score'],
            'color': info['color'],
            'rarity': info['rarity'],
            'rarity_desc': info['rarity_desc'],
            'hit': info['hit'],
            'hit_tags': info['hit_tags'],
            'main_struct': info.get('main_struct'),
            'weak_tags': info['weak_tags'],
            'combo': info['combo'],
            'tags': info['tags'],
            'level': info['level'],
            'status': '',
            'reason': ''
        }
        if not ok:
            item['status'] = 'invalid'
            item['reason'] = reason
        elif plate in seen:
            item['status'] = 'duplicate'
            item['reason'] = '与前面的意向号重复'
        else:
            seen.add(plate)
            p_used = used_probability(info['score'] / 100.0, age_days)
            item['p_used'] = round(p_used, 4)
            if random.random() < p_used:
                item['status'] = 'taken'
                item['reason'] = '已被其他申请人选走（模拟概率 %.0f%%）' % (p_used * 100)
            else:
                item['status'] = 'hit'
                item['reason'] = '可用，系统按意向顺序验证到此处即自动锁定'
                if hit_index is None:
                    hit_index = idx
        items.append(item)
        if hit_index is not None:
            # 真实规则：第一个可用即自动确认选号，后续意向不再验证
            for rest in candidates[idx + 1:]:
                items.append({
                    'index': len(items) + 1,
                    'group': len(items) // PICK_GROUP_SIZE + 1,
                    'order': len(items) % PICK_GROUP_SIZE + 1,
                    'plate': rest,
                    'score': 0,
                    'color': RARITY_LEVELS[0]['color'],
                    'rarity': RARITY_LEVELS[0]['name'],
                    'rarity_desc': RARITY_LEVELS[0]['desc'],
                    'hit': 0,
                    'hit_tags': [],
                    'main_struct': None,
                    'tags': [],
                    'status': 'skipped',
                    'reason': '选号已锁定，未继续验证'
                })
            break

    random_pool = []
    if params.get('random_pool', True):
        sets = template_char_sets(tpl)
        for batch in range(PICK_RANDOM_BATCHES):
            plates = []
            for _ in range(PICK_RANDOM_PER_BATCH):
                for _try in range(30):
                    candidate = ''.join(random.choice(s) for s in sets)
                    ok, _reason = check_plate_format(candidate, tpl)
                    if ok and candidate not in plates:
                        break
                info = plate_score(candidate, tpl)
                plates.append({
                    'plate': candidate,
                    'score': info['score'],
                    'color': info['color'],
                    'rarity': info['rarity'],
                    'rarity_desc': info['rarity_desc'],
                    'hit': info['hit'],
                    'hit_tags': info['hit_tags'],
                    'main_struct': info.get('main_struct'),
                    'tags': info['tags'],
                    'level': info['level'],
                    'hot': info['hit'] >= 2
                })
            random_pool.append(plates)

    notes = []
    if age_days < 7:
        notes.append('号段投放仅 %d 天，尚未满 7 天，不能进入自编池' % age_days)
    elif age_days > 30:
        notes.append('号段投放已 %d 天，好号大概率被提前选走，建议换更新的号段' % age_days)
    else:
        notes.append('号段投放 %d 天，处于经验上的 10-15 天黄金窗口' % age_days)
    notes.append('自编按意向顺序逐条验证，第一个可用即锁定，因此意向顺序 = 优先级')

    return {
        'template': tpl,
        'age_days': age_days,
        'items': items,
        'hit': hit_index is not None,
        'hit_plate': candidates[hit_index] if hit_index is not None else None,
        'checked': len([i for i in items if i['status'] != 'skipped']),
        'remaining': max(0, PICK_MAX_CHOICES - len([i for i in items if i['status'] != 'skipped'])),
        'random_pool': random_pool,
        'notes': notes
    }


def enum_pick_plates(params):
    """按号段模板枚举号段内的好号（保留兼容，已合并到 build_pick_pool：号段留空 = 整个模板空间）"""
    return build_pick_pool({
        'first': params.get('first', 'A'),
        'patterns': [params.get('pattern') or '##@##'],
        'segment': '',
        'limit': params.get('limit', 100),
        'only_good': True,
        'sort_by': 'score',
    })


def tj12123_status(force=False):
    """12123 数据接入状态：规则来源、本地号段库、官方规则原文。"""
    bundle = get_rules_bundle(force=force)
    raw = tj12123.load_pool_cache_raw()
    segments = raw.get('segments') or []
    official = tj12123.fetch_official_rules(force=False)
    dates = sorted([s.get('release_date') for s in segments if s.get('release_date')])
    return {
        'rules': bundle,
        'official_text': official.get('rule_text'),
        'official_url': official.get('source_url'),
        'pool': {
            'cached': bool(segments),
            'count': len(segments),
            'source': raw.get('source'),
            'fetched_at': raw.get('fetched_at'),
            'latest_date': raw.get('watermark') or tj12123.pool_watermark(segments),
            'date_from': dates[0] if dates else None,
            'date_to': dates[-1] if dates else None,
            'span_days': (datetime.strptime(dates[-1], '%Y-%m-%d')
                          - datetime.strptime(dates[0], '%Y-%m-%d')).days if len(dates) > 1 else 0,
            'url': 'https://tj.122.gov.cn/#/vehxhhdpub',
        },
        'ocr_engines': tj12123.ocr_engines(),
        'session': tj12123.session_status(),
    }


# ---------------------------------------------------------------- HTTP 层


class Handler(BaseHTTPRequestHandler):
    server_version = 'CarNo/1.0'

    def log_message(self, fmt, *args):
        print('[http] %s - %s' % (self.address_string(), fmt % args))

    # -------- 基础工具 --------

    def _send_json(self, payload, status=200):
        body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path, content_type):
        try:
            with open(path, 'rb') as f:
                body = f.read()
        except OSError:
            self._send_json({'code': 1, 'msg': '文件不存在: %s' % path}, status=404)
            return
        self.send_response(200)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get('Content-Length') or 0)
        if not length:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode('utf-8'))
        except Exception as exc:
            raise ValueError('请求体不是合法 JSON: %s' % exc)

    # -------- 路由 --------

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ('/', '/index.html'):
            self._send_file(os.path.join(STATIC_DIR, 'index.html'), 'text/html; charset=utf-8')
            return
        if path.startswith('/static/'):
            # 静态资源（图表库等）：限定在 static 目录内，防目录穿越
            rel = path[len('/static/'):]
            target = os.path.normpath(os.path.join(STATIC_DIR, rel))
            if not target.startswith(STATIC_DIR + os.sep):
                self._send_json({'code': 1, 'msg': '非法路径'}, status=403)
                return
            ctype = {
                '.js': 'application/javascript; charset=utf-8',
                '.css': 'text/css; charset=utf-8',
                '.json': 'application/json; charset=utf-8',
                '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
                '.svg': 'image/svg+xml', '.ico': 'image/x-icon',
                '.woff': 'font/woff', '.woff2': 'font/woff2',
            }.get(os.path.splitext(target)[1].lower(), 'application/octet-stream')
            self._send_file(target, ctype)
            return
        if path == '/api/health':
            self._send_json({'code': 0, 'data': {'status': 'ok', 'time': time.strftime('%Y-%m-%d %H:%M:%S')}})
            return
        if path == '/api/months':
            index = get_month_index('force=1' in self.path)
            self._send_json({'code': 0, 'data': index})
            return
        if path == '/api/tj12123/status':
            self._send_json({'code': 0, 'data': tj12123_status()})
            return
        if path == '/api/tj12123/session':
            # 官方会话状态（脱敏，不回传 Cookie 原文）
            self._send_json({'code': 0, 'data': tj12123.session_status()})
            return
        self._send_json({'code': 1, 'msg': '接口不存在: %s' % path}, status=404)

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            params = self._read_json()
        except ValueError as exc:
            self._send_json({'code': 1, 'msg': str(exc)}, status=400)
            return

        try:
            if path == '/api/analyse':
                months = params.get('months')
                if months:
                    payload = fetch_analyse_by_months(months, force=bool(params.get('force', False)))
                else:
                    start = int(params.get('start', 1))
                    end = int(params.get('end', 5))
                    if start < 1 or end < start:
                        raise ValueError('页码范围不合法，结束页码需大于等于起始页码')
                    force = bool(params.get('force', False))
                    payload = fetch_analyse(start, end, force=force)
                self._send_json({'code': 0, 'data': payload})
                return

            if path == '/api/plates':
                payload = build_plate_stats(params)
                self._send_json({'code': 0, 'data': payload})
                return

            if path == '/api/pick/simulate':
                self._send_json({'code': 0, 'data': simulate_pick(params)})
                return

            if path == '/api/pick/enum':
                self._send_json({'code': 0, 'data': enum_pick_plates(params)})
                return

            if path == '/api/pick/formats':
                self._send_json({'code': 0, 'data': official_formats()})
                return

            if path == '/api/pick/next-chars':
                self._send_json({'code': 0, 'data': pick_next_chars(params)})
                return

            if path == '/api/pick/pool':
                self._send_json({'code': 0, 'data': build_pick_pool(params)})
                return

            if path == '/api/segments/import':
                self._send_json({'code': 0, 'data': import_segments(params)})
                return

            if path == '/api/tj12123/status':
                self._send_json({'code': 0, 'data': tj12123_status()})
                return

            if path == '/api/tj12123/rules':
                self._send_json({'code': 0, 'data': tj12123_status(
                    force=bool(params.get('force', False)))})
                return

            if path == '/api/tj12123/ocr':
                # 图片 OCR 录入：识别官方页面截图 → 解析成号段行（不落库，先给前端预览）
                image = tj12123.decode_image_data_url(params.get('image'))
                self._send_json({'code': 0, 'data': tj12123.recognize_image(image)})
                return

            if path == '/api/tj12123/pool/parse':
                # 录入预览：解析文本（手动粘贴或 OCR 识别结果），不写库
                rows = tj12123.parse_pool_text(params.get('text') or '')
                self._send_json({'code': 0, 'data': {'segments': rows, 'count': len(rows)}})
                return

            if path == '/api/tj12123/pool/import':
                # 录入写入：粘贴文本或 OCR 识别结果，写入本地号段库（与已有缓存合并去重）
                payload = params.get('text')
                if not payload:
                    payload = json.dumps(params, ensure_ascii=False)
                segments = tj12123.import_pool(payload)
                self._send_json({'code': 0, 'data': {
                    'segments': segments,
                    'count': len(segments),
                    'source': 'manual',
                }})
                return

            if path == '/api/tj12123/pool/update':
                # 维护：修改号段库里的一条（号段文本 / 投放时间 / 号牌种类）
                updated = tj12123.update_pool_segment(
                    params.get('segment'),
                    release_date=params.get('release_date'),
                    new_segment=params.get('new_segment'),
                    new_release_date=params.get('new_release_date'),
                    plate_type=params.get('plate_type'))
                self._send_json({'code': 0, 'data': {'segment': updated}})
                return

            if path == '/api/tj12123/pool/delete':
                # 管理维护：剔除单条号段（官方误投 / 本地脏数据）
                seg = (params.get('segment') or '').strip()
                if not seg:
                    raise ValueError('缺少 segment 参数')
                self._send_json({'code': 0, 'data': tj12123.delete_pool_segment(seg)})
                return

            if path == '/api/tj12123/segments':
                self._send_json({'code': 0, 'data': import_segments(params)})
                return

            if path == '/api/tj12123/session':
                # 保存 / 清除用户授权的官方会话（Cookie + UA），只落在本机
                if params.get('clear'):
                    self._send_json({'code': 0, 'data': tj12123.clear_session()})
                    return
                self._send_json({'code': 0, 'data': tj12123.save_session(
                    params.get('cookie'), params.get('ua'))})
                return

            if path == '/api/tj12123/pool':
                # 增量 / 回补：用已授权的官方会话拉号段并写进本地缓存
                payload = tj12123.fetch_official_list(
                    days=int(params.get('days') or 365),
                    full=bool(params.get('full', False)),
                    hpzl=(params.get('hpzl') or None))
                self._send_json({'code': 0, 'data': payload})
                return

            self._send_json({'code': 1, 'msg': '接口不存在: %s' % path}, status=404)
        except ValueError as exc:
            self._send_json({'code': 1, 'msg': str(exc)}, status=400)
        except Exception as exc:
            traceback.print_exc()
            self._send_json({'code': 1, 'msg': '服务端异常: %s' % exc}, status=500)


def main():
    parser = argparse.ArgumentParser(description='车牌数据可视化服务')
    parser.add_argument('--host', default='127.0.0.1', help='监听地址，默认 127.0.0.1')
    parser.add_argument('--port', type=int, default=8000, help='监听端口，默认 8000')
    args = parser.parse_args()

    # 启动初始化检测：号段缓存缺失或为空时，自动从 data 源文件加载（双向绑定见 tj12123）
    boot = tj12123.ensure_pool_initialized()
    print('号段库初始化检测: 缓存 %d 条, 源文件 %s（%s ~ %s）' % (
        boot['cache_count'], boot.get('data_file') or '无',
        boot.get('date_from') or '-', boot.get('date_to') or '-'))

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    print('车牌数据可视化服务已启动: http://%s:%s' % (args.host, args.port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print('\n服务已停止')
    finally:
        server.server_close()


if __name__ == '__main__':
    main()
