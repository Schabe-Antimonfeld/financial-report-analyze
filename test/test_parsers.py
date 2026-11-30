"""格式解析器单元测试（pytest 风格）。

覆盖 HTML 编码识别、正文容器、标题路径、表格网格和附件引用，并用
伪造的 pdftotext XHTML、Tesseract TSV 输出覆盖 PDF 与 PNG 的坐标和
错误分支。测试不依赖 Poppler 或 Tesseract 可执行文件。

运行：``python -m pytest test/test_parsers.py -v``
"""
from __future__ import annotations

import codecs
import struct
import subprocess
from unittest.mock import patch

import pytest

from backend.models import Block, ExtractionResult, RawArticle, ReportMetadata
from backend.parsers import extract_blocks
from backend.parsers.html import decode_html, extract_html
from backend.parsers.pdf import (
    PDF_LAYOUT_COMMAND,
    PDF_TEXT_COMMAND,
    build_column_edges,
    extract_pdf,
    group_words,
)
from backend.parsers.png import TESSERACT_COMMAND, extract_png
from backend.parsers.table import extract_strategy_table
from backend.rules import extract_metadata, extract_opinions


def _article(content: bytes, file_format: str) -> RawArticle:
    """构造测试用原文。"""
    return RawArticle(
        article_id=7,
        relative_path=f"reports/sample.{file_format}",
        content_hash="hash-7",
        format=file_format,
        content=content,
    )


def _completed(stdout: bytes) -> subprocess.CompletedProcess[bytes]:
    """构造成功的子进程结果。"""
    return subprocess.CompletedProcess(
        args=[],
        returncode=0,
        stdout=stdout,
        stderr=b"",
    )


def test_mixed_html_keeps_prose_between_sections_in_reading_order():
    html = """<article><div><h2>铜</h2><div>库存数据</div>
        预计<strong>铜价</strong>下周震荡。<br>留意交割。
        <h2>铝</h2>预计铝价短期偏弱。<div><a href="/">返回首页</a></div>
        </div></article>"""
    blocks = extract_blocks(_article(html.encode(), "html")).blocks
    clauses = [block for block in blocks if block.text.startswith("预计")]
    assert [(block.text, block.heading_path[-1]) for block in clauses] == [
        ("预计铜价下周震荡。", "铜"), ("预计铝价短期偏弱。", "铝"),
    ]
    scopes = extract_opinions(blocks, ReportMetadata()).scopes
    assert {(scope.scope_id, scope.direction) for scope in scopes} == {
        ("cu||week:next", "range"), ("al||short_term", "bearish"),
    }


def test_plain_table_headers_link_forecast_to_row_product():
    html = """<article><table><tr><td>品种</td><td>分析要点</td></tr>
        <tr><td>铜</td><td>昨日价格下跌。预计短期偏强。</td></tr>
        <tr><td>铝</td><td>预计锌价上涨。</td></tr></table></article>"""
    blocks = extract_blocks(_article(html.encode(), "html")).blocks
    [scope] = extract_opinions(blocks, ReportMetadata()).scopes
    assert (scope.scope_id, scope.direction) == ("cu||short_term", "bullish")
    [evidence] = scope.evidence
    assert evidence.quote == "预计短期偏强"
    assert evidence.block_id == next(block.block_id for block in blocks if evidence.quote in block.text)


def test_current_html_headline_supplies_title_and_direction():
    article = _article("""<article><h1>全国客服热线</h1>
        <h2>【徽商头条】玻璃震荡偏空</h2><p>关注库存变化。</p>
        <p>上一篇：铜短期看涨</p></article>""".encode(), "html")
    blocks = extract_blocks(article).blocks
    metadata = extract_metadata(article, blocks)
    [scope] = extract_opinions(blocks, metadata).scopes
    assert metadata.title == "【徽商头条】玻璃震荡偏空"
    assert (scope.product_id, scope.direction) == ("fg", "bearish")
    assert scope.evidence[0].quote == metadata.title
    assert all("上一篇" not in block.text for block in blocks)


def test_html_headline_date_does_not_make_the_direction_historical():
    title = "检修装置增多，甲醇偏强运行-甲醇早评-2024年3月19日"
    article = _article(f"<article><h2>{title}</h2><p>关注库存。</p></article>".encode(), "html")
    blocks = extract_blocks(article).blocks
    [scope] = extract_opinions(blocks, extract_metadata(article, blocks)).scopes
    assert (scope.product_id, scope.direction, scope.evidence[0].quote) == ("ma", "bullish", title)


def test_html_headline_uses_report_topic_to_resolve_price_alias():
    title = "供应收紧或致油价维持震荡-原油早评-2024年3月4日"
    article = _article(f"<article><h2>{title}</h2><p>关注库存。</p></article>".encode(), "html")
    blocks = extract_blocks(article).blocks
    [scope] = extract_opinions(blocks, extract_metadata(article, blocks)).scopes
    assert (scope.product_id, scope.direction, scope.evidence[0].quote) == ("sc", "range", title)


def test_html_layout_table_keeps_named_forecast_and_ignores_other_products():
    forecast = "短期来看，棉花依旧维持震荡整理的概率较大"
    html = (
        "<article><h1>棉花早评2024-03-15</h1><table>"
        "<tr><td>昨日棉花下跌。预计铜价上涨。"
        "短期来看，我们认为棉花现货价格仍将下跌。</td></tr>"
        f"<tr><td>{forecast}。建议观望。</td></tr></table></article>"
    )
    article = _article(html.encode(), "html")
    blocks = extract_blocks(article).blocks
    scopes = extract_opinions(blocks, extract_metadata(article, blocks)).scopes
    [scope] = [scope for scope in scopes if scope.direction]
    assert (scope.product_id, scope.period_key, scope.direction) == ("cf", "short_term", "range")
    assert scope.evidence[0].quote == forecast


