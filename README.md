# 金融报告分析走势

## 路径

```
Project_4/
├── data/
│   ├── data1/      20240301 至 20240315，共 15 个日期目录
│   ├── data2/      20240316 至 20240331，共 16 个日期目录
├── docs/
│   └── project/    前期资料
├── .gitignore
└── README.md
```

后端代码在 `backend/`，接口与批处理说明见
[docs/06-python-batch-api.md](docs/06-python-batch-api.md)。

## 管理员页面（数据录入／清洗）

FastAPI 直接托管的管理台，不需要 Node 或打包步骤：

```powershell
python -m pip install -r requirements.txt
mysql -u root -p futures_reports < backend/database/003_admin_audit.sql   # 审计表（可选）
python -m backend.cli api --port 8000
# 浏览器打开 http://127.0.0.1:8000/admin
```

需要先在 `config.local.json` 的 `admin.token` 填写管理令牌（与只读查询的
`api.token` 分开）。页面提供：

- **数据录入**：拖拽上传 PDF／HTML／PNG，按内容指纹去重、同名登记新版本，一键
  解析预览或解析入库。
- **数据清洗**：五类待处理队列（元数据待确认、观点待复核、格式异常、解析失败、
  证据来自旧版本），可修正机构／标题／发布日期、观点方向与复核状态，改动写审计。
- **资料目录**：直接管理 `data/`——扫描对账（待导入／内容已变／已同步／库内残留）、
  批量导入、删除磁盘文件并同步库内副本；上传时可选择同时写入 `data/`，让语料从
  静态快照变成可动态增删的数据源。
- **完整源文件**：任意证据都能打开对应的**整篇原文**（HTML 也会返回全文，而不是
  摘录），支持浏览器内预览与下载原始文件，中文文件名、版本指纹与安全响应头齐全。

详见 [docs/07-admin-console.md](docs/07-admin-console.md)。
