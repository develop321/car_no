#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
天津 12123 号段数据层
====================

这个模块只做两件事：把官方公布的号段数据「录进来」，以及从录进来的真实号段反推规则。

1. 录入层  parse_pool_text() / import_pool()
   号段数据由人工录入，两种来源：
     - 手动粘贴：官方页面表格文本（每行一条）或官方接口返回的 JSON
     - 图片 OCR：recognize_image() 识别官方页面截图，识别结果同样走 parse_pool_text 解析
   录入的号段落到本地缓存，重复录入按「号段 + 投放日期」合并去重。

2. 实证规则层  infer_rules_from_segments()
   官方没有逐位写死的规则（例如「每一位能用哪些字母」「相邻数字能不能连号」），用真实
   投放出来的号段反推：统计每个位置上真实出现过的字符、真实出现过的组合，得到逐位规则
   与组合约束。

另有官方规则层 fetch_official_rules()：抓一次官方页面的投放规则原文（静态模板，带缓存），
解析成结构化规则（投放满几天进自编池等）。

3. 官方会话与回补层  save_session() / fetch_official_list()
   官方号池接口 getTfhdList 带滑块校验，程序不识别验证码、也不绕过滑块：
   由用户本人在官方页完成滑块验证后，把浏览器里的 Cookie 授权给本工具，
   工具用这份「已验证的会话」按日期区间拉号段并写进本地缓存，
   下次跑增量只从缓存水位线往后拉，不重复抓历史。
   请求串行、间隔 1.2 秒，单次运行有请求数硬上限。
   人工录入（粘贴 / OCR）与这条通道并存，互不影响。
"""
import base64
import io
import json
import os
import random
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timedelta

import requests

# ---------------------------------------------------------------- 站点常量

BASE_URL = 'https://tj.122.gov.cn'
STATIC_URL = 'https://static.122.gov.cn/V1.34.4/static'

# 号池公布页面（人工录入的数据来源：打开它 → 复制表格文字或截图）
POOL_VIEW_HTML = STATIC_URL + '/indexView/vehxhhdpub.html'
# 官方前端模板库：号池表格的字段名与「投放规则」原文都在里面
TPLS_JS = STATIC_URL + '/js/tpls.js'
# 号池表格模板名（对应官方表格：牌证发放机关/行政区划/号牌种类/投放号段/投放时间）
POOL_TPL_NAME = 'usrVehxhHd'
# 官方表格字段契约（从官方模板里读出来的列名 → 接口字段名）
POOL_FIELDS = {
    'dept': 'bmmc',         # 牌证发放机关
    'district': 'xzqh',     # 行政区划
    'plate_type': 'hpzlStr',  # 号牌种类
    'segment': 'subhd',     # 投放号段
    'release_date': 'tfrq',  # 投放时间
}

# 统一的 UA：说明这是个普通浏览器访问，别伪装成别的客户端
UA = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')

# 请求间隔（秒）：官方是政务站点，串行 + 限速，不给人家添麻烦
REQUEST_INTERVAL = 1.2
HTTP_TIMEOUT = 25

# 缓存
CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.cache')
POOL_CACHE_FILE = os.path.join(CACHE_DIR, 'tj12123_pool.json')
RULES_CACHE_FILE = os.path.join(CACHE_DIR, 'tj12123_rules.json')
RULES_CACHE_TTL = 7 * 24 * 3600  # 规则文案变化很慢，缓存一周

# 号段库源文件：data/tj12123_pool_*.txt 是号段库的持久镜像（留档 + 冷启动恢复）。
# 与 .cache/tj12123_pool.json 双向绑定：缓存写入时回写源文件，源文件手工编辑后重建缓存；
# 本机缓存不进仓库（.gitignore 已忽略 .cache/）。
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data')
DATA_SOURCE_PREFIX = 'tj12123_pool_'

# 号段文本解析：形如「津D700H0-709H9」「D88L55」，日期形如 2026-11-05 / 2026年11月5日
SEGMENT_TOKEN_RE = re.compile(r'([A-Z])(\d[A-Z0-9]{4})(?:\s*[-~]\s*(\d[A-Z0-9]{4}))?')
# 官方号池公布的真实写法：「津D850K0 ~ D859K9」（第二个端点会省略首字母）
SEGMENT_RANGE_RE = re.compile(r'([A-Z])?\s*(\d[A-Z0-9]{4})\s*[-~]\s*([A-Z])?\s*(\d[A-Z0-9]{4})')
DATE_RE = re.compile(r'(\d{4})[-年](\d{1,2})[-月](\d{1,2})日?')

# 官方默认：字母位不含 I、O（与数字 1、0 混淆）
DEFAULT_LETTERS = 'ABCDEFGHJKLMNPQRSTUVWXYZ'
DEFAULT_DIGITS = '0123456789'
# 竞价发放占用：后三位含 33/66/88/99 的号归竞价，普通自编选不到
DEFAULT_BID_BLOCK_TAILS = ('33', '66', '88', '99')


# ---------------------------------------------------------------- 底层 HTTP


class _Client:
    """带限速与重试的 HTTP 客户端（会话复用 + 串行 + 间隔）"""

    def __init__(self, interval=REQUEST_INTERVAL):
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': UA,
            'Accept-Language': 'zh-CN,zh;q=0.9',
        })
        self.interval = interval
        self._last_request = 0.0

    def _wait(self):
        """保证两次请求之间有间隔，避免把官方站点当靶子打"""
        elapsed = time.time() - self._last_request
        if elapsed < self.interval:
            time.sleep(self.interval - elapsed)
        self._last_request = time.time()

    def get(self, url, **kw):
        self._wait()
        resp = self.session.get(url, timeout=HTTP_TIMEOUT, **kw)
        resp.raise_for_status()
        return resp

    def get_text(self, url, **kw):
        return self.get(url, **kw).content.decode('utf-8', 'replace')

_client = _Client()


# ---------------------------------------------------------------- 号段工具


def expand_segment_range(text):
    """把号段写法展开成可枚举的号牌主体列表。

    支持三种写法：
      - '88___'        单个带通配的前缀 → ['88___']
      - '700H0-709H9'  号段区间 → 逐位展开成 ['700H0', '700H1', ...]
      - ''             不指定 → []

    区间按「逐位比较」展开：数字位按数值区间、字母位按字母序，其余情况报错。
    12123 号池公布里的「投放号段」就是这种区间写法，例如 津D700H0-709H9
    表示 5 位主体中第 3 位 0~9、第 5 位 0~9，共 100 个可用号。
    """
    s = str(text or '').strip().upper()
    if not s:
        return []
    if '-' not in s:
        return [s]
    start_s, end_s = [x.strip() for x in s.split('-', 1)]
    if len(start_s) != len(end_s):
        raise ValueError('号段区间两端位数不一致（%d 位 vs %d 位）' % (len(start_s), len(end_s)))
    ranges = []
    for pos, (a, b) in enumerate(zip(start_s, end_s), 1):
        if a == b:
            ranges.append([a])
        elif a.isdigit() and b.isdigit():
            lo, hi = int(a), int(b)
            if lo > hi:
                raise ValueError('号段区间第 %d 位起始 %s 大于结束 %s' % (pos, a, b))
            ranges.append([str(x) for x in range(lo, hi + 1)])
        elif a.isalpha() and b.isalpha():
            lo, hi = ord(a), ord(b)
            if lo > hi:
                raise ValueError('号段区间第 %d 位起始 %s 大于结束 %s' % (pos, a, b))
            ranges.append([chr(x) for x in range(lo, hi + 1)])
        else:
            raise ValueError('号段区间 %s-%s 的第 %d 位无法比较' % (start_s, end_s, pos))
    prefixes = ['']
    for options in ranges:
        prefixes = [p + c for p in prefixes for c in options]
    return prefixes


def segment_shape(prefix):
    """由号段主体推断形态：数字位→#，字母位→@"""
    return ''.join('#' if ch.isdigit() else '@' for ch in prefix)