def _pdf_xhtml() -> bytes:
    """构造两页的 bbox-layout XHTML。"""
    return """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
<body>
<div class="doc">
<page width="600" height="800">
<flow><block>
<line xMin="10" yMin="20" xMax="140" yMax="35">
<word xMin="10" yMin="20" xMax="40" yMax="35">Hello</word>
<word xMin="45" yMin="20" xMax="80" yMax="35">world</word>
<word xMin="85" yMin="20" xMax="110" yMax="35">沪铜</word>
<word xMin="112" yMin="20" xMax="140" yMax="35">2404</word>
</line>
<line xMin="20" yMin="50" xMax="80" yMax="70">
<word xMin="20" yMin="50" xMax="80" yMax="70">第二行</word>
</line>
</block></flow>
</page>
<page width="400" height="500">
<flow><block>
<line xMin="5" yMin="10" xMax="60" yMax="30">
<word xMin="5" yMin="10" xMax="60" yMax="30">风险提示</word>
</line>
</block></flow>
</page>
</div>
</body>
</html>""".encode("utf-8")


def _pdf_strategy_xhtml() -> bytes:
    """构造与宝城样本一致的品种 × 周期版面词框。"""
    return """<html xmlns="http://www.w3.org/1999/xhtml"><body><page width="595.32" height="841.92">
    <block><line><word xMin="92.184" yMin="189.61664" xMax="114.5" yMax="200.65664">品种</word></line></block>
    <block><line><word xMin="162.38" yMin="189.61664" xMax="185.06" yMax="200.65664">短期</word></line></block>
    <block><line><word xMin="197.81" yMin="189.61664" xMax="220.49" yMax="200.65664">中期</word></line></block>
    <block><line><word xMin="233.21" yMin="189.61664" xMax="255.89" yMax="200.65664">日内</word></line></block>
    <block><line><word xMin="300" yMin="189.61664" xMax="346" yMax="200.65664">策略参考</word></line></block>
    <block><line><word xMin="92.184" yMin="224.82896" xMax="106.22" yMax="235.38896">铜</word><word xMin="106.22" yMin="224.82896" xMax="128.18" yMax="235.38896">2404</word></line></block>
    <block><line><word xMin="164.45" yMin="225.569" xMax="183.05" yMax="234.569">上涨</word></line></block>
    <block><line><word xMin="199.85" yMin="225.569" xMax="218.45" yMax="234.569">震荡</word></line></block>
    <block><line><word xMin="235.01" yMin="219.689" xMax="253.85" yMax="228.689">震荡</word></line></block>
    <block><line><word xMin="304" yMin="225.569" xMax="341.47" yMax="234.569">逢低做多</word></line></block>
    <block><line><word xMin="235.01" yMin="231.449" xMax="253.85" yMax="240.449">偏强</word></line></block>
    <block><line><word xMin="92.184" yMin="252.69896" xMax="106.22" yMax="263.25896">锌</word><word xMin="106.22" yMin="252.69896" xMax="128.18" yMax="263.25896">2404</word></line></block>
    <block><line><word xMin="164.45" yMin="253.439" xMax="183.05" yMax="262.439">下跌</word></line></block>
    <block><line><word xMin="199.85" yMin="253.439" xMax="218.45" yMax="262.439">上涨</word></line></block>
    <block><line><word xMin="222" yMin="253.439" xMax="250.97" yMax="262.439">震荡</word></line></block>
    <block><line><word xMin="56" yMin="300" xMax="100" yMax="312">后市展望</word></line></block>
    <block><line><word xMin="56" yMin="330" xMax="200" yMax="342">铜价震荡上行</word></line></block>
    </page></body></html>""".encode("utf-8")


def _strategy_words() -> list[dict]:
    """宝城策略表的词框（单位：PDF 点），供表结构单元测试使用。"""
    raw = [
        ("品种", [92.184, 189.61664, 114.5, 200.65664]),
        ("短期", [162.38, 189.61664, 185.06, 200.65664]),
        ("中期", [197.81, 189.61664, 220.49, 200.65664]),
        ("日内", [233.21, 189.61664, 255.89, 200.65664]),
        ("铜", [92.184, 224.82896, 106.22, 235.38896]),
        ("2404", [106.22, 224.82896, 128.18, 235.38896]),
        ("上涨", [164.45, 225.569, 183.05, 234.569]),
        ("震荡", [199.85, 225.569, 218.45, 234.569]),
        ("震荡偏强", [222, 225.569, 250.97, 234.569]),
        ("锌", [92.184, 252.69896, 106.22, 263.25896]),
        ("2404", [106.22, 252.69896, 128.18, 263.25896]),
        ("下跌", [164.45, 253.439, 183.05, 262.439]),
        ("上涨", [199.85, 253.439, 218.45, 262.439]),
        ("震荡", [222, 253.439, 250.97, 262.439]),
    ]
    return [
        {"text": text, "bbox": list(bbox), "order": index}
        for index, (text, bbox) in enumerate(raw)
    ]


def _scale(words: list[dict], factor: float) -> list[dict]:
    """按坐标系比例缩放词框，模拟 300 DPI 派生 PNG 的像素坐标。"""
    return [
        {
            **word,
            "bbox": [value * factor for value in word["bbox"]],
        }
        for word in words
    ]


def _cells_by_label(table: dict | None) -> dict[tuple[str, str], dict]:
    """把策略表单元格按 (行标签, 周期) 建索引。"""
    assert table is not None
    return {
        (cell["table"]["row_label"], cell["table"]["headers"][0]): cell
        for cell in table["cells"]
    }


def _png_bytes(width: int = 640, height: int = 480) -> bytes:
    """构造只含签名和 IHDR 的 PNG 头部。"""
    return (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">II", width, height)
    )


