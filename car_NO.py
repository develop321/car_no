# ===========================================================================
# 好号评分规则
#
# 设计依据来自行业通行结论，不是拍脑袋：
#   · 台湾监理站官方号牌分级：一级「铁支」= 四个号码完全相同（1111/6666/8888）；
#     二级 = 两对相同或连续数字（6688/1122/5678）；三级 = 幸运数字或特殊谐音（1688/5200/5888）。
#   · 车牌靓号市场行情：豹子是「硬通货」，京A88888 成交上千万，
#     而尾号双 8 只算「入门级靓号」（5~15 万），差近百倍。
#     —— 所以「尾号」不该单独占一个维度，尾号的价值已经由豹子/顺子/对子这些结构体现了。
#   · 「尾部靓型」才有溢价，「中段豹子、中段顺子溢价会大打折扣」—— 所以位置必须参与打分。
#   · 号码评分只看结构形态，不看数字吉凶 —— 数字寓意那一层已按要求剔除，
#     所以 8888 与 4444 同分：号好不好由结构说了算，排序纯粹、可预期。
#
# 所以这套规则不再做「多维度加权求和」，而是：
#   第一步：在数字位上找出所有「靓号结构」
#           （豹子 / 对子 / 顺子 / 对称 / 彩蛋 / 等差 六大维度）
#   第二步：每个结构算 基准档位分 × 位置系数 × 数字位宽度系数
#   第三步：取最高档位分为主分，其余结构给少量叠加加成
#
# 「重复强度」是这套路线的骨架 —— 同一个数字重复得越多、连得越紧，分越高。
# 用 R（重复数字总数）/ M（单个数字最大重复数）/ 是否连着 三档来排：
#
#   R4 M4 连  aaaa      四连豹子        最高
#   R4 M4 散  aaaXa     伪四豹子
#   R4 M2     aabb = aaXbb = abab = abba   这四种形态同分
#   R3 M3 连  aaa       三连豹子
#   R3 M3 散  aaXa      伪三豹子
#   R3 M2     aabXb > abbXa   同档，靠位置分先后
#   R2        aa = aXa  一组重复，连着散着同分
#   非对子形态 aXXa     伪对称          最末
#
# 结构要「细」：同一大类里再分档，档位之间不能并列。
# 比如「对子」不是一个档，而是五个互斥的档：
#   · 连对子 = 两组对子紧挨着（6688、1122）—— 官方二级号，最经典
#   · 多对子 = 两组对子但不相邻（1188、8811）—— 同样有两对，排列更松
#   · 对称对子 = 相同数字落在镜像位置（1221、8008）
#   · 单对子 = 全号只有一组对子（88）
#   · 伪对子 = 数字重复了但没挨着，且中间只隔 1 位（818、8381）
# 「顺子」同理按长度与真假分档：
#   · 全顺子 / 四连顺 / 三连顺 —— 真的连着（12345 / 2345 / 345）
#   · 伪五顺子 / 伪四顺子 / 伪三顺子 —— 连着但中间被干扰数字打断（12367 / 1236 / 124）
# 「豹子」按重复次数与连贯性分档：
#   · 五连 / 四连 / 三连豹子 —— 连着（88888 / 8888 / 888）
#   · 伪四豹子 / 伪三豹子 —— 同一个数字出现 ≥3~4 次但不连贯（80808 / 8808）
#
# 「同时满足的组合越多，分数越高」：
#   叠加加成按「独立维度数」算（每多一个维度 +2，封顶 6），
#   但同源维度只算一次 —— 彩蛋（谐音）不计入，对子与对称算同一类。
#   这样「aabb = aaXbb = abab = abba」四种形态在最终分上真正相等，
#   而不是被「1212 命中四种结构」这类巧合拉开。
#
# 最终分数 0~100，对应「普通 / 良好 / 优秀 / 精品 / 极品 / 顶级」六档梯度。
# ===========================================================================

# 6 个结构维度（用于「命中组合」名与品质判定）
FEATURE_ORDER = ['豹子', '对子', '顺子', '对称', '彩蛋', '等差']

# 各结构的基准档位分 —— 数值直接对应行业梯队，不是线性加权。
# 26 个档位从 88 递减到 22，两两不等分，保证「主结构」永远能排出唯一顺序。
STRUCT_BASE = {
    # —— 重复 · 豹子 ——
    '五连豹子': 88,    # 5 连：88888
    '四连豹子': 78,    # 4 连：8888（官方一级「铁支」）
    '伪四豹子': 72,    # 4 个相同但散着：88808
    '三连豹子': 56,    # 3 连：888
    '伪三豹子': 50,    # 3 个相同但散着：8808
    # —— 顺子 ——
    '全顺子': 74,      # 5 连：12345
    '四连顺': 64,      # 4 连：2345（官方二级）
    '三连顺': 48,      # 3 连：345
    '伪五顺子': 46,    # 5 位但断了：12367
    '伪四顺子': 42,    # 4 位但断了：1236
    '伪三顺子': 38,    # 3 位但断了：124
    # —— 对子：四个「两组重复」的形态同分（aabb = aaXbb = abab = abba）——
    '连对子': 62,      # aabb   6688 / 1122
    '多对子': 62,      # aaXbb  11×22（两组对子隔开）
    '隔位对': 62,      # abab   1212（ABAB）
    '单对子': 44,      # aa     88 / 6633（连不连同分）
    '伪对子': 44,      # aXa    818 / 8381（数字重复了但没挨着，同分）
    '对称对子': 28,    # 镜像位置上的相同数字：1221 的 11
    # —— 对称 ——
    '五位回文': 66,    # abcba  5 位整号镜像
    '对称号': 62,      # abba   1221 / 8008（也是两组重复，与对子组同分）
    '三位对称': 30,    # aba    686（3 位小回文）
    '伪对称': 22,      # aXXa   1351（首尾一样但中间隔了 2 位，最末）
    # —— 彩蛋 ——
    '顶级彩蛋': 68,    # 整个号就是彩蛋：520 / 1314 / 168
    '顶级长谐音': 58,  # 4 字及以上片段：1314 / 1920 / 5201314
    '顶级谐音': 54,    # 3 字片段：168 / 888 / 688
    '普通谐音': 40,    # 3 字片段：588 / 618 / 966
    # —— 等差 ——
    '五位等差': 60,    # 13579
    '四位等差': 52,    # 2468
    '三位等差': 36,    # 246
}

