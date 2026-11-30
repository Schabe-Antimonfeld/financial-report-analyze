# 阶段 03 交接 · HTML 提取及清洗

对应实施手册《03-3号-HTML提取及清洗》。本文件说明 `extract_html` 的输入、输出、
真实样本验收结果、问题码口径与已知差异，供 1 号（规则层）和 4 号（编排层）对接。

| 项 | 内容 |
| --- | --- |
| 模块 | `backend/parsers/html.py` |
| 入口 | `extract_html(article: RawArticle) -> ExtractionResult` |
| 分发入口 | `backend.parsers.extract_blocks(article)`（按 `article.format` 选解析器并补公共字段） |
| 数据模型 | `backend/models.py`（`Block`、`AttachmentRef`、`Issue`、`ExtractionResult`） |
| 测试 | `test/test_parsers.py`，`python -m pytest test/test_parsers.py -q` → 45 passed |

## 1. 输入构造

```python
from backend.models import RawArticle
from backend.parsers.html import extract_html

article = RawArticle(
    article_id=102,                              # 必填，来自 raw_articles.id
    relative_path="data1/20240301/大越期货_210629_0.html",  # 必填，/ 分隔的规范相对路径
    content_hash="e68ec1d5d495d6e020ae1e46df5e62a6a1bf3d783992a3ce627acea6df1f4d59",  # 必填，64 位小写 SHA-256
    format="html",                               # 必填，实际识别格式
    content=path.read_bytes(),                   # 必填，从 MySQL 读出的原始字节
)
result = extract_html(article)
```

说明：

- `content` 必须是**数据库里的字节**，不要用磁盘文件实时读取；`relative_path` 决定附件
  相对路径的基准目录，`content_hash` 会原样写进每个 `Block`。
- `collected_on`、`institution_hint` 等字段本模块不使用，可省略。
- `format` 必须是 `"html"`；分发器对 `pdf`、`png` 另有解析器，格式未知时返回
  `parser_unavailable` 问题码。

## 2. 输出结构

`ExtractionResult` 三个字段：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `blocks` | `list[Block]` | 按文档阅读顺序排列的正文块 |
| `attachment_refs` | `list[AttachmentRef]` | 正文容器内发现的附件候选 |
| `issues` | `list[Issue]` | 解析问题，见第 5 节 |

`Block` 字段：

| 字段 | 说明 |
| --- | --- |
| `block_id` | `b-0001` 形式。**由 `extract_blocks` 统一赋值**，直接调 `extract_html` 时为空字符串 |
| `order` | 从 1 开始的阅读序号，同样由 `extract_blocks` 赋值 |
| `raw_article_id` / `content_hash` | 来源原文与内容版本，解析器直接填入 |
| `kind` | `heading` / `paragraph` / `table_cell` |
| `heading_path` | 从外到内的小节路径；大越模板的「品种：」行会作为一级路径 |
| `text` | 原文字串，引用与回查使用它 |
| `normalized` | NFKC + 空白归一后的副本，只供匹配 |
| `location` | `{"format": "html", "element_index": N}`，`N` 从 1 开始、按文档顺序稳定 |
| `table` | 普通块为 `None`；表格块为 `{row, col, headers, row_label, contract_text}`，行列从 1 开始 |

`AttachmentRef` 字段：`href`（原始链接）、`label`（链接文字）、`relative_path`
（解析后的 `data/` 下相对路径，无法解析时为 `None`）、`location`。

## 3. 大越真实样本验收

文件：`data/data1/20240301/大越期货_210629_0.html`

| 指标 | 结果 |
| --- | --- |
| 正文容器 | `div#js_content.rich_media_content` |
| 实际编码 | `utf-8` |
| 容器文本 | 16,489 字符 |
| 提取块数 | 277 |
| 问题码 | 无 |
| 铁矿石小节 | `heading` 块，`heading_path = ["铁矿石："]` |

关键块节选（`block_id` 由 `extract_blocks` 赋值，此处为示意）：

```json
{
  "block_id": "b-0007",
  "order": 7,
  "raw_article_id": 102,
  "content_hash": "e68ec1d5d495d6e020ae1e46df5e62a6a1bf3d783992a3ce627acea6df1f4d59",
  "kind": "heading",
  "heading_path": ["铁矿石："],
  "text": "铁矿石：",
  "normalized": "铁矿石:",
  "location": {"format": "html", "element_index": 7},
  "table": null
}
```

```json
{
  "block_id": "b-0013",
  "order": 13,
  "raw_article_id": 102,
  "content_hash": "e68ec1d5d495d6e020ae1e46df5e62a6a1bf3d783992a3ce627acea6df1f4d59",
  "kind": "paragraph",
  "heading_path": ["铁矿石："],
  "text": "6、预期：在铁水产量复产偏慢低位延续的情况下，短期铁矿需求改善空间不大，预计本周矿价维持震荡运行。I2405：890-915区间逢高抛空，止损925。",
  "normalized": "6、预期:在铁水产量复产偏慢低位延续的情况下,短期铁矿需求改善空间不大,预计本周矿价维持震荡运行。I2405:890-915区间逢高抛空,止损925。",
  "location": {"format": "html", "element_index": 13},
  "table": null
}
```