def _tesseract_tsv() -> bytes:
    """构造带两行和低置信度词的 Tesseract TSV。"""
    header = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\t"
        "left\ttop\twidth\theight\tconf\ttext\n"
    )
    rows = [
        "5\t1\t1\t1\t1\t1\t10\t20\t30\t20\t95\t沪\n",
        "5\t1\t1\t1\t1\t2\t40\t20\t20\t20\t90\t铜\n",
        "5\t1\t1\t1\t2\t1\t12\t50\t40\t20\t45\t看多\n",
        "5\t2\t1\t1\t1\t1\t5\t8\t30\t12\t99\t风险\n",
    ]
    return (header + "".join(rows)).encode("utf-8")


def _strategy_tesseract_tsv() -> bytes:
    """构造含品种、周期表头和铜 2404 一行的 OCR 表格。"""
    header = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\t"
        "left\ttop\twidth\theight\tconf\ttext\n"
    )
    rows = [
        "5\t1\t1\t1\t1\t1\t10\t10\t20\t10\t95\t品种\n",
        "5\t1\t1\t1\t1\t2\t40\t10\t20\t10\t95\t短期\n",
        "5\t1\t1\t1\t1\t3\t70\t10\t20\t10\t95\t中期\n",
        "5\t1\t1\t1\t1\t4\t100\t10\t20\t10\t95\t日内\n",
        "5\t1\t1\t1\t2\t1\t10\t40\t10\t10\t95\t铜\n",
        "5\t1\t1\t1\t2\t2\t20\t40\t25\t10\t95\t2404\n",
        "5\t1\t1\t1\t2\t3\t40\t40\t20\t10\t95\t上涨\n",
        "5\t1\t1\t1\t2\t4\t70\t40\t20\t10\t95\t震荡\n",
        "5\t1\t1\t1\t2\t5\t96\t40\t24\t10\t95\t震荡偏强\n",
    ]
    return (header + "".join(rows)).encode("utf-8")


# --------------------------------------------------------------------------
# HTML 编码
# --------------------------------------------------------------------------


def test_decode_utf8_without_meta() -> None:
    """无声明时按 UTF-8 解码。"""
    source = "<html><body>中文正文</body></html>"
    text, encoding = decode_html(source.encode("utf-8"))
    assert text == source
    assert encoding == "utf-8"


def test_decode_gb18030_with_meta_charset() -> None:
    """meta charset 的 GB2312 别名映射到 GB18030。"""
    source = '<html><head><meta charset="gb2312"></head><body>中文正文</body></html>'
    text, encoding = decode_html(source.encode("gb18030"))
    assert text == source
    assert encoding == "gb18030"


def test_decode_gb18030_with_http_equiv() -> None:
    """http-equiv Content-Type 同样能识别中文编码。"""
    source = (
        '<html><head><meta http-equiv="Content-Type" '
        'content="text/html; charset=gb_2312-80"></head>'
        "<body>期货早报</body></html>"
    )
    text, encoding = decode_html(source.encode("gb18030"))
    assert text == source
    assert encoding == "gb18030"


def test_decode_utf8_bom() -> None:
    """UTF-8 BOM 优先于页面声明。"""
    source = "<html><body>带 BOM 的正文</body></html>"
    content = codecs.BOM_UTF8 + source.encode("utf-8")
    text, encoding = decode_html(content)
    assert text == source
    assert encoding == "utf-8-sig"


def test_decode_utf16_bom() -> None:
    """UTF-16 LE BOM 能被正确剥离和识别。"""
    source = "<html><body>UTF16 正文</body></html>"
    content = codecs.BOM_UTF16_LE + source.encode("utf-16-le")
    text, encoding = decode_html(content)
    assert text == source
    assert encoding == "utf-16-le"


def test_decode_all_encodings_fail() -> None:
    """非法字节在全部严格解码失败后抛出 encoding_error。"""
    content = b"<html><body>" + bytes([0x81]) + b"</body></html>"
    with pytest.raises(ValueError, match="encoding_error"):
        decode_html(content)


# --------------------------------------------------------------------------
# HTML 正文、表格与附件
# --------------------------------------------------------------------------


def test_container_selection_removes_nav_and_hidden() -> None:
    """优先正文容器，并去掉导航、脚本和隐藏节点。"""
    source = (
        "<html><body>"
        "<nav><p>导航链接</p></nav>"
        '<div class="rich_media_content article">'
        "<p>第一段正文</p>"
        '<p style="display: none">隐藏段</p>'
        "<p>第二段正文</p>"
        "</div>"
        "<script>忽略脚本</script>"
        "</body></html>"
    )
    result = extract_html(_article(source.encode("utf-8"), "html"))
    assert [block.text for block in result.blocks] == ["第一段正文", "第二段正文"]
    assert result.issues == []


def test_heading_path() -> None:
    """语义标题弹出同级或更低层级并维护路径。"""
    source = (
        "<html><body><article>"
        "<h1>一、总览</h1><p>甲</p>"
        "<h2>铜</h2><p>乙</p>"
        "<h1>二、风险</h1><p>丙</p>"
        "</article></body></html>"
    )
    result = extract_html(_article(source.encode("utf-8"), "html"))
    assert [
        (block.kind, block.text, block.heading_path) for block in result.blocks
    ] == [
        ("heading", "一、总览", ["一、总览"]),
        ("paragraph", "甲", ["一、总览"]),
        ("heading", "铜", ["一、总览", "铜"]),
        ("paragraph", "乙", ["一、总览", "铜"]),
        ("heading", "二、风险", ["二、风险"]),
        ("paragraph", "丙", ["二、风险"]),
    ]


