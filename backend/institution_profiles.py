"""Observed institution layouts used by the common opinion extractor."""
from __future__ import annotations

from dataclasses import dataclass
import re


@dataclass(frozen=True)
class FormatProfile:
    layouts: tuple[str, ...]
    outlook_fields: tuple[str, ...] = ()


# Layouts were classified by extracted HTML structure and PDF front matter.
PROFILES: dict[str, dict[str, FormatProfile]] = {
    "宝城期货": {
        "pdf": FormatProfile(
            ("labeled", "outlook_table", "period_table", "prose"),
            ("参考策略", "核心观点", "后市展望", "日内观点", "中期观点", "结论"),
        ),
    },
    "倍特期货": {
        "html": FormatProfile(
            ("site:limited", "site:prose"),
            (),
        ),
    },
    "渤海期货": {
        "html": FormatProfile(
            ("wechat:prose",),
            (),
        ),
    },
    "财信期货": {
        "html": FormatProfile(
            ("wechat:labeled",),
            (),
        ),
    },
    "大越期货": {
        "html": FormatProfile(
            ("site:labeled", "site:limited", "wechat:labeled"),
            ("结论",),
        ),
        "pdf": FormatProfile(
            ("cover_or_limited", "labeled", "prose"),
            ("每日观点",),
        ),
    },
    "道通期货": {
        "html": FormatProfile(
            ("site:labeled", "site:limited", "site:prose"),
            ("操作建议",),
        ),
    },
    "东方汇金": {
        "html": FormatProfile(
            ("site:limited",),
            (),
        ),
    },
    "东海期货": {
        "pdf": FormatProfile(
            ("cover_or_limited", "labeled", "outlook_table", "prose"),
            ("操作建议",),
        ),
    },
    "东吴期货": {
        "html": FormatProfile(
            ("site:prose",),
            (),
        ),
        "pdf": FormatProfile(
            ("cover_or_limited", "data", "image_or_unreadable", "outlook_table", "prose"),
            ("日内观点",),
        ),
    },
    "东兴期货": {
        "html": FormatProfile(
            ("site:limited", "wechat:prose"),
            (),
        ),
    },
    "格林大华": {
        "pdf": FormatProfile(
            ("labeled", "outlook_table"),
            ("操作策略", "操作建议", "品种观点", "市场观点", "投资建议"),
        ),
    },
    "冠通期货": {
        "pdf": FormatProfile(
            ("cover_or_limited", "labeled", "outlook_table", "prose"),
            ("操作建议", "核心观点"),
        ),
    },
    "光大期货": {
        "pdf": FormatProfile(
            ("cover_or_limited", "data", "labeled", "outlook_table", "prose"),
            (),
        ),
    },
    "广发期货": {
        "html": FormatProfile(
            ("wechat:labeled",),
            ("操作建议", "短期观点", "核心观点", "后市展望", "行情展望"),
        ),
    },
    "广金期货": {
        "pdf": FormatProfile(
            ("labeled", "outlook_table"),
            ("参考策略", "核心观点", "后市展望", "日内观点", "中期观点", "结论"),
        ),
    },
    "广州期货": {
        "html": FormatProfile(
            ("site:labeled", "site:limited", "site:prose"),
            ("操作建议", "行情展望"),
        ),
        "pdf": FormatProfile(
            ("labeled",),
            (),
        ),
    },
    "国都期货": {
        "html": FormatProfile(
            ("wechat:prose",),
            (),
        ),
    },
    "国海良时": {
        "html": FormatProfile(
            ("wechat:limited",),
            (),
        ),
    },
    "国金期货": {
        "pdf": FormatProfile(
            ("labeled", "outlook_table", "prose", "recap"),
            ("核心观点", "行情展望", "结论"),
        ),
    },
    "国联期货": {
        "pdf": FormatProfile(
            ("cover_or_limited", "labeled", "outlook_table", "prose"),
            ("核心观点", "行情展望", "主要观点"),
        ),
    },
    "国贸期货": {
        "html": FormatProfile(
            ("wechat:limited", "wechat:prose"),
            (),
        ),
    },
    "国投安信": {
        "html": FormatProfile(
            ("wechat:prose",),
            (),
        ),
    },
    "国信期货": {
        "html": FormatProfile(
            ("site:labeled", "site:limited", "site:prose"),
            ("操作建议",),
        ),
        "pdf": FormatProfile(
            ("cover_or_limited", "labeled", "prose"),
            ("后市展望",),
        ),
    },
    "国元期货": {
        "html": FormatProfile(
            ("site:limited", "wechat:limited"),
            (),
        ),
        "pdf": FormatProfile(
            ("cover_or_limited", "labeled", "prose"),
            ("后市展望",),
        ),
    },
    "海通期货": {
        "html": FormatProfile(
            ("wechat:limited", "wechat:prose"),
            (),
        ),
    },
    "和合期货": {
        "html": FormatProfile(
            ("site:limited",),
            ("每日观点",),
        ),
        "pdf": FormatProfile(
            ("labeled", "prose"),
            ("后市展望",),
        ),
    },
    "恒泰期货": {
        "html": FormatProfile(
            ("site:limited",),
            (),
        ),
    },
    "恒银期货": {
        "html": FormatProfile(
            ("wechat:prose",),
            (),
        ),
    },
    "弘业期货": {
        "html": FormatProfile(
            ("site:labeled", "site:limited", "site:prose"),
            ("操作建议",),
        ),
        "pdf": FormatProfile(
            ("labeled", "prose"),
            ("操作建议", "后市展望"),
        ),
    },
    "宏源期货": {
        "html": FormatProfile(
            ("site:attachment", "site:labeled", "site:limited", "site:prose"),
            ("策略建议", "核心观点", "交易策略"),
        ),
        "pdf": FormatProfile(
            ("cover_or_limited", "labeled", "outlook_table", "prose"),
            ("操作建议", "策略建议", "核心观点", "交易策略", "投资策略", "行情展望", "主要观点"),
        ),
    },
    "华安期货": {
        "html": FormatProfile(
            ("wechat:labeled", "wechat:limited", "wechat:prose"),
            ("投资策略",),
        ),
    },
    "华创期货": {
        "html": FormatProfile(
            ("site:prose",),
            (),
        ),
    },
    "华金期货": {
        "html": FormatProfile(
            ("site:attachment",),
            (),
        ),
        "pdf": FormatProfile(
            ("cover_or_limited", "labeled", "prose"),
            ("后市展望", "行情展望"),
        ),
    },
    "华龙期货": {
        "html": FormatProfile(
            ("site:labeled",),
            ("操作建议", "核心观点", "后市展望", "交易策略"),
        ),
        "pdf": FormatProfile(
            ("labeled", "prose"),
            ("操作策略", "操作建议", "核心观点", "后市展望", "交易策略"),
        ),
    },
    "华融融达": {
        "html": FormatProfile(
            ("site:attachment",),
            (),
        ),
        "pdf": FormatProfile(
            ("image_or_unreadable", "labeled", "prose"),
            ("操作建议", "策略建议"),
        ),
    },
    "华泰期货": {
        "pdf": FormatProfile(
            ("cover_or_limited", "data", "labeled", "outlook_table", "prose"),
            ("策略摘要", "核心观点"),
        ),
    },
    "华鑫期货": {
        "html": FormatProfile(
            ("site:limited",),
            (),
        ),
        "pdf": FormatProfile(
            ("cover_or_limited", "image_or_unreadable", "labeled", "prose"),
            (),
        ),
    },
    "徽商期货": {
        "html": FormatProfile(
            ("site:prose",),
            (),
        ),
    },
    "汇鑫期货": {
        "html": FormatProfile(
            ("site:attachment",),
            (),
        ),
    },
    "混沌天成": {
        "html": FormatProfile(
            ("wechat:prose",),
            (),
        ),
    },
    "金瑞期货": {
        "html": FormatProfile(
            ("wechat:labeled",),
            ("投资策略",),
        ),
    },
    "金石期货": {
        "pdf": FormatProfile(
            ("cover_or_limited", "data", "labeled", "prose"),
            ("行情展望",),
        ),
    },
    "金信期货": {
        "pdf": FormatProfile(
            ("labeled",),
            ("投资建议",),
        ),
    },
    "金元期货": {
        "html": FormatProfile(
            ("site:limited",),
            (),
        ),
        "pdf": FormatProfile(
            ("cover_or_limited", "data"),
            (),
        ),
    },
    "锦泰期货": {
        "pdf": FormatProfile(
            ("labeled", "prose"),
            ("核心观点",),
        ),
    },
    "民生期货": {
        "html": FormatProfile(
            ("wechat:labeled", "wechat:prose"),
            ("操作建议",),
        ),
    },
    "宁证期货": {
        "html": FormatProfile(
            ("wechat:labeled", "wechat:prose"),
            ("操作建议",),
        ),
    },
    "瑞达期货": {
        "html": FormatProfile(
            ("site:labeled", "site:limited", "site:prose"),
            ("操作策略", "策略建议", "后市展望", "行情展望"),
        ),
        "pdf": FormatProfile(
            ("cover_or_limited", "labeled", "prose"),
            ("策略建议", "行情展望"),
        ),
    },
    "瑞奇期货": {
        "html": FormatProfile(
            ("site:limited", "wechat:labeled", "wechat:limited", "wechat:prose"),
            (),
        ),
    },
    "山金期货": {
        "pdf": FormatProfile(
            ("labeled", "prose"),
            ("操作建议",),
        ),
    },
    "山西三立": {
        "html": FormatProfile(
            ("wechat:prose",),
            (),
        ),
    },
    "上海中期": {
        "html": FormatProfile(
            ("site:attachment",),
            (),
        ),
    },
    "盛达期货": {
        "html": FormatProfile(
            ("wechat:limited",),
            (),
        ),
    },
    "天富期货": {
        "html": FormatProfile(
            ("site:limited",),
            (),
        ),
    },
    "铜冠金源": {
        "pdf": FormatProfile(
            ("labeled", "outlook_table"),
            ("操作建议", "策略建议", "核心观点"),
        ),
    },
    "五矿期货": {
        "pdf": FormatProfile(
            ("cover_or_limited", "labeled", "outlook_table", "prose"),
            ("策略建议", "交易策略", "市场展望"),
        ),
    },
    "西南期货": {
        "pdf": FormatProfile(
            ("cover_or_limited",),
            (),
        ),
    },
    "先锋期货": {
        "html": FormatProfile(
            ("wechat:limited", "wechat:prose"),
            (),
        ),
    },
    "新湖期货": {
        "html": FormatProfile(
            ("wechat:labeled", "wechat:prose"),
            (),
        ),
    },
    "新纪元期货": {
        "html": FormatProfile(
            ("wechat:labeled", "wechat:prose"),
            ("操作建议", "核心观点"),
        ),
    },
    "信达期货": {
        "html": FormatProfile(
            ("wechat:labeled", "wechat:limited", "wechat:prose"),
            ("操作建议", "主要观点"),
        ),
    },
    "兴业期货": {
        "html": FormatProfile(
            ("site:limited", "site:prose", "wechat:labeled", "wechat:prose"),
            (),
        ),
        "pdf": FormatProfile(
            ("labeled", "outlook_table"),
            ("市场展望",),
        ),
    },
    "兴证期货": {
        "html": FormatProfile(
            ("site:limited", "site:prose"),
            (),
        ),
        "pdf": FormatProfile(
            ("labeled", "prose"),
            ("策略建议", "核心观点", "后市展望"),
        ),
    },
    "一德期货": {
        "html": FormatProfile(
            ("wechat:labeled",),
            ("策略建议", "投资策略"),
        ),
    },
    "英大期货": {
        "html": FormatProfile(
            ("site:limited",),
            (),
        ),
    },
    "永安期货": {
        "html": FormatProfile(
            ("wechat:labeled",),
            (),
        ),
    },
    "云晨期货": {
        "html": FormatProfile(
            ("wechat:labeled",),
            (),
        ),
    },
    "云期货": {
        "html": FormatProfile(
            ("site:limited", "wechat:labeled", "wechat:limited", "wechat:prose"),
            ("策略建议", "主要观点"),
        ),
    },
    "长安期货": {
        "html": FormatProfile(
            ("site:labeled", "site:limited", "site:prose"),
            ("结论",),
        ),
        "pdf": FormatProfile(
            ("cover_or_limited", "labeled"),
            ("操作思路",),
        ),
    },
    "长江期货": {
        "pdf": FormatProfile(
            ("cover_or_limited", "labeled"),
            ("后市展望", "投资建议"),
        ),
    },
    "招商期货": {
        "html": FormatProfile(
            ("wechat:labeled",),
            ("核心观点",),
        ),
    },
    "浙江新世纪": {
        "pdf": FormatProfile(
            ("image_or_unreadable", "labeled", "prose"),
            ("操作建议", "观点摘要"),
        ),
    },
    "浙商期货": {
        "html": FormatProfile(
            ("site:labeled", "site:limited", "site:prose"),
            (),
        ),
        "pdf": FormatProfile(
            ("image_or_unreadable",),
            (),
        ),
    },
    "中财期货": {
        "html": FormatProfile(
            ("site:attachment",),
            (),
        ),
    },
    "中国国际": {
        "html": FormatProfile(
            ("site:limited",),
            (),
        ),
    },
    "中金财富": {
        "html": FormatProfile(
            ("site:attachment", "site:labeled"),
            (),
        ),
        "pdf": FormatProfile(
            ("labeled", "outlook_table"),
            ("结论",),
        ),
    },
    "中金期货": {
        "html": FormatProfile(
            ("wechat:labeled",),
            (),
        ),
    },
    "中融汇信": {
        "html": FormatProfile(
            ("site:limited", "site:prose"),
            (),
        ),
    },
    "中泰期货": {
        "html": FormatProfile(
            ("wechat:limited",),
            (),
        ),
    },
    "中信期货": {
        "html": FormatProfile(
            ("site:limited", "wechat:limited"),
            (),
        ),
    },
    "中衍期货": {
        "html": FormatProfile(
            ("site:labeled", "site:limited", "site:prose"),
            ("操作策略", "操作建议", "策略建议", "行情展望"),
        ),
    },
    "中银期货": {
        "html": FormatProfile(
            ("site:limited",),
            ("投资策略",),
        ),
    },
    "中原期货": {
        "html": FormatProfile(
            ("site:limited",),
            ("交易策略",),
        ),
        "pdf": FormatProfile(
            ("cover_or_limited",),
            (),
        ),
    },
    "中州期货": {
        "html": FormatProfile(
            ("wechat:labeled",),
            ("操作策略", "操作建议", "策略建议", "核心观点", "投资建议"),
        ),
    },
    "紫金天风": {
        "html": FormatProfile(
            ("site:attachment", "site:labeled", "site:limited", "site:prose"),
            ("核心观点",),
        ),
    },
}

COMPANY_SUFFIX = re.compile(r"(?:有限责任公司|股份有限公司|有限公司)$")
FILE_ISSUER = re.compile(r"^(.+?)_\d+(?:_[A-Za-z0-9]+)*$")
ISSUERS = {
    spelling: name
    for name in PROFILES
    for spelling in (name, name.removesuffix("期货"), name if name.endswith("期货") else name + "期货")
}
ISSUERS["广州金控期货"] = "广金期货"
ISSUERS["浙江新世纪期货"] = "浙江新世纪"
ISSUERS["中金财富期货"] = "中金财富"


def resolve_profile(
    institution: str | None, title: str | None, file_format: str | None
) -> tuple[str | None, FormatProfile | None]:
    """Find a profile by authenticated metadata or a recognised collection filename."""
    name = COMPANY_SUFFIX.sub("", (institution or "").strip())
    if not name and (match := FILE_ISSUER.fullmatch(title or "")):
        name = match[1]
    issuer = ISSUERS.get(name)
    if issuer is None or file_format is None:
        return issuer, None
    return issuer, PROFILES[issuer].get(file_format)
