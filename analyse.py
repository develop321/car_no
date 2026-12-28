import re
from PyPDF2 import PdfReader
from io import BytesIO
from lxml import etree
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock

Domain = 'https://xkctk.jtys.tj.gov.cn'

# 列表页标题里的年月，如「关于2026年10月天津市小客车增量指标配置数量的通告」
MONTH_RE = re.compile(r'(20\d{2})\s*年\s*(\d{1,2})\s*月')

# 线程安全的结果存储
ret_lock = Lock()
ret = {}
count_ret = {}
seen_urls = set()  # URL 去重
url_lock = Lock()

def is_url_seen(url):
    """检查 URL 是否已处理"""
    with url_lock:
        if url in seen_urls:
            return True
        seen_urls.add(url)
        return False


def process_notice_url(url):
    """处理通告 URL，返回年月和配置数量"""
    if is_url_seen(url.strip()):
        return None
    date_time, set_no = get_date_notice_set_no(url.strip())
    if not date_time:
        return None
    year, month, _ = date_time.split('.')
    return (year, month, set_no)


def process_person_url(url):
    """处理个人摇号 URL，返回数据和年月"""
    if is_url_seen(url):
        return None
    count_data = get_person_set_info(url)
    date_time = count_data.get('date_time')
    if not date_time:
        return None
    # 站点部分「个人普通车」链接实际指向节能车 PDF，按 PDF 标题剔除
    plate_type = count_data.get('plate_type')
    if plate_type and plate_type != '个人普通':
        return None
    year, month, _ = date_time.split('-')
    return (year, month, count_data)


def run(start, end, verbose=False):
    """抓取 [start, end] 页公告数据（run_pages 的连续页版）。

    返回:
        tuple: (ret, count_ret)
            ret: {年: {月: {set_no, apply_no, succ_no, set_percent, date_time}}}
            count_ret: {年: {all_apply_no, all_succ_no, all_set_no}}
    """
    return run_pages(list(range(start, end + 1)), verbose=verbose)


def run_pages(pages, verbose=False):
    """抓取指定页集合的公告数据（页码可以跳跃，不连续）。"""
    global ret, count_ret, seen_urls
    ret = {}
    count_ret = {}
    seen_urls = set()

    notice_data_list = list()
    person_set_data_list = list()

    # 阶段1: 并发收集所有列表页
    page_urls = [
        f'{Domain}/xxgb/index.html' if no == 1 else f'{Domain}/xxgb/index_{no}.html'
        for no in sorted(pages)
    ]

    with ThreadPoolExecutor(max_workers=10) as executor:
        futures = [executor.submit(collect_notice_data, url) for url in page_urls]
        for future in as_completed(futures):
            set_notice_list, set_ret_list = future.result()
            person_set_data_list.extend(set_ret_list)
            notice_data_list.extend(set_notice_list)

    # 去重
    notice_data_list = list(dict.fromkeys(notice_data_list))
    person_set_data_list = list(dict.fromkeys(person_set_data_list))

    # 阶段2: 并发获取通告数据
    with ThreadPoolExecutor(max_workers=15) as executor:
        futures = [executor.submit(process_notice_url, url) for url in notice_data_list]
        for future in as_completed(futures):
            result = future.result()
            if result:
                year, month, set_no = result
                ret.setdefault(year, {}).setdefault(month, {})['set_no'] = set_no

    # 阶段3: 并发获取个人摇号数据
    with ThreadPoolExecutor(max_workers=15) as executor:
        futures = [executor.submit(process_person_url, url) for url in person_set_data_list]
        for future in as_completed(futures):
            result = future.result()
            if not result:
                continue
            year, month, count_data = result
            if year not in ret or month not in ret[year]:
                print(f"警告: {year}-{month} 在 ret 中不存在，跳过")
                continue
            apply_no = count_data.get('apply_no')
            if not apply_no or int(apply_no) <= 0:
                print(f"警告: {year}-{month} 缺少有效申请数，跳过")
                continue
            count_data['set_percent'] = round(ret[year][month]['set_no'] / int(apply_no) * 100, 2)
            # 同月可能有多份结果（不同批次），保留有效申请量最大的一份，保证口径稳定
            existed_apply_no = ret[year][month].get('apply_no')
            if existed_apply_no and int(existed_apply_no) >= int(apply_no):
                continue
            ret[year][month].update(count_data)

    if verbose:
        print(ret)

    # 计算汇总（按月份顺序求和，避免依赖字典插入顺序导致结果不稳定）
    for _year, month_value in ret.items():
        all_apply_no = all_succ_no = all_set_no = 0
        for _month in sorted(month_value):
            i = month_value[_month]
            all_apply_no += int(i.get('apply_no', 0))
            all_succ_no += int(i.get('succ_no', 0))
            all_set_no += int(i.get('set_no', 0))
        count_ret[_year] = {'all_apply_no': all_apply_no, 'all_succ_no': all_succ_no, 'all_set_no': all_set_no}

    if verbose:
        print(count_ret)

    return ret, count_ret


def fetch_html(url):
    """抓取页面并按 UTF-8 解码（站点响应头未声明 charset，需从字节解码）"""
    response = requests.get(url, timeout=15)
    response.raise_for_status()
    return response.content.decode('utf-8')