def test_br_split_and_wechat_heading_line() -> None:
    """无 p 的微信正文按 br 拆行，并识别短冒号标题行。"""
    source = (
        '<html><body><div id="js_content">'
        "已知品种：<br>沪铜<br>2026 年展望：<br>看多"
        "</div></body></html>"
    )
    result = extract_html(_article(source.encode("utf-8"), "html"))
    assert [(block.kind, block.text) for block in result.blocks] == [
        ("heading", "已知品种："),
        ("paragraph", "沪铜"),
        ("heading", "2026 年展望："),
        ("paragraph", "看多"),
    ]
    assert result.blocks[1].heading_path == ["已知品种："]
    assert result.blocks[3].heading_path == ["2026 年展望："]


def test_table_grid_headers_and_row_label() -> None:
    """表格遵守 rowspan/colspan，并生成表头和行标签。"""
    source = (
        "<html><body><article><h2>价格</h2><table>"
        '<tr><th rowspan="2">品种</th><th colspan="2">价格</th>'
        '<th rowspan="2">观点</th></tr>'
        "<tr><th>收盘</th><th>涨跌</th></tr>"
        "<tr><th>cu2404</th><td>70000</td><td>+100</td><td>看多</td></tr>"
        "</table></article></body></html>"
    )
    result = extract_html(_article(source.encode("utf-8"), "html"))
    cells = {block.text: block for block in result.blocks if block.kind == "table_cell"}
    assert len(cells) == 9
    assert (cells["看多"].table or {})["row"] == 3
    assert (cells["看多"].table or {})["col"] == 4
    assert (cells["看多"].table or {})["headers"] == ["观点"]
    assert (cells["70000"].table or {})["headers"] == ["价格", "收盘"]
    assert (cells["70000"].table or {})["row_label"] == "cu2404"
    assert (cells["70000"].table or {})["contract_text"] == "cu2404"
    assert cells["看多"].heading_path == ["价格"]


def test_manual_table_sample_is_one_based() -> None:
    """手工样例的表格行列从 1 开始，且表头为外层到内层。"""
    source = (
        "<html><body><article><table>"
        '<tr><th rowspan="2">品种</th><th colspan="2">走势</th></tr>'
        "<tr><th>日内</th><th>短期</th></tr>"
        "<tr><th>铜</th><td>震荡偏强</td><td>上涨</td></tr>"
        "</table></article></body></html>"
    )
    result = extract_html(_article(source.encode("utf-8"), "html"))
    cells = {block.text: block for block in result.blocks if block.kind == "table_cell"}
    table = cells["震荡偏强"].table or {}
    assert table["row"] == 3
    assert table["col"] == 2
    assert table["headers"] == ["走势", "日内"]
    assert table["row_label"] == "铜"
    assert table["contract_text"] is None


def test_attachment_refs() -> None:
    """扩展名匹配或带 download 的链接成为附件引用。"""
    source = (
        '<html><body><div id="js_content"><p>正文</p>'
        '<a href="files/a.PDF?download=1">附件一</a>'
        '<a href="/reports/b.html">附件二</a>'
        '<a href="/files/c.docx" download>下载文档</a>'
        '<a href="/files/d.txt">普通链接</a>'
        '<a href="https://example.com/e.png#preview">图片</a>'
        "</div></body></html>"
    )
    result = extract_html(_article(source.encode("utf-8"), "html"))
    assert [ref.href for ref in result.attachment_refs] == [
        "files/a.PDF?download=1",
        "/reports/b.html",
        "/files/c.docx",
        "https://example.com/e.png#preview",
    ]
    assert [ref.label for ref in result.attachment_refs] == [
        "附件一",
        "附件二",
        "下载文档",
        "图片",
    ]
    assert all(
        ref.location.get("format") == "html" for ref in result.attachment_refs
    )


def test_attachment_refs_are_absent_for_plain_body() -> None:
    """纯正文页面不产生附件引用。"""
    source = "<html><body><article><p>正文</p></article></body></html>"
    result = extract_html(_article(source.encode("utf-8"), "html"))
    assert result.attachment_refs == []


def test_body_missing() -> None:
    """只有导航时返回 body_missing 和空正文。"""
    source = "<html><body><nav>导航</nav><script>脚本</script></body></html>"
    result = extract_html(_article(source.encode("utf-8"), "html"))
    assert result.blocks == []
    assert len(result.issues) == 1
    assert result.issues[0].code == "body_missing"
    assert result.issues[0].detail == "No readable report body"


def test_empty_container_returns_body_missing() -> None:
    """容器存在但抽不出正文时返回 body_missing，而不是抛异常。"""
    source = '<html><body><div id="js_content"> <br/> </div></body></html>'
    result = extract_html(_article(source.encode("utf-8"), "html"))
    assert result.blocks == []
    assert "body_missing" in [issue.code for issue in result.issues]


def _html_article(source: str, relative_path: str, article_id: int) -> RawArticle:
    """构造指定相对路径的 HTML 原文。"""
    return RawArticle(
        article_id=article_id,
        relative_path=relative_path,
        content_hash=f"hash-{article_id}",
        format="html",
        content=source.encode("utf-8"),
    )


def test_attachment_relative_path() -> None:
    """合法相对链接解析成 data/ 下的规范相对路径。"""
    source = (
        '<html><body><div id="js_content"><p>正文</p>'
        '<a href="./铜月报.PDF?download=1#page=2">下载报告</a>'
        '<a href="/files/c.docx" download>文档</a>'
        "</div></body></html>"
    )
    result = extract_html(_html_article(source, "data1/20240301/页.html", 9))
    assert [ref.relative_path for ref in result.attachment_refs] == [
        "data1/20240301/铜月报.PDF",
        "files/c.docx",
    ]
    assert result.issues == []


def test_attachment_remote_rejected() -> None:
    """远端链接保留引用但标记 attachment_remote，不给相对路径。"""
    source = (
        '<html><body><div id="js_content"><p>正文</p>'
        '<a href="https://example.com/e.png#preview">图片</a>'
        "</div></body></html>"
    )
    result = extract_html(_html_article(source, "data1/20240301/页.html", 10))
    assert [ref.relative_path for ref in result.attachment_refs] == [None]
    assert [issue.code for issue in result.issues] == ["attachment_remote"]