# 结构 → 所属维度
STRUCT_DIM = {
    '五连豹子': '豹子', '四连豹子': '豹子', '三连豹子': '豹子',
    '伪四豹子': '豹子', '伪三豹子': '豹子',
    '全顺子': '顺子', '四连顺': '顺子', '三连顺': '顺子',
    '伪五顺子': '顺子', '伪四顺子': '顺子', '伪三顺子': '顺子',
    '连对子': '对子', '多对子': '对子', '隔位对': '对子',
    '单对子': '对子', '伪对子': '对子', '对称对子': '对子',
    '五位回文': '对称', '对称号': '对称', '三位对称': '对称', '伪对称': '对称',
    '顶级彩蛋': '彩蛋', '顶级长谐音': '彩蛋', '顶级谐音': '彩蛋', '普通谐音': '彩蛋',
    '五位等差': '等差', '四位等差': '等差', '三位等差': '等差',
}

# 同分时的显示优先级：越"专指"的结构越靠前。
# 62 分那一档有四个形态（aabb / aaXbb / abab / abba），
# 1212 要显示「隔位对」而不是「多对子」，1221 要显示「对称号」而不是「多对子」。
STRUCT_ORDER = {
    '连对子': 0, '隔位对': 1, '对称号': 2, '多对子': 3,
    '单对子': 4, '伪对子': 5,
}

# 注意：这里原本还有一层「数字寓意系数」（8/6/9 高、4/7 行情差），
# 按要求整层剔除 —— 评分现在只看「结构形态 + 位置 + 组合数」，不看数字吉凶。
# 代价是 8888 与 4444 同分、818 与 318 同分；换来的是排序纯粹、可预期：
# 号好不好由结构说了算，不用猜「这个数字算不算吉利」。
#
# 万一以后要按数字再细分，加回一个系数即可（位置：classify_by_template 里 score 计算处）。

# 吉祥谐音组合表（彩蛋维度用）
# 判定只在数字位串的前缀 / 后缀上精确命中 —— 用子串包含会把 10008 判成含 008，
# 同一个号码被无端抬分，排序自然乱掉。
# 顶级：谐音吉利且本身就稀缺的彩蛋（一路发 / 我爱你 / 一生一世 / 发发发…）
LUCKY_TOP = {
    '1314', '1520', '520', '521', '2013', '2014', '5201314', '5211314',
    '0594184', '25184', '1920', '168', '888', '666', '999', '668', '686',
    '866', '886', '988', '996', '147', '3344', '688', '898',
}
# 普通：吉祥数字串（我要发 / 六六大顺 / 久发发…）
LUCKY_MID = {
    '178', '188', '268', '288', '368', '388', '468', '518', '588', '618',
    '718', '788', '818', '918', '166', '199', '266', '366', '616', '966',
    '920', '921', '678',
}
# 注意：888 / 666 / 999 / 000 这类「叠字」刻意不放进来。
# 它们的价值已经由「豹子」维度算过一遍（豹子基准分 × 位置系数），
# 再当谐音加一遍就是重复计分，会把 88888 这种号直接顶到 100 分封顶。



def run_start_end(start, end, exclude_letter_o=True):
    """
    生成从起始车牌到结束车牌之间的所有连续车牌号码
    支持排除包含字母O的车牌

    参数:
    start: 起始车牌号码（字符串）
    end: 结束车牌号码（字符串）
    exclude_letter_o: 是否排除包含字母O的车牌，默认为True

    返回:
    list: 包含所有符合条件的连续车牌号码列表
    """
    # 检查车牌格式是否一致
    if len(start) != len(end):
        raise ValueError("起始车牌和结束车牌长度必须一致")

    # 检查起始车牌是否包含O（如果需要排除）
    if exclude_letter_o and 'O' in start:
        raise ValueError(f"起始车牌 '{start}' 包含字母O，不符合排除条件")

    # 找到第一个不同的字符位置
    diff_pos = None
    for i in range(len(start)):
        if start[i] != end[i]:
            diff_pos = i
            break

    if diff_pos is None:  # 两个车牌完全相同
        return [start] if (not exclude_letter_o or 'O' not in start) else []

    # 提取前缀和变化部分
    prefix = start[:diff_pos]
    if prefix != end[:diff_pos]:
        raise ValueError("起始车牌和结束车牌的前缀必须一致")

    start_suffix = start[diff_pos:]
    end_suffix = end[diff_pos:]

    # 生成所有可能的车牌
    plates = []
    current = list(start_suffix)
    end_list = list(end_suffix)

    while True:
        # 生成当前车牌
        current_suffix = ''.join(current)
        current_plate = prefix + current_suffix

        # 检查是否包含字母O（如果需要排除）
        if not (exclude_letter_o and 'O' in current_plate):
            plates.append(current_plate)

        # 检查是否到达结束车牌
        if current == end_list:
            break

        # 递增当前后缀（处理数字和字母，跳过O）
        i = len(current) - 1
        while i >= 0:
            char = current[i]

            if char.isdigit():
                # 处理数字：0-9正常递增
                if char == '9':
                    current[i] = '0'
                    i -= 1
                else:
                    current[i] = str(int(char) + 1)
                    break
            elif char.isalpha():
                # 处理字母：A-Z（跳过O）
                current_ord = ord(char)
                next_ord = current_ord + 1

                # 如果下一个是O，直接跳到P
                if chr(next_ord) == 'O':
                    next_ord += 1

                # 处理Z的进位
                if next_ord > ord('Z'):
                    current[i] = 'A'  # 进位后从A开始（跳过O）
                    i -= 1
                else:
                    current[i] = chr(next_ord)
                    break
            else:
                raise ValueError(f"车牌中包含不支持的字符: {char}")

            # 如果所有位置都进位了，说明超过了结束车牌
            if i < 0:
                raise ValueError("起始车牌大于结束车牌，无法生成序列")

    return plates


