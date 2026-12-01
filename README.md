# 期货研报观点提取与分析

从期货机构的 PDF、HTML 和 PNG 研报中提取价格展望。系统把原文和版本存入 MySQL，按品种、合约和周期识别方向，并保留可以回查的原文引文和位置。规则未能定向时，可调用模型补充。

- **观点看板**使用 Vue 和 ECharts，支持按品种、周期、来源和日期筛选，查看机构投票、单日明细和整份原文。
- **管理台**由 FastAPI 提供，支持上传与批量导入、解析预览、复核、资料目录对账和审计。
- **批处理**通过 Python CLI 导入原文和写入分析，支持预览、并发和按文章 ID 续跑。

## 本地启动

以下命令以 Windows PowerShell 为例，除前端启动步骤外都在仓库根目录执行。

### 1. 安装依赖

- Python 3.12 和 MySQL 8。
- Node.js 22.12 或更高版本，用于运行和构建观点看板。
- Poppler 的 `pdftotext` 和 `pdftoppm` 加入 `PATH`，用于读取 PDF 文字层和渲染扫描页。
- Tesseract 加入 `PATH`，安装 `chi_sim` 和 `eng`，用于扫描页及 PNG 的 OCR。可以用 `pdftotext -v`、`pdftoppm -v` 和 `tesseract --list-langs` 验证。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

已有用 `uv` 创建的虚拟环境时，可以用 `uv pip install --python .\.venv\Scripts\python.exe -r requirements.txt` 安装依赖。

### 2. 初始化数据库和本地配置

第一次建库时，按顺序执行迁移。最后一条用于启用管理台审计。

```powershell
mysql -h 127.0.0.1 -P 3306 -u root -p --execute="SOURCE backend/database/001_raw.sql"
mysql -h 127.0.0.1 -P 3306 -u root -p --execute="SOURCE backend/database/002_analysis.sql"
mysql -h 127.0.0.1 -P 3306 -u root -p --execute="SOURCE backend/database/003_admin_audit.sql"
```

初次配置时复制示例文件，已有本地配置时直接编辑。

```powershell
Copy-Item .\config.example.json .\config.local.json
```

| 配置 | 用途 |
| --- | --- |
| `database` | MySQL 主机、端口、库名和连接账号。迁移默认使用 `futures_reports`。 |
| `data_root` | 本地资料根目录，默认 `data/`。 |
| `api.token` | 观点看板和查询 API 的 Bearer 令牌。 |
| `admin.token` | 管理台登录令牌，与查询令牌分别设置。 |
| `fallback` | 可选的模型兜底配置，默认关闭。 |

本地数据库密码和令牌放在 `config.local.json`。该文件由 Git 忽略。

### 3. 启动后端和看板

在第一个 PowerShell 窗口启动后端。

```powershell
.\.venv\Scripts\python.exe -m backend.cli api --port 8000
```