def test_attachment_outside_root_rejected() -> None:
    """跳出资料根的相对链接标记 attachment_outside_root。"""
    source = (
        '<html><body><div id="js_content"><p>正文</p>'
        '<a href="../../../x.pdf">越界</a>'
        "</div></body></html>"
    )
    result = extract_html(_html_article(source, "data1/20240301/页.html", 11))
    assert [ref.relative_path for ref in result.attachment_refs] == [None]
    assert [issue.code for issue in result.issues] == ["attachment_outside_root"]


def test_section_span_lines_become_blocks() -> None:
    """大越模板：section 内 span 用 <br> 分行时每行都要成为块。"""
    source = (
        '<html><body><div id="js_content">'
        "<section><span>铁矿石：<br/>"
        "1、基本面：本周港口库存继续积累；偏空<br/>"
        "6、预期：预计本周矿价维持震荡运行。I2405：890-915区间逢高抛空，止损925。<br/>"
        "</span></section>"
        "</div></body></html>"
    )
    result = extract_html(_article(source.encode("utf-8"), "html"))

    texts = [block.text for block in result.blocks]
    assert "铁矿石：" in texts
    assert any("890-915" in text for text in texts)
    assert all(block.heading_path == ["铁矿石："] for block in result.blocks[1:])

def test_rowspan_zero_spans_group() -> None:
    """rowspan=0 在所在行组内延伸，日内与短期仍能区分。"""
    source = (
        '<html><body><div id="js_content"><table>'
        '<thead><tr><th rowspan="2">品种</th><th colspan="2">走势</th></tr>'
        "<tr><th>日内</th><th>短期</th></tr></thead>"
        "<tbody>"
        '<tr><th rowspan="0">铜</th><td>震荡偏强</td><td>上涨</td></tr>'
        "<tr><td>观望</td><td>回落</td></tr>"
        "</tbody></table></div></body></html>"
    )
    result = extract_html(_article(source.encode("utf-8"), "html"))

    cells = {block.text: block.table for block in result.blocks if block.kind == "table_cell"}
    assert cells["震荡偏强"]["headers"] == ["走势", "日内"]
    assert cells["上涨"]["headers"] == ["走势", "短期"]
    assert cells["震荡偏强"]["row_label"] == "铜"
    assert result.issues == []


def test_attachment_only_page_keeps_reference() -> None:
    """只含附件链接的页面也要返回可查的附件引用与位置。"""
    source = (
        '<html><body><div id="js_content"><p> </p>'
        '<a href="files/铜月报.PDF">下载报告</a>'
        "</div></body></html>"
    )
    result = extract_html(_html_article(source, "data1/20240301/页.html", 12))

    assert [ref.href for ref in result.attachment_refs] == ["files/铜月报.PDF"]
    assert result.attachment_refs[0].relative_path == "data1/20240301/files/铜月报.PDF"
    assert result.attachment_refs[0].location["element_index"] >= 1

def test_nested_leaf_div_span_has_no_duplicate() -> None:
    """span 在叶子 div 内时只输出一次，不重复（回归）。"""
    source = (
        '<html><body><div id="js_content">'
        "<span>铜：<br/>预计上涨</span>"
        "</div></body></html>"
    )
    result = extract_html(_article(source.encode("utf-8"), "html"))

    texts = [block.text for block in result.blocks]
    assert texts.count("铜：") == 1
    assert sum(1 for text in texts if "预计上涨" in text) == 1


def test_malformed_attachment_url_keeps_body() -> None:
    """畸形附件 URL 不应让整篇解析失败（回归）。"""
    source = (
        '<html><body><div id="js_content"><p>正文一段</p>'
        '<a href="http://[bad]/x.pdf">坏链接</a>'
        "</div></body></html>"
    )
    result = extract_html(_html_article(source, "data1/20240301/页.html", 13))

    assert any("正文一段" in block.text for block in result.blocks)
    assert [ref.relative_path for ref in result.attachment_refs] == [None]
    assert "attachment_invalid" in [issue.code for issue in result.issues]



def test_encoding_error_result() -> None:
    """编码失败返回 encoding_error 且不抛异常。"""
    content = b"<html><body>" + bytes([0x81]) + b"</body></html>"
    result = extract_html(_article(content, "html"))
    assert result.blocks == []
    assert [issue.code for issue in result.issues] == ["encoding_error"]


def test_visibility_hidden_content_is_kept() -> None:
    """``#js_content`` 带 ``visibility:hidden`` 时仍应抽取正文。"""
    html = (
        '<html><body><nav>首页</nav>'
        '<div id="js_content" style="visibility: hidden;">'
        "<h2>铁矿石</h2>"
        "<p>预计本周矿价维持震荡运行。</p>"
        "</div></body></html>"
    )
    result = extract_html(_article(html.encode("utf-8"), "html"))
    texts = [block.text for block in result.blocks]
    assert "铁矿石" in texts
    assert any("预计本周矿价" in text for text in texts)
    assert not any("首页" in text for text in texts)
    assert result.issues == []


def test_first_column_cell_becomes_row_label() -> None:
    """``<td>股指</td>`` 不是 ``th``，也应成为该行的 row_label。"""
    html = (
        "<html><body><div id=\"js_content\">"
        "<table>"
        "<tr><th>品种</th><th>分析要点</th><th>团队</th></tr>"
        "<tr><td>股指</td><td>四组期指偏强震荡。</td><td>宏观团队</td></tr>"
        "<tr><td>铜及国际铜</td><td>沪铜震荡为主。</td><td>金属团队</td></tr>"
        "</table>"
        "</div></body></html>"
    )
    result = extract_html(_article(html.encode("utf-8"), "html"))
    labels = {
        block.table["row_label"]
        for block in result.blocks
        if block.kind == "table_cell" and block.table is not None
    }
    assert "股指" in labels
    assert "铜及国际铜" in labels
    analysis = next(
        block
        for block in result.blocks
        if block.kind == "table_cell" and "四组期指" in block.text
    )
    assert analysis.table["row_label"] == "股指"
    assert analysis.table["row"] == 2
    assert analysis.table["col"] == 2


