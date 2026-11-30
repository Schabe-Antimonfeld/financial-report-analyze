"""规则层基线：元数据补全与基于词表的方向识别。

本模块只依赖 ``models`` 与 ``textutil``。``extract_metadata`` 从元数据块
和标题补全机构、标题与发布日期；``extract_opinions`` 依次应用表格单元
格、正文分句与标题规则，合并同一（品种, 合约, 周期）范围，并为没有方向
的正文范围留下 ``no_explicit_view`` 兜底候选，供后续模型兜底使用。
"""
from __future__ import annotations

import datetime
import os
import re
from dataclasses import dataclass, field, replace
from itertools import groupby
from typing import Any

from backend.errors import (
    REASON_DIRECTION_CONFLICT,
    REASON_NO_EXPLICIT_VIEW,
    REASON_TARGET_REVIEW,
)
from backend.institution_profiles import FormatProfile, resolve_profile
from backend.models import (
    Block,
    Evidence,
    Issue,
    RawArticle,
    ReportMetadata,
    RuleResult,
    ScopeResult,
)
from backend.textutil import normalize_text

# 机构后缀、块类型与规则常量。
INSTITUTION_SUFFIXES = ("期货", "证券", "银行", "研究院")
METADATA_KIND = "metadata"
HEADING_KIND = "heading"
TABLE_CELL_KIND = "table_cell"
REPORT_KINDS = (METADATA_KIND, HEADING_KIND)
REASON_NEGATED_VIEW = "negated_view"
REASON_METADATA_REVIEW = "metadata_review"

RANGE_BIASES = {
    "偏强": "bullish",
    "强势": "bullish",
    "走强": "bullish",
    "上行": "bullish",
    "偏弱": "bearish",
    "弱势": "bearish",
    "走弱": "bearish",
    "下行": "bearish",
}

# 方向词表：匹配时按长度降序，保证「震荡偏强」优先于「震荡」。
DIRECTIONS = {
    **{
        f"{prefix}震荡{bias}": direction
        for prefix in ("", "区间", "维持")
        for bias, direction in RANGE_BIASES.items()
    },
    **{f"{bias}震荡": direction for bias, direction in RANGE_BIASES.items()},
    "预计上涨": "bullish",
    "上涨": "bullish",
    "偏强": "bullish",
    "偏多": "bullish",
    "看涨": "bullish",
    "看多": "bullish",
    "易涨难跌": "bullish",
    "走强": "bullish",
    "上行": "bullish",
    "反弹": "bullish",
    "预计下跌": "bearish",
    "下跌": "bearish",
    "偏弱": "bearish",
    "偏空": "bearish",
    "看跌": "bearish",
    "看空": "bearish",
    "易跌难涨": "bearish",
    "走弱": "bearish",
    "下行": "bearish",
    "回落": "bearish",
    "维持震荡": "range",
    "区间震荡": "range",
    "区间波动": "range",
    "窄幅波动": "range",
    "横盘": "range",
    "震荡": "range",
    "震荡运行": "range",
}
DIRECTION_PHRASES = sorted(DIRECTIONS, key=lambda item: (-len(item), item))
DIRECTION_PATTERN = re.compile("|".join(re.escape(phrase) for phrase in DIRECTION_PHRASES))

# 品种词表：别名按长度降序匹配，代码用于合约规范化。
def _product(
    product_id: str,
    name: str,
    aliases: list[str],
    exchange: str,
    code: str,
) -> dict[str, Any]:
    """构造一个品种词表条目。

    :param product_id: 标准品种 ID。
    :param name: 中文名。
    :param aliases: 用于正文匹配的别名。
    :param exchange: 交易所。
    :param code: 合约代码前缀。
    :return: 词表字典。
    """
    return {
        "product_id": product_id,
        "name": name,
        "aliases": aliases,
        "exchange": exchange,
        "code": code,
    }


PRODUCTS: list[dict[str, Any]] = [
    _product("cu", "铜", ["沪铜", "铜"], "SHFE", "CU"),
    _product("al", "铝", ["沪铝", "电解铝", "铝"], "SHFE", "AL"),
    _product("ao", "氧化铝", ["氧化铝"], "SHFE", "AO"),
    _product("zn", "锌", ["沪锌", "锌"], "SHFE", "ZN"),
    _product("pb", "铅", ["沪铅", "铅"], "SHFE", "PB"),
    _product("ni", "镍", ["沪镍", "镍"], "SHFE", "NI"),
    _product("sn", "锡", ["沪锡", "锡"], "SHFE", "SN"),
    _product("au", "黄金", ["沪金", "黄金"], "SHFE", "AU"),
    _product("ag", "白银", ["沪银", "白银"], "SHFE", "AG"),
    _product("rb", "螺纹钢", ["螺纹钢", "螺纹"], "SHFE", "RB"),
    _product("hc", "热卷", ["热轧卷板", "热卷"], "SHFE", "HC"),
    _product("ss", "不锈钢", ["不锈钢"], "SHFE", "SS"),
    _product("bu", "沥青", ["石油沥青", "沥青"], "SHFE", "BU"),
    _product("fu", "燃料油", ["燃料油", "燃油"], "SHFE", "FU"),
    _product("lu", "低硫燃料油", ["低硫燃料油"], "INE", "LU"),
    _product("sp", "纸浆", ["纸浆"], "SHFE", "SP"),
    _product("ru", "天然橡胶", ["天然橡胶", "橡胶", "沪胶"], "SHFE", "RU"),
    _product("br", "丁二烯橡胶", ["丁二烯橡胶", "合成橡胶"], "SHFE", "BR"),
    _product("sc", "原油", ["原油"], "INE", "SC"),
    _product("nr", "20号胶", ["20号胶"], "INE", "NR"),
    _product("bc", "国际铜", ["国际铜"], "INE", "BC"),
    _product("iron_ore", "铁矿石", ["铁矿石", "铁矿", "连铁"], "DCE", "I"),
    _product("j", "焦炭", ["焦炭"], "DCE", "J"),
    _product("jm", "焦煤", ["焦煤"], "DCE", "JM"),
    _product("a", "豆一", ["豆一", "黄大豆一号"], "DCE", "A"),
    _product("b", "豆二", ["豆二", "黄大豆二号"], "DCE", "B"),
    _product("m", "豆粕", ["豆粕"], "DCE", "M"),
    _product("y", "豆油", ["豆油"], "DCE", "Y"),
    _product("p", "棕榈油", ["棕榈油"], "DCE", "P"),
    _product("c", "玉米", ["玉米"], "DCE", "C"),
    _product("cs", "玉米淀粉", ["玉米淀粉", "淀粉"], "DCE", "CS"),
    _product("lh", "生猪", ["生猪"], "DCE", "LH"),
    _product("jd", "鸡蛋", ["鸡蛋"], "DCE", "JD"),
    _product("eg", "乙二醇", ["乙二醇", "MEG", "EG"], "DCE", "EG"),
    _product("pp", "聚丙烯", ["聚丙烯"], "DCE", "PP"),
    _product("l", "聚乙烯", ["聚乙烯", "塑料"], "DCE", "L"),
    _product("v", "聚氯乙烯", ["聚氯乙烯", "PVC"], "DCE", "V"),
    _product("eb", "苯乙烯", ["苯乙烯", "EB"], "DCE", "EB"),
    _product("pg", "液化石油气", ["液化石油气", "LPG"], "DCE", "PG"),
    _product("ma", "甲醇", ["甲醇"], "CZCE", "MA"),
    _product("ta", "PTA", ["精对苯二甲酸", "PTA"], "CZCE", "TA"),
    _product("sr", "白糖", ["白糖", "郑糖"], "CZCE", "SR"),
    _product("cf", "棉花", ["棉花", "郑棉"], "CZCE", "CF"),
    _product("oi", "菜油", ["菜籽油", "菜油"], "CZCE", "OI"),
    _product("rm", "菜粕", ["菜籽粕", "菜粕"], "CZCE", "RM"),
    _product("fg", "玻璃", ["玻璃"], "CZCE", "FG"),
    _product("zc", "动力煤", ["动力煤", "郑煤"], "CZCE", "ZC"),
    _product("sh", "烧碱", ["烧碱"], "CZCE", "SH"),
    _product("px", "对二甲苯", ["对二甲苯", "PX"], "CZCE", "PX"),
    _product("ec", "集运指数（欧线）", ["集运指数（欧线）", "集运指数(欧线)", "集运欧线", "欧线集运"], "INE", "EC"),
    _product("sa", "纯碱", ["纯碱"], "CZCE", "SA"),
    _product("ur", "尿素", ["尿素"], "CZCE", "UR"),
    _product("ap", "苹果", ["苹果"], "CZCE", "AP"),
    _product("cj", "红枣", ["红枣"], "CZCE", "CJ"),
    _product("pk", "花生", ["花生"], "CZCE", "PK"),
    _product("pf", "短纤", ["涤纶短纤", "短纤"], "CZCE", "PF"),
    _product("sm", "锰硅", ["锰硅"], "CZCE", "SM"),
    _product("sf", "硅铁", ["硅铁"], "CZCE", "SF"),
    _product("si", "工业硅", ["工业硅"], "GFEX", "SI"),
    _product("lc", "碳酸锂", ["碳酸锂"], "GFEX", "LC"),
    _product("ps", "多晶硅", ["多晶硅"], "GFEX", "PS"),
    _product("if", "沪深300股指", ["沪深300", "股指", "期指"], "CFFEX", "IF"),
    _product("ih", "上证50股指", ["上证50"], "CFFEX", "IH"),
    _product("ic", "中证500股指", ["中证500"], "CFFEX", "IC"),
    _product("im", "中证1000股指", ["中证1000"], "CFFEX", "IM"),
    _product("t", "十年国债", ["十年国债", "国债"], "CFFEX", "T"),
    _product("tf", "五年国债", ["五年国债"], "CFFEX", "TF"),
    _product("ts", "两年国债", ["两年国债"], "CFFEX", "TS"),
    _product("tl", "三十年国债", ["三十年国债"], "CFFEX", "TL"),
]
PRODUCT_BY_ID = {product["product_id"]: product for product in PRODUCTS}
PRODUCT_BY_CODE = {product["code"]: product for product in PRODUCTS}
PRODUCT_ALIASES: list[tuple[str, str]] = sorted(
    (
        (alias, product["product_id"])
        for product in PRODUCTS
        for alias in product["aliases"]
    ),
    key=lambda item: (-len(item[0]), item[0]),
)
PRODUCT_BY_ALIAS = {alias.upper(): product_id for alias, product_id in PRODUCT_ALIASES}
PRODUCT_PATTERN = re.compile(
    "|".join(
        rf"(?<![A-Za-z]){re.escape(alias)}(?![A-Za-z])" if alias.isascii() else re.escape(alias)
        for alias, _ in PRODUCT_ALIASES
    ),
    re.IGNORECASE,
)

# 周期词表与期限定义。
PERIOD_WORDS = {
    "日内": "intraday",
    "日间": "intraday",
    "短期": "short_term",
    "短线": "short_term",
    "中期": "medium_term",
    "中线": "medium_term",
    "长期": "long_term",
    "本周": "week:this",
    "下周": "week:next",
}
PERIOD_DEFINITIONS = {
    "intraday": "当天",
    "short_term": "<=1w",
    "medium_term": "2w-1mo",
    "long_term": ">1mo",
    "week:this": "本周",
    "week:next": "下周",
    "unspecified": None,
}
PERIOD_MATCH_ORDER = sorted(PERIOD_WORDS, key=lambda item: (-len(item), item))