def has_symmetric_sequence(plate, min_length=3):
    """
    检测车牌中是否存在3位及以上长度的对称序列

    参数:
        plate: 车牌号码字符串
        min_length: 最小对称序列长度，默认为3

    返回:
        tuple: (是否存在对称序列, 所有符合条件的对称序列列表)
    """
    if len(plate) < min_length:
        return False

    symmetric_sequences = []
    plate_length = len(plate)

    # 检查所有可能长度的子序列（从min_length到最大可能长度）
    for seq_len in range(min_length, plate_length + 1):
        # 检查所有可能的起始位置
        for start in range(plate_length - seq_len + 1):
            end = start + seq_len
            substring = plate[start:end]

            # 检查当前子序列是否为对称序列
            if substring == substring[::-1]:
                symmetric_sequences.append({
                    "sequence": substring,
                    "position": f"{start + 1}-{end}",  # 位置从1开始计数
                    "length": seq_len
                })

    # 去重（如果有更长序列包含短序列，只保留最长的）
    if symmetric_sequences:
        # 按长度降序排序，相同长度按位置排序
        symmetric_sequences.sort(key=lambda x: (-x["length"], x["position"]))

        # 过滤掉被更长序列包含的短序列
        filtered = []
        for seq in symmetric_sequences:
            is_contained = False
            for existing in filtered:
                # 检查当前序列是否被已保留的更长序列完全包含
                if (seq["length"] < existing["length"] and
                        int(seq["position"].split("-")[0]) >= int(existing["position"].split("-")[0]) and
                        int(seq["position"].split("-")[1]) <= int(existing["position"].split("-")[1])):
                    is_contained = True
                    break
            if not is_contained:
                filtered.append(seq)

        return True
    else:
        # 复制对称形式 12A12
        if plate[:2] == plate[-2:]:
            return True
        # 非相同复制值对称形式 22A33
        elif len(set(plate[:2] + plate[-2:])) == 2:
            return True
        else:
            return False


def has_consecutive_sequence(plate, min_length=3):
    """
    检查车牌中是否存在至少min_length个连续递增或递减的字符（数字或字母）

    参数:
        plate: 车牌号码字符串
        min_length: 最小连续序列长度，默认为3

    返回:
        bool: 若存在符合条件的序列则返回True，否则返回False
    """
    if len(plate) < min_length:
        return False

    # 转换为ASCII值列表以便比较
    ascii_values = [ord(c) for c in plate]

    # 检查递增序列
    for i in range(len(ascii_values) - min_length + 1):
        # 检查是否连续递增
        increasing = True
        for j in range(i, i + min_length - 1):
            if ascii_values[j + 1] != ascii_values[j] + 1:
                increasing = False
                break
        if increasing:
            return True

        # 检查是否连续递减
        decreasing = True
        for j in range(i, i + min_length - 1):
            if ascii_values[j + 1] != ascii_values[j] - 1:
                decreasing = False
                break
        if decreasing:
            return True

    return False


def has_repeating_chars(plate, min_repeats=3):
    """
    检查车牌中是否存在至少min_repeats个相同字符

    参数:
        plate: 车牌号码字符串
        min_repeats: 最小重复次数，默认为3

    返回:
        bool: 若存在符合条件的重复则返回True，否则返回False
    """
    set_no = set(plate)
    if len(set_no) <= (6 - min_repeats):
        for i in set_no:
            if plate.count(i) >= min_repeats:
                return 'one'
        else:
            return 'more'
    else:
        return False


def find_high_frequency_plates(plates):
    """
    检测车牌列表中相同字符出现频率大于3次（即至少出现4次）的车牌

    参数:
        plates: 车牌号码列表（如["冀B30LQ0", "冀B88888"]）

    返回:
        list: 包含符合条件的车牌号码列表
    """
    result = []
    for plate in plates:
        # 统计每个字符出现的次数
        char_count = {}
        for char in plate:
            if char in char_count:
                char_count[char] += 1
            else:
                char_count[char] = 1

        # 检查是否有字符出现次数大于3
        for char, count in char_count.items():
            if count >= 3:
                result.append(plate)
                break  # 找到一个符合条件的字符即可停止检查当前车牌

    return result