# --------------------------------------------------------------------------
# PDF 正文、策略表与错误分支
# --------------------------------------------------------------------------


def test_pdf_layout_bbox_and_pages() -> None:
    """XHTML 行坐标、分页和页码映射正确。"""
    with patch("backend.parsers.pdf.subprocess.run") as run:
        run.return_value = _completed(_pdf_xhtml())
        result = extract_pdf(_article(b"%PDF-fake", "pdf"))
    assert run.call_count == 1
    assert run.call_args.args[0] == PDF_LAYOUT_COMMAND
    assert run.call_args.kwargs["input"] == b"%PDF-fake"
    assert [block.text for block in result.blocks] == [
        "Hello world沪铜2404",
        "第二行",
        "风险提示",
    ]
    first = result.blocks[0].location
    assert first["format"] == "pdf"
    assert first["page"] == 1
    assert first["bbox"] == [10.0, 20.0, 140.0, 35.0]
    assert first["page_size"] == [600.0, 800.0]
    second = result.blocks[2].location
    assert second["page"] == 2
    assert second["bbox"] == [5.0, 10.0, 60.0, 30.0]
    assert second["page_size"] == [400.0, 500.0]


def test_pdf_strategy_table_cells_and_body_are_separated() -> None:
    """PDF 策略表还原三个周期，并不再与正文行重复。"""
    with patch("backend.parsers.pdf.subprocess.run") as run:
        run.return_value = _completed(_pdf_strategy_xhtml())
        result = extract_blocks(_article(b"%PDF-fake", "pdf"))
    cells = {
        ((block.table or {})["row_label"], (block.table or {})["headers"][0]): block
        for block in result.blocks
        if block.kind == "table_cell"
    }
    assert cells[("铜", "日内")].text == "震荡偏强"
    assert cells[("铜", "短期")].text == "上涨"
    assert cells[("铜", "中期")].text == "震荡"
    assert cells[("铜", "短期")].location["bbox"] == [
        164.45,
        225.569,
        183.05,
        234.569,
    ]
    assert cells[("铜", "短期")].table["contract_text"] == "2404"
    assert cells[("铜", "短期")].table["row"] == 2
    assert cells[("铜", "短期")].table["col"] == 2
    assert cells[("锌", "中期")].text == "上涨"
    paragraphs = [block.text for block in result.blocks if block.kind == "paragraph"]
    assert paragraphs == ["策略参考", "逢低做多", "后市展望", "铜价震荡上行"]
    scopes = extract_opinions(result.blocks, ReportMetadata()).scopes
    assert {scope.period_key: scope.direction for scope in scopes if scope.contract == "CU2404"} == {
        "intraday": "bullish", "short_term": "bullish", "medium_term": "range",
    }


def test_pdf_scanned_page_uses_ocr_and_maps_coordinates() -> None:
    """只有空文字层页面进入 OCR，像素框按页尺寸映射回 PDF。"""
    mixed = (
        b'<html xmlns="http://www.w3.org/1999/xhtml"><body>'
        b'<page width="600" height="800"><block><line>'
        b'<word xMin="10" yMin="20" xMax="80" yMax="35">Normal text</word>'
        b"</line></block></page>"
        b'<page width="600" height="800"></page></body></html>'
    )
    ocr_block = Block(
        block_id="",
        order=0,
        raw_article_id=7,
        content_hash="hash",
        kind="paragraph",
        text="扫描正文",
        location={
            "format": "png",
            "bbox": [120, 160, 240, 200],
            "image_size": [1200, 1600],
        },
    )
    with (
        patch("backend.parsers.pdf.subprocess.run") as run,
        patch("backend.parsers.png.extract_png") as ocr,
    ):
        run.side_effect = [_completed(mixed), _completed(_png_bytes(1200, 1600))]
        ocr.return_value = ExtractionResult(blocks=[ocr_block])
        result = extract_pdf(_article(b"%PDF-fake", "pdf"))
    assert run.call_count == 2
    assert run.call_args_list[1].args[0][:4] == ["pdftoppm", "-f", "2", "-l"]
    assert [block.text for block in result.blocks] == ["Normal text", "扫描正文"]
    assert result.blocks[0].location["page"] == 1
    assert result.blocks[1].location["format"] == "pdf"
    assert result.blocks[1].location["page"] == 2
    assert result.blocks[1].location["bbox"] == [60.0, 80.0, 120.0, 100.0]
    assert result.blocks[1].location["page_size"] == [600.0, 800.0]
    assert [
        issue.page for issue in result.issues if issue.code == "pdf_ocr_fallback"
    ] == [2]


def test_ocr_failure_keeps_readable_text_layer() -> None:
    """OCR 失败时不丢弃仍可读的文字层，并记录回退原因。"""
    degraded = (
        b'<html xmlns="http://www.w3.org/1999/xhtml"><body>'
        b'<page width="600" height="800"><block><line>'
        b'<word xMin="10" yMin="20" xMax="40" yMax="35">'
        + "铜价".encode("utf-8")
        + b"</word>"
        b'<word xMin="40" yMin="20" xMax="70" yMax="35">'
        + "\ufffd\ufffd".encode("utf-8")
        + b"</word>"
        b"</line></block></page></body></html>"
    )
    with patch("backend.parsers.pdf.subprocess.run") as run:
        run.side_effect = [
            _completed(degraded),
            FileNotFoundError("pdftoppm"),
        ]
        result = extract_pdf(_article(b"%PDF-fake", "pdf"))
    assert [block.text for block in result.blocks] == ["铜价\ufffd\ufffd"]
    assert [issue.code for issue in result.issues] == [
        "pdf_ocr_fallback",
        "pdf_render_missing",
        "pdf_text_fallback",
    ]
    assert result.issues[-1].page == 1