# 合约、日期与句式模式。
CONTRACT_PATTERN = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{1,3})\s*([0-9]{3,4})(?![A-Za-z0-9])")
DATE_PATTERN = re.compile(
    r"(?<!\d)((?:19|20)\d{2})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})\s*日?(?!\d)"
)
MONTH_DAY = re.compile(r"(\d{1,2})\s*[-/月]\s*(\d{1,2})\s*日?")
SENTENCE_SPLIT = re.compile(r"[。！？!?\n]+")
COMMA_SPLIT = re.compile(r"(?<!\d)[，,]|[，,](?!\d)")
SEGMENT_SPLIT = re.compile(rf"(?:{COMMA_SPLIT.pattern})(?!\s*(?:止损|止盈|参考区间))")
CONDITION_START = r"仅在|如果|只有|除非|若(?!干)"
BRANCH_SPLIT = re.compile(rf"[；;]+|[，,]\s*(?=否则|{CONDITION_START})")
CONDITION_MARKER = re.compile(CONDITION_START)
CONDITION = re.compile(
    rf"(?:{CONDITION_START})(?P<premise>.+?)"
    rf"(?:(?:{COMMA_SPLIT.pattern})\s*(?:那么|则|才|就)?|那么|则|才|就)"
    r"\s*(?P<outlook>.+)$"
)
OTHERWISE = re.compile(r"^否则\s*")
FUNDAMENTAL = re.compile(r"库存|政策|成本|供需|需求|供应|产量|开工|进口|利润|消费|持仓|基本面")
PRICE_SUBJECT = re.compile(
    rf"价格|期价|盘面|行情|[矿金银蛋猪]价|(?:{PRODUCT_PATTERN.pattern})价",
    re.IGNORECASE,
)
PRICE_CONTINUATION = re.compile(r"^(?:价格|期价|盘面|行情)(?:仍|继续)?(?:维持|保持|延续)")
IMPLICIT_PRICE = re.compile(
    r"^(?:(?:预计|预期|展望|短期内?|中期|长期|近期|本周|下周|后市|来看)\s*[:，,]?\s*)*"
    r"(?:价格|期价|盘面|行情|期货价格|主力合约)(?!指数)"
)
NAMED_PRICE_OUTLOOK = re.compile(
    rf"(?:{PRODUCT_PATTERN.pattern})\s*(?:期价|价格|盘面)?\s*"
    r"(?:短期|中期|仍在|仍将|仍|继续|或将|预计|可能)*\s*"
    r"(?:筑底|磨底|盘整|横盘|冲高|下探|探底|强势不改|弱势难改)",
    re.IGNORECASE,
)
RELATIVE_VIEW = re.compile(
    r"强于|弱于|好于|差于|相对强|相对弱|跟随.{0,16}(?:走势|上涨|下跌|上行|下行|回落|反弹)"
)
PERIOD_FIELD = re.compile(r"^(?:日内|短期|中期|长期|本周|下周)\s*(?:观点|方向|展望|预期|判断)?\s*:")
SECTION_PREFIX = r"^(?:[■●◆]\s*|[一二三四五六七八九十0-9]+[、.]\s*)*[【\[]?\s*"
OUTLOOK_LABEL = r"(?:核心|重点|品种|日内|短期|中期|中长期|长期|每日|研究)?观点|后市展望|价格展望|走势判断|策略摘要|预期"
STRATEGY_LABEL = r"操作建议|操作策略|交易建议|交易策略|策略建议|操作思路"
RISK_LABEL = re.compile(
    rf"{SECTION_PREFIX}(?:上行风险|下行风险|风险(?:提示|因素|点)?)\s*(?:[\]】:]+|$)"
)
OUTLOOK_FIELD = re.compile(rf"(?:{OUTLOOK_LABEL})\s*[:】]")
OUTLOOK_SECTION = re.compile(rf"{SECTION_PREFIX}(?:{OUTLOOK_LABEL})\s*[:】]")
STRATEGY_FIELD = re.compile(rf"(?:{STRATEGY_LABEL})\s*[:】]")
SECTION_LABEL = re.compile(
    rf"{SECTION_PREFIX}(?:{OUTLOOK_LABEL}|{STRATEGY_LABEL}|市场分析|基本面|行情回顾)"
    r"\s*(?:[\]】:]+|$)"
)
PRODUCT_SECTION = re.compile(
    rf"{SECTION_PREFIX}(?P<product>[\u4e00-\u9fffA-Za-z0-9]+?)(?:方面\s*:?|[:】\]])$"
)
PRODUCT_FIELD = re.compile(
    rf"{SECTION_PREFIX}(?P<product>[\u4e00-\u9fffA-Za-z0-9]+?)\s*:"
)
PRODUCT_DECLARATION = re.compile(r"^(?:品种|标的|合约)\s*:\s*(?P<value>.+)$")
RECAP_TITLE = re.compile(r"^(?:[【\[]\s*复盘\s*[】\]]|(?:周度|分析师|行情)?复盘(?:\s*[:：]|$))")
NEW_OUTLOOK = re.compile(r"^(?:【|\[)?(?:下周|下期|下月|未来)(?:展望|观点)\s*(?:[:：】\]]|$)")
COMMON_OUTLOOK_FIELDS = (
    "核心观点", "主要观点", "品种观点", "后市展望", "行情展望", "日内观点",
    "短期观点", "中期观点", "长期观点", "下周展望", "下期展望", "下月展望",
    "多空方向", "走势判断", "行情研判", "单边", "单边观点",
)
SECTION_HEADING = re.compile(r"^(?:【[^】]+】|\[[^\]]+\])$")
PERIOD_SECTION = re.compile(
    rf"{SECTION_PREFIX}(?:日内|短期|中期|长期|本周|下周)"
    r"(?:交易逻辑|操作思路|观点|预期|展望|方向|判断)\s*[\]】:]*$"
)
REPORT_TITLE = re.compile(
    r"(?:[\u4e00-\u9fff]{2,12}期货\s*)?(?P<product>.+?)(?:期货)?(?:数据)?"
    r"(?:早评|早报|日报|日评|周报|周评|月报|月评|周度策略)"
    r"(?:\s*\(?\d{4}[\d年月日/.\s-]*\)?)?"
)
TITLE_TOPIC = re.compile(
    rf"(?P<topic>{PRODUCT_PATTERN.pattern})(?:期货)?(?:数据)?"
    r"(?:早评|早报|日报|日评|周报|周评|月报|月评|周度报告|周度策略)"
    r"|(?:全球商品研究|品种研究)\s*[·|：:]\s*(?P<research>.+)$",
    re.IGNORECASE,
)
FORECAST_STANCES = DIRECTIONS | {
    "走势较弱": "bearish", "走势较强": "bullish", "弱势运行": "bearish",
    "强势运行": "bullish", "承压下探": "bearish", "震荡下探": "bearish",
    "震荡下跌": "bearish", "震荡上行": "bullish", "震荡走高": "bullish",
    "区间运行": "range", "区间整理": "range", "区间内运行": "range",
    "振荡": "range", "震荡偏多": "bullish", "震荡偏空": "bearish",
    "震荡调整": "range", "偏稳运行": "range", "偏稳": "range",
    "震荡反弹": "bullish", "震荡走低": "bearish", "震荡回落": "bearish",
    "震荡上扬": "bullish", "弱势整理": "bearish", "强势整理": "bullish",
    "盘整运行": "range", "区间盘整": "range", "走势震荡": "range",
}
FORECAST_PATTERN = "|".join(map(re.escape, sorted(FORECAST_STANCES, key=len, reverse=True)))
HTML_HEADLINE_STANCE = re.compile(
    rf"(?P<subject>{PRODUCT_PATTERN.pattern})(?:主力合约|期货|期价|价格|价)?\s*[:：]?\s*"
    r"(?P<period>短期|短线|中期|中线|中长期|长期|后市)?(?:或将|仍将|或|延续|维持|预计|谨慎)*"
    r"(?P<stance>震荡偏[多空强弱]|偏[多空强弱](?:运行)?|看[多空涨跌]|"
    r"强势运行|弱势运行|(?:宽幅|窄幅)震荡|震荡为主)"
    r"(?:[\s—–-]+[^。；;]*(?:早评|日评|早报|日报|周报|月报)[^。；;]*)?$",
    re.IGNORECASE,
)
HTML_HEADLINE_PRICE = re.compile(
    rf"(?:或致|将使|预计|仍将|或将)(?P<subject>油价|胶价|矿价|棉价|糖价)"
    rf"(?:仍|继续|维持|延续)*(?P<stance>{FORECAST_PATTERN})"
    r"(?:运行|态势|为主)?\s*[-—–]\s*(?:[^。；;]+)$"
)
HTML_PRICE_TOPIC = {
    "油价": {"sc"}, "胶价": {"ru", "nr", "br"}, "矿价": {"iron_ore"},
    "棉价": {"cf"}, "糖价": {"sr"},
}
HTML_METRIC_SUBJECT = re.compile(r"日耗|用量|消费量|成交量|到港量|发运量|库存量|产销量")
HTML_PRICE_REFERENCE = re.compile(r"^(?:价格|期价|期货(?:价格)?|盘面|主力合约)")
HTML_CAUSAL_OUTLOOK = re.compile(
    r"^(?:驱动|带动|支撑|压制)(?:期货(?:价格)?|期价|盘面|主力合约)"
    rf"(?P<stance>{FORECAST_PATTERN})(?:运行)?$"
)
HTML_CONTEXT_BREAK = re.compile(r"现货|基差|价差|^据.{1,16}(?:称|表示|预计)|采访|转述")
HTML_CAUSAL_CONTEXT = re.compile(r"预计|后市|短期|仍|依然|尚|目前|难以")
HTML_OUTLOOK_CUE = re.compile(
    r"^(?:(?:从)?(?:日内|短期|短线|中期|中长期|长期)(?:维度|角度)?(?:看|来看|而言)|"
    r"展望后市|预计)$"
)
HTML_TABLE_PROSE = re.compile(r"[。！？；]")
HTML_RANGE_BOUND = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
HTML_PRICE_RANGE = re.compile(
    rf"^(?:预计|预期|料)(?P<subject>[^，,。；;]{{1,30}}?)"
    rf"(?P<verb>运行区间(?:为|在)?|(?:将|或)?在)"
    rf"(?P<low>{HTML_RANGE_BOUND})\s*(?:[-–—~～至到])\s*(?P<high>{HTML_RANGE_BOUND})"
    r"(?:元(?:/吨)?|点|美元(?:/桶)?)?(?:区间)?(?P<end>运行|震荡|波动)?$"
)
HTML_SECTION_OUTLOOK = re.compile(r"(?:为主|后市|短期|短线|中期|长期|预计|有望)")
HTML_SECTION_LINE = re.compile(r"^(?P<label>[^:：]+)(?P<separator>[:：]\s*)(?P<outlook>.+)$")
HTML_TOPIC_TITLE = re.compile(
    rf"^(?:每日|每周|每月)(?:策略|研判|观点)\s*[:—–-]+\s*"
    rf"(?P<topic>{PRODUCT_PATTERN.pattern})(?:\s*\([\d月日./-]+\))?$",
    re.IGNORECASE,
)
HTML_AUTHOR_STANCE = re.compile(
    r"^(?:因此|综上|我们|整体仍|继续|仍然|仍|维持|保持|谨慎)+"
    r"(?P<stance>看空|看多|看跌|看涨)$"
)
HTML_OUTLOOK_STANCE = re.compile(
    r"^(?:后市|短期|中期|长期)(?:宜|仍宜)?(?:保持|维持)"
    r"(?P<stance>震荡偏[多空强弱])(?:走势|运行|格局|思路)$"
)
HTML_SHARED_STANCE = re.compile(
    r"^(?:[^，,。]{1,18}公布前)?(?P<before>预计|预期|料)?"
    r"(?P<products>金银|黄金(?:和|与|及|、)白银)(?:期货|价格|期价)?"
    r"(?P<after>预计|预期|仍将|将|有望|或将|料将)?"
    r"(?:继续|延续|维持|面临|短期|短线|中期|长期)*"
    rf"(?P<stance>{FORECAST_PATTERN}|回调)(?:走势|格局|运行|为主)?$"
)
HTML_PRICE_SPACE = re.compile(r"^(?P<side>上|下)方仍有(?:一定|进一步的?)?(?:上涨|下跌|上行|下行)?空间$")
HTML_PRICE_MOVE = re.compile(
    r"(?P<subject>油价|胶价|矿价|棉价|糖价)"
    r"(?:(?:短期|后市)(?:将|或将)?面临(?:一定)?(?P<pressure>回调|下行)压力|"
    r"(?:后市)?(?:有望|预计|或将)(?:继续)?(?P<move>冲高|走强|反弹|回落|回调|下探))$"
)
FORECAST_TIME = r"预计|预期|有望|料将|后市|未来|后续|下周|短线|中线|短期|中期|长期|或将"
PAST_SESSION = re.compile(
    r"(?:^|[:】])(?:上周[一二三四五六日天]?|周[一二三四五六日天]|昨日|昨天|上一交易日|上月|隔夜|此前)"
    r"(?:夜盘|早盘|午盘|盘中|开盘|收盘)?$|^(?:夜盘|早盘|午盘|截至收盘)$"
)
OUTLOOK_RESUMES = re.compile(rf"{FORECAST_TIME}|仍将|我们(?:认为|判断)|展望")
FORECAST_WORDS = rf"(?:{FORECAST_TIME}|近期|今日|总体|仍将|大概率|或有|或|将|会|为|以|继续|延续|保持|维持|内|仍|在|宽幅|窄幅|高位|低位)*"
PRICE_NAMES = {"棉价": "cf", "猪价": "lh", "金价": "au", "银价": "ag", "蛋价": "jd", "国际油价": "sc"}
PRICE_FORECAST = re.compile(
    rf"^{FORECAST_WORDS}(?:(?:{PRODUCT_PATTERN.pattern})(?:主力)?(?:合约)?|"
    r"(?:期货)?盘面|期货|主力合约|期价|价格|国际油价|[蛋棉胶糖油矿锂银金猪]价)?"
    rf"(?:期价|价格|价)?{FORECAST_WORDS}"
    rf"(?P<stance>{FORECAST_PATTERN})"
    r"(?:运行|走势|整理|格局|态势|为主|行情|趋势仍在|趋势|的概率较大|的可能性较大)*"
    r"(?:基调(?:不变|维持|(?:不会|难以)(?:有大的|明显)?(?:改变|转变)))?$",
    re.IGNORECASE,
)
PRICE_STANCE = re.compile(
    r"^(?:整体|总体|单边|盘面上?|期价|价格|走势|行情|短线|中线|短期|中期|长期|后市|预计|"
    r"建议以|维持|延续|保持|仍|将|或|以|谨慎|高位|低位|宽幅|窄幅|为|[:：])*"
    rf"(?P<stance>{FORECAST_PATTERN})"
    r"(?P<ending>为主|对待|看待|的思路对待|的观点|思路|格局)$"
)
NON_PRICE_METRIC = re.compile(r"基差|价差|加工费|加工差|汇率|美元指数|利润率|开工率|收益率|升贴水|波动率")
OUTLOOK_SCORE = re.compile(r"\s*\(观点评分\s*:\s*[+-]?\d+(?:\.\d+)?\)\s*$")
MARKET_RECAP = re.compile(
    r"(?:周度|月度|当日|当周|当月|环比|同比)(?:大幅|小幅)?(?:上涨|下跌)"
    r"|(?:价格|油价|金价|银价|现货|报价)(?:大幅|小幅)(?:上涨|下跌)$"
    r"|(?:上涨|下跌)\s*[\d.%]+|是.{0,12}(?:共振|共同作用)下?的结果"
)
SESSION_CLOSE = re.compile(r"(?:收于|收报|报收|收盘(?:价)?(?:为|报|于))\s*\d")
SESSION_CHANGE = re.compile(r"^(?:涨|跌|上涨|下跌|收涨|收跌)\s*\d")
RISK_CAUTION = re.compile(r"^(?:但\s*)?(?:需(?:要)?\s*)?(?:谨防|提防|警惕|防范)")
PUBLICATION_FIELD = re.compile(r"^(?:发布时间|发布日期|发布日|发表时间|published_at|published_on)\s*:")
INSTITUTION_FIELD = re.compile(r"^(?:发布机构|机构|来源|署名)\s*:")
PERIOD_DEFINITION = re.compile(
    r"(短期|中期|长期)\s*(?:为|指|:|\()\s*([1-9][0-9]?|[一二两三四五六七八九])"
    r"(天|日|周|个月|月)\s*(以内|以下|至|到|[-–])"
    r"(?:\s*([1-9][0-9]?|[一二两三四五六七八九])(天|日|周|个月|月))?"
)
DURATION_UNITS = {"天": "d", "日": "d", "周": "w", "个月": "mo", "月": "mo"}
DURATION_NUMBERS = dict(zip("一二三四五六七八九", range(1, 10), strict=True)) | {"两": 2}
FUTURE_PERIOD = re.compile(r"未来([1-9][0-9]?|[一二两三四五六七八九])(天|日|周|个月|月)")
MOVEMENT_PATTERN = re.compile(r"上涨|下跌|走强|走弱|反弹|回落|震荡|偏强|偏弱|涨|跌")
DATED_MOVEMENT = re.compile(r"(?<!\d)\d{1,2}月\d{1,2}日")
STRATEGY_PATTERN = re.compile(
    r"逢高(?:抛空|做空|沽空)|逢低(?:做多|买入|吸纳)|"
    r"区间操作|高抛低吸|止损|止盈|观望|轻仓|短线操作|(?:低位多|高位空)配|"
    r"建议[^:，,。]{0,16}(?:偏多|偏空)操作"
)
NEGATION_PATTERN = re.compile(
    r"不看(?:涨|跌|多|空|好)|不看好|"
    r"不(?:会|太|宜)(?:上涨|下跌|看涨|看跌|看多|看空)|"
    r"未必(?:会)?(?:上涨|下跌|涨|跌)|难以(?:上涨|下跌)|"
    r"不(?:再|会)?(?:上涨|下跌|回落|走强|走弱)|"
    r"(?:缺乏|缺少|没有)(?:上涨|下跌)(?:动力|空间)|"
    r"(?:上涨|下跌)(?:动力|空间)(?:不足|有限)|"
    r"不具备(?:上涨|下跌)(?:条件|动力|空间)?"
)