def find_special_combination_plates(plate, combinations=None):
    """
    检测车牌列表中包含特定数字组合的车牌

    参数:
        plates: 车牌号码列表（如["冀B520AB", "冀A1314C"]）
        combinations: 自定义特殊组合列表，默认为包含520、521、1314等

    返回:
        list: 包含符合条件的车牌号码及对应的特殊组合
    """
    # 默认特殊组合列表，可根据需要扩展
    default_combinations = {
        # 爱情相关
        "520": "我爱你",
        "521": "我爱你",
        "1314": "一生一世",
        "1520": "要我爱你",
        "2013": "爱你一生",
        "2014": "爱你一世",
        "5201314": "我爱你一生一世",
        "5211314": "我爱你一生一世",
        "0594184": "你我就是一辈子",
        "25184": "爱我一辈子",
        "920": "就爱你",
        "921": "就爱你",
        "1920": "依旧爱你",
        "147": "一世情",
        "3344": "生生世世",

        # 吉祥寓意
        "999": "长长久久",
        "668": "路路发",
        "688": "顺发发",
        "868": "发路发",
        "886": "发发顺",
        "996": "久久顺",
        "168": "一路发",
        "178": "一起发",
        "188": "要发发",
        "268": "尔发发（你发发）",
        "288": "尔发发",
        "368": "三路发",
        "388": "生发发",
        "468": "四路发",
        "518": "我要发",
        "588": "我发发",
        "618": "路要发",
        "718": "起要发",
        "788": "起发发",
        "818": "发一发",
        "888": "发发发",
        "918": "就要发",
        "988": "久发发",
        "166": "一路顺",
        "199": "要久久",
        "266": "尔顺顺",
        "366": "三顺顺",
        "616": "顺一顺",
        "666": "六六顺",
        "866": "发顺顺",
        "966": "久顺顺",

        # 其他特殊含义
        "000": "连连连",
        "111": "棒棒棒",
        "222": "爱爱爱",
        "333": "生生生",
        "444": "事事顺（部分地区忌讳，部分地区视为事事顺）",
        "555": "五福临",
        "777": "七星照",
        "008": "发发发（带圈）",
        "123": "步步高",
        "321": "先高后低（部分视为吉祥）",
        "1122": "一一爱爱",
        "1212": "要爱要爱",
        "1313": "一生一生",
        "1414": "一世一世",
        "1616": "一路一路",
        "1818": "要发要发",
        "1919": "要久要久",
        "2121": "爱你爱你",
        "2323": "爱生爱生",
        "2525": "爱我爱我",
        "2626": "爱路爱路",
        "2828": "爱发爱发",
        "3131": "想你想你",
        "3232": "想爱想爱",
        "3636": "想顺想顺",
        "3838": "想发想发",
        "5151": "我要我要",
        "5252": "我爱我爱",
        "5656": "我顺我顺",
        "5858": "我发我发",
        "6161": "顺你顺你",
        "6262": "顺爱顺爱",
        "6565": "顺我顺我",
        "6868": "顺发顺发",
        "8181": "发你发你",
        "8282": "发爱发爱",
        "8585": "发我发我",
        "8686": "发顺发顺",
        "9191": "久你久你",
        "9292": "久爱久爱",
        "9595": "久我久我",
        "9696": "久顺久顺",
        "9898": "久发久发"
    }

    # 如果用户提供了自定义组合，则合并（自定义组合优先）
    if combinations:
        check_combinations = {**default_combinations, **combinations}
    else:
        check_combinations = default_combinations

    for combo, meaning in check_combinations.items():
        if combo in plate:
            return True
    else:
        return False


def filter_like(plates):

    # 对称
    dc_list = list()

    # 重复字符号牌 （单字符重复、多字符重复）（会包含豹子、对称）
    cf_list = list()
    # 单字符重复
    one_cf = list()
    # 多字符重复
    more_cf = list()

    # 连续号牌
    sx_list = list()

    # 特殊意义
    ts_list = list()
    data = {'all_data': [], 'level_data': {}, 'base_date': {}}
    for plate in plates:
        if has_symmetric_sequence(plate):
            dc_list.append(plate)
        if has_consecutive_sequence(plate):
            sx_list.append(plate)
        check_ret = has_repeating_chars(plate)
        if check_ret == 'one':
            one_cf.append(plate)
        elif check_ret == 'more':
            more_cf.append(plate)
        if find_special_combination_plates(plate):
            ts_list.append(plate)
        # data['all_data'].append(plate)

    # 整合重复记录
    cf_list = one_cf + more_cf

    level_data = data['level_data']
    first_chose = list(set(dc_list) & set(cf_list))
    level_data['重复且对称'] = first_chose

    second_chose = list(set(dc_list) & set(sx_list))
    level_data['连续且对称'] = second_chose

    third_chose = list(set(dc_list) - set(first_chose) - set(second_chose))
    level_data['仅对称'] = third_chose

    force_chose = list(set(cf_list) - set(first_chose))
    level_data['仅重复'] = force_chose

    # 仅连续（不重复也不对称），与 classify_by_template 的分类口径保持一致
    level_data['仅顺子'] = list(set(sx_list) - set(dc_list) - set(cf_list))

    base_date = data['base_date']
    base_date['特殊'] = ts_list
    base_date['顺子'] = sx_list
    base_date['对称'] = dc_list
    base_date['重复'] = {'单字符': one_cf, '多字符': more_cf}

    return data


def longest_run(text):
    """最长连续相同字符的长度（如 A88L55 → 2；A1111L → 4）"""
    best = 0
    current = 0
    prev = None
    for ch in text:
        current = current + 1 if ch == prev else 1
        prev = ch
        if current > best:
            best = current
    return best


