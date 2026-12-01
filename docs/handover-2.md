# 二号模块交接：PDF 与 PNG 提取及清洗

## 本次交付

- `backend/parsers/pdf.py`
  - 使用 Poppler `pdftotext -bbox-layout` 保留页码、行框和页尺寸。
  - 识别“品种 × 日内 / 短期 / 中期”策略表，输出带坐标的 `table_cell`。
  - 表格词不再重复出现在普通正文块中；清理跨页重复页眉页脚和页脚页码。
  - 只将空文字层或异常字符比例达到 5% 的页面送入 OCR。
  - 使用 `pdftoppm` 单页 300 DPI 渲染，并把 OCR 像素框映射回 PDF 点坐标。
- `backend/parsers/png.py`
  - 校验 PNG 签名、IHDR 和图片尺寸。
  - 使用 Tesseract TSV 保留原图像素框，按行聚合正文。
  - 低置信度词记录为 `ocr_review`，图片损坏或工具失败不中断其他文章。
  - 与 PDF 共用策略表识别规则。
- `backend/parsers/table.py`
  - 提供 `build_column_edges()`、`group_words()` 和通用策略表还原。
  - 以词框中心而不是整框是否相交来分配行列。
- `test/test_parsers.py`
  - 覆盖 PDF/PNG 三周期表格、列边界、扫描页 OCR、坐标映射、低置信度和工具错误。
- `samples/extraction_pdf.json`
  - 宝城期货真实 PDF 的完整 `ExtractionResult` 输出。

## 外部依赖

```powershell
pdftotext -v
pdftoppm -v
tesseract --version
tesseract --list-langs
```

需要 Poppler，以及 Tesseract 的 `chi_sim` 和 `eng` 语言数据。三个命令都应在 `PATH` 中。未安装 Tesseract 时，普通文字版 PDF 和全部模拟单元测试仍可运行；PNG 与扫描页会返回 `ocr_tool_missing`，不会伪造文本。

## 测试

```powershell
python -m pytest test/test_parsers.py -v
```

pytest 会显示本次收集的解析器测试数量。真实宝城样本的验收结果如下。

| 品种 | 合约 | 日内 | 短期 | 中期 |
| --- | --- | --- | --- | --- |
| 铜 | 2404 | 震荡偏强 | 上涨 | 震荡 |

三个周期均为独立 `table_cell`，`location.page = 1`，短期“上涨”的 PDF 词框为 `[164.45, 225.569, 183.05, 234.569]`；同时保留正文块。

## 统一接口

继续通过 `backend.parsers.extract_blocks(article)` 调用，不要直接拼接 PDF 或 PNG 的内部函数。返回值为 `ExtractionResult`，PDF/PNG 的 `attachment_refs` 为空数组。

表格块示例字段：

```json
{
  "kind": "table_cell",
  "text": "上涨",
  "location": {
    "format": "pdf",
    "page": 1,
    "bbox": [164.45, 225.569, 183.05, 234.569],
    "page_size": [595.32, 841.92]
  },
  "table": {
    "row": 2,
    "col": 2,
    "headers": ["短期"],
    "row_label": "铜",
    "contract_text": "2404"
  }
}
```

## 主要问题码

- PDF：`pdf_tool_missing`、`pdf_timeout`、`pdf_command_failed`、`pdf_layout_failed`、`pdf_text_fallback`、`pdf_text_empty`。
- 扫描页：`pdf_ocr_fallback`、`pdf_render_missing`、`pdf_render_timeout`、`pdf_render_failed`。
- PNG/OCR：`png_corrupt`、`ocr_tool_missing`、`ocr_timeout`、`ocr_failed`、`ocr_parse_failed`、`ocr_review`。

## 识别边界

当前策略表启发式要求首列表头为“品种 / 合约 / 标的”，周期表头为“日内 / 短期 / 中期”，且数据行含可识别方向词。复杂多层合并表头、跨页续表或扫描质量过差的页面可能需要结合新样本扩展规则；未能可靠还原的内容保留为正文或记录复核问题，不猜测表格结构。