# 语境、时态与等级标记。
OUTLOOK_MARKERS = (
    "预计",
    "展望",
    "认为",
    "维持",
    "有望",
    "料",
    "将",
    "判断",
    "偏",
    "看",
    "震荡",
    "上涨",
    "下跌",
)
LABELED_STANCE = re.compile(
    r"^(?:(?:预计|或迎来|有望|或将|可能|谨慎|趋势|延续|短期|中期|长期|日内|本周|下周|内|的|[宽窄横]幅)\s*)*"
    rf"(?P<direction>{FORECAST_PATTERN})"
    r"(?:对待|运行|走势|为主|整理|格局)*$"
)
CONTRACT_HEADING = re.compile(
    rf"^\s*(?:\d{{1,2}}[、.\s]*)?(?P<product>{PRODUCT_PATTERN.pattern})"
    r"(?:期货)?主力合约\s*[:：]\s*", re.IGNORECASE,
)
FUTURE_MARKERS = ("预计", "将", "展望", "认为", "有望", "料将", "可能")
PAST_MARKERS = ("昨日", "昨天", "上一交易日", "此前", "上周", "上月", "夜盘", "早盘", "盘中", "曾")
PARAGRAPH_GRADE_MARKERS = ("后市", "展望", "核心逻辑")
ANALYSIS_SIGNAL = re.compile(
    r"增加|下降|减少|回落|增长|下滑|维持|恢复|改善|放缓|趋弱|转弱|偏紧|宽松|"
    r"收窄|扩大|累积|累库|去库|紧张|充裕|受限|不足|承压|支撑|延续|上调|下调"
)
NON_ANALYSIS = re.compile(
    r"^(?:图\s*\d+|表\s*\d+|数据来源|资料来源|免责声明|联系人)|[.…]{4,}"
)
GRADE_RANK = {"A": 0, "B": 1, "C": 2, "D": 3}
MAX_EVIDENCE = 3


@dataclass
class _Segment:
    """一个用于匹配的文本片段。

    :param quote: 原文中的精确子串，用于证据引文。
    :param normalized: 匹配副本。
    """

    quote: str
    normalized: str
    context: str | None = None
    price_context: bool = False


@dataclass
class _Candidate:
    """分句级方向候选。

    :param direction: 方向或 ``None``。
    :param grade: 证据等级 A/B/C/D。
    :param order: 首块阅读顺序，用于稳定排序。
    :param evidence: 该候选携带的证据。
    :param statement_type: 陈述类型。
    :param review_state: 覆盖默认复核状态。
    :param reason_code: 覆盖默认原因码。
    :param conditions: 条件分支。
    """

    direction: str | None
    grade: str
    order: int
    evidence: list[Evidence] = field(default_factory=list)
    statement_type: str = "unconditional"
    review_state: str | None = None
    reason_code: str | None = None
    conditions: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class _Branch:
    """条件句的一个方向分支。

    :param product_id: 品种。
    :param contract: 规范合约或 ``None``。
    :param period_key: 周期键。
    :param period_text: 周期原文。
    :param period_definition: 期限定义。
    :param direction: 分支方向。
    :param quote: 分支原文。
    :param grade: 证据等级。
    """

    product_id: str
    contract: str | None
    period_key: str
    period_text: str | None
    period_definition: str | None
    direction: str
    premise: str
    quote: str
    grade: str


@dataclass
class _ScopeBucket:
    """同一 scope_id 下的候选、附带证据与兜底块。

    :param product_id: 品种。
    :param contract: 规范合约或 ``None``。
    :param period_key: 周期键。
    :param period_text: 周期原文。
    :param period_definition: 期限定义。
    :param target_reliable: 目标是否可靠。
    :param creation: 创建序号，用于稳定排序。
    :param candidates: 方向候选。
    :param attachments: 操作建议等附带证据。
    :param fallback_only: 是否仅为兜底候选。
    :param fallback_blocks: 兜底原文块。
    """

    product_id: str
    contract: str | None
    period_key: str
    period_text: str | None = None
    period_definition: str | None = None
    target_reliable: bool = True
    creation: int = 0
    candidates: list[_Candidate] = field(default_factory=list)
    attachments: list[Evidence] = field(default_factory=list)
    fallback_only: bool = False
    fallback_blocks: list[Block] = field(default_factory=list)

    @property
    def scope_id(self) -> str:
        """返回业务键字符串。

        :return: ``品种|合约|周期``。
        """
        return _scope_id(self.product_id, self.contract, self.period_key)


class _RuleState:
    """规则提取过程中的可变状态。"""

    def __init__(self, definitions: dict[str, str]) -> None:
        """初始化空状态。"""
        self.buckets: dict[str, _ScopeBucket] = {}
        self.issues: list[Issue] = []
        self.issue_keys: set[tuple[str, str]] = set()
        self.creation = 0
        self.definitions = definitions
        self.report_product: str | None = None
        self.reasons: list[tuple[str, Block, Evidence]] = []
        self.fallback: dict[
            tuple[str, str | None, str], tuple[str | None, list[tuple[bool, Block]]]
        ] = {}

    def period_definition(self, period_key: str) -> str | None:
        return self.definitions.get(period_key, PERIOD_DEFINITIONS.get(period_key))

    def bucket(
        self,
        product_id: str,
        contract: str | None,
        period_key: str,
        period_text: str | None,
        period_definition: str | None,
    ) -> _ScopeBucket:
        """取得或创建范围桶。

        :param product_id: 品种。
        :param contract: 规范合约或 ``None``。
        :param period_key: 周期键。
        :param period_text: 周期原文。
        :param period_definition: 期限定义。
        :return: 已存在的或新建的范围桶。
        """
        key = _scope_id(product_id, contract, period_key)
        bucket = self.buckets.get(key)
        if bucket is None:
            self.creation += 1
            bucket = _ScopeBucket(
                product_id=product_id,
                contract=contract,
                period_key=period_key,
                period_text=period_text,
                period_definition=period_definition,
                creation=self.creation,
            )
            self.buckets[key] = bucket
        elif bucket.period_text is None:
            bucket.period_text = period_text
        return bucket

    def add_issue(self, code: str, detail: str) -> None:
        """按（代码, 说明）去重追加问题。

        :param code: 问题代码。
        :param detail: 中文说明。
        :return: ``None``。
        """
        key = (code, detail)
        if key in self.issue_keys:
            return
        self.issue_keys.add(key)
        self.issues.append(Issue(code=code, page=None, detail=detail))