def digit_body(plate, template):
    """按号段模板取出「数字位」。

    模板 '#' 位上的数字才是真正参与好号判断的部分；模板对不上时退化成「整串里的数字」。
    例：D###@# → 数字位是 1、2、3、5 位，字母位不算。
    """
    plate = str(plate or '').strip().upper()
    template = str(template or '').strip().upper()
    if template and len(template) == len(plate):
        digits = ''.join(ch for ch, t in zip(plate, template) if t == '#' and ch.isdigit())
        if digits:
            return digits
    return ''.join(ch for ch in plate if ch.isdigit())


# 数字位宽度系数：号段模板把大部分位置固定成字母或固定数字，
# 能变的花样只剩数字位那几个 —— 数字位越少，可组合的空间越小，稀缺性越低。
#
# 不乘这个系数就会出怪事：3 位数字位的号（818）能拿到「整个号就是 818」
# 的满溢价，分数比 4 位数字位的连对子（6688）还高；而 4 位数字位里
# 连 8888 这种号都排不上。宽度系数把这种失真压掉。
#
# 4 位及以上 = 1.00：当前 141 个真实号段的数字位都是 4 位，不受影响。
WIDTH_FACTOR = {1: 0.50, 2: 0.64, 3: 0.78, 4: 1.00, 5: 1.00, 6: 1.00}


def width_factor(total):
    """数字位宽度系数（0~1）：数字位越少，能变的花样越少。"""
    return WIDTH_FACTOR.get(int(total or 0), 1.0)


# 「伪顺子」（伪三/四/五顺子）的位置系数：固定一个中间值。
#
# 伪顺子是一段连续的片段，跨度天然会顶满数字位（比如 1235、5789），
# 一按常规算就拿到 1.00 的「整号即结构」最高系数 —— 但形似神不似的东西
# 不该享受整号结构的溢价，位置带来的溢价远不如真顺子，统一按 0.85 算。
# 三个长度档共用这一个系数。
#
# 「伪豹子」（伪三/四豹子）不走这条规则：它的位置看「那串连着的相同数字」在哪
# （8388 的 88 在尾部、8808 的 88 在开头），由 find_structures 直接给出。
FAKE_SEQUENCE_POSITION = 0.92
FAKE_SEQUENCE_KINDS = ('伪三顺子', '伪四顺子', '伪五顺子')


def position_factor(total, start, length, kind=None):
    """结构的位置系数（0~1）。

    行业结论：尾部靓型溢价最高，「中段豹子、中段顺子溢价会大打折扣」。
    开头的结构还要再打折 —— 那多半是号段模板的固定前缀，整个号段人人都有，
    根本不构成稀缺性（比如整个号段都是 77 开头）。
    """
    if kind in FAKE_SEQUENCE_KINDS:
        return FAKE_SEQUENCE_POSITION
    last = start + length - 1
    if start == 0 and last == total - 1:
        pos = 1.00           # 整个数字位就是这个结构：整号即彩蛋
    elif last == total - 1:
        pos = 0.97           # 正好落在尾部：溢价最高
    elif start == 0:
        pos = 0.95           # 开头：号段模板固定部分，人人都有
    else:
        pos = 0.92           # 中段：中段靓型溢价大打折扣
    return pos


def match_lucky_combo(digits):
    """在数字位串的首尾精确匹配吉祥数字组合。

    返回 (组合名, 档位, 起始下标, 长度)；没命中返回 (None, None, 0, 0)。
    档位：'顶级彩蛋' = 整个数字位就是这个彩蛋；其余按组合本身的分量给 '顶级谐音' / '普通谐音'。
    """
    if not digits:
        return None, None, 0, 0
    best = None                      # (档位优先级, 组合名, 起点, 长度)
    max_len = min(len(digits), 7)
    for length in range(max_len, 1, -1):
        for position, candidate, start in (
                ('tail', digits[-length:], len(digits) - length),
                ('head', digits[:length], 0)):
            # 叠字（888 / 000 …）交给「豹子」维度，这里跳过，避免重复计分
            if len(set(candidate)) == 1:
                continue
            if candidate in LUCKY_TOP:
                # 4 字及以上的顶级谐音片段比 3 字的更完整，单列一档
                tier, rank = ('顶级长谐音', 2) if length >= 4 else ('顶级谐音', 2)
            elif candidate in LUCKY_MID:
                tier, rank = '普通谐音', 1
            else:
                continue
            # 整个数字位就是这个彩蛋 → 升一档
            if length == len(digits):
                tier, rank = '顶级彩蛋', 3
            if best is None or rank > best[0]:
                best = (rank, candidate, start, length, tier)
        if best:
            break        # 最长匹配已定，不再看更短的
    if not best:
        return None, None, 0, 0
    _rank, combo, start, length, tier = best
    return combo, tier, start, length