def test_pdf_command_failure_falls_back_to_text() -> None:
    """命令失败后调用 -layout 回退并保留部分正文。"""
    failure = subprocess.CalledProcessError(1, ["pdftotext"], stderr=b"bad")
    fallback = _completed("第一页\n第二行\f第二页\n".encode("utf-8"))
    with patch("backend.parsers.pdf.subprocess.run") as run:
        run.side_effect = [failure, fallback]
        result = extract_pdf(_article(b"%PDF-fake", "pdf"))
    assert run.call_count == 2
    assert run.call_args_list[1].args[0] == PDF_TEXT_COMMAND
    assert [issue.code for issue in result.issues] == [
        "pdf_command_failed",
        "pdf_text_fallback",
    ]
    assert [block.text for block in result.blocks] == ["第一页", "第二行", "第二页"]
    assert result.blocks[0].location["bbox"] is None
    assert result.blocks[0].location["page_size"] is None
    assert result.blocks[2].location["page"] == 2


def test_pdf_layout_failure_falls_back_to_text() -> None:
    """XHTML 损坏时记录 pdf_layout_failed 并回退。"""
    with patch("backend.parsers.pdf.subprocess.run") as run:
        run.side_effect = [
            _completed(b"not-xhtml"),
            _completed("回退正文".encode("utf-8")),
        ]
        result = extract_pdf(_article(b"%PDF-fake", "pdf"))
    assert [issue.code for issue in result.issues] == [
        "pdf_layout_failed",
        "pdf_text_fallback",
    ]
    assert [block.text for block in result.blocks] == ["回退正文"]


def test_pdf_tool_missing_falls_back_to_text() -> None:
    """缺少 pdftotext 时记录 pdf_tool_missing 并尝试回退。"""
    with patch("backend.parsers.pdf.subprocess.run") as run:
        run.side_effect = [
            FileNotFoundError("pdftotext"),
            _completed(b"fallback text"),
        ]
        result = extract_pdf(_article(b"%PDF-fake", "pdf"))
    assert [issue.code for issue in result.issues] == [
        "pdf_tool_missing",
        "pdf_text_fallback",
    ]
    assert [block.text for block in result.blocks] == ["fallback text"]


def test_pdf_timeout_falls_back_to_text() -> None:
    """超时记录 pdf_timeout 并尝试回退。"""
    timeout = subprocess.TimeoutExpired(["pdftotext"], 60)
    with patch("backend.parsers.pdf.subprocess.run") as run:
        run.side_effect = [timeout, _completed(b"timeout fallback")]
        result = extract_pdf(_article(b"%PDF-fake", "pdf"), timeout=5)
    assert [issue.code for issue in result.issues] == [
        "pdf_timeout",
        "pdf_text_fallback",
    ]
    assert run.call_args.kwargs["timeout"] == 5
    assert result.blocks[0].text == "timeout fallback"


def test_pdf_empty_text_layer() -> None:
    """没有文字行时返回 pdf_text_empty。"""
    empty = (
        b'<html xmlns="http://www.w3.org/1999/xhtml"><body>'
        b'<page width="10" height="10"></page></body></html>'
    )
    with patch("backend.parsers.pdf.subprocess.run") as run:
        run.return_value = _completed(empty)
        result = extract_pdf(_article(b"%PDF-fake", "pdf"), allow_ocr=False)
    assert result.blocks == []
    assert [issue.code for issue in result.issues] == ["pdf_text_empty"]
    assert run.call_count == 1


# --------------------------------------------------------------------------
# PNG / OCR
# --------------------------------------------------------------------------


def test_png_tsv_lines_bbox_and_confidence() -> None:
    """TSV 按行聚合，并记录低置信度词。"""
    content = _png_bytes(640, 480)
    with patch("backend.parsers.png.subprocess.run") as run:
        run.return_value = _completed(_tesseract_tsv())
        result = extract_png(_article(content, "png"))
    assert run.call_count == 1
    assert run.call_args.args[0] == TESSERACT_COMMAND
    assert run.call_args.kwargs["input"] == content
    assert [block.text for block in result.blocks] == ["沪铜", "看多", "风险"]
    first = result.blocks[0].location
    assert first["format"] == "png"
    assert first["bbox"] == [10, 20, 60, 40]
    assert first["image_size"] == [640, 480]
    assert result.blocks[1].location["bbox"] == [12, 50, 52, 70]
    assert [issue.code for issue in result.issues] == ["ocr_review"]
    assert "看多" in result.issues[0].detail
    assert result.issues[0].page == 1


def test_png_strategy_table() -> None:
    """PNG OCR 词框可还原与 PDF 相同的周期单元格。"""
    with patch("backend.parsers.png.subprocess.run") as run:
        run.return_value = _completed(_strategy_tesseract_tsv())
        result = extract_png(_article(_png_bytes(), "png"))
    cells = {
        ((block.table or {})["row_label"], (block.table or {})["headers"][0]): block
        for block in result.blocks
        if block.kind == "table_cell"
    }
    assert cells[("铜", "日内")].text == "震荡偏强"
    assert cells[("铜", "短期")].text == "上涨"
    assert cells[("铜", "中期")].text == "震荡"
    assert cells[("铜", "短期")].table["contract_text"] == "2404"
    assert cells[("铜", "短期")].location["bbox"] == [40, 40, 60, 50]
    assert cells[("铜", "短期")].location["image_size"] == [640, 480]