def extract_metadata(article: RawArticle, blocks: list[Block]) -> ReportMetadata:
    """从元数据块与标题补全报告元数据。

    :param article: 原文记录，提供采集日期与机构提示。
    :param blocks: 解析得到的块，按 ``order`` 排序后使用。
    :return: 不虚构日期或机构的报告元数据。
    """
    ordered = sorted(
        (block for block in blocks
         if (block.raw_article_id, block.content_hash) == (article.article_id, article.content_hash)),
        key=lambda block: block.order,
    )
    metadata = ReportMetadata(collected_on=article.collected_on)
    sources: dict[str, Any] = {}
    issues: list[Issue] = []
    hint = (article.institution_hint or "").strip()
    institution, institution_block, institution_values = _find_institution(
        ordered,
        article,
    )
    if institution:
        metadata.institution = institution
        if institution_block is not None:
            sources["institution"] = {"block_id": institution_block.block_id}
        else:
            sources["institution"] = {"source": "institution_hint"}
    if len(institution_values) > 1:
        detail = "机构表述不一致：" + "、".join(institution_values)
        issues.append(Issue(code=REASON_METADATA_REVIEW, page=None, detail=detail))
    if hint and institution_values and not any(
        hint in value or value in hint for value in institution_values
    ):
        detail = f"机构提示与正文不一致：{hint} / {institution_values[0]}"
        issues.append(Issue(code=REASON_METADATA_REVIEW, page=None, detail=detail))

    # 标题优先取第一个标题块，否则退回文件名主干。
    heading_blocks = [
        block for block in ordered if block.kind == HEADING_KIND and block.text.strip()
    ]
    filename_title = _filename_stem(article.relative_path)
    title_text = ""
    if heading_blocks:
        first_heading = next(
            (block for block in heading_blocks if block.location.get("report_headline")),
            heading_blocks[0],
        )
        title_text = first_heading.text.strip()
        metadata.title = title_text
        sources["title"] = {"block_id": first_heading.block_id}
    elif filename_title:
        title_text = filename_title
        metadata.title = title_text
        sources["title"] = {"source": "filename"}

    date_candidates = _publication_dates(ordered, article.collected_on)
    if heading_blocks:
        for value in _find_dates(title_text):
            date_candidates.append((value, "title", dict(sources["title"])))
    if date_candidates:
        metadata.published_on, metadata.date_source, sources["published_on"] = date_candidates[0]
        distinct = sorted({value for value, _source, _location in date_candidates})
        if len(distinct) > 1:
            detail = "发布日期不一致：" + "、".join(item.isoformat() for item in distinct)
            issues.append(Issue(code=REASON_METADATA_REVIEW, page=None, detail=detail))
    elif article.collected_on is not None:
        metadata.published_on = article.collected_on
        metadata.date_source = "directory"
        sources["published_on"] = {"source": "directory"}

    metadata.issues = issues
    metadata.field_sources = sources
    return metadata


def _publication_dates(
    blocks: list[Block], collected: datetime.date | None
) -> list[tuple[datetime.date, str, dict[str, Any]]]:
    dates = []
    for block in blocks:
        if block.kind != METADATA_KIND:
            continue
        text = normalize_text(block.text)
        field = PUBLICATION_FIELD.match(text)
        if field is None and block.location.get("field") not in {
            "publication", "published_at", "published_on", "article:published_time"
        }:
            continue
        value = text[field.end():].strip() if field else text
        source = {"block_id": block.block_id, "text": block.text}
        try:
            timestamp = datetime.datetime.fromisoformat(value)
        except ValueError:
            dates.extend((value, "publication", source) for value in _find_dates(value))
            month_day = MONTH_DAY.fullmatch(value)
            if collected and month_day and tuple(map(int, month_day.groups())) == (collected.month, collected.day):
                dates.append((collected, "publication", {**source, "year_inferred_from": "directory"}))
        else:
            if timestamp.tzinfo is not None:
                timestamp = timestamp.astimezone(datetime.timezone(datetime.timedelta(hours=8)))
            dates.append((timestamp.date(), "publication", source))
    return dates


def extract_opinions(blocks: list[Block], metadata: ReportMetadata) -> RuleResult:
    """按规则识别各（品种, 合约, 周期）范围的观点。

    :param blocks: 解析得到的块，按 ``order`` 顺序处理。
    :param metadata: 报告标题用于补全单品种展望的目标。
    :return: 范围结果与问题列表。
    """
    ordered = sorted(blocks, key=lambda block: block.order)
    state = _RuleState(_period_definitions(ordered))
    sources = groupby(ordered, key=lambda block: (block.raw_article_id, block.content_hash))
    for index, (_, group) in enumerate(sources):
        source_blocks = list(group)
        title = metadata.title if index == 0 else None
        file_format = next(
            (block.location["format"] for block in source_blocks if block.location.get("format")),
            None,
        )
        issuer, profile = resolve_profile(metadata.institution if index == 0 else None, title, file_format)
        state.report_product = _report_product(title, source_blocks)
        headline = next((block for block in source_blocks if block.location.get("report_headline")), None)
        if headline and (match := HTML_HEADLINE_STANCE.search(headline.normalized)
                          or HTML_HEADLINE_PRICE.search(headline.normalized)):
            products = _mentioned_products(headline.normalized)
            if allowed := HTML_PRICE_TOPIC.get(match["subject"]):
                topic = TITLE_TOPIC.search(headline.normalized[match.end("stance"):])
                named = PRODUCT_BY_ALIAS.get((topic["topic"] or "").upper()) if topic else None
                products = {named} if named in allowed and products == {named} else set()
            if len(products) == 1 and not (
                RECAP_TITLE.match(headline.normalized)
                or _is_past_background(headline.normalized[:match.end("stance")])
            ):
                product = next(iter(products))
                state.report_product = state.report_product or product
                term = match.groupdict().get("period") or ""
                period, label = _period_pair(term) or ("unspecified", None)
                if term == "中长期":
                    label = term
                stance = match["stance"].removesuffix("运行")
                direction = FORECAST_STANCES.get(match["stance"]) or FORECAST_STANCES.get(stance)
                if direction and _has_location(headline.location):
                    bucket = state.bucket(product, None, period, label, state.period_definition(period))
                    bucket.target_reliable = True
                    evidence = _evidence(headline, headline.text, "outlook", "html_headline", "C", None)
                    bucket.candidates.append(_Candidate(direction, "C", headline.order, [evidence]))
        _apply_blocks(source_blocks, state, issuer, profile, title)
    _apply_fallback(state)
    _attach_reasons(state)
    block_orders = {block.block_id: block.order for block in ordered}
    scopes = _finalize(state, block_orders)
    for scope in scopes:
        if scope.reason_code == REASON_DIRECTION_CONFLICT:
            state.add_issue(
                REASON_DIRECTION_CONFLICT,
                f"{scope.scope_id} 存在同级相反方向",
            )
    if not any(block.kind != METADATA_KIND and block.text.strip() for block in ordered):
        state.add_issue("no_content", "未找到可读正文")
    return RuleResult(scopes=scopes, issues=state.issues)


def _apply_blocks(
    blocks: list[Block],
    state: _RuleState,
    issuer: str | None,
    profile: FormatProfile | None,
    title: str | None,
) -> None:
    fields = set(COMMON_OUTLOOK_FIELDS)
    if profile:
        fields.update(profile.outlook_fields)
    labels = "|".join(sorted(map(re.escape, fields), key=lambda value: (-len(value), value)))
    outlook_field = re.compile(rf"^\s*(?:[■●◆]\s*)?(?:[【\[])?(?P<label>{labels})\s*(?:[:：】\]]+|$)")
    recap = any(RECAP_TITLE.match(normalize_text(value)) for value in [
        title or "", *(block.text for block in blocks[:12]),
    ])
    if issuer == "华融融达" and state.report_product is None:
        contracts = [_find_contract(block.normalized) for block in blocks[:24]]
        products = {_contract_product(contract) for contract in contracts if contract is not None}
        mentions = _mentioned_products(" ".join(block.normalized for block in blocks[:24]))
        if len(products) == 1 and not mentions - products:
            state.report_product = products.pop()
    table_aliases = (
        {"棕榈": "p"}
        if issuer == "宝城期货" and profile and "period_table" in profile.layouts
        else {}
    )
    risk_section = False
    previous_page = None
    section_product = None
    section_period = None
    pending = None
    for block in blocks:
        page = block.location.get("page")
        if recap:
            if not NEW_OUTLOOK.match(block.normalized):
                continue
            recap = False
        if block.location.get("format") == "html" and (topic := HTML_TOPIC_TITLE.fullmatch(block.normalized)):
            section_product = PRODUCT_BY_ALIAS[topic["topic"].upper()]
            risk_section = False
            section_period = pending = None
            continue
        section = PRODUCT_SECTION.match(block.normalized)
        label = section or PRODUCT_FIELD.match(block.normalized)
        product_id = PRODUCT_BY_ALIAS.get(label["product"].upper()) if label else None
        if product_id is None and block.kind in (HEADING_KIND, "paragraph"):
            bare = block.normalized.removesuffix("期货")
            if bare and bare in PRODUCT_BY_ALIAS and (
                page is not None or block.kind == HEADING_KIND
            ):
                product_id = PRODUCT_BY_ALIAS[bare]
        role = SECTION_LABEL.match(block.normalized)
        raw = block.text.strip()
        field = outlook_field.match(raw)
        if page != previous_page or (block.kind == HEADING_KIND and not (field or role)):
            section_product = section_period = None
            risk_section = False
            if page != previous_page:
                pending = None
        if product_id or role or field:
            risk_section = False
        if SECTION_HEADING.fullmatch(block.normalized) and not (product_id or role or field):
            section_product = section_period = None
        previous_page = page
        if risk := RISK_LABEL.match(block.normalized):
            risk_section = risk_section or risk.end() == len(block.normalized)
        if risk or risk_section or any(
            RISK_LABEL.match(normalize_text(heading)) for heading in block.heading_path
        ):
            pending = None
            continue
        if block.kind == TABLE_CELL_KIND:
            if block.table:
                if (
                    block.location.get("format") == "html"
                    and not block.table.get("headers")
                    and not block.table.get("row_label")
                    and HTML_TABLE_PROSE.search(block.text)
                    and (table_product := _heading_product(block.heading_path) or state.report_product)
                ):
                    _apply_text_block(block, state, table_product, None, set(), forecast_only=True)
                else:
                    _apply_table_cell(block, state, table_aliases)
            pending = None
            continue
        if block.kind == METADATA_KIND or not block.text.strip():
            continue
        if named := CONTRACT_HEADING.match(raw):
            section_product = PRODUCT_BY_ALIAS[named["product"].upper()]
            section_period = pending = None
            body = raw[named.end():].strip()
            if not body or (LABELED_STANCE.fullmatch(normalize_text(body)) and
                            _apply_labeled_outlook(block, body, section_product, None,
                                                   "", state, raw[:named.end()])):
                continue
        if declaration := PRODUCT_DECLARATION.fullmatch(block.normalized):
            value = declaration["value"]
            detected = _mentioned_products(value)
            if len(detected) == 1:
                section_product, section_period = detected.pop(), None
                pending = None
                continue
        if product_id is not None:
            section_product, section_period = product_id, None
            pending = None
            if section:
                continue
        if PERIOD_SECTION.match(block.normalized):
            section_period = _period_pair(block.normalized)
            pending = field["label"] if field else None
            continue
        if field and not raw[field.end():].strip():
            pending = field["label"]
            continue
        heading_field = (
            outlook_field.fullmatch(block.heading_path[-1].strip()) if block.heading_path else None
        )
        current_field = field or heading_field
        field_name = current_field["label"] if current_field else pending
        recognized: set[str] = set()
        if field_name and (field or not role):
            body = raw[field.end():].lstrip() if field else raw
            prefix = raw[:len(raw) - len(body)] if field else ""
            recognized = _apply_labeled_outlook(
                block, body, section_product, section_period, field_name, state, prefix,
            )
            if field:
                recognized.update(prefix + quote for quote in tuple(recognized))
        if product_id is not None and label and block.location.get("format") == "html":
            first_line = raw.splitlines()[0].strip()
            if (
                (line := HTML_SECTION_LINE.fullmatch(first_line))
                and PRODUCT_BY_ALIAS.get(normalize_text(line["label"]).upper()) == product_id
                and HTML_SECTION_OUTLOOK.search(line["outlook"])
                and LABELED_STANCE.fullmatch(normalize_text(line["outlook"]))
                and _apply_labeled_outlook(
                    block, line["outlook"], product_id, section_period,
                    "", state, first_line[:line.start("outlook")],
                )
            ):
                recognized.add(first_line)
        pending = None
        _apply_text_block(block, state, section_product, section_period, recognized)


def _outlook_segments(sentence: str) -> list[str]:
    """Carry a standalone past-session label over subsequent comma-separated clauses."""
    parts = []
    past = False
    for piece in SEGMENT_SPLIT.split(sentence):
        quote = piece.strip()
        text = normalize_text(quote)
        if PAST_SESSION.search(text):
            past = True
        elif past and (OUTLOOK_RESUMES.search(text) or OUTLOOK_FIELD.search(text)):
            past = False
        if quote and not past:
            parts.append(quote)
    return parts