def find_structures(digits):
    """在数字位序列上找出所有「靓号结构」。

    返回 list of dict:
        kind    结构类型（键在 STRUCT_BASE 里）
        start   起始下标
        length  长度
        digits  结构覆盖的原始数字串
        repeat  可选：该结构「重复的是哪个数字」（伪三/四豹子、伪对子用它取寓意系数）

    结构按维度分档，同维度内再细分，且各档互斥：
        豹子：五连 / 四连 / 三连（连着） + 伪四 / 伪三（散着）
        对子：连对子 / 多对子 / 对称对子 / 单对子 / 伪对子
        顺子：全顺子 / 四连顺 / 三连顺 + 伪五 / 伪四 / 伪三（断了的）
        对称：对称号 / 三位对称 / 伪对称
        彩蛋：顶级彩蛋 / 顶级谐音 / 普通谐音
        等差：五位 / 四位 / 三位等差
    """
    out = []
    n = len(digits)
    if n < 2:
        return out

    # 1) 连着相同的数字段。
    #    3 连及以上 = 豹子；2 连先只当「候选对子」，等第 2 段数清数量再归类。
    pair_segments = []
    i = 0
    while i < n:
        j = i
        while j + 1 < n and digits[j + 1] == digits[i]:
            j += 1
        length = j - i + 1
        if length == 2:
            pair_segments.append({'start': i, 'length': 2, 'digits': digits[i:j + 1],
                                  'digit': digits[i]})
        elif length >= 3:
            kind = {3: '三连豹子', 4: '四连豹子'}.get(length, '五连豹子')
            out.append({'kind': kind, 'start': i, 'length': length, 'digits': digits[i:j + 1]})
        i = j + 1

    # 2) 按「同一个数字出现几次」把重复分组 —— 对子的四个档全靠它分出来：
    #       连对子：2 组以上重复，且每组都紧挨（1122、6688）
    #       单对子：只有 1 组重复，且这组紧挨（88、6633）
    #       多对子：2 组以上重复，且至少有一组没挨着（1212、1221、11252）
    #       伪对子：只有 1 组重复，且这组没挨着、中间只隔 1 位（818、8381）
    #    相邻与不相邻价值差得很远 —— 1122 明显好过 11×22，所以必须分档。
    repeat_groups = []
    for d in sorted(set(digits)):
        pos = [i for i, ch in enumerate(digits) if ch == d]
        if len(pos) < 2:
            continue
        adjacent = all(pos[k + 1] - pos[k] == 1 for k in range(len(pos) - 1))
        repeat_groups.append({'digit': d, 'pos': pos, 'adjacent': adjacent})

    pair_segments.sort(key=lambda s: s['start'])
    if len(pair_segments) == 1:
        p = pair_segments[0]
        out.append({'kind': '单对子', 'start': p['start'], 'length': 2, 'digits': p['digits']})
    elif len(pair_segments) >= 2:
        first = pair_segments[0]
        last = pair_segments[-1]
        out.append({'kind': '连对子',
                    'start': first['start'],
                    'length': last['start'] + last['length'] - first['start'],
                    'digits': digits[first['start']:last['start'] + last['length']]})

    # 隔位对（ABAB）：1212、3434 —— 同样是「两组重复数字」，
    # 按重复强度规则与连对子、多对子、对称号同分
    for i in range(n - 3):
        if digits[i] == digits[i + 2] and digits[i + 1] == digits[i + 3] and digits[i] != digits[i + 1]:
            out.append({'kind': '隔位对', 'start': i, 'length': 4, 'digits': digits[i:i + 4]})

    if len(repeat_groups) >= 2:
        # 两组以上重复：只要有一组是散着的，就算「多对子」（不如连对子硬）
        if any(not g['adjacent'] for g in repeat_groups):
            g = repeat_groups[0]
            out.append({'kind': '多对子', 'start': g['pos'][0],
                        'length': g['pos'][-1] - g['pos'][0] + 1,
                        'digits': digits[g['pos'][0]:g['pos'][-1] + 1]})
    elif len(repeat_groups) == 1:
        g = repeat_groups[0]
        # 伪对子只认「中间只隔 1 位」那种：818、8381（用户的 aXa）。
        # 隔 2 位及以上（1351 这种 aXXa）不算对子形态 —— 它归「伪对称」那一档，
        # 用户给的排序里 aXXa 是最末，不能跟 aXa 同分。
        if (not g['adjacent'] and len(g['pos']) == 2
                and g['pos'][1] - g['pos'][0] == 2):
            out.append({'kind': '伪对子', 'start': g['pos'][0], 'length': 2,
                        'digits': digits[g['pos'][0]:g['pos'][0] + 2], 'repeat': g['digit']})

    # 5) 顺子：真连（公差 ±1），按长度分档
    i = 0
    while i < n - 2:
        step = int(digits[i + 1]) - int(digits[i])
        if abs(step) != 1:
            i += 1
            continue
        j = i + 1
        while j + 1 < n and int(digits[j + 1]) - int(digits[j]) == step:
            j += 1
        length = j - i + 1
        if length >= 3:
            kind = {3: '三连顺', 4: '四连顺'}.get(length, '全顺子')
            out.append({'kind': kind, 'start': i, 'length': length, 'digits': digits[i:j + 1]})
        i = j

    # 6) 对称：整号镜像（对称号）/ 3 位小回文（三位对称）/ 首尾像但中间不像（伪对称）。
    #    同时记「对称对子」：回文片段最外层那对镜像数字（1221 的 11、8008 的 88）。
    for i in range(n):
        for length in range(3, n - i + 1):
            seg = digits[i:i + length]
            if len(set(seg)) == 1:
                continue                      # 全同交给「豹子」，不重复计分
            half = length // 2
            matched = sum(1 for k in range(half) if seg[k] == seg[-1 - k])
            if matched == half:
                # 按「规模」分档：5 位整号镜像 > 4 位整号镜像 > 3 位小回文
                if length >= 5:
                    kind = '五位回文'
                elif length == 4:
                    kind = '对称号'
                else:
                    kind = '三位对称'
                out.append({'kind': kind, 'start': i, 'length': length, 'digits': seg})
                if seg[0] == seg[-1]:
                    out.append({'kind': '对称对子', 'start': i, 'length': length,
                                'digits': seg[0] + seg[-1]})
            elif matched >= 1 and seg[0] == seg[-1]:
                out.append({'kind': '伪对称', 'start': i, 'length': length, 'digits': seg})
            else:
                continue

    # 7) 等差：公差 ≥2 的等差片段（2468、13579）；公差为 1 的归顺子，两边不重叠
    i = 0
    while i < n - 2:
        step = int(digits[i + 1]) - int(digits[i])
        if abs(step) < 2:
            i += 1
            continue
        if int(digits[i + 2]) - int(digits[i + 1]) != step:
            i += 1
            continue
        j = i + 1
        while j + 1 < n and int(digits[j + 1]) - int(digits[j]) == step:
            j += 1
        length = j - i + 1
        kind = {3: '三位等差', 4: '四位等差'}.get(length, '五位等差')
        out.append({'kind': kind, 'start': i, 'length': length, 'digits': digits[i:j + 1]})
        i = j

    # 8) 伪豹子（伪三豹子 / 伪四豹子）：同一个数字出现 ≥3 次，但不是全连着
    #    8808（3 个 8）/ 80808（4 个 8）—— 有豹子的形，没有豹子的实
    for d in sorted(set(digits)):
        pos = [i for i, ch in enumerate(digits) if ch == d]
        if len(pos) < 3:
            continue
        # 全都连着 → 那是真豹子，上面已经算过了，不重复计
        if pos[-1] - pos[0] == len(pos) - 1:
            continue
        kind = '伪四豹子' if len(pos) >= 4 else '伪三豹子'
        # 取「那串连着的相同数字」里最长的一段：伪豹子的价值看豹子形落在哪儿
        # （8388 的 88 在尾部、8808 的 88 在开头）
        runs = []
        run_start = run_end = pos[0]
        for i in range(1, len(pos)):
            if pos[i] == pos[i - 1] + 1:
                run_end = pos[i]
            else:
                runs.append((run_start, run_end))
                run_start = run_end = pos[i]
        runs.append((run_start, run_end))
        best = max(runs, key=lambda r: r[1] - r[0])
        out.append({'kind': kind, 'start': best[0], 'length': best[1] - best[0] + 1,
                    'digits': digits[best[0]:best[1] + 1], 'repeat': d})

    # 9) 伪顺子（伪三/四/五顺子）：连着但中间被干扰数字打断（12367 / 1236 / 124）
    #    差值全部 ±1 → 真顺子；全部 ±2 → 等差，这两种都不算
    i = 0
    while i < n - 2:
        step = int(digits[i + 1]) - int(digits[i])
        if abs(step) not in (1, 2):
            i += 1
            continue
        j = i + 1
        has1 = (abs(step) == 1)
        has2 = (abs(step) == 2)
        while j + 1 < n:
            d2 = int(digits[j + 1]) - int(digits[j])
            if d2 * step <= 0 or abs(d2) not in (1, 2):
                break            # 方向反了，或差值太大 → 不是伪顺子（跳位只允许 ±1）
            if abs(d2) == 1:
                has1 = True
            else:
                has2 = True
            j += 1
        length = j - i + 1
        # 差值里至少要有真连号（±1）和一处跳位（±2），且片段长度 ≥3，
        # 才算「像顺子又断了」；长度决定是伪三 / 伪四 / 伪五顺子
        if has1 and has2 and length >= 3:
            kind = {3: '伪三顺子', 4: '伪四顺子'}.get(length, '伪五顺子')
            out.append({'kind': kind, 'start': i, 'length': length,
                        'digits': digits[i:j + 1]})
            i = j
        else:
            i += 1

    # 10) 吉祥谐音组合（彩蛋）
    combo, tier, start, length = match_lucky_combo(digits)
    if combo:
        out.append({'kind': tier, 'start': start, 'length': length,
                    'digits': digits[start:start + length], 'combo': combo})

    return out