交给 1 号的结论：展望原句与「区间逢高抛空」的操作建议**在同一块内、可定位**，
规则层按「预计本周矿价维持震荡运行」得 `range`、「890-915区间逢高抛空」得操作建议即可。

## 4. 人工表格用例（多层表头 + `rowspan=0`）

输入：

```html
<table>
  <thead>
    <tr><th rowspan="2">品种</th><th colspan="2">走势</th></tr>
    <tr><th>日内</th><th>短期</th></tr>
  </thead>
  <tbody>
    <tr><th rowspan="0">铜</th><td>震荡偏强</td><td>上涨</td></tr>
    <tr><td>观望</td><td>回落</td></tr>
  </tbody>
</table>
```

输出 9 个 `table_cell` 块（`row`/`col` 从 1 开始），节选：

| text | row | col | headers | row_label |
| --- | ---: | ---: | --- | --- |
| 日内 | 2 | 2 | `["走势","日内"]` | `null` |
| 短期 | 2 | 3 | `["走势","短期"]` | `null` |
| 震荡偏强 | 3 | 2 | `["走势","日内"]` | `"铜"` |
| 上涨 | 3 | 3 | `["走势","短期"]` | `"铜"` |
| 观望 | 4 | 2 | `["走势","日内"]` | `null` |

结论：多层表头能区分「日内 / 短期」，`rowspan=0` 在 `tbody` 内延伸；
第 4 行行标签未继承（见第 6 节已知差异）。

## 5. 问题码

| code | 触发条件 | 调用方处理 |
| --- | --- | --- |
| `encoding_error` | BOM、meta 声明、UTF-8、GB18030 全部解码失败 | 保留原文、进入复核；不得当作「无观点」 |
| `body_missing` | 找不到正文容器，或容器内抽不出任何块 | 保留 `attachment_refs`；正文无观点不计入召回分母 |
| `layout_review` | 表格单元格无法确定列归属（跨列、重叠格等） | 该表交人工复核，其余块照常使用 |
| `attachment_remote` | 附件链接带 scheme 或 host（远端 URL） | 记录原因，不做本地查找 |
| `attachment_outside_root` | 相对路径回溯越过资料根（`../`） | 拒绝查找，记录原因 |
| `attachment_invalid` | 链接无路径、只有 query/fragment，或解码后为空 | 拒绝查找，记录原因 |
| `parser_unavailable` | 由 `extract_blocks` 产生，格式未注册解析器 | 记录到解析失败统计 |

问题码的交接口径（与 4 号约定）：

```json
{"code": "encoding_error", "page": null, "detail": "HTML 编码识别失败"}
{"code": "body_missing", "page": null, "detail": "No readable report body"}
{"code": "layout_review", "page": null, "detail": "表格单元格跨列，无法确认周期列"}
```

## 6. 附件引用交接

`attachment_refs` 由 4 号用于查库。示例：

```json
{
  "href": "./铜月报.PDF?download=1#page=2",
  "label": "下载报告",
  "relative_path": "data1/20240301/铜月报.PDF",
  "location": {"format": "html", "element_index": 12}
}
```

约定：

- 解析器**只负责发现与归一化**，不读磁盘、不查库；
- 4 号按 `relative_path` 查 `raw_articles`；查不到记 `attachment_missing`；
- `relative_path` 为 `null` 时不要回退用 `href` 直接查库，`href` 只用于展示与排查。

只含附件链接的页面（无正文）会返回 `body_missing` + 非空 `attachment_refs`，
不会丢弃附件候选。

## 7. 已知差异与后续

| 差异 | 现状 | 影响与建议 |
| --- | --- | --- |
| `heading_path` 带冒号 | 输出 `["铁矿石："]`，手册示例为 `["铁矿石"]` | 规则层做等值匹配时需注意；建议后续在 `_is_heading_line` 统一裁剪冒号 |
| `rowspan=0` 跨行的行标签未继承 | 第二行 `row_label` 为 `null`，应为「铜」 | 表格证据不完整，不影响方向抽取；按手册第 4 步第 3 条用重叠网格推导后可修 |
| `kind="metadata"` 未产出 | 标题、发布时间不在本模块输出 | 由元数据模块单独处理；如规则层需要，再约定本模块输出 metadata 块 |
| 真实 GB18030 文件用例缺失 | 只有构造样本覆盖声明分支 | 后续从语料中挑一份真实 GB18030 页面补一条用例 |

## 8. 测试与验收状态

```
python -m pytest test/test_parsers.py -q
45 passed
```

手册第 6 步六组验收：

| 输入 | 结果 |
| --- | --- |
| 大越期货 HTML | 通过：277 块，铁矿石小节与合约建议均可定位 |
| 通用 `main` / `article` | 通过：导航、脚本被剔除，标题路径与顺序保留 |
| GB18030 文件 | 通过（构造样本）：正确识别编码 |
| 多层表头、`rowspan=0` | 通过：日内与短期可区分（行标签继承见已知差异） |
| 附件页和缺附件 | 通过：返回 `attachment_refs` 与位置，远端链接被标记 |
| 错误页、乱码、无法还原的表 | 通过：分别返回 `body_missing`、`encoding_error`、`layout_review` |