def _apply_labeled_outlook(
    block: Block,
    text: str,
    section_product: str | None,
    section_period: tuple[str, str] | None,
    field_name: str,
    state: _RuleState,
    prefix: str,
) -> set[str]:
    """Read explicit price stances in a named section, preserving the source quote."""
    if not _has_location(block.location):
        return set()
    processed = set()
    heading = section_product or _heading_product(block.heading_path) or state.report_product
    heading_period = _period_pair(field_name) or _heading_period(block.heading_path) or section_period
    for sentence in SENTENCE_SPLIT.split(text):
        if CONDITION_MARKER.search(sentence):
            continue
        for quote in _outlook_segments(sentence):
            normalized = normalize_text(quote)
            contract = _find_contract(normalized)
            if contract and (contract_match := CONTRACT_PATTERN.match(normalized)):
                normalized = normalized[contract_match.end():].lstrip(" :")
            product = _contract_product(contract)
            if named := PRODUCT_PATTERN.match(normalized):
                product = product or PRODUCT_BY_ALIAS[named[0].upper()]
                normalized = normalized[named.end():].lstrip(" :")
            product = product or heading
            stance = LABELED_STANCE.fullmatch(normalized)
            if stance is None and block.location.get("format") == "html" and field_name in {
                "核心观点", "主要观点", "品种观点",
            }:
                stance = LABELED_STANCE.fullmatch(normalized.partition(" ")[0])
            if product is None or stance is None:
                continue
            period, period_text = _resolve_period(normalize_text(quote), heading_period)
            duplicate = not contract and any(
                bucket.product_id == product and bucket.contract and bucket.period_key == period
                and any(item.grade == "A" for item in bucket.candidates)
                for bucket in state.buckets.values()
            )
            if not duplicate:
                bucket = state.bucket(product, contract, period, period_text, state.period_definition(period))
                bucket.target_reliable = True
                full_quote = prefix + quote if text.startswith(quote) else quote
                evidence = _evidence(block, full_quote, "outlook", "labeled_price_view", "B", contract)
                bucket.candidates.append(_Candidate(
                    direction=FORECAST_STANCES[stance["direction"]], grade="B",
                    order=block.order, evidence=[evidence],
                ))
            processed.add(quote)
    return processed


def _report_product(title: str | None, blocks: list[Block]) -> str | None:
    candidates = [title or ""]
    candidates.extend(
        block.text for block in blocks[:12]
        if block.location.get("page") in (None, 1) and block.kind != TABLE_CELL_KIND
    )
    products = set()
    for candidate in candidates:
        match = REPORT_TITLE.fullmatch(normalize_text(candidate))
        if match and (product := PRODUCT_BY_ALIAS.get(match["product"].strip().upper())):
            products.add(product)
        elif len(candidate) <= 85 and (topic := TITLE_TOPIC.search(normalize_text(candidate))):
            named = _mentioned_products(normalize_text(candidate))
            if len(named) > 1:
                return None
            if len(named) == 1:
                products.update(named)
    for block in blocks[:18]:
        if block.location.get("format") == "html" and (topic := HTML_TOPIC_TITLE.fullmatch(block.normalized)):
            products.add(PRODUCT_BY_ALIAS[topic["topic"].upper()])
    return products.pop() if len(products) == 1 else None


def _period_definitions(blocks: list[Block]) -> dict[str, str]:
    definitions = {}
    for block in blocks:
        for name, number, unit, relation, end, end_unit in PERIOD_DEFINITION.findall(normalize_text(block.text)):
            start = f"{DURATION_NUMBERS.get(number, number)}{DURATION_UNITS[unit]}"
            if relation in ("以内", "以下"):
                definitions.setdefault(PERIOD_WORDS[name], f"<={start}")
            elif end:
                finish = f"{DURATION_NUMBERS.get(end, end)}{DURATION_UNITS[end_unit]}"
                definitions.setdefault(PERIOD_WORDS[name], f"{start}–{finish}")
    return definitions


def direction_matches(clause: str) -> list[tuple[str, str]]:
    """按最长优先匹配方向词。

    :param clause: 已规范化的分句或原文。
    :return: ``[(词, 方向)]``，按出现顺序排列。
    """
    return [
        (match.group(0), DIRECTIONS[match.group(0)])
        for match in DIRECTION_PATTERN.finditer(clause)
    ]


def _apply_table_cell(block: Block, state: _RuleState, aliases: dict[str, str]) -> None:
    """规则 A：从表格单元格提取明确观点。

    :param block: ``table_cell`` 块。
    :param state: 规则状态。
    :return: ``None``。
    """
    table = block.table or {}
    headers = table.get("headers") or []
    row_label = normalize_text(str(table.get("row_label") or ""))
    product_id = aliases.get(row_label) or _match_product(row_label)
    if product_id is None:
        product_id = _match_product(normalize_text(block.text))
    raw_contract = str(table.get("contract_text") or "")
    contract = _normalize_contract(raw_contract, product_id)
    if contract is None and row_label:
        contract = _contract_from_row_label(row_label, product_id)
    prefix_product = _contract_product(contract)
    if product_id is None:
        product_id = prefix_product
    if product_id is None:
        return
    if prefix_product is not None and prefix_product != product_id:
        contract = None
    header_text = ""
    if headers:
        raw_header = headers[-1]
        if isinstance(raw_header, (list, tuple)):
            raw_header = raw_header[-1] if raw_header else ""
        header_text = str(raw_header or "").strip()
    if normalize_text(header_text) in {"品种", "合约", "标的", "名称", "代码"}:
        return
    if header_text in {"分析要点", "观点及操作建议"}:
        targets = _mentioned_products(row_label)
        for sentence in SENTENCE_SPLIT.split(block.text):
            if CONDITION_MARKER.search(sentence):
                continue
            for quote in _outlook_segments(sentence):
                text = normalize_text(quote)
                if not re.search(FORECAST_TIME, text):
                    continue
                named = _mentioned_products(text)
                if named and targets and not named <= targets:
                    continue
                subject = next(iter(targets)) if len(targets) == 1 else None
                if subject is None and len(named) != 1:
                    continue
                _apply_segment(block, _Segment(quote, text), subject, None, "C", False,
                               state, section_product=subject, sentence_product=None)
        return
    period_key, _word = _period_pair(header_text) or ("unspecified", None)
    period_definition = table.get("period_definition")
    if not period_definition:
        period_definition = state.period_definition(period_key)
    text = block.normalized or normalize_text(block.text)
    if NEGATION_PATTERN.search(text) or RELATIVE_VIEW.search(text) or CONDITION_MARKER.search(text):
        return
    matches = direction_matches(text)
    if STRATEGY_PATTERN.search(text) and not matches:
        _attach_strategy(
            block, _Segment(block.text, text), product_id, contract, period_key,
            header_text or None, "A", state,
        )
        return
    if not matches:
        return
    if len({direction for _, direction in matches}) > 1:
        state.add_issue("table_direction_review", block.text)
        return
    bucket = state.bucket(
        product_id,
        contract,
        period_key,
        header_text or None,
        period_definition,
    )
    bucket.target_reliable = True
    evidence = _evidence(
        block,
        block.text,
        "outlook",
        "table_direction",
        "A",
        contract,
    )
    bucket.candidates.append(
        _Candidate(
            direction=matches[0][1],
            grade="A",
            order=block.order,
            evidence=[evidence],
        )
    )


def _apply_text_block(
    block: Block,
    state: _RuleState,
    section_product: str | None,
    section_period: tuple[str, str] | None,
    recognized: set[str],
    *,
    forecast_only: bool = False,
) -> None:
    """规则 B/C/D：对正文或标题逐句提取方向候选。

    :param block: 正文、标题或其他文本块。
    :param state: 规则状态。
    :param section_product: 当前小节品种。
    :param section_period: 当前小节周期。
    :return: ``None``。
    """
    heading_product = _heading_product(block.heading_path)
    heading_period = _heading_period(block.heading_path) or section_period
    is_heading = block.kind == HEADING_KIND
    grade = _block_grade(block, is_heading, heading_product is not None)
    branches: dict[str, list[_Branch]] = {}
    for sentence in SENTENCE_SPLIT.split(block.text):
        normalized = normalize_text(sentence)
        if RISK_LABEL.match(normalized):
            continue
        sentence_grade = "B" if grade == "C" and OUTLOOK_SECTION.match(normalized) else grade
        previous = None
        for part in BRANCH_SPLIT.split(sentence):
            quote = part.strip()
            if not quote:
                continue
            condition = CONDITION.search(quote) or OTHERWISE.match(quote)
            if condition:
                if forecast_only:
                    continue
                previous = _collect_branch(
                    block, quote, condition, previous, heading_product or section_product,
                    heading_period, grade, is_heading, branches, state,
                )
                continue
            if CONDITION_MARKER.search(quote):
                state.add_issue("condition_unresolved", quote)
                previous = None
                continue
            previous = None
            products = _mentioned_products(normalize_text(quote))
            sentence_product = _sentence_product(quote, products)
            current_product = section_product if not products - {section_product} else None
            contextual_product = None
            antecedent = None
            outlook_cue = None
            cue_start = 0
            previous_text = None
            use_context = block.location.get("format") == "html" and not is_heading and len(products) == 1
            pieces = _outlook_segments(quote)
            closing = next(
                (index for index, piece in enumerate(pieces) if SESSION_CLOSE.search(normalize_text(piece))),
                None,
            )
            for index, segment_quote in enumerate(pieces):
                if segment_quote in recognized:
                    continue
                segment_text = normalize_text(segment_quote)
                if not segment_text:
                    continue
                if RISK_LABEL.match(segment_text):
                    break
                if block.location.get("format") == "html" and HTML_OUTLOOK_CUE.fullmatch(segment_text):
                    outlook_cue = segment_text
                    cue_start = quote.find(segment_quote)
                    continue
                if RISK_CAUTION.match(segment_text) or (
                    closing is not None
                    and (index <= closing or SESSION_CHANGE.match(segment_text))
                    and not any(marker in segment_text for marker in FUTURE_MARKERS)
                    and not STRATEGY_PATTERN.search(segment_text)
                ):
                    continue
                candidate_product = sentence_product
                context = None
                price_context = False
                if outlook_cue:
                    end = quote.find(segment_quote, cue_start) + len(segment_quote)
                    context = quote[cue_start:end]
                if use_context:
                    named = _mentioned_products(segment_text)
                    causal = HTML_CAUSAL_OUTLOOK.fullmatch(segment_text)
                    if HTML_CONTEXT_BREAK.search(segment_text):
                        contextual_product = antecedent = None
                    elif named:
                        contextual_product = next(iter(named)) if len(named) == 1 else None
                        antecedent = segment_text
                    elif contextual_product and (
                        HTML_PRICE_REFERENCE.match(segment_text) or
                        (causal and antecedent and HTML_CAUSAL_CONTEXT.search(antecedent)
                         and not any(marker in antecedent for marker in PAST_MARKERS))
                    ):
                        candidate_product = contextual_product
                        context = context or quote
                if (
                    block.location.get("format") == "html" and not is_heading and previous_text
                    and PRICE_SUBJECT.search(previous_text) and not HTML_CONTEXT_BREAK.search(previous_text)
                    and not _is_past_background(previous_text) and not any(
                        marker in previous_text for marker in PAST_MARKERS
                    )
                    and HTML_PRICE_SPACE.fullmatch(segment_text)
                ):
                    prior = _mentioned_products(previous_text)
                    if len(prior) <= 1:
                        price_context = True
                        context = quote
                        candidate_product = next(iter(prior), candidate_product)
                _apply_segment(
                    block, _Segment(segment_quote, segment_text, context, price_context),
                    heading_product, heading_period, sentence_grade, is_heading, state,
                    section_product=current_product, sentence_product=candidate_product,
                    outlook_cue=outlook_cue, forecast_only=forecast_only,
                )
                outlook_cue = None
                previous_text = segment_text
    _emit_branches(block, branches, state)