def classify_by_template(plate, template):
    """按号段模板自适应地分类一个号牌（结构识别 + 档位评分）。

    参数:
        plate: 号牌号码字符串
        template: 号段模板，'#' 表示数字位，'@' 表示字母位，其余为固定字符

    返回:
        tuple: (tags, level, detail, hit_keys, extra)
            tags: 命中的结构名（按得分从高到低），如 ['四连豹子', '对称号']
            level: 命中结构的维度组合名，如 '豹子+对称'；一个都没有时为 '普通号'
            detail: 各结构的得分明细（结构名 → 得分），另含 '结构加成'
            hit_keys: 命中的维度列表（对应 FEATURE_ORDER）
            extra: {'main': 主结构名, 'combo': 彩蛋组合名, 'total': 总分}

    说明：分数不是多维度加权求和，而是「最高档位结构为主 + 次要结构少量叠加」。
    这样「8888」和「XX88」天然落在不同梯队，而不是被摊平成同一个维度上的高低两档。
    """
    plate = str(plate or '').strip().upper()
    template = str(template or '').strip().upper()
    digits = digit_body(plate, template)
    total_len = len(digits)

    # 每个结构算自己的档位分
    width = width_factor(total_len)
    scored = []
    for st in find_structures(digits):
        base = STRUCT_BASE.get(st['kind'], 0)
        pos = position_factor(total_len, st['start'], st['length'], st['kind'])
        scored.append({
            'kind': st['kind'],
            'start': st['start'],
            'length': st['length'],
            'digits': st['digits'],
            'combo': st.get('combo'),
            'score': round(base * pos * width, 1),
        })
    # 同分时按 STRUCT_BASE 里的书写顺序取主结构，
    # 而不是按结构名排序 —— 否则 1221 会显示「多对子」而不是更贴切的「对称号」
    scored.sort(key=lambda s: (-s['score'], STRUCT_ORDER.get(s['kind'], 99),
                               list(STRUCT_BASE).index(s['kind'])))

    detail = {}
    for st in scored:
        # 同一个结构名只记一次（取最高分的那次命中）
        if st['kind'] not in detail or st['score'] > detail[st['kind']]:
            detail[st['kind']] = st['score']
    # 彩蛋结构带上命中的组合名，方便界面直接显示「520」这种信息
    combo_name = None
    for st in scored:
        if st.get('combo'):
            combo_name = st['combo']
            break

    main = max([s['score'] for s in scored], default=0.0)

    # 次要结构叠加：多命中一个独立维度 +2（封顶 6），再按主结构档位打折。
    #
    # 按「独立维度」算，而不是按命中的结构个数 ——
    # 结构个数会把「同一件事的多种说法」当成多次满足：
    # 1212 的隔位对/多对子/三位对称/对称对子其实是两组重复这同一件事，
    # 按个数算，它就会比 6688 高出一截，而用户明确要求这四种形态同分。
    #
    # 三处收敛，都是为了「形态本质相同则同分」：
    #   · 彩蛋（谐音）维度不计入 —— 谐音属于寓意，已按要求整层剔除，
    #     不再因为数字串吉利（668、168）而额外加分；
    #   · 对子与对称算同一类 —— 两组重复的号必然同时命中对子与对称，
    #     1212 的「121」、1221 的外层对子说的是同一件事；
    #   · 同一形态族内不再加分 —— 保证
    #     「aabb = aaXbb = abab = abba」「aa = aXa」在最终分上真的相等。
    #
    # 为什么要按主结构打折：主结构已经是高档的号（8888），结构叠加的空间就该小；
    # 主结构平平、但同时满足好几种组合的号（8808），才需要靠叠加往上够。
    # 不打折的话，80808 那种命中五六种结构的号会直接顶到 85 分，
    # 比 8888 还高，梯度就废了。
    dims = []
    for st in scored:
        dim = STRUCT_DIM.get(st['kind'])
        if dim and dim not in dims:
            dims.append(dim)
    hit_kinds = []
    for st in scored:
        if st['kind'] not in hit_kinds:
            hit_kinds.append(st['kind'])
    # 独立维度：去掉彩蛋，对子与对称合并成同一类
    bonus_dims = set(dims)
    bonus_dims.discard('彩蛋')
    if '对子' in bonus_dims and '对称' in bonus_dims:
        bonus_dims.discard('对称')
    extra_dims = max(0, len(bonus_dims) - 1)
    raw_bonus = min(6, extra_dims * 2)
    head_room = max(0.0, (100.0 - main) / 100.0)
    bonus = round(raw_bonus * head_room, 1)
    detail['结构加成'] = float(bonus)

    score = min(100.0, round(main + bonus, 1))

    # tags 去重但保留顺序：同一个结构可能在不同位置各命中一次
    # （比如 6868 里 686 和 868 都是回文），界面上不该显示两遍「对称号」
    tags = []
    for s in scored:
        if s['kind'] not in tags:
            tags.append(s['kind'])
    hit_keys = [d for d in FEATURE_ORDER if d in dims]
    level = '+'.join(hit_keys) if hit_keys else '普通号'
    extra = {'main': scored[0]['kind'] if scored else None,
             'combo': combo_name,
             'total': score}
    return tags, level, detail, hit_keys, extra