def test_png_zero_dimension_is_rejected() -> None:
    """零宽或零高图片不进入 OCR。"""
    with patch("backend.parsers.png.subprocess.run") as run:
        result = extract_png(_article(_png_bytes(width=0), "png"))
    assert run.call_count == 0
    assert [issue.code for issue in result.issues] == ["png_corrupt"]


def test_png_corrupt() -> None:
    """签名或 IHDR 无效时不调用 OCR。"""
    with patch("backend.parsers.png.subprocess.run") as run:
        result = extract_png(_article(b"not a png", "png"))
    assert run.call_count == 0
    assert [issue.code for issue in result.issues] == ["png_corrupt"]
    assert result.blocks == []


def test_png_ocr_tool_missing() -> None:
    """缺少 tesseract 时返回 ocr_tool_missing。"""
    with patch("backend.parsers.png.subprocess.run") as run:
        run.side_effect = FileNotFoundError("tesseract")
        result = extract_png(_article(_png_bytes(), "png"))
    assert [issue.code for issue in result.issues] == ["ocr_tool_missing"]


def test_png_ocr_timeout() -> None:
    """OCR 超时返回 ocr_timeout。"""
    timeout = subprocess.TimeoutExpired(["tesseract"], 60)
    with patch("backend.parsers.png.subprocess.run") as run:
        run.side_effect = timeout
        result = extract_png(_article(_png_bytes(), "png"), timeout=3)
    assert [issue.code for issue in result.issues] == ["ocr_timeout"]
    assert run.call_args.kwargs["timeout"] == 3


def test_png_ocr_command_failed() -> None:
    """OCR 返回非零状态时返回 ocr_failed。"""
    failure = subprocess.CalledProcessError(1, ["tesseract"])
    with patch("backend.parsers.png.subprocess.run") as run:
        run.side_effect = failure
        result = extract_png(_article(_png_bytes(), "png"))
    assert [issue.code for issue in result.issues] == ["ocr_failed"]


# --------------------------------------------------------------------------
# 表格几何：行列分配与坐标系
# --------------------------------------------------------------------------


def test_word_center_assigned_to_row_and_column() -> None:
    """根据词框中心点，将词分配到正确的行列。"""
    words = [
        {
            "text": "上涨",
            "bbox": [164.45, 225.569, 183.05, 234.569],
        }
    ]
    cells = group_words(
        words,
        [210, 243],
        [130, 153, 190, 225],
    )
    assert cells[1, 2] == words


def test_column_edges_follow_sorted_header_centers() -> None:
    """乱序表头按横坐标排序，相邻中心的中点成为列边界。"""
    headers = [
        {"text": "品种", "bbox": [0, 0, 20, 10]},
        {"text": "日内", "bbox": [60, 0, 80, 10]},
        {"text": "短期", "bbox": [20, 0, 40, 10]},
        {"text": "中期", "bbox": [40, 0, 60, 10]},
    ]
    edges = build_column_edges(headers, 0, 80)
    assert edges == [0, 20, 40, 60, 80]
    cells = group_words(
        [{"text": "上涨", "bbox": [25, 12, 35, 20]}],
        [10, 25],
        edges,
    )
    assert [word["text"] for word in cells[1, 2]] == ["上涨"]


def test_strategy_table_handles_pdf_points() -> None:
    """PDF 点坐标下两行数据都进入表结构。"""
    table = extract_strategy_table(_strategy_words())
    cells = _cells_by_label(table)
    assert cells[("铜", "日内")]["text"] == "震荡偏强"
    assert cells[("铜", "短期")]["text"] == "上涨"
    assert cells[("铜", "中期")]["text"] == "震荡"
    assert cells[("锌", "日内")]["text"] == "震荡"
    assert cells[("锌", "短期")]["text"] == "下跌"
    assert cells[("锌", "中期")]["text"] == "上涨"


def test_strategy_table_rows_scale_with_png_pixels() -> None:
    """300 DPI 派生 PNG 的像素坐标下，行距阈值不能按点值截断。"""
    # 300 / 72 ≈ 4.167：宝城表格行距从 27.87 点变成约 116 像素
    scaled = _scale(_strategy_words(), 300 / 72)
    table = extract_strategy_table(scaled)
    cells = _cells_by_label(table)
    assert cells[("铜", "日内")]["text"] == "震荡偏强"
    assert cells[("锌", "短期")]["text"] == "下跌"
    # 第二行必须保留，而不是只识别到第一行
    assert cells[("锌", "中期")]["text"] == "上涨"
    # 两行 × 四列（品种 + 三个周期），共 8 个单元格
    assert len(table["cells"]) == 8


def test_strategy_table_last_column_beyond_header() -> None:
    """最右列取值比表头更宽时仍算作表格单元格。"""
    words = _strategy_words()
    for word in words:
        if word["text"] == "震荡偏强":
            word["bbox"] = [244, 225.569, 280, 234.569]
    table = extract_strategy_table(words)
    cells = _cells_by_label(table)
    assert ("铜", "日内") in cells
    assert cells[("铜", "日内")]["text"] == "震荡偏强"


def test_strategy_table_ends_before_next_section() -> None:
    words = _strategy_words()
    section = [
        {"text": "后市展望", "bbox": [56, 265, 100, 275]},
        {"text": "正文导语", "bbox": [165, 265, 200, 275]},
        {"text": "铁矿2405", "bbox": [92, 285, 128, 295]},
        {"text": "预计下跌", "bbox": [164, 285, 182, 295]},
    ]
    table = extract_strategy_table(words + section)
    cells = _cells_by_label(table)
    assert {label for label, _header in cells} == {"铜", "锌"}
    assert cells[("锌", "短期")]["text"] == "下跌"
    assert all(id(word) not in table["consumed"] for word in section)