管理台由后端直接提供。打开 [http://127.0.0.1:8000/admin](http://127.0.0.1:8000/admin)，输入 `admin.token` 登录。API 文档在 [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)。

在第二个 PowerShell 窗口启动观点看板。

```powershell
$env:VITE_API_TOKEN = (Get-Content .\config.local.json -Raw | ConvertFrom-Json).api.token
Set-Location .\frontend
npm.cmd ci
npm.cmd run dev
```

打开 [http://localhost:5173](http://localhost:5173)。开发服务器将同源 `/api` 请求代理到后端 `127.0.0.1:8000`。选择品种、周期和有数据的日期范围后点击「查询」。周期「未指定」只匹配原文没有明确期限的观点。

总览和单日圆环采用同一套机构投票统计，包含看涨、看空、震荡、方向分歧和未明确。每张明细卡片对应一票，展开可查原始观点和证据。「查看原文」会在新标签页打开整份文件。图表和投票明细均排除待复核的观点和报告。

### 管理台操作

管理台可上传 PDF、HTML 和 PNG，先预览解析结果，再保存分析。复核队列可处理元数据、观点方向、格式异常、解析失败和证据版本问题。资料目录页面管理本地文件并与库内原文对账。启用审计表后，可查看人工改动的前后值。 [管理台操作说明](docs/07-admin-console.md)

## 导入与分析

将资料放入 `data/`，保留原来的目录层级，例如 `data/data1/20240301/`。组内需另行共享完整语料，仓库的 `test/fixtures/` 提供少量测试文件。

### 导入原文

```powershell
# 预览前 10 份文件的路径与识别格式
.\.venv\Scripts\python.exe -m backend.cli ingest --limit 10 --dry-run

# 导入资料目录中的全部原文
.\.venv\Scripts\python.exe -m backend.cli ingest
```

导入会根据文件内容识别格式，以 SHA-256 保存原始字节。重复导入相同路径和内容会跳过。同一路径的内容变化时会登记新版本。

### 分析并写入观点

```powershell
# 预览单篇文章的规则结果和拟提交模型的片段
.\.venv\Scripts\python.exe -m backend.cli analyze --article-id 1 --dry-run

# 分析最多 10000 份已入库原文，并保存批处理汇总
.\.venv\Scripts\python.exe -m backend.cli analyze --limit 10000 --workers 4 --output analyze.json
```

`--article-id` 和 `--limit` 二选一。批处理中确认无正文的 HTML 会输出 `skipped` 和原因。对已有报告重跑会更新分析结果。

续跑时可加 `--after-id`，例如 `--limit 10000 --after-id 4301` 会在前 10000 个原文 ID 中处理大于 4301 的记录。断点使用已确认处理完的文章 ID。并发执行时，应以逐篇结果为准。

### 模型兜底

需要使用模型时，在 `config.local.json` 中将 `fallback.enabled` 设为 `true`，并填写对应的服务配置。

| `fallback.provider` | 配置方式 |
| --- | --- |
| `wenhua` | 填完整的文华 HTTPS 接口地址，按服务要求设置 `api_token`。 |
| `openai` | 填模型 ID 和 API 令牌。默认使用 OpenAI 的 `/v1/chat/completions`，兼容服务填写完整的 HTTPS Chat Completions 地址。 |

启用后，正式分析会把触发兜底的研报片段发给配置的服务。模型返回的品种、方向和原文引文需经过校验。用 `--dry-run` 可以预览拟提交的范围和片段。

## 测试与构建

```powershell
.\.venv\Scripts\python.exe -m pip install pytest
.\.venv\Scripts\python.exe -m pytest -q
```

MySQL 集成测试通过 `TEST_DB_USER`、`TEST_DB_PASSWORD` 和 `TEST_DB_PORT` 连接本机测试实例。测试账号需要能创建和删除临时测试库。缺少 `TEST_DB_USER` 时，这部分测试会跳过。

生产产物在新的 PowerShell 窗口构建。启动看板时设置的 `VITE_API_TOKEN` 用于本地开发。

```powershell
Set-Location .\frontend
npm.cmd ci
npm.cmd run build
```

前端产物位于 `frontend/dist/`。部署时由静态站点提供产物，并将同源 `/api` 代理到 FastAPI。生产查询令牌由受信任的服务端代理附加。

## 仓库结构

| 路径 | 内容 |
| --- | --- |
| [backend/](backend/) | 原文入库、解析、规则与模型、分析入库、查询 API 和管理台静态文件 |
| [backend/database/](backend/database/) | 原文、分析和管理员审计的 MySQL 迁移 |
| [frontend/](frontend/) | Vue 观点看板 |
| [test/](test/) | Python 测试与样本文件 |
| [samples/](samples/) | 解析、观点及 API 返回示例 |
| [docs/](docs/) | 项目需求、接口和交接文档 |

## 详细文档

- [后端接口、批处理和交接口径](docs/06-python-batch-api.md)
- [管理台操作、清洗和审计](docs/07-admin-console.md)
- [项目需求](docs/期货研报观点提取需求.md)
- [技术调研](docs/期货研报提取技术调研.md)