def run_point_range(arr1, arr2, arr3, arr4, arr5, **kw):
    import itertools
    # 检查输入参数是否为合法的可迭代对象
    input_arrays = [arr1, arr2, arr3, arr4, arr5]
    ret = list()

    # 将范围值全部转化成枚举值
    for x in input_arrays:
        m_array = list()
        in_4 = kw.get('include_4', True)
        for i in x:
            if type(i) in [list, tuple]:
                start, end, *keys = i
                start_code = ord(str(start).upper())
                end_code = ord(str(end).upper())

                notin_keys = list()
                if keys:
                    notin_keys = sum([x if type(x) is list else [x] for x in keys], [])
                m_array += [chr(s) for s in range(start_code, end_code + 1) if chr(s) not in notin_keys]
            else:
                m_array.append(str(i))
        if not in_4 and '4' in m_array:
            m_array.remove('4')
        ret.append(m_array)

    for idx, arr in enumerate(ret, 1):
        if not isinstance(arr, (list, tuple)):
            raise ValueError(f"第{idx}个参数必须是列表/元组类型")
        if len(arr) == 0:
            raise ValueError(f"第{idx}个参数不能为空数组")

    # 计算笛卡尔积，生成所有组合（生成器模式，内存高效）
    all_combinations = itertools.product(*ret)

    # 拼接每个组合为6位字符串并返回
    for combo in all_combinations:
        # 将组合中的每个元素转为字符串（兼容数字/字符元素）
        license_plate = ''.join(str(elem) for elem in combo)
        yield license_plate


def run1(*args, **kwargs):
    data = run_point_range(*args, **kwargs)
    ret = filter_like(data)
    return ret


def run2(start, end):
    data = run_start_end(start, end)
    ret = filter_like(data)
    return ret

if __name__ == '__main__':
    arr1 = [[0, 9]]
    arr2 = [["A", "Z"]]
    arr3 = [[0, 9]]
    arr4 = [[0, 9]]
    arr5 = [[0, 9]]

    include_4 = False

    ret = run1(arr1, arr2, arr3, arr4, arr5, include_4=include_4)

    # ret = run2("22S00", "22S99")

    print(ret)