def _apply_segment(
    block: Block,
    segment: _Segment,
    heading_product: str | None,
    heading_period: tuple[str, str] | None,
    grade: str,
    is_heading: bool,
    state: _RuleState,
    *,
    section_product: str | None,
    sentence_product: str | None,
    outlook_cue: str | None = None,
    forecast_only: bool = False,
) -> None:
    """处理一个普通分句（规则 B/C/D）。

    :param block: 所属块。
    :param segment: 分句。
    :param heading_product: 标题路径中的品种。
    :param heading_period: 标题路径中的周期。
    :param grade: 等级。
    :param is_heading: 是否标题块。
    :param state: 规则状态。
    :param section_product: 由正文的独立品种标签确认的小节品种。
    :param sentence_product: 同一句话中唯一提及的品种。
    :return: ``None``。
    """
    text = segment.normalized.lstrip("Ø◼●■◆⚫ ").strip()
    is_html = block.location.get("format") == "html"
    if (outlook_cue or forecast_only) and HTML_CONTEXT_BREAK.search(text):
        return
    if _is_past_background(text) or NON_ANALYSIS.search(text):
        return
    if re.search(r"(?:昨日|此前|上周|当时|曾经)(?:我们|市场)?(?:预计|预期|认为)", text):
        return
    if is_html and not (is_heading or forecast_only) and (shared := HTML_SHARED_STANCE.fullmatch(text)):
        if outlook_cue or shared["before"] or shared["after"]:
            period, label = _resolve_period(text, _period_pair(outlook_cue or "") or heading_period)
            stance = shared["stance"]
            direction = "bearish" if stance == "回调" else FORECAST_STANCES[stance]
            evidence = _evidence(block, segment.context or segment.quote, "outlook", "shared_price_view", "B", None)
            for product in ("au", "ag"):
                bucket = state.bucket(product, None, period, label, state.period_definition(period))
                bucket.target_reliable = True
                bucket.candidates.append(_Candidate(direction, "B", block.order, [evidence]))
            return
    contract = _find_contract(text)
    product_id = _contract_product(contract) or _match_product(text) or heading_product
    period_key, period_text = _resolve_period(text, _period_pair(outlook_cue or "") or heading_period)
    if is_html and period_text == "长期" and "中长期" in text:
        period_text = "中长期"
    period_definition = state.period_definition(period_key)
    matches = direction_matches(text)
    explicit_field = PERIOD_FIELD.match(text) or OUTLOOK_FIELD.search(text)
    is_forward = any(marker in text for marker in FUTURE_MARKERS)
    forecast_text = OUTLOOK_SCORE.sub("", text)
    if is_html:
        forecast_text = forecast_text.replace("中长期", "长期")
        forecast_text = forecast_text.replace("承压回落", "震荡回落")
        if outlook_cue:
            forecast_text = "预计" + forecast_text.replace("依旧", "仍")
    forecast = PRICE_FORECAST.fullmatch(forecast_text) if (
        outlook_cue or re.search(FORECAST_TIME, text) or "或维持" in text
    ) else None
    forecast = forecast or PRICE_STANCE.fullmatch(text)
    if is_html and (section_product or state.report_product) and not forecast:
        forecast = HTML_AUTHOR_STANCE.fullmatch(text) or HTML_OUTLOOK_STANCE.fullmatch(text)
    if segment.context and not forecast:
        forecast = HTML_CAUSAL_OUTLOOK.fullmatch(text)
    price_space = HTML_PRICE_SPACE.fullmatch(text) if segment.price_context and not forecast_only else None
    price_range = HTML_PRICE_RANGE.fullmatch(text) if is_html else None
    price_move = HTML_PRICE_MOVE.search(text) if is_html and not forecast else None
    if price_range:
        range_subject = price_range["subject"]
        targets = _mentioned_products(range_subject)
        low, high = (float(price_range[key].replace(",", "")) for key in ("low", "high"))
        if (
            len(targets) > 1 or not low < high
            or not (price_range["verb"].startswith("运行区间") or price_range["end"])
            or HTML_CONTEXT_BREAK.search(range_subject)
            or FUNDAMENTAL.search(range_subject)
            or NON_PRICE_METRIC.search(range_subject)
            or not (targets or PRICE_SUBJECT.search(range_subject))
        ):
            price_range = None
        else:
            product_id = product_id or sentence_product or section_product or state.report_product
    if forecast:
        named_price = next((product for word, product in PRICE_NAMES.items() if word in text), None)
        product_id = named_price or product_id or sentence_product or section_product or state.report_product
        stance = forecast["stance"]
        matches = [(stance, FORECAST_STANCES[stance])]
    if price_range:
        matches = [(text[price_range.end("subject"):], "range")]
    if price_space:
        product_id = sentence_product or product_id or section_product or state.report_product
        matches = [(text, "bullish" if price_space["side"] == "上" else "bearish")]
    if price_move:
        context_product = product_id or sentence_product or section_product or state.report_product
        prefix = text[:price_move.start()]
        if (
            context_product in HTML_PRICE_TOPIC[price_move["subject"]]
            and (not prefix or prefix.endswith(("使", "令", "使得")))
            and not (HTML_CONTEXT_BREAK.search(prefix) or _is_past_background(prefix))
        ):
            product_id = context_product
            direction = "bullish" if price_move["move"] in {"冲高", "走强", "反弹"} else "bearish"
            matches = [(price_move[0], direction)]
        else:
            price_move = None
    if forecast_only and (
        not (forecast or price_range) or product_id != section_product
        or not (outlook_cue or re.search(FORECAST_TIME, text))
    ):
        return
    if matches and (("是否" in text and not forecast) or
                    (not is_forward and MARKET_RECAP.search(text))):
        return
    strategy_field = STRATEGY_FIELD.search(text)
    if strategy_field and not text[strategy_field.end():].strip():
        return
    if strategy_field or re.search(r"(?:偏多|偏空)(?:短线|轻仓)?(?:参与|操作)", text) or (
        STRATEGY_PATTERN.search(text) and (not matches or not is_forward)
    ):
        product_id = product_id or section_product or state.report_product
        if product_id is not None:
            advice_period, advice_text = _period_pair(text) or ("unspecified", None)
            _attach_strategy(
                block, segment, product_id, contract, advice_period, advice_text, grade, state
            )
        return
    if product_id is None and (explicit_field or is_forward):
        product_id = sentence_product or section_product
        if product_id is None and (explicit_field or PRICE_SUBJECT.search(text)):
            product_id = state.report_product
    if product_id is None and sentence_product and matches and PRICE_CONTINUATION.match(text):
        _add_fallback(
            state, block, segment, sentence_product, contract, period_key, period_text, outlook=True,
        )
        return
    named_outlook = NAMED_PRICE_OUTLOOK.search(text)
    if product_id is not None and not is_heading and explicit_field and named_outlook and not matches:
        _add_fallback(state, block, segment, product_id, contract, period_key, period_text, outlook=True)
        return
    subject = text.partition(matches[0][0])[0] if matches else text
    if is_html and matches and (metric := HTML_METRIC_SUBJECT.search(subject)):
        if not PRICE_SUBJECT.search(subject[metric.end():]):
            return
    if matches and NON_PRICE_METRIC.search(subject) and not PRICE_SUBJECT.search(
        NON_PRICE_METRIC.split(subject)[-1]
    ):
        return
    if (
        FUNDAMENTAL.search(subject)
        and not PRICE_SUBJECT.search(subject)
        and not NEGATION_PATTERN.search(text)
    ):
        product_id = product_id or sentence_product or section_product
        if product_id is None:
            return
        state.reasons.append((
            product_id, block, _evidence(block, segment.quote, "reason", "fundamental", grade, contract)
        ))
        if ANALYSIS_SIGNAL.search(text) and not is_heading:
            _add_fallback(
                state, block, segment, product_id, contract, "unspecified", None, outlook=False,
            )
        return
    reason = None
    if NEGATION_PATTERN.search(text):
        reason = REASON_NEGATED_VIEW
    elif comparison := RELATIVE_VIEW.search(text):
        reason = "relative_view"
        subject = text[:comparison.start()]
        contract = _find_contract(subject)
        product_id = (
            _contract_product(contract) or _match_product(subject)
            or heading_product or section_product or state.report_product
        )
    if reason:
        if product_id is None:
            if not is_heading:
                state.add_issue(
                    REASON_TARGET_REVIEW,
                    f"方向表述缺少品种：{segment.quote[:40]}",
                )
            return
        bucket = state.bucket(
            product_id,
            contract,
            period_key,
            period_text,
            period_definition,
        )
        bucket.target_reliable = True
        evidence = _evidence(
            block,
            segment.quote,
            "outlook",
            reason,
            grade,
            contract,
        )
        bucket.candidates.append(
            _Candidate(
                direction=None,
                grade=grade,
                order=block.order,
                evidence=[evidence],
                statement_type="none",
                review_state="review",
                reason_code=reason,
            )
        )
        return
    if not matches or not (forecast or price_range or price_space or price_move or _has_outlook_context(text)):
        if (
            product_id is not None and not is_heading
            and (explicit_field or is_forward)
            and (PRICE_SUBJECT.search(text) or named_outlook)
        ):
            _add_fallback(
                state, block, segment, product_id, contract, period_key, period_text, outlook=True,
            )
        return
    if product_id is None:
        if not is_heading:
            state.add_issue(
                REASON_TARGET_REVIEW,
                f"方向表述缺少品种：{segment.quote[:40]}",
            )
        return
    bucket = state.bucket(
        product_id,
        contract,
        period_key,
        period_text,
        period_definition,
    )
    bucket.target_reliable = True
    if explicit_field:
        grade = "A"
    elif grade == "C" and (forecast or price_range or (
        text.startswith(("预计", "后市预计", "我们预计"))
        and len(_mentioned_products(text)) == 1 and len(matches) == 1
        and not re.search(r"空间|动力|风险|或许|是否|可能性不大|缺乏|有限|难", text)
    )):
        grade = "B"
    evidence = _evidence(
        block,
        segment.context if segment.context and (forecast or outlook_cue or price_space) else segment.quote,
        "outlook",
        "direction_phrase",
        grade,
        contract,
    )
    for direction in dict.fromkeys(direction for _phrase, direction in matches):
        bucket.candidates.append(_Candidate(
            direction=direction,
            grade=grade,
            order=block.order,
            evidence=[evidence],
        ))


def _mentioned_products(text: str) -> set[str]:
    return {PRODUCT_BY_ALIAS[match[0].upper()] for match in PRODUCT_PATTERN.finditer(text)}


def _sentence_product(quote: str, products: set[str]) -> str | None:
    text = normalize_text(quote)
    field = OUTLOOK_SECTION.match(text)
    if field:
        text = text[field.end():].lstrip()
    leading = PRODUCT_PATTERN.match(text)
    if not leading:
        return None
    product = PRODUCT_BY_ALIAS[leading[0].upper()]
    return product if products == {product} else None


def _add_fallback(
    state: _RuleState,
    block: Block,
    segment: _Segment,
    product_id: str,
    contract: str | None,
    period_key: str,
    period_text: str | None,
    *,
    outlook: bool,
) -> None:
    if not _has_location(block.location):
        return
    products = _mentioned_products(segment.normalized)
    if products - {product_id}:
        return
    explicit_target = product_id in products or _contract_product(contract) == product_id
    if not explicit_target and (not outlook or not IMPLICIT_PRICE.match(segment.normalized)):
        return
    text = block.normalized
    same_scope = (
        not _mentioned_products(text) - {product_id}
        and not CONDITION_MARKER.search(text)
        and not SESSION_CLOSE.search(text)
        and not STRATEGY_PATTERN.search(text)
        and not STRATEGY_FIELD.search(text)
        and not RELATIVE_VIEW.search(text)
        and all(
            not (RISK_LABEL.match(piece) or RISK_CAUTION.match(piece) or _is_past_background(piece))
            and _period_pair(piece) in (None, (period_key, period_text))
            for piece in map(str.strip, SEGMENT_SPLIT.split(text))
        )
        and len([part for part in SENTENCE_SPLIT.split(text) if part.strip()]) == 1
        and (not explicit_target or len(SEGMENT_SPLIT.split(text)) == 1)
    )
    key = (product_id, contract, period_key)
    _, fragments = state.fallback.setdefault(key, (period_text, []))
    fragment = block if same_scope else replace(block, text=segment.quote, normalized=segment.normalized)
    fragments.append((outlook, fragment))