def normalize_date(text):
    """把各种日期写法归一成 'YYYY-MM-DD'"""
    m = DATE_RE.search(str(text or ''))
    if not m:
        return None
    return '%04d-%02d-%02d' % (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def days_between(date_str, today=None):
    """算两个日期相差多少天（未来日期返回负数）"""
    if not date_str:
        return None
    try:
        d1 = datetime.strptime(date_str, '%Y-%m-%d')
        today = today or datetime.now()
        d2 = datetime.strptime(today.strftime('%Y-%m-%d'), '%Y-%m-%d')
        return (d2 - d1).days
    except ValueError:
        return None


# ---------------------------------------------------------------- 官方规则层


def fetch_official_rules(force=False):
    """抓取并解析官方规则原文，返回结构化规则。

    来源：12123 官方前端模板库里的号池表格模板（官方自己写的投放规则说明）。
    解析出两条最关键的规则：
      - self_compile_open_days：投放多少天后进入自编池（官方写的是 7 日）
      - first_segment_open_immediately：每种号牌种类「首次投放」的号段从投放当天即可自编
    """
    cached = _read_cache(RULES_CACHE_FILE, RULES_CACHE_TTL)
    if cached and not force:
        return cached

    # 规则原文在官方模板 tpls.js 的号池表格模板里（静态 HTML 只有页面骨架）
    tpls = _client.get_text(TPLS_JS)
    start = tpls.find('"%s"' % POOL_TPL_NAME)
    text = ''
    if start >= 0:
        well = re.search(r'<div class="well">(.*?)</div>', tpls[start:start + 4000], re.S)
        if well:
            text = re.sub(r'<[^>]+>', '', well.group(1))
            text = re.sub(r'\s+', ' ', text).strip()

    open_days = 7
    m = re.search(r'(\d+)\s*日内?只提供随机选号', text)
    if m:
        open_days = int(m.group(1))
    first_immediate = ('首次投放的号段' in text and '自投放时间起，提供自编选号' in text)

    rules = {
        'source': 'official-page',
        'source_url': TPLS_JS,
        'rule_text': text,
        'self_compile_open_days': open_days,
        'first_segment_open_immediately': bool(first_immediate),
        'pool_fields': POOL_FIELDS,
        'fetched_at': time.strftime('%Y-%m-%d %H:%M:%S'),
    }
    _write_cache(RULES_CACHE_FILE, rules)
    return rules


# ---------------------------------------------------------------- 官方号段层


def parse_pool_payload(payload):
    """解析官方 getTfhdList 返回的 JSON。

    官方返回结构（由前端模板反推）：
        data.list.content[] → {bmmc, xzqh, hpzlStr, subhd, tfrq}
            bmmc     牌证发放机关
            xzqh     行政区划
            hpzlStr  号牌种类（小型汽车 / 小型新能源汽车 ...）
            subhd    投放号段（如 700H0-709H9）
            tfrq     投放时间（如 2026-11-05）
    """
    data = payload.get('data') if isinstance(payload, dict) else None
    if not data:
        return []
    rows = []
    content = (data.get('list') or {}).get('content') or []
    for row in content:
        segment = str(row.get('subhd') or '').strip()
        if not segment:
            continue
        rows.append({
            'dept': row.get('bmmc') or '',
            'district': row.get('xzqh') or '',
            'plate_type': row.get('hpzlStr') or '',
            'segment': segment,
            'release_date': normalize_date(row.get('tfrq')),
            'raw': row,
        })
    return rows


# 号牌种类取值（按长度降序匹配，避免「小型汽车」被「汽车」抢先命中）
PLATE_TYPE_KEYWORDS = ('小型新能源汽车', '大型新能源汽车', '小型汽车', '大型汽车',
                       '新能源汽车', '汽车')


def parse_pool_text(text):
    """从粘贴的文本里解析号段（兼容多种来源）。

    1) 官方接口返回的 JSON（整个响应体）
    2) 浏览器采集脚本回传的 {"rows": [官方原始行...]}
    3) 已经归一化的 {"segments": [...]}
    4) 官方页面上复制的一行文本：「车管所市所 小型汽车 津D850K0 ~ D859K9 2026-11-24 11:38」
    5) 纯号段行：「津D850K0 ~ D859K9」逐行，可带日期
    """
    raw = str(text or '').strip()
    if not raw:
        return []

    # 1~3) JSON
    if raw[0] in '{[':
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            if 'data' in obj:
                return parse_pool_payload(obj)
            if isinstance(obj.get('rows'), list):
                # 采集脚本回传的官方原始行
                return parse_pool_payload({'data': {'list': {'content': obj['rows']}}})
            if isinstance(obj.get('segments'), list):
                out = []
                for item in obj['segments']:
                    if not isinstance(item, dict):
                        continue
                    seg = str(item.get('segment') or item.get('subhd') or '').strip()
                    if not seg:
                        continue
                    out.append({
                        'dept': item.get('dept') or '',
                        'district': item.get('district') or '',
                        'plate_type': item.get('plate_type') or '',
                        'segment': seg,
                        'release_date': item.get('release_date') or normalize_date(item.get('date')),
                    })
                return out

    # 4)/5) 逐行文本
    segments = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        date = normalize_date(line)
        # 号牌种类：OCR 会在汉字之间插空格，这里先去掉全部空白再按词表匹配
        flat = re.sub(r'\s+', '', line)
        plate_type = ''
        for keyword in PLATE_TYPE_KEYWORDS:
            if keyword in flat:
                plate_type = keyword
                break

        # 官方写法「津D850K0 ~ D859K9」：区间两端，第二个端点会省略首字母
        ranged = SEGMENT_RANGE_RE.search(line)
        if ranged:
            first = ranged.group(1) or ''
            start = ranged.group(2)
            end = ranged.group(4)
            segments.append({
                'dept': '',
                'district': '',
                'plate_type': plate_type,
                'segment': '%s%s-%s' % (first, start, end),
                'label': line,
                'release_date': date,
            })
            continue

        # 单个号段「津D88L55」
        single = SEGMENT_TOKEN_RE.search(line)
        if not single:
            continue
        first = single.group(1)
        body = single.group(2)
        end = single.group(3)
        segment = '%s%s-%s' % (first, body, end) if end else '%s%s' % (first, body)
        segments.append({
            'dept': '',
            'district': '',
            'plate_type': plate_type,
            'segment': segment,
            'label': line,
            'release_date': date,
        })
    return segments


def import_pool(text, source='manual', merge=True):
    """把人工录入（粘贴文本或图片 OCR）的号段写入本地号段库。

    text 支持：官方接口 JSON、官方页面表格文本（每行一条）、纯号段行。
    merge=True 时与已有缓存合并（同一条「号段 + 投放日期」只留一条），
    并保留原有缓存的来源标记。
    """
    segments = parse_pool_text(text)
    if not segments:
        raise ValueError('没解析出号段：支持官方接口 JSON，或形如「津D850K0 ~ D859K9 2026-11-24」的文本')
    for seg in segments:
        seg.setdefault('source', source)
    old_source = None
    if merge:
        cache = load_pool_cache_raw()
        merged = merge_segments(cache.get('segments') or [], segments)
        old_source = cache.get('source')
    else:
        merged = segments
    payload = save_pool_cache(merged, source=old_source or source)
    # 返回排序后的结果（新号段在最前），和缓存文件保持一致
    return sorted(payload['segments'],
                  key=lambda s: (s.get('release_date') or '', s.get('segment') or ''),
                  reverse=True)


# ---------------------------------------------------------------- 缓存与增量


def load_pool_cache_raw():
    """读取号段缓存原始内容（忽略 TTL，增量更新要靠它算水位线）"""
    try:
        with open(POOL_CACHE_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception:
        return {'segments': [], 'fetched_at': None, 'source': None}
    payload = data.get('data') or {}
    payload.setdefault('segments', [])
    payload['ts'] = data.get('ts', 0)
    return payload


def find_data_source():
    """发现号段库源文件：data/tj12123_pool_*.txt 按文件名倒序取最新。

    文件名带日期（tj12123_pool_20261124.txt），换新快照时改文件名即可切换绑定。
    """
    try:
        names = sorted((n for n in os.listdir(DATA_DIR)
                        if n.startswith(DATA_SOURCE_PREFIX) and n.endswith('.txt')),
                       reverse=True)
    except OSError:
        return None
    return os.path.join(DATA_DIR, names[0]) if names else None


def export_pool_text(segments):
    """把号段库导出成官方公布列表同格式的文本（每行一条，Tab 分列）。

    行格式与人工留档一致：「车管所市所\t小型汽车\tD850K0 ~ 859K9\t2026-11-24」；
    区间写法把归一时的 '-' 还原成 ' ~ '，单号保持原样。导出的文本再走
    parse_pool_text 能逐字还原 —— 双向绑定必须真正可逆，否则对不齐。
    """
    lines = []
    for seg in segments:
        seg_text = str(seg.get('segment') or '').strip().upper()
        if not seg_text:
            continue
        lines.append('\t'.join([
            str(seg.get('dept') or ''),
            str(seg.get('plate_type') or ''),
            seg_text.replace('-', ' ~ '),
            str(seg.get('release_date') or ''),
        ]))
    return '\n'.join(lines) + ('\n' if lines else '')


def sync_data_file(segments, path=None):
    """把号段库当前内容写回 data 源文件（原子替换），返回源文件路径。

    没有源文件时按命名规范新建一个 —— 双向绑定下源文件是号段库的持久镜像，
    删掉 .cache 也能从它完整恢复。
    """
    path = path or find_data_source() or os.path.join(
        DATA_DIR, DATA_SOURCE_PREFIX + time.strftime('%Y%m%d') + '.txt')
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(export_pool_text(segments))
    os.replace(tmp, path)
    return path


def save_pool_cache(segments, source='manual', sync_data=True, data_sync=None):
    """写号段缓存（原子替换），并与 data 源文件保持双向绑定。

    sync_data=True（默认）：写缓存的同时把号段库回写成源文件 ——
    界面上的新增/修改/剔除最终都会走到这里，源文件永远不落后于缓存。
    data_sync=(文件名, mtime)：从源文件加载缓存的场景用（源文件本身就是
    最新内容，只记录同步水位、不回写），取值见 _rebind_data_source。
    """
    segments = sorted(segments, key=lambda s: (s.get('release_date') or '', s.get('segment') or ''),
                      reverse=True)
    if sync_data:
        path = sync_data_file(segments)
        data_sync = (os.path.basename(path), os.path.getmtime(path))
    payload = {
        'fetched_at': time.strftime('%Y-%m-%d %H:%M:%S'),
        'source': source,
        'segments': segments,
        'watermark': pool_watermark(segments),
        'count': len(segments),
        'date_from': min([s.get('release_date') for s in segments if s.get('release_date')] or ['']),
        'date_to': pool_watermark(segments),
        'data_file': (data_sync or (None,))[0],
        'data_mtime': (data_sync or (None, None))[1],
    }
    _write_cache(POOL_CACHE_FILE, payload)
    return payload


def delete_pool_segment(segment):
    """从缓存里删掉一条号段（管理维护用，例如官方误投的数据要剔除）。

    删完重算水位线，缓存文件的条数、覆盖区间会同步更新。
    """
    raw = load_pool_cache_raw()
    segments = raw.get('segments') or []
    key = (segment or '').strip()
    keep = [s for s in segments if (s.get('segment') or '').strip() != key]
    removed = len(segments) - len(keep)
    if removed:
        save_pool_cache(keep, source=raw.get('source') or 'official-import')
    return {'removed': removed, 'total': len(keep), 'segment': key}


def pool_watermark(segments):
    """水位线：已缓存号段里最新的投放日期（增量更新的起点）"""
    dates = [s.get('release_date') for s in segments or [] if s.get('release_date')]
    return max(dates) if dates else None


def update_pool_segment(old_segment, release_date=None, new_segment=None,
                        new_release_date=None, plate_type=None, dept=None):
    """修改号段库里的一条记录（按「号段 + 投放日期」定位）。"""
    raw = load_pool_cache_raw()
    segments = raw.get('segments') or []
    key = (old_segment or '').strip()
    target = None
    for seg in segments:
        if (seg.get('segment') or '').strip() != key:
            continue
        if release_date and (seg.get('release_date') or '') != release_date:
            continue
        target = seg
        break
    if target is None:
        raise ValueError('号段库里没有 %s' % key)
    updated = dict(target)
    if new_segment:
        updated['segment'] = new_segment.strip().upper()
    if new_release_date:
        updated['release_date'] = new_release_date.strip()
    if plate_type is not None:
        updated['plate_type'] = plate_type.strip()
    if dept is not None:
        updated['dept'] = dept.strip()
    rest = [s for s in segments if s is not target]
    merged = merge_segments(rest, [updated])
    save_pool_cache(merged, source=raw.get('source') or 'manual')
    return updated


def load_pool_cached():
    """读取本地号段库。

    号段库是人工录入的持久数据（不再自动采集），所以不按 TTL 过期：
    录入一次就一直有效，只在人工剔除/新增时变化。

    读取前先做 data 源文件 ↔ 缓存 的双向绑定检测（_rebind_data_source）：
    缓存为空自动从源文件加载；源文件被手工编辑后以源文件为准重建。
    """
    return _rebind_data_source(load_pool_cache_raw())


def _rebind_data_source(raw):
    """data 源文件 ↔ 号段缓存 的双向绑定检测（读路径上的自愈）。

    · 缓存为空、源文件有内容 → 冷启动兜底：从源文件加载并记录同步水位；
    · 缓存有 data_mtime、源文件的修改时间对不上 → 用户手工改了源文件，
      源文件是持久事实，以它为准全量重建缓存（界面增删改都会回写源文件，
      所以源文件永远不会落后于缓存，重建不丢数据）；
    · 其余情况原样返回。旧缓存没有 data_mtime 字段时不误判，
      等下一次写入建立绑定后，检测才生效。
    """
    src = find_data_source()
    if not src:
        return raw
    try:
        mtime = os.path.getmtime(src)
    except OSError:
        return raw
    segments = raw.get('segments') or []
    synced = raw.get('data_mtime')
    if segments and (not synced or mtime == synced):
        return raw
    # 走到这里只有两种情况：缓存为空（冷启动）、或源文件被手工改动（mtime 漂移）
    try:
        with open(src, 'r', encoding='utf-8') as f:
            segs = parse_pool_text(f.read())
    except OSError:
        return raw
    if not segs:
        return raw
    if segments:
        print('检测到 data 源文件被手工修改（%s），已按源文件重建号段库'
              % os.path.basename(src))
    save_pool_cache(segs, source=raw.get('source') if segments else 'data-import',
                    sync_data=False, data_sync=(os.path.basename(src), mtime))
    return load_pool_cache_raw()


def ensure_pool_initialized():
    """服务启动时的初始化检测：号段缓存缺失或为空时，自动从 data 源文件加载。

    双向绑定的另一半（缓存写入回写源文件、源文件改动重建缓存）分别在
    save_pool_cache / load_pool_cached 里做；这里只负责启动这一刻的自愈，
    返回摘要给启动日志。
    """
    raw = _rebind_data_source(load_pool_cache_raw())
    segments = raw.get('segments') or []
    return {
        'cache_count': len(segments),
        'data_file': raw.get('data_file') or (find_data_source() or '').split(os.sep)[-1] or None,
        'date_from': raw.get('date_from') or None,
        'date_to': raw.get('date_to') or None,
        'source': raw.get('source'),
    }


def merge_segments(old, new):
    """合并号段：同一条号段（号段文本 + 投放日期）只保留一条，新数据覆盖旧的。"""
    merged = {}
    order = []
    for seg in list(old or []) + list(new or []):
        seg = dict(seg)
        key = (seg.get('segment'), seg.get('release_date'))
        if key not in merged:
            order.append(key)
        merged[key] = seg
    return [merged[k] for k in order]


# ---------------------------------------------------------------- 官方会话与回补
#
# 这一层解决「我要近一年的数据」：
#   · 官方 getTfhdList 带滑块校验，程序不识别验证码、也不绕过滑块；
#   · 由用户本人在官方页完成滑块验证，把浏览器里的 Cookie 授权给本工具；
#   · 工具用这份「已验证的会话」按日期区间拉号段，写进本地缓存；
#   · 下次再跑增量，只从缓存水位线往后拉，不重复抓历史。
#
# 请求礼貌：串行、每次间隔 1.2 秒、单次运行有请求数硬上限。

# 用户授权的官方浏览器会话，只落在本机 .cache 下
SESSION_FILE = os.path.join(CACHE_DIR, 'tj12123_session.json')

# 官方号池相关接口
TFHD_LIST_API = BASE_URL + '/m/mvehxh/getTfhdList'
GLBM_DATA_API = BASE_URL + '/m/mvehxh/glbmData'
# 天津车管所市所的牌证发放机关代码
DEFAULT_GLBM = '120000000400'

# 单次运行的硬上限：政务站点，别把人家当靶子打
MAX_PAGES_PER_TYPE = 3
MAX_REQUESTS_PER_RUN = 60


def save_session(cookie, ua=None):
    """保存用户授权的官方会话（Cookie + UA）。

    会话来自用户本人在官方页完成滑块验证之后的浏览器，程序只复用这份会话，
    不做任何验证码识别或绕过。Cookie 只写在本机 .cache 下，文件权限 600。
    """
    cookie = (cookie or '').strip()
    if not cookie:
        raise ValueError('缺少 Cookie：请在官方页完成滑块验证后，把浏览器请求头里的 Cookie 整段贴进来')
    payload = {
        'cookie': cookie,
        'ua': (ua or '').strip() or UA,
        'saved_at': time.strftime('%Y-%m-%d %H:%M:%S'),
    }
    os.makedirs(CACHE_DIR, exist_ok=True)
    tmp = SESSION_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.chmod(tmp, 0o600)
    os.replace(tmp, SESSION_FILE)
    return session_status()


def load_session():
    """读取已保存的官方会话；没有或损坏返回 None。"""
    try:
        with open(SESSION_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception:
        return None
    if not isinstance(data, dict) or not data.get('cookie'):
        return None
    return data


def clear_session():
    """清除本机保存的官方会话。"""
    existed = os.path.exists(SESSION_FILE)
    if existed:
        os.remove(SESSION_FILE)
    return {'cleared': existed}


def session_status():
    """会话状态（给前端看）：只给脱敏摘要，不回传 Cookie 原文。"""
    sess = load_session()
    if not sess:
        return {'has_session': False}
    cookie = sess.get('cookie') or ''
    names = []
    for part in cookie.split(';'):
        part = part.strip()
        if not part or '=' not in part:
            continue
        key, val = part.split('=', 1)
        val = val.strip()
        names.append('%s=%s' % (key.strip(), (val[:2] + '***') if val else ''))
    return {
        'has_session': True,
        'saved_at': sess.get('saved_at'),
        'ua': sess.get('ua'),
        'cookie_preview': '; '.join(names)[:240],
        'cookie_len': len(cookie),
    }


def _session_client(sess):
    """带用户会话的 HTTP 客户端：复用会话里的 UA 与 Cookie，串行 + 限速。"""
    client = _Client()
    client.session.headers.update({
        'User-Agent': sess.get('ua') or UA,
        'Referer': BASE_URL + '/',
        'Origin': BASE_URL,
    })
    # 把 Cookie 拆成键值对交给会话，Cookie 头部由 requests 自动拼接
    for part in (sess.get('cookie') or '').split(';'):
        part = part.strip()
        if not part or '=' not in part:
            continue
        key, val = part.split('=', 1)
        client.session.cookies.set(key.strip(), val.strip())
    return client


def _post_official(client, url, payload):
    """POST 一个 JSON 请求（自动限速），返回解析后的 JSON。"""
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    try:
        resp = client.session.post(
            url, data=body, timeout=HTTP_TIMEOUT,
            headers={'Content-Type': 'application/json;charset=UTF-8'})
        resp.raise_for_status()
    except requests.exceptions.HTTPError as exc:
        code = getattr(getattr(exc, 'response', None), 'status_code', '?')
        raise ValueError('官方返回 HTTP %s：会话可能已失效（Cookie 过期、或 User-Agent 与官方页不一致），'
                         '请重新在官方页拖一次滑块再保存会话' % code)
    except requests.exceptions.RequestException as exc:
        raise ValueError('连不上官方：%s' % exc)
    text = resp.content.decode('utf-8', 'replace')
    try:
        return json.loads(text)
    except ValueError:
        raise ValueError('官方接口返回的不是 JSON（会话可能已失效）：%s' % text[:140])


def fetch_plate_types(glbm=DEFAULT_GLBM, sess=None, client=None):
    """向官方要「号牌种类」列表。

    官方页面上的号牌种类下拉是动态填充的（glbmData 接口），所以这里不写死代码，
    直接问官方要一份，省得漏掉新型号牌种类。
    """
    sess = sess or load_session()
    if not sess:
        raise ValueError('还没有官方会话：先在官方页完成滑块验证，再把 Cookie 存进来')
    client = client or _session_client(sess)
    data = _post_official(client, GLBM_DATA_API, {'glbm': glbm})
    if data.get('code') not in (200, '200'):
        raise ValueError('官方返回 code=%s：%s' % (data.get('code'), data.get('message') or ''))
    items = (data.get('data') or {}).get('hpzlList') or []
    return [{'key': it.get('key'), 'value': it.get('value')}
            for it in items if isinstance(it, dict) and it.get('key')]


def fetch_official_list(days=365, full=False, glbm=DEFAULT_GLBM, hpzl=None,
                         max_pages=MAX_PAGES_PER_TYPE,
                         max_requests=MAX_REQUESTS_PER_RUN):
    """用已保存的官方会话拉取号段列表，并合并进本地缓存。

    full=False（增量）：从缓存水位线往前留一天重叠开始拉到今天，
    官方按投放日期查询，重叠一天是为了不漏掉边界那天投放的号段。
    full=True（回补）：从 days 天前开始拉，用来补齐历史区间。

    只使用用户本人验证过的会话，不识别验证码；串行请求、每次间隔 1.2 秒，
    并对单次运行的请求总数设硬上限。
    """
    sess = load_session()
    if not sess:
        raise ValueError('还没有官方会话：先在官方页完成滑块验证，再把 Cookie 存进来')

    today = datetime.now()
    raw = load_pool_cache_raw()
    old_segments = raw.get('segments') or []
    watermark = raw.get('watermark') or pool_watermark(old_segments)

    if full or not watermark:
        start = today - timedelta(days=days)
    else:
        try:
            start = datetime.strptime(watermark, '%Y-%m-%d') - timedelta(days=1)
        except (ValueError, TypeError):
            start = today - timedelta(days=days)
    start_s = start.strftime('%Y-%m-%d')
    end_s = today.strftime('%Y-%m-%d')

    client = _session_client(sess)
    plate_types = fetch_plate_types(glbm, sess, client)
    if hpzl:
        plate_types = [t for t in plate_types if t['key'] == hpzl]
        if not plate_types:
            plate_types = [{'key': hpzl, 'value': hpzl}]

    all_rows = []
    per_type = []
    requests_used = 0
    truncated = False

    for ptype in plate_types:
        got = 0
        error = None
        for page in range(max(1, int(max_pages))):
            if requests_used >= max_requests:
                truncated = True
                break
            body = {
                'page': page,
                'glbm': glbm,
                'hpzl': ptype['key'],
                'type': '0',
                'startTime': start_s,
                'endTime': end_s,
                'random': str(random.random()),
            }
            try:
                data = _post_official(client, TFHD_LIST_API, body)
            except Exception as exc:
                error = str(exc)
                break
            requests_used += 1
            if data.get('code') not in (200, '200'):
                error = data.get('message') or ('官方返回 code=%s' % data.get('code'))
                break
            listinfo = (data.get('data') or {}).get('list') or {}
            content = listinfo.get('content') or []
            all_rows.extend(content)
            got += len(content)
            if not content:
                break
            total_pages = listinfo.get('totalPages')
            if total_pages and page + 1 >= int(total_pages):
                break
        per_type.append({'hpzl': ptype['key'], 'name': ptype['value'],
                         'rows': got, 'error': error})

    segments = parse_pool_payload({'data': {'list': {'content': all_rows}}})
    old_keys = set((s.get('segment'), s.get('release_date')) for s in old_segments)
    merged = merge_segments(old_segments, segments)
    new_keys = set((s.get('segment'), s.get('release_date')) for s in merged)

    payload = save_pool_cache(merged, source=raw.get('source') or 'official-session')
    return {
        'mode': 'full' if full else 'incremental',
        'start': start_s,
        'end': end_s,
        'watermark_before': watermark,
        'watermark_after': payload.get('watermark'),
        'plate_types': per_type,
        'requests_used': requests_used,
        'request_cap': max_requests,
        'truncated': truncated,
        'fetched_rows': len(all_rows),
        'added': len(new_keys - old_keys),
        'total': len(merged),
        'date_from': payload.get('date_from'),
        'date_to': payload.get('date_to'),
        'errors': [t for t in per_type if t.get('error')],
    }


# ---------------------------------------------------------------- 图片 OCR 层

# OCR 引擎优先级：rapidocr（自带中英文模型，识别效果最好）→ tesseract 命令行
_ocr_engine_cache = {}

OCR_INSTALL_HINT = (
    '本机没有可用的 OCR 引擎，任选一种安装后重启服务：'
    '① pip install rapidocr-onnxruntime（自带中英文模型，推荐）；'
    '② brew install tesseract tesseract-lang（自带 chi_sim 中文包）'
)


def ocr_engines():
    """探测本机可用的 OCR 引擎（不加载模型）"""
    engines = []
    try:
        import rapidocr_onnxruntime  # noqa: F401
        engines.append('rapidocr')
    except Exception:
        pass
    if shutil.which('tesseract'):
        engines.append('tesseract')
    return engines


def decode_image_data_url(data_url):
    """把前端传来的 data URL 解成图片字节"""
    raw = str(data_url or '').strip()
    if not raw:
        raise ValueError('没有收到图片')
    if raw.startswith('data:'):
        _, _, raw = raw.partition(',')
    try:
        return base64.b64decode(raw, validate=False)
    except Exception as exc:
        raise ValueError('图片解码失败：%s' % exc)


def _prepare_image(data):
    """小图放大 + 灰度 + 提对比度，提高文字表格的识别率（没有 PIL 就原样返回）"""
    try:
        from PIL import Image, ImageEnhance, ImageOps
    except Exception:
        return data
    try:
        img = Image.open(io.BytesIO(data)).convert('RGB')
    except Exception:
        return data
    longest = max(img.size)
    if longest and longest < 1600:
        ratio = 1600.0 / longest
        resample = getattr(Image, 'LANCZOS', None)
        if resample is None:
            resample = Image.Resampling.LANCZOS
        img = img.resize((int(img.width * ratio), int(img.height * ratio)), resample)
    img = ImageOps.grayscale(img)
    img = ImageEnhance.Contrast(img).enhance(1.6)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return buf.getvalue()


def _ocr_rapidocr(data):
    """用 rapidocr_onnxruntime 识别，返回行文本与置信度"""
    if 'rapidocr' not in _ocr_engine_cache:
        from rapidocr_onnxruntime import RapidOCR
        _ocr_engine_cache['rapidocr'] = RapidOCR()
    result, _elapse = _ocr_engine_cache['rapidocr'](data)
    lines = []
    for item in result or []:
        if not item or len(item) < 2:
            continue
        text = str(item[1]).strip()
        if not text:
            continue
        score = None
        if len(item) > 2:
            try:
                score = round(float(item[2]), 4)
            except (TypeError, ValueError):
                score = None
        lines.append({'text': text, 'score': score})
    return lines


def _ocr_tesseract(data):
    """用 tesseract 命令行识别（chi_sim 中文 + eng）"""
    with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as tmp:
        tmp.write(data)
        path = tmp.name
    try:
        proc = subprocess.run(
            ['tesseract', path, 'stdout', '-l', 'chi_sim+eng', '--psm', '6'],
            capture_output=True, timeout=120)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
    if proc.returncode != 0:
        detail = (proc.stderr or b'').decode('utf-8', 'replace')[:200]
        raise RuntimeError(detail or 'tesseract 执行失败')
    text = proc.stdout.decode('utf-8', 'replace')
    return [{'text': ln.strip(), 'score': None} for ln in text.splitlines() if ln.strip()]


def normalize_ocr_text(text):
    """OCR 文本归一化：全角转半角、区间连接符统一、压缩空白。

    只用于 OCR 路径（手动粘贴的文本按原样解析）。
    """
    out = []
    for ch in str(text or ''):
        code = ord(ch)
        if code == 0x3000:
            out.append(' ')
        elif 0xFF01 <= code <= 0xFF5E:
            out.append(chr(code - 0xFEE0))
        else:
            out.append(ch)
    text = ''.join(out)
    for ch in ('~', '～', '—', '–', '−'):
        text = text.replace(ch, '-')
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n{2,}', '\n', text)
    return text.strip()


def recognize_image(data):
    """识别图片里的官方号段表格，返回识别文本与解析出的号段行。

    参数:
        data: 图片字节（PNG / JPEG 等）

    返回:
        dict: {'engine', 'text', 'lines', 'segments', 'count'}
    """
    engines = ocr_engines()
    if not engines:
        raise ValueError(OCR_INSTALL_HINT)
    prepared = _prepare_image(data)
    lines = []
    engine = None
    errors = []
    for name in engines:
        try:
            lines = _ocr_rapidocr(prepared) if name == 'rapidocr' else _ocr_tesseract(prepared)
            engine = name
            break
        except Exception as exc:
            errors.append('%s: %s' % (name, exc))
    if engine is None:
        raise ValueError('OCR 识别失败：%s' % '；'.join(errors))
    if not lines:
        return {'engine': engine, 'text': '', 'lines': [], 'segments': [], 'count': 0}

    text = normalize_ocr_text('\n'.join(item['text'] for item in lines))
    rows = parse_pool_text(text)
    return {
        'engine': engine,
        'text': text,
        'lines': lines,
        'segments': rows,
        'count': len(rows),
    }


# ---------------------------------------------------------------- 实证规则层


def infer_rules_from_segments(segments):
    """用真实投放的号段反推 12123 的逐位规则。

    官方没有逐位写死「第 2 位能是哪些字母」「相邻数字能不能连号」，这些规则要靠真实
    号段统计出来：

      - positions[i].chars：第 i 位真实出现过的字符集合（字母位就是真实可用字母集）
      - allow_consecutive  ：真实号段里有没有「相邻两位数字差 1」
      - allow_repeat_run  ：官方硬规则 —— 自编号牌不能编写 3 个一样的数字（连续或不连续都算）。
                            不从号段统计推导：号段里出现这种号是系统随机投放的，只能随机选到，
                            手工编不出来。号段统计只用来说明「这种号确实存在但只能随机选到」。
      - allow_zero_head   ：真实号段里有没有「首位是 0」
      - allow_bid_tail    ：真实号段里有没有「末三位含 33/66/88/99」

    返回:
        dict: {'positions': [...], 'constraints': {...}, 'evidence': {...}, 'source': ...}
    """
    stats = {
        'total': 0,
        'consecutive': 0,
        'repeat_run': 0,
        'zero_head': 0,
        'bid_tail': 0,
        'all_zero': 0,
        'shapes': {},
        'first_letters': {},
        'position_chars': [{} for _ in range(5)],
    }

    for seg in segments:
        # 号段文本形如「D700H0-709H9」，取出主体（去掉首字母）
        raw = str(seg.get('segment') or '')
        body = re.sub(r'^[A-Z]', '', raw.upper())
        # 展开**完整区间**，不是只取区间起点：
        # 只看起点的话，142 个号段只能统计到 142 个前缀，逐位字符集和四条组合约束
        # 的实证依据就只剩起点那一个样本（body 第 3、5 位会被误判成恒为 0）。
        for prefix in expand_segment_range(body):
            stats['total'] += 1
            shape = segment_shape(prefix)
            stats['shapes'][shape] = stats['shapes'].get(shape, 0) + 1

            # 逐位记录真实出现过的字符
            for idx, ch in enumerate(prefix[:5]):
                stats['position_chars'][idx][ch] = stats['position_chars'][idx].get(ch, 0) + 1

            # 首字母（地区字母）真实出现过哪些
            first = re.match(r'^([A-Z])', raw.upper())
            if first:
                key = first.group(1)
                stats['first_letters'][key] = stats['first_letters'].get(key, 0) + 1

            # 相邻两位都是数字且差 1（顺子）
            for i in range(len(prefix) - 1):
                a, b = prefix[i], prefix[i + 1]
                if a.isdigit() and b.isdigit() and abs(int(a) - int(b)) == 1:
                    stats['consecutive'] += 1
                    break

            # 数字位里同一个数字出现 3 次及以上（官方口径：连续或不连续都算）。
            # 统计它不是为了推导规则（那条是官方硬规则），而是说明
            # 「这些号在号段里存在，但只能随机选到、手工编不出来」
            digit_pos = [i for i, t in enumerate(shape) if t == '#']
            digit_counts = {}
            for i in digit_pos:
                digit_counts[prefix[i]] = digit_counts.get(prefix[i], 0) + 1
            if any(n >= 3 for n in digit_counts.values()):
                stats['repeat_run'] += 1

            if prefix and prefix[0] == '0':
                stats['zero_head'] += 1
            if prefix and all(ch == '0' for ch in prefix if ch.isdigit()) and any(ch.isdigit() for ch in prefix):
                stats['all_zero'] += 1
            tail = prefix[-3:]
            if any(p in tail for p in DEFAULT_BID_BLOCK_TAILS):
                stats['bid_tail'] += 1

    total = stats['total'] or 1

    # 逐位字符集：数字位统一按 0-9（真实限制体现在组合约束上），
    # 字母位用真实出现过的字母（这正是「I、O 不可用」这类规则的来源）
    positions = []
    for idx in range(5):
        observed = sorted(stats['position_chars'][idx].keys())
        letters = ''.join(ch for ch in observed if ch.isalpha())
        digits = ''.join(ch for ch in observed if ch.isdigit())
        if letters and not digits:
            kind = 'letter'
            chars = letters
        elif digits and not letters:
            kind = 'digit'
            chars = DEFAULT_DIGITS
        elif letters and digits:
            kind = 'mixed'
            chars = ''.join(letters + digits)
        else:
            kind = 'unknown'
            chars = ''
        positions.append({
            'index': idx,
            'kind': kind,
            'chars': chars,
            'observed': ''.join(observed),
            'observed_count': sum(stats['position_chars'][idx].values()),
        })

    constraints = {
        'allow_consecutive': stats['consecutive'] > 0,
        # 官方硬规则，不推导：自编号牌不能编写 3 个一样的数字（连续或不连续都包含）
        'allow_repeat_run': False,
        'allow_zero_head': stats['zero_head'] > 0,
        'allow_bid_tail': stats['bid_tail'] > 0,
        'forbid_all_zero': True,
        'bid_block_tails': list(DEFAULT_BID_BLOCK_TAILS),
    }

    evidence = {
        'total_prefixes': stats['total'],
        'consecutive': stats['consecutive'],
        'repeat_run': stats['repeat_run'],
        'zero_head': stats['zero_head'],
        'bid_tail': stats['bid_tail'],
        'all_zero': stats['all_zero'],
        'shapes': stats['shapes'],
        'first_letters': stats['first_letters'],
    }

    return {
        'source': 'pool-empirical',
        'positions': positions,
        'first_letter_chars': ''.join(sorted(stats['first_letters'].keys())),
        'constraints': constraints,
        'evidence': evidence,
        'notes': [
            ('相邻数字差 1', stats['consecutive'], constraints['allow_consecutive']),
            ('数字位里同一数字出现 3 次以上', stats['repeat_run'],
             constraints['allow_repeat_run'], '官方规则'),
            ('首位为 0', stats['zero_head'], constraints['allow_zero_head'],
             '实证推断'),
            ('末三位含 33/66/88/99', stats['bid_tail'], constraints['allow_bid_tail']),
        ],
    }


# ---------------------------------------------------------------- 逐位联动
#
# 官方自编选号页是「虚拟键盘」交互：填到第 N 位时，第 N+1 位的键盘只显示
# 「在已公示号段里、且前缀等于已填内容」的那些字符。官方原文：
#
#   「自编选号操作页面，号牌号码只允许通过虚拟键盘输入，只有可用的字符在虚拟键盘中
#     才可以选择。不可选择的则代表还未投放至号池（用户可依据已公示号段进行编写）」
#
# 关键认知：官方并没有一张「哪一位能填什么」的静态表 —— **联动关系完全来自已公示号段**。
# 把号段区间展开成完整号牌集合，再建一棵前缀字典树，就能精确回答：
#   · 「第 N+1 位能填哪些字符」
#   · 「填到当前前缀，还剩多少个号真实存在」
#   · 「这个前缀在号段库里已经死了没有」
#
# 与 infer_rules_from_segments 的分工：
#   · infer_rules_from_segments 反推「组合允不允许」（相邻连号、3 个相同数字、0 开头…）
#   · 本层回答「这一位能填什么」—— 前缀在已公示号段里还能不能活下来


def split_segment_text(raw):
    """号段文本拆成 (首字母, 主体区间)。

    'D700H0-709H9' → ('D', '700H0-709H9')
    'D'            → ('D', '')
    """
    s = str(raw or '').strip().upper()
    if not s:
        return '', ''
    m = re.match(r'^([A-Z])(.*)$', s)
    if not m:
        return '', s
    return m.group(1), m.group(2)


def build_prefix_tree(segments):
    """把号段集合展开成前缀字典树。

    节点结构：
        {'children': {字符: 子节点}, 'plates': [完整号牌, ...],
         'shape': 形态, 'count': 子树里的完整号牌数}

    根节点的 children 是首字母（地区字母，如 D）。每往下一层一位，
    到第 6 层（首字母 + 5 位主体）就是完整号牌。
    shape 是这个号牌的形态（'###@#'），记在路径上，前缀级校验要用；
    count 是子树里的完整号牌数 —— 回答「填到这儿还剩多少号」靠它。
    """
    tree = {'children': {}, 'plates': [], 'shape': None, 'count': 0}
    for seg in segments or []:
        raw = seg.get('segment')
        first, body = split_segment_text(raw)
        if not body:
            continue
        try:
            bodies = expand_segment_range(body)
        except ValueError:
            # 号段写法异常就跳过这一条，不能让整棵树的构建失败
            continue
        label = str(raw or '').strip().upper()
        release_date = seg.get('release_date')
        for one in bodies:
            shape = segment_shape(one)
            node = tree
            # 每经过一层，count 加 1 —— 于是每个节点的 count 就是它子树里的号牌数
            node['count'] += 1
            for ch in first + one:
                child = node['children'].get(ch)
                if child is None:
                    child = {'children': {}, 'plates': [], 'shape': None, 'count': 0}
                    node['children'][ch] = child
                node = child
                node['count'] += 1
                if node['shape'] is None:
                    node['shape'] = shape
            node['plates'].append({
                'plate': first + one,
                'segment': label,
                'release_date': release_date,
            })
    return tree


def find_prefix_node(tree, typed):
    """按已输入内容在字典树里往下走；走不通返回 None（这个前缀在号段库里已经不存在了）。"""
    node = tree
    for ch in str(typed or '').strip().upper():
        node = node['children'].get(ch)
        if node is None:
            return None
    return node


def collect_plates(node, limit=5):
    """从节点往下收集完整号牌样本（最多 limit 个）。

    叶子上的 plates 是空的（号牌只在叶子登记），要沿着 children 往下找。
    """
    out = []
    stack = [node]
    while stack and len(out) < limit:
        cur = stack.pop()
        if cur['plates']:
            out.extend(cur['plates'][:limit - len(out)])
        # 反向压栈，保证取到的是字典序靠前的号牌
        for ch in sorted(cur['children'].keys(), reverse=True):
            stack.append(cur['children'][ch])
    return out


# ---------------------------------------------------------------- 缓存工具


def _read_cache(path, ttl):
    """读缓存（过期或损坏都当作没有）"""
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except Exception:
        return None
    if ttl and time.time() - data.get('ts', 0) > ttl:
        return None
    return data.get('data')


def _write_cache(path, data):
    """写缓存（原子替换，避免写坏）"""
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        tmp = path + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump({'ts': time.time(), 'data': data}, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception as exc:
        print('[warn] 缓存写入失败: %s' % exc)


if __name__ == '__main__':
    import sys

    cmd = sys.argv[1] if len(sys.argv) > 1 else 'status'
    if cmd == 'rules':
        print(json.dumps(fetch_official_rules(force=True), ensure_ascii=False, indent=2))
    elif cmd == 'infer':
        segs = load_pool_cached()
        if not segs:
            print('本地没有号段缓存，先在页面里手动录入或用图片 OCR 录入')
        else:
            print(json.dumps(infer_rules_from_segments(segs['segments']), ensure_ascii=False, indent=2))
    elif cmd == 'ocr':
        print('可用 OCR 引擎：%s' % (ocr_engines() or '无（请先安装 rapidocr-onnxruntime 或 tesseract）'))
    else:
        print('用法: python tj12123.py [rules|infer|ocr]')
