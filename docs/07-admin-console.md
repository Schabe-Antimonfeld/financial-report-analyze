# 阶段 07 · 管理员页面：数据录入与清洗

管理页面用于在数据进入图表之前做人工把关：上传原文、触发解析、修正报告元数据与
观点方向、按证据回查**完整源文件**；还能直接管理 `data/` 目录（扫描对账、导入、
删除），把静态语料变成动态数据源。页面由 FastAPI 直接托管，不依赖 5 号的 Vue
工程，也不需要 Node 或打包步骤。

![概览](images/admin-overview.png)

![报告详情与观点修正](images/admin-report.png)

![证据对应的完整源文件](images/admin-evidence.png)

```text
backend/
  admin_api.py      管理端路由：登录、录入、清洗、资料目录、完整源文件、审计
  admin_store.py    录入与清洗的读写层：路径校验、上传入库、队列、修正、证据文件
  admin_dataset.py  资料目录：扫描对账、导入、删除、原子写盘
  admin_sessions.py 内存会话与登录限流
  static/admin/     管理页面（index.html / admin.css / admin.js / favicon.svg）
  database/003_admin_audit.sql  审计表（只新增表，不改 001／002）
```

## 一、启动

```powershell
# 1. 依赖（不装 python-multipart 时上传接口会报 500）
python -m pip install -r requirements.txt

# 2. 建审计表（可选；不建也能用，只是没有操作日志）
mysql -u root -p futures_reports < backend/database/003_admin_audit.sql

# 3. 在 config.local.json 里填管理令牌
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

```jsonc
{
  "admin": {
    "token": "把上一步生成的令牌粘到这里",
    "session_hours": 8,
    "max_upload_bytes": 67108864,
    "max_files_per_request": 20,
    "page_size": 50,
    "max_page_size": 200,
    "audit_limit": 200
  }
}
```

```powershell
python -m backend.cli api --port 8000
# 打开 http://127.0.0.1:8000/admin
```

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `admin.token` | 空 | 管理令牌。**为空时管理端接口一律 503**，页面只提示未配置；与只读的 `api.token` 相互独立 |
| `admin.session_hours` | 8 | 登录会话有效期，决定 Cookie 的 `Max-Age` |
| `admin.max_upload_bytes` | 64 MiB | 单个上传文件上限，也是管理端下载源文件的放宽上限 |
| `admin.max_files_per_request` | 20 | 单次上传文件数上限 |
| `admin.page_size` / `max_page_size` | 50 / 200 | 队列与原文库分页 |
| `admin.audit_limit` | 200 | 操作日志默认条数，接口最多返回 1000 条 |

令牌建议用 URL 安全随机串，只放在 `config.local.json`（已列入 `.gitignore`），不要
写进前端源码或提交到仓库。经反向代理对外时使用 HTTPS，Cookie 会自动带 `Secure`。

## 二、登录与会话

1. 打开 `/admin`，页面先请求 `GET /admin/session`；未登录显示令牌输入框。
2. 提交令牌到 `POST /admin/session`，服务端**等时比较**令牌，成功签发随机会话，
   写入 `HttpOnly; SameSite=strict; Path=/admin` 的 Cookie。
3. 之后所有管理请求只带 Cookie；脚本也可继续用 `Authorization: Bearer <admin.token>`。
4. `DELETE /admin/session` 注销；服务重启会清空全部会话，重新登录即可。

防御措施：

- 令牌比较使用 `hmac.compare_digest`，不按字节短路。
- 同一客户端地址 5 分钟内失败 8 次后返回 `429 login_throttled`；登录成功清零。
- 会话只存在内存里，不落库、不写日志；令牌与 Cookie 都不出现在页面源码中。
- 页面响应带 `X-Frame-Options: DENY`、`frame-ancestors 'none'`、`script-src 'self'`
  的 CSP，脚本与样式只从本站加载。

> 反向代理后面所有请求的来源地址可能相同，登录限流会按代理地址计数；对外提供服务
> 时应由代理层再做一层访问控制。

## 三、数据录入

页面「数据录入」支持拖拽或一次选择多个 PDF／HTML／PNG：

- **去重与版本**：入库复用 `backend.store.store_source`，按内容 SHA-256 去重；同一
  相对路径再次上传会登记为新版本（`raw_article_versions` 保留历史版本）。
- **默认路径**：不填相对路径时存成 `uploads/YYYYMMDD/文件名-内容指纹前 8 位.扩展名`，
  同名不同内容不会互相覆盖，同内容重复上传得到 `skipped`。
- **指定路径**：需要覆盖同一篇原文时填写相对路径（如
  `data1/20240301/宝城期货_210703.PDF`），此时按路径登记新版本。
- **机构与采集日期**：写入 `raw_articles.institution_hint / collected_on`，解析时
  作为机构提示与目录日期依据。
- **格式校验**：空文件、超过上限、无法识别签名（PDF/HTML/PNG 之外）直接拒绝，逐条
  返回错误码，不影响同批其他文件。

上传成功后每行可「解析预览」（不写库）或「解析入库」（调用
`pipeline.analyze_article`，写分析记录与观点）。解析结果面板展示机构、标题、日期、
范围表（品种／合约／周期／方向／陈述／复核／证据数）、问题码与耗时，便于判断是否
需要人工修正。

单进程同时只跑一个解析任务，重复触发返回 `429 analysis_busy`，避免误点把数据库
压满。

## 四、数据清洗

「数据清洗」按五类队列列出需要人工处理的记录，点开报告进入右侧抽屉：

| 队列 | 含义 | 处理方式 |
| --- | --- | --- |
| `report_metadata` | `metadata_review=1`、发布日期或日期来源缺失 | 修正机构、标题、发布日期、日期来源，勾选「已复核」 |
| `opinion_review` | 观点 `review_state` 为 `review`／`unresolved` | 选方向、陈述类型、复核状态 |
| `article_format` | `format_issue` 非空或扩展名与内容不符 | 打开完整文件确认，必要时重新解析；导入错误的原文可直接删除 |
| `failed_attempts` | 每篇文章最近一次分析为 `failed`／`stale` | 看错误码与源文件后重跑 |
| `stale_evidence` | 证据指向的历史版本已不是当前版本 | 打开完整文件核对，必要时重新解析 |

修正规则（服务端强制，不信任页面）：

- 修改 `published_on` 会在**同一事务**里把该报告全部观点的 `sort_day` 改成新日期，
  否则趋势图仍按旧日期统计；同时按机构＋日期＋标题重算 `report_group_key`，保证
  去重口径不因人工修正而失真。
- 没有发布日期时，日期来源只能留空或 `manual`。
- `direction` 只能是 `bullish`／`bearish`／`range` 或清空；
  `statement_type='none'` 不能有方向；无条件观点标记 `recognized` 时必须给方向。
- 只改方向、没提交复核状态时，`unresolved` 自动转为 `recognized`。
- 修改合约导致同一报告内「品种＋合约＋周期」重复时返回 `409 conflict`。
- 删除观点会级联删除其证据，页面二次确认；删除不可撤销。

抽屉里同时展示解析记录（最近 5 次），包含状态、错误码、观点数与起止时间。

## 五、资料目录：让 `data` 成为动态数据源

老师给的语料是「死」的：`data/data1`、`data/data2` 是固定快照。实际使用中语料每天
都在变，所以管理端新增了「资料目录」，把 `data/` 变成可增删改的数据源：

![资料目录](images/admin-dataset.png)

**设计口径**：磁盘上的 `data/` 是原文存放地，数据库是供解析使用的副本。面板每次
写盘、删盘都会同步库内记录；扫描时按相对路径对账，得到四种状态：

| 状态 | 含义 | 页面操作 |
| --- | --- | --- |
| 已同步 | 磁盘与库内都有、字节数一致 | 查看、重新导入（强制校验指纹）、删除 |
| 待导入 | 只在磁盘上有（新放进 `data/` 的文件） | 导入 |
| 内容已变 | 两边都有但字节数不同 | 更新（登记为新版本） |
| 库内残留 | 只在库里有（磁盘文件被移走或删除） | 库内查看、删除库内记录 |

**页面能做的事**：

1. **扫描对账**：`data_root` 来自 `config.local.json`，页面顶部显示绝对路径；列出
   全部文件并标注状态，支持按路径关键字、格式、状态筛选。
2. **导入 / 更新**：单行「导入」「更新」，或勾选后「导入选中」；「同步待导入 / 变更」
   会循环分批处理，直到没有剩余。
3. **删除**：勾选后「删除选中」，默认同时删除库内副本；被报告或证据引用的原文会
   **跳过并提示**，避免证据链断开。也可以取消勾选「同时删除库内副本」，只删磁盘。
4. **上传写盘**：「数据录入」页勾选「同时写入资料目录」后，上传的文件先落到
   `data/uploads/YYYYMMDD/`，再登记入库，因此也会出现在资料目录里，形成闭环。

**为什么是「磁盘为准、库为副本」**：解析、观点、证据依赖库内的 `raw_articles` /
`raw_contents`，让 Python 直接读文件会破坏现有流水线；而只把文件留在库里又满足不了
「data 动态变化」。所以面板同时写两边，扫描时以磁盘为准核对库内副本。

**安全与细节**：

- 所有路径走 `normalize_relative_path`，再确认落在 `data_root` 之内，拒绝 `..`、
  绝对路径、盘符与越界路径。
- 删除文件后清理空目录，但保留第一层目录（`data1`、`data2`、`uploads`）。
- 写盘用「同目录临时文件 + `os.replace`」原子替换，避免扫描或解析读到半个文件；
  入库失败会自动回滚刚写入的文件。
- 库内副本删除后，顺带清理不再被任何行引用的 `raw_contents`，避免 BLOB 白占空间。
- 扫描用 `os.scandir` 逐层遍历，9330 个文件约 0.4 秒；翻页耗时相同。

## 六、证据与完整源文件

这是本阶段的核心需求：**证据必须能回到完整的原始文件**，而不是只看到摘录。

| 方法与路径 | 返回 |
| --- | --- |
| `GET /admin/evidence/{id}` | 证据上下文：摘录、位置（页码／坐标／标题路径／字符区间）、所在观点与报告、源文件相对路径、指纹、是否仍为当前版本、同文件的其它证据 |
| `GET /admin/evidence/{id}/file` | **完整源文件字节**，`mode=inline`（默认）或 `mode=download`，`render=true` 时渲染 HTML |
| `GET /admin/articles/{id}/file` | 某篇文章的完整源文件；可带 `content_hash` 取历史版本 |
| `GET /admin/articles/{id}` | 原文元数据（格式、大小、指纹、问题码、报告数），查看器据此选择预览方式 |

响应行为：

- **PDF／PNG**：按真实媒体类型内联，交给浏览器自带阅读器；下载模式为
  `Content-Disposition: attachment`。
- **HTML**：默认以 `text/plain; charset=utf-8` 输出**整篇原文**，避免把第三方文章
  当本站页面执行；`render=true` 时改为 `text/html` 并附
  `Content-Security-Policy: sandbox; default-src 'none'; img-src data:;` —— 无脚本、
  无表单、无外链，仅用于在原文里定位证据段落。
- 中文文件名同时给出 ASCII 兜底名与 RFC 5987 的 `filename*=UTF-8''…`。
- 统一响应头：`X-Content-Type-Options: nosniff`、`Cache-Control: private, no-store`、
  `Referrer-Policy: no-referrer`、`ETag` 为源文件指纹、`Content-Length`。
- 大小上限取 `api.max_source_bytes` 与 `admin.max_upload_bytes` 的较大者；超过返回
  `413 source_too_large`，并且**先查 `byte_size` 再取 BLOB**，避免把超大文件读进内存。
- 证据版本按 `raw_article_id + content_hash` 核对；页面会标注「旧版本」，方便判断
  是否需要重新解析。

与公开接口的区别：`GET /evidence/{id}/source` 是给 5 号前端用的只读接口，HTML 只
返回已保存的摘录（不读原文文件）。需要整篇原文时走管理端接口，两者鉴权令牌不同。

## 七、接口一览

除页面与静态资源外，所有接口都需要管理令牌（Cookie 或 Bearer）。错误统一为
`{"error": 错误码, "detail": 说明}`。

| 方法与路径 | 说明 |
| --- | --- |
| `GET /admin` | 管理页面（无需登录即可打开页面本身） |
| `GET /admin/static/{name}` | 仅白名单内的 `admin.css`、`admin.js`、`favicon.svg` |
| `POST /admin/session` | 用令牌换会话 Cookie |
| `GET /admin/session` | 查询登录状态 |
| `DELETE /admin/session` | 注销 |
| `GET /admin/options` | 枚举中文标签、上传后缀与上限 |
| `GET /admin/overview` | 总量与各队列待处理数 |
| `GET /admin/queue/{kind}` | 分页取某类待清洗记录 |
| `GET /admin/articles` | 原文库：路径关键字、格式、只看异常、分页 |
| `POST /admin/articles` | multipart 上传，逐条返回 `inserted`／`skipped`／`updated`／`failed`；`write_to_disk=true` 时同时写入资料目录 |
| `GET /admin/articles/{id}` | 原文元数据 |
| `DELETE /admin/articles/{id}` | 删除未被报告或证据引用的原文（清理导入错误），否则 409 |
| `GET /admin/articles/{id}/file` | 完整源文件（可指定历史版本） |
| `POST /admin/articles/{id}/analyze?dry_run=` | 解析预览／解析入库 |
| `GET /admin/reports/{id}` | 报告、观点、证据、解析记录 |
| `PATCH /admin/reports/{id}` | 修正元数据；只提交需要改的字段 |
| `POST /admin/reports/{id}/approve` | 标记元数据已复核 |
| `PATCH /admin/opinions/{id}` | 修正方向、陈述类型、复核状态、期限、观点原文、合约 |
| `DELETE /admin/opinions/{id}` | 删除误抽观点（证据级联删除） |
| `GET /admin/evidence/{id}` | 证据上下文 |
| `GET /admin/evidence/{id}/file` | 完整源文件 |
| `GET /admin/audit` | 最近的管理员改动 |
| `GET /admin/dataset` | 资料目录概览：根路径、四类状态计数、磁盘大小与格式分布 |
| `GET /admin/dataset/files` | 分页对账列表；`query`／`file_format`／`status` 筛选 |
| `POST /admin/dataset/import` | 按 `paths` 导入，或按 `status=missing/changed` 批量同步；`dry_run` 只预览 |
| `POST /admin/dataset/delete` | 删除磁盘文件，`delete_db` 控制是否同时删除库内副本 |
| `GET /admin/dataset/file` | 预览尚未入库的磁盘文件（`mode=inline/download`、`render`） |

状态码：

| 状态码 | 场景 |
| --- | --- |
| 401 | 未登录、令牌错误或会话过期 |
| 404 | 报告、观点、证据、原文不存在 |
| 409 | 观点业务键与已有记录冲突，或原文仍被报告／证据引用不能删除 |
| 413 | 上传或下载超过大小上限 |
| 422 | 枚举非法、日期格式错误、路径越界、空改动、`relative_path` 与多文件同传、资料目录状态非法、单批超过 200 个、删除时两个开关都关闭 |
| 429 | 登录失败过多，或已有解析任务在跑 |
| 503 | 未配置 `admin.token`，或数据库不可用 |

## 八、审计

每次清洗改动与批量上传写一条 `admin_audit_log`：动作、目标类型与 ID、操作人、改动
前后快照、时间。页面「操作日志」按时间倒序展示，并把前后差异压缩成一行（如
`direction: 空 → bullish`）。

审计写入是**尽力而为**的：表不存在（未执行 003）或写入失败只记服务日志，不会让
已经提交的业务改动回滚；页面会提示执行迁移脚本。

## 九、安全与边界

- 管理端与只读端令牌分离：`api.token` 只能查观点，`admin.token` 才能改数据；
  用管理令牌请求 `/opinions` 会得到 401。
- 上传路径做归一与黑名单校验：拒绝绝对路径、盘符、`..`、控制字符、系统保留名与
  非 PDF/HTML/PNG 扩展名；入库路径固定为 POSIX 风格。
- 页面所有动态内容经 `esc()` 转义后写入 DOM，研报正文不会被当作 HTML 执行。
- 管理端默认不直接写本地磁盘：原文以 BLOB 存进 MySQL。只有「资料目录」的导入/删除
  与上传时勾选「同时写入资料目录」才会动 `data/`，且所有路径都经过根目录校验。
- 解析与上传都在线程池里执行，不阻塞事件循环；解析并发上限为 1。
- 没有实现「新增观点」：观点方向只能来自规则／模型抽取后的人工修正，
  `opinions.source` 仍然只有 `rule`／`llm`，避免污染趋势统计口径。

## 十、自测

```powershell
python -m unittest discover -s test -t . -v
```

全套 250 个用例通过；本阶段新增的用例分布在 `test_admin_sessions.py`、
`test_admin_store.py`、`test_admin_api.py`、`test_admin_dataset.py` 以及
`test_config.py` 的管理端配置断言里，覆盖：

- 会话签发、过期、注销、容量淘汰；登录失败限流与窗口滑动。
- 上传路径归一（绝对路径、盘符、`..`、控制字符、保留名、非法扩展名）。
- 上传入库：空文件、超限、格式无法识别、指定路径、机构与采集日期回写；
  勾选写盘时先落盘再入库、入库失败回滚文件。
- 队列计数与分页参数、未知队列名、概览计数。
- 元数据修正：改日期同步 `sort_day`、日期与来源矛盾、报告不存在。
- 观点修正：方向自动识别、`none` 不能有方向、`unconditional` 必须有方向、
  业务键冲突、删除快照。
- 删除原文：被引用时 409、未被引用时先删版本链再删原文、不存在时 404。
- 完整源文件：HTML 返回整篇而不是摘录、先查大小再取 BLOB、历史版本、中文文件名、
  `inline`／`attachment`、`render` 的 sandbox CSP、404／413。
- 登录 Cookie 的 `HttpOnly`／`Path`／`SameSite`、退出后失效、错误令牌 401、
  管理令牌不能访问只读接口。
- 资料目录：四种对账状态、筛选与分页、越界路径拒绝、批量上限、导入失败逐条返回、
  被引用原文拒绝删除、只删磁盘不动库、空目录清理与一级目录保留、原子写盘与回滚。

测试全部使用假连接与假 `backend.store`，不连数据库、不调用外部命令。

## 十一、Windows 上补 Poppler（PDF 解析）

`backend/parsers/pdf.py` 调用 Poppler 的 `pdftotext`。缺少它时分析不会崩，但每篇 PDF
都会以 `pdf_tool_missing` 进入「解析失败」队列。Windows 没有包管理器时：

1. 从 <https://github.com/oschwartz10612/poppler-windows/releases> 下载 Release zip；
2. 解压到固定目录，例如 `D:\tools\poppler`；
3. 把 `D:\tools\poppler\Library\bin` 加进用户 PATH（新开终端生效）：

   ```powershell
   $bin = 'D:\tools\poppler\Library\bin'
   [Environment]::SetEnvironmentVariable(
       'Path',
       [Environment]::GetEnvironmentVariable('Path', 'User') + ';' + $bin,
       'User')
   ```

4. 验证：`pdftotext -v` 输出版本号后，重新解析该文章即可把记录从「解析失败」队列移除。

同理，PNG 走 OCR 时需要 Tesseract 与 `chi_sim`／`eng` 语言包。