def _collect_branch(
    block: Block,
    quote: str,
    condition: re.Match[str],
    previous: _Branch | None,
    heading_product: str | None,
    heading_period: tuple[str, str] | None,
    grade: str,
    is_heading: bool,
    branches: dict[str, list[_Branch]],
    state: _RuleState,
) -> _Branch | None:
    """Resolve a conditional direction from its conclusion and carry its target into the next branch."""
    otherwise = condition.re is OTHERWISE
    premise, outlook = ("否则", quote[condition.end():]) if otherwise else condition.group("premise", "outlook")
    normalized = normalize_text(outlook)
    conclusion = []
    for piece in SEGMENT_SPLIT.split(normalized):
        if RISK_CAUTION.match(piece.strip()) or RISK_LABEL.match(piece.strip()):
            break
        conclusion.append(piece)
    normalized = ",".join(conclusion)
    if any(FUNDAMENTAL.search(piece) for piece in conclusion[:-1]) and re.match(
        r"^(?:但)?(?:现实|需求|供应|供需|库存)", conclusion[-1] if conclusion else ""
    ):
        state.add_issue("condition_unresolved", quote)
        return None
    directions = {direction for _phrase, direction in direction_matches(normalized)}
    if (
        len(directions) != 1 or NEGATION_PATTERN.search(normalized)
        or RELATIVE_VIEW.search(normalized) or (otherwise and previous is None)
    ):
        state.add_issue("condition_unresolved", quote)
        return None
    prefix = normalize_text(quote[:condition.start()])
    contract = _find_contract(normalized) or _find_contract(prefix)
    product_id = _contract_product(contract) or _match_product(normalized) or _match_product(prefix)
    period = _period_pair(normalized) or _period_pair(prefix)
    if previous is not None and product_id in (None, previous.product_id):
        product_id = previous.product_id
        contract = contract or previous.contract
        if period is None and contract == previous.contract and previous.period_text is not None:
            heading_period = (previous.period_key, previous.period_text)
    product_id = product_id or heading_product or state.report_product
    if product_id is None:
        if not is_heading:
            state.add_issue(
                REASON_TARGET_REVIEW,
                f"方向表述缺少品种：{quote[:40]}",
            )
        return None
    period_key, period_text = period or heading_period or ("unspecified", None)
    branch = _Branch(
        product_id=product_id,
        contract=contract,
        period_key=period_key,
        period_text=period_text,
        period_definition=state.period_definition(period_key),
        direction=directions.pop(),
        premise=premise.strip(),
        quote=quote,
        grade=grade,
    )
    key = _scope_id(product_id, contract, period_key)
    branches.setdefault(key, []).append(branch)
    return branch


def _emit_branches(
    block: Block,
    branches: dict[str, list[_Branch]],
    state: _RuleState,
) -> None:
    """合并同一范围的条件分支，必要时生成情景范围。

    :param block: 所属块。
    :param branches: 按范围键收集的分支。
    :param state: 规则状态。
    :return: ``None``。
    """
    for items in branches.values():
        first = items[0]
        bucket = state.bucket(
            first.product_id,
            first.contract,
            first.period_key,
            first.period_text,
            first.period_definition,
        )
        bucket.target_reliable = True
        directions = {item.direction for item in items}
        by_premise: dict[tuple[bool, str], set[str]] = {}
        prior = ""
        for item in items:
            otherwise = item.premise == "否则"
            if not otherwise:
                prior = normalize_text(item.premise)
            by_premise.setdefault((otherwise, prior), set()).add(item.direction)
        conflict = any(len(values) > 1 for values in by_premise.values())
        conditions = [
            {
                "condition": item.premise,
                "direction": item.direction,
                "contract": item.contract,
                "block_id": block.block_id,
            }
            for item in items
        ]
        evidence = [
            _evidence(block, item.quote, "condition", "conditional_branch", item.grade, item.contract)
            for item in items
        ]
        bucket.candidates.append(_Candidate(
            direction=first.direction if len(directions) == 1 else None,
            grade=first.grade,
            order=block.order,
            evidence=evidence,
            statement_type="conditional" if len(directions) == 1 else "scenario",
            review_state="review" if conflict else None,
            reason_code=REASON_DIRECTION_CONFLICT if conflict else None,
            conditions=conditions,
        ))


def _attach_strategy(
    block: Block,
    segment: _Segment,
    product_id: str,
    contract: str | None,
    period_key: str,
    period_text: str | None,
    grade: str,
    state: _RuleState,
) -> None:
    """把操作建议挂到同品种最近的范围上。

    :param block: 所属块。
    :param segment: 分句。
    :param product_id: 品种。
    :param contract: 规范合约。
    :param period_key: 周期键。
    :param period_text: 周期原文。
    :param grade: 等级。
    :param state: 规则状态。
    :return: ``None``。
    """
    related = [
        bucket for bucket in state.buckets.values()
        if bucket.product_id == product_id
        and (period_key == "unspecified" or bucket.period_key == period_key)
    ]
    target: _ScopeBucket | None = None
    for bucket in reversed(related):
        if bucket.contract == contract:
            target = bucket
            break
    if target is None:
        for bucket in reversed(related):
            if bucket.contract is None:
                target = bucket
                break
    if target is None:
        target = state.bucket(
            product_id,
            contract,
            period_key,
            period_text,
            state.period_definition(period_key),
        )
        target.target_reliable = False
    target.attachments.append(
        _evidence(
            block,
            segment.quote,
            "strategy",
            "strategy_advice",
            grade,
            contract,
        )
    )


def _attach_reasons(state: _RuleState) -> None:
    for product, block, evidence in state.reasons:
        if not _has_location(evidence.location):
            continue
        related = [
            bucket for bucket in state.buckets.values()
            if bucket.product_id == product and (bucket.candidates or bucket.fallback_only)
            and (evidence.contract is None or bucket.contract in (None, evidence.contract))
        ]
        for bucket in related:
            bucket.attachments.append(evidence)


def _apply_fallback(state: _RuleState) -> None:
    """为没有方向的正文品种范围生成兜底候选。

    :param state: 规则状态。
    :return: ``None``。
    """
    for (product, contract, period), (period_text, fragments) in state.fallback.items():
        if any(
            bucket.candidates and bucket.product_id == product
            and bucket.contract in (None, contract)
            and (bucket.period_key == period or period == "unspecified")
            for bucket in state.buckets.values()
        ):
            continue
        bucket = state.bucket(
            product, contract, period, period_text, state.period_definition(period),
        )
        bucket.fallback_only = True
        bucket.target_reliable = True
        if not any(outlook for outlook, _ in fragments):
            continue
        ranked = sorted(fragments, key=lambda item: (not item[0], _fallback_priority(item[1])))
        unique: dict[str, Block] = {}
        for _, block in ranked:
            unique.setdefault(block.normalized, block)
        bucket.fallback_blocks = sorted(
            list(unique.values())[:MAX_EVIDENCE], key=lambda block: block.order
        )


def _finalize(
    state: _RuleState,
    block_orders: dict[str, int],
) -> list[ScopeResult]:
    """构建范围结果并按证据块顺序稳定排序。

    :param state: 规则状态。
    :param block_orders: 块 ID 到阅读顺序的映射。
    :return: 稳定排序后的范围结果。
    """
    recognized: list[tuple[int, int, ScopeResult]] = []
    fallback: list[tuple[int, int, ScopeResult]] = []
    for bucket in state.buckets.values():
        scope = _build_scope(bucket)
        if bucket.fallback_only:
            order = min(
                (block.order for block in bucket.fallback_blocks),
                default=min((block_orders.get(item.block_id, 0) for item in scope.evidence), default=0),
            )
            fallback.append((order, bucket.creation, scope))
            continue
        orders = [block_orders.get(item.block_id, 0) for item in scope.evidence]
        order = min(orders) if orders else 0
        recognized.append((order, bucket.creation, scope))
    recognized.sort(key=lambda item: (item[0], item[1]))
    fallback.sort(key=lambda item: (item[0], item[1]))
    return [scope for _order, _creation, scope in recognized + fallback]


def _build_scope(bucket: _ScopeBucket) -> ScopeResult:
    """把一个范围桶合并为最终范围结果。

    :param bucket: 范围桶。
    :return: 范围结果。
    """
    scope = ScopeResult(
        scope_id=bucket.scope_id,
        product_id=bucket.product_id,
        contract=bucket.contract,
        period_key=bucket.period_key,
        period_text=bucket.period_text,
        period_definition=bucket.period_definition,
        target_reliable=bucket.target_reliable,
    )
    if bucket.fallback_only:
        scope.source = None
        scope.statement_type = "none"
        scope.review_state = "unresolved"
        scope.reason_code = REASON_NO_EXPLICIT_VIEW
        scope.fallback_blocks = list(bucket.fallback_blocks)
        scope.evidence = _attach_evidence([], bucket.attachments)
        if bucket.fallback_blocks:
            scope.outlook_text = bucket.fallback_blocks[0].text
        return scope
    for candidate in bucket.candidates:
        if candidate.evidence and not _has_location(candidate.evidence[0].location):
            candidate.direction = None
            candidate.statement_type = "none"
            candidate.review_state = "review"
            candidate.reason_code = "no_evidence"
            candidate.evidence = []
            candidate.conditions = []
    scope.conditions = [condition for item in bucket.candidates for condition in item.conditions]
    has_higher = any(
        GRADE_RANK.get(item.grade, 9) < GRADE_RANK["D"]
        for item in bucket.candidates
    )
    plain = [
        item
        for item in bucket.candidates
        if item.statement_type == "unconditional" and item.direction is not None
    ]
    conditional = [
        item
        for item in bucket.candidates
        if item.statement_type == "conditional" and item.direction is not None
    ]
    if has_higher:
        plain = [item for item in plain if item.grade != "D"]
        conditional = [item for item in conditional if item.grade != "D"]
    scenarios = [
        item for item in bucket.candidates if item.statement_type == "scenario"
    ]
    reviews = [
        item
        for item in bucket.candidates
        if item.review_state == "review"
    ]
    pool = plain or conditional
    statement = "unconditional" if plain else "conditional"
    if pool:
        direction, top, conflicted = _resolve_pool(pool)
        if conflicted:
            scope.source = "rule"
            scope.statement_type = statement
            scope.review_state = "review"
            scope.reason_code = REASON_DIRECTION_CONFLICT
            scope.outlook_text = _first_quote(top)
            evidence = _candidate_evidence(top)
            scope.evidence = _attach_evidence(evidence, bucket.attachments)
            return scope
        chosen = [item for item in pool if item.direction == direction]
        chosen.sort(
            key=lambda item: (GRADE_RANK.get(item.grade, 9), item.order)
        )
        scope.direction = direction
        scope.source = "rule"
        scope.statement_type = statement
        scope.review_state = "recognized"
        scope.outlook_text = _first_quote(chosen)
        evidence = _candidate_evidence(chosen)
        evidence.extend(_reason_evidence(bucket.candidates, direction))
        scope.evidence = _attach_evidence(evidence, bucket.attachments)
        return scope
    if scenarios:
        scope.source = "rule"
        scope.statement_type = "scenario"
        if any(item.review_state == "review" for item in scenarios):
            scope.review_state = "review"
            scope.reason_code = REASON_DIRECTION_CONFLICT
        scope.outlook_text = _first_quote(scenarios)
        evidence = _candidate_evidence(scenarios)
        scope.evidence = _attach_evidence(evidence, bucket.attachments)
        return scope
    if reviews:
        scope.source = "rule"
        scope.statement_type = "none"
        scope.review_state = "review"
        scope.reason_code = reviews[0].reason_code
        scope.outlook_text = _first_quote(reviews)
        evidence = _candidate_evidence(reviews)
        scope.evidence = _attach_evidence(evidence, bucket.attachments)
        return scope
    scope.source = None
    scope.statement_type = "none"
    scope.review_state = "unresolved"
    evidence = _attach_evidence([], bucket.attachments)
    scope.evidence = evidence
    scope.outlook_text = evidence[0].quote if evidence else None
    return scope


def _resolve_pool(
    pool: list[_Candidate],
) -> tuple[str | None, list[_Candidate], bool]:
    """返回最高等级候选、方向与同级冲突标记。

    :param pool: 同一类型的候选。
    :return: ``（方向, 最高等级候选, 是否同级冲突）``。
    """
    ordered = sorted(
        pool,
        key=lambda item: (GRADE_RANK.get(item.grade, 9), item.order),
    )
    best_grade = ordered[0].grade
    top = [item for item in ordered if item.grade == best_grade]
    directions = {
        item.direction for item in top if item.direction is not None
    }
    if len(directions) > 1:
        return None, top, True
    direction = directions.pop() if directions else None
    return direction, top, False