def list_page_months(no):
    """解析单个公告列表页标题里的年月"""
    url = f'{Domain}/xxgb/index.html' if no == 1 else f'{Domain}/xxgb/index_{no}.html'
    tree = etree.HTML(fetch_html(url))
    months = set()
    for link in tree.xpath('//div[@class="blist"]/dl/dd/a'):
        text = (link.text or '').strip()
        matched = MONTH_RE.search(text)
        if matched:
            months.add('%s-%02d' % (matched.group(1), int(matched.group(2))))
    return months


def scan_month_index(max_pages=80, stop_empty_batches=2):
    """扫描公告列表页，建立「年月 → 页码」索引（只解析列表，不抓 PDF，速度快）。

    返回:
        dict: {'months': ['2023-09', ...]（由旧到新）, 'page_of': {'2026-11': [1]}, 'scanned_pages': n}
    """
    page_of = {}
    scanned = 0
    empty_batches = 0
    for batch_start in range(1, max_pages + 1, 10):
        batch = list(range(batch_start, min(batch_start + 10, max_pages + 1)))
        found_new = False
        with ThreadPoolExecutor(max_workers=10) as executor:
            futures = {executor.submit(list_page_months, no): no for no in batch}
            for future in as_completed(futures):
                no = futures[future]
                scanned += 1
                try:
                    page_months = future.result()
                except Exception:
                    continue
                for ym in page_months:
                    if ym not in page_of:
                        page_of[ym] = []
                        found_new = True
                    if no not in page_of[ym]:
                        page_of[ym].append(no)
        if found_new:
            empty_batches = 0
        else:
            empty_batches += 1
            if empty_batches >= stop_empty_batches:
                break
    return {
        'months': sorted(page_of.keys()),
        'page_of': {ym: sorted(pages) for ym, pages in page_of.items()},
        'scanned_pages': scanned,
    }


def collect_notice_data(url):
    """收集页面中的通知和摇号数据链接"""
    if is_url_seen(url):
        return [], []
    content = fetch_html(url)
    tree = etree.HTML(content)
    set_notice_list = list()
    set_ret_list = list()
    target_links = tree.xpath('//div[@class="blist"]/dl/dd/a')
    for link in target_links:
        href = link.get('href')
        text = link.text.strip() if link.text else ''
        if '摇号指标配置结果' in text:
            # 并发收集个人摇号数据
            with ThreadPoolExecutor(max_workers=5) as executor:
                futures = [executor.submit(collect_person_set_data, href)]
                for future in as_completed(futures):
                    set_ret_list.extend(future.result())
        elif '配置数量的通告' in text:
            set_notice_list.append(href)
    return set_notice_list, set_ret_list


def collect_person_set_data(url):
    """收集个人摇号指标数据链接"""
    if is_url_seen(url):
        return []
    content = fetch_html(url)
    ret = list()
    tree = etree.HTML(content)
    target_links = tree.xpath('//div[@class="process"]/p/span/p/a')
    for link in target_links:
        href = link.get('href')
        # 标题优先取 textvalue 属性（新版页面），否则取 span 文本的最后一个；
        # 两者都空的是页面占位链接（无标题），无法判定类型，跳过
        text = link.get('textvalue')
        if not text:
            span_texts = [t.strip() for t in link.xpath('./span/text()') if t.strip()]
            text = span_texts[-1] if span_texts else ''
        if '个人普通车摇号指标配置结果' in text:
            ret.append(href)
    return ret


def get_date_notice_set_no(url) -> tuple:
    """获取发布日期和配置数量"""
    patterns = [r'以摇号方式向单位和个人配置普通车增量指标.*?个人指标.*?><?.*?>(.*?)<.*?个',
                r'以摇号方式向单位和个人配置普通车增量指标.*?个人指标.*?><?.*?>?(.*?)<.*?个',
                r'以摇号方式向单位和个人配置普通车增量指标.*?个人指标.*?><.*?>(.*?)<.*?个']

    content = fetch_html(url).replace('\n', '')
    all_set_no = 0

    for pattern in patterns:
        result = re.search(pattern, content)
        if result:
            try:
                all_set_no = int(result.group(1).strip())
                break
            except (ValueError, IndexError):
                continue
    pattern = r'发布日期：(\d{4})年(\d{2})月(\d{2})日'
    result = re.search(pattern, content)
    if result:
        date_time = f'{result.group(1)}.{result.group(2)}.{result.group(3)}'
        return date_time, all_set_no
    return None, all_set_no


def get_person_set_info(url) -> dict:
    """抓取个人摇号 PDF 首页文本，解析日期与申请/中签数量。

    只返回真正匹配到的字段，未匹配到的字段不会出现（不保留正则原文）。
    """
    field_patterns = {
        "date_time": r'分期指标配置日期：(\d{4}-\d{2}-\d{2})',
        "apply_no": r'有效个人申请编码总数：(\d+)',
        "succ_no": r'配置个人指标总数：(\d+)',
        "plate_type": r'(个人普通|个人节能|单位普通|单位节能)指标配置'
    }

    response = requests.get(url, timeout=15)
    response.raise_for_status()
    pdf_stream = BytesIO(response.content)
    reader = PdfReader(pdf_stream)

    text = reader.pages[0].extract_text()

    result = {}
    for field_name, pattern in field_patterns.items():
        match = re.search(pattern, text, re.IGNORECASE)  # 忽略大小写
        if match:
            # 取第一个捕获组的内容，若没有捕获组则取完整匹配
            result[field_name] = match.group(1) if match.groups() else match.group()
    return result

if __name__ == '__main__':
    run(1, 5, verbose=True)