def _candidate_evidence(
    candidates: list[_Candidate],
    *,
    limit: int = MAX_EVIDENCE,
) -> list[Evidence]:
    """按等级与块顺序收集候选证据并去重。

    :param candidates: 候选列表。
    :param limit: 最多保留的证据数。
    :return: 去重后的证据。
    """
    ordered = sorted(
        candidates,
        key=lambda item: (GRADE_RANK.get(item.grade, 9), item.order),
    )
    result: list[Evidence] = []
    seen: set[tuple[str, str]] = set()
    for candidate in ordered:
        for item in candidate.evidence:
            key = (item.block_id, item.quote)
            if key in seen:
                continue
            if len(result) >= limit:
                return result
            seen.add(key)
            result.append(item)
    return result


def _attach_evidence(
    evidence: list[Evidence],
    attachments: list[Evidence],
    *,
    limit: int = 2,
) -> list[Evidence]:
    """把操作建议等附带证据追加到证据列表。

    :param evidence: 已有证据。
    :param attachments: 附带证据。
    :param limit: 最多追加的附带证据数。
    :return: 追加后的证据列表。
    """
    seen = {(item.block_id, item.quote) for item in evidence}
    added = 0
    for item in attachments:
        if added >= limit:
            break
        key = (item.block_id, item.quote)
        if key in seen:
            continue
        seen.add(key)
        evidence.append(item)
        added += 1
    return evidence


def _reason_evidence(
    candidates: list[_Candidate],
    direction: str | None,
) -> list[Evidence]:
    """把低等级相反方向改记为理由证据。

    :param candidates: 全部候选。
    :param direction: 已确定的方向。
    :return: 种类为 ``reason`` 的证据，最多两条。
    """
    result: list[Evidence] = []
    ordered = sorted(
        candidates,
        key=lambda item: (GRADE_RANK.get(item.grade, 9), item.order),
    )
    for candidate in ordered:
        if candidate.direction is None or candidate.direction == direction:
            continue
        for item in candidate.evidence:
            result.append(_copy_evidence(item, "reason"))
        if len(result) >= 2:
            break
    return result[:2]


def _first_quote(candidates: list[_Candidate]) -> str | None:
    """取候选中的第一条引文。

    :param candidates: 候选列表。
    :return: 引文或 ``None``。
    """
    for candidate in candidates:
        if candidate.evidence:
            return candidate.evidence[0].quote
    return None


def _copy_evidence(evidence: Evidence, kind: str) -> Evidence:
    """复制证据并替换种类。

    :param evidence: 原证据。
    :param kind: 新种类。
    :return: 新证据。
    """
    return Evidence(
        kind=kind,
        quote=evidence.quote,
        block_id=evidence.block_id,
        raw_article_id=evidence.raw_article_id,
        content_hash=evidence.content_hash,
        location=dict(evidence.location),
        rule_id=evidence.rule_id,
        grade=evidence.grade,
        contract=evidence.contract,
        attachment_chain=list(evidence.attachment_chain),
    )


def _evidence(
    block: Block,
    quote: str,
    kind: str,
    rule_id: str,
    grade: str,
    contract: str | None,
) -> Evidence:
    """构造带出处和标题路径的证据。

    :param block: 来源块。
    :param quote: 原文引文。
    :param kind: 证据种类。
    :param rule_id: 规则标识。
    :param grade: 证据等级。
    :param contract: 规范合约。
    :return: 证据对象。
    """
    location = dict(block.location)
    location["heading_path"] = list(block.heading_path)
    return Evidence(
        kind=kind,
        quote=quote,
        block_id=block.block_id,
        raw_article_id=block.raw_article_id,
        content_hash=block.content_hash,
        location=location,
        rule_id=rule_id,
        grade=grade,
        contract=contract,
    )


def _has_location(location: dict[str, Any]) -> bool:
    if location.get("format") == "png":
        box = location.get("bbox")
        return isinstance(box, (tuple, list)) and len(box) == 4
    index = location.get("element_index") if location.get("format") == "html" else location.get("page")
    return type(index) is int and index > 0


def _block_grade(block: Block, is_heading: bool, has_product_heading: bool) -> str:
    """按块类型与段落特征给出规则等级。

    :param block: 文本块。
    :param is_heading: 是否标题块。
    :param has_product_heading: 标题路径是否含品种。
    :return: ``A``/``B``/``C``/``D``。
    """
    if is_heading:
        return "D"
    if has_product_heading and any(
        marker in heading for heading in block.heading_path for marker in PARAGRAPH_GRADE_MARKERS
    ):
        return "B"
    return "C"


def _is_past_background(text: str) -> bool:
    """判断分句是否只是过去行情回顾。

    :param text: 匹配副本。
    :return: 无未来标记且含过去标记与涨跌词时为 ``True``。
    """
    if any(marker in text for marker in FUTURE_MARKERS):
        return False
    if re.search(r"(?:周[一二三四五六日天]|隔夜|收涨|收跌|报收|收于|收盘|开盘)", text):
        return MOVEMENT_PATTERN.search(text) is not None
    if not DATED_MOVEMENT.search(text) and not any(marker in text for marker in PAST_MARKERS):
        return False
    return MOVEMENT_PATTERN.search(text) is not None


def _has_outlook_context(text: str) -> bool:
    """判断分句是否包含展望语境词。

    :param text: 匹配副本。
    :return: 命中任一展望词时为 ``True``。
    """
    return any(marker in text for marker in OUTLOOK_MARKERS)


def _resolve_period(
    text: str,
    heading_period: tuple[str, str] | None,
) -> tuple[str, str | None]:
    """按分句、标题、未指定顺序确定周期。

    :param text: 分句匹配副本。
    :param heading_period: 标题路径中的周期。
    :return: ``（周期键, 周期原文）``。
    """
    explicit = _period_pair(text)
    if explicit is not None:
        return explicit
    if heading_period is not None:
        return heading_period
    return "unspecified", None


def _period_pair(text: str) -> tuple[str, str] | None:
    """返回文本中优先级最高的周期词及其键。

    :param text: 任意文本。
    :return: ``（周期键, 原文词）`` 或 ``None``。
    """
    normalized = normalize_text(text)
    if not normalized:
        return None
    best: tuple[int, int, str] | None = None
    for word in PERIOD_MATCH_ORDER:
        index = normalized.find(word)
        if index < 0:
            continue
        if best is None or (index, -len(word)) < best[:2]:
            best = (index, -len(word), word)
    future = FUTURE_PERIOD.search(normalized)
    if future and (best is None or future.start() < best[0]):
        number, unit = future.groups()
        return f"future:{DURATION_NUMBERS.get(number, number)}{DURATION_UNITS[unit]}", future[0]
    if best is None:
        return None
    word = best[2]
    return PERIOD_WORDS[word], word


def _match_product(text: str) -> str | None:
    """按别名在文本中的最先出现位置识别品种。

    :param text: 已规范化的文本。
    :return: 品种 ID 或 ``None``。
    """
    match = PRODUCT_PATTERN.search(text)
    return PRODUCT_BY_ALIAS[match[0].upper()] if match else None


def _find_contract(text: str) -> str | None:
    """从文本中提取并规范第一个有效合约。

    :param text: 分句匹配副本。
    :return: 规范合约或 ``None``。
    """
    return _normalize_contract(text, None)


def _normalize_contract(value: str, product_id: str | None) -> str | None:
    """把合约写法规范为大写品种代码加合约月份。

    :param value: 表格合约文本或正文片段。
    :param product_id: 已知品种，用于补全纯数字合约。
    :return: 规范合约或 ``None``。
    """
    text = normalize_text(value)
    if not text:
        return None
    for match in CONTRACT_PATTERN.finditer(text):
        prefix = match.group(1).upper()
        digits = match.group(2)
        product = PRODUCT_BY_CODE.get(prefix)
        if product is None or (len(digits) == 3 and product["exchange"] != "CZCE"):
            continue
        if not 1 <= int(digits[-2:]) <= 12:
            continue
        return f"{prefix}{digits}"
    product = PRODUCT_BY_ID.get(product_id)
    if product is None or not re.fullmatch(r"[0-9]{3,4}", text):
        return None
    if (len(text) == 3 and product["exchange"] != "CZCE") or not 1 <= int(text[-2:]) <= 12:
        return None
    return f'{product["code"]}{text}'


def _contract_from_row_label(row_label: str, product_id: str | None) -> str | None:
    """从品种列文本中提取合约。

    宝城样本把品种和四位合约号放在同一格，例如「铜2404」「铜 2404」；
    也兼容「CU2404」这种带代码前缀的写法。

    :param row_label: 表格行标签原文。
    :param product_id: 已识别品种，用于补全纯数字合约。
    :return: 规范合约或 ``None``。
    """
    contract = _find_contract(row_label)
    if contract is not None:
        return contract
    if product_id is None:
        return None
    matched = re.search(r"(?<!\d)([0-9]{3,4})(?!\d)", row_label)
    if matched is None:
        return None
    return _normalize_contract(matched.group(1), product_id)


def _contract_product(contract: str | None) -> str | None:
    """由规范合约代码反查品种。

    :param contract: 规范合约或 ``None``。
    :return: 品种 ID 或 ``None``。
    """
    if not contract:
        return None
    match = CONTRACT_PATTERN.fullmatch(contract)
    if match is None:
        return None
    prefix = match[1].upper()
    for product in PRODUCTS:
        if str(product["code"]) == prefix:
            return str(product["product_id"])
    return None


def _heading_product(heading_path: list[str]) -> str | None:
    """从标题路径最内层向外查找品种。

    :param heading_path: 标题路径。
    :return: 品种 ID 或 ``None``。
    """
    for heading in reversed(heading_path):
        product_id = _match_product(normalize_text(heading))
        if product_id is not None:
            return product_id
    return None


def _heading_period(heading_path: list[str]) -> tuple[str, str] | None:
    """从标题路径最内层向外查找周期。

    :param heading_path: 标题路径。
    :return: ``（周期键, 原文词）`` 或 ``None``。
    """
    for heading in reversed(heading_path):
        period = _period_pair(heading)
        if period is not None:
            return period
    return None


def _fallback_priority(block: Block) -> tuple[int, int]:
    text = block.normalized
    outlook = OUTLOOK_FIELD.search(text) or any(word in text for word in FUTURE_MARKERS)
    if outlook and PRICE_SUBJECT.search(text):
        return 0, block.order
    return (1 if outlook else 2), block.order


def _scope_id(product_id: str, contract: str | None, period_key: str) -> str:
    """拼接（品种, 合约, 周期）业务键。

    :param product_id: 品种。
    :param contract: 规范合约或 ``None``。
    :param period_key: 周期键。
    :return: ``品种|合约|周期``。
    """
    return f"{product_id}|{contract or ''}|{period_key}"


def _find_institution(
    blocks: list[Block],
    article: RawArticle,
) -> tuple[str | None, Block | None, list[str]]:
    """查找机构名并返回题名块与全部候选。

    :param blocks: 按 ``order`` 排序的块。
    :param article: 原文记录。
    :return: ``（机构名, 来源块, 全部候选文本）``。
    """
    matches: list[Block] = []
    for block in blocks:
        if block.kind != METADATA_KIND:
            continue
        text = block.text.strip()
        if text and any(suffix in text for suffix in INSTITUTION_SUFFIXES):
            matches.append(block)
    if matches:
        values = [
            re.sub(r"(?:有限责任公司|股份有限公司|有限公司)$", "",
                   INSTITUTION_FIELD.sub("", normalize_text(item.text)).strip())
            for item in matches
        ]
        return values[0], matches[0], values
    hint = (article.institution_hint or "").strip()
    if hint:
        return hint, None, []
    return None, None, []


def _filename_stem(relative_path: str) -> str:
    """取相对路径的文件名主干。

    :param relative_path: 原文相对路径。
    :return: 不含扩展名的文件名。
    """
    name = relative_path.replace("\\", "/").rsplit("/", 1)[-1]
    stem, _extension = os.path.splitext(name)
    return stem.strip()


def _find_dates(text: str) -> list[datetime.date]:
    """提取文本中形如发布日期的日期。

    :param text: 任意文本。
    :return: 合法日期列表。
    """
    results: list[datetime.date] = []
    for match in DATE_PATTERN.finditer(text):
        year, month, day = (int(part) for part in match.groups())
        if not 1990 <= year <= 2100:
            continue
        try:
            value = datetime.date(year, month, day)
        except ValueError:
            continue
        results.append(value)
    return results
