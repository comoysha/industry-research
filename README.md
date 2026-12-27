# 行业研究

Python 命令行工具，用于公司背调和行业研究。它聚合采集结果、生成有固定结构的 Markdown 报告，并记录来源和采集失败原因。

## 运行

需要 Python 3.11+ 和 uv。在仓库根目录运行：

```sh
uv run --locked industry-research --help
uv run --locked industry-research research --mode industry --topic '虚构仓储标签工具' \
  --skip-boss --skip-social --skip-qcc --no-notify --archive-dir ./reports
```

完整生成需要本机已安装并配置 sub-auto-router 的 `medium` 执行链。可设置 `INDUSTRY_RESEARCH_ROUTER_PYTHON` 指向其 Python 环境。研究命令还会发起公开检索。使用假客户端离线演练公司和行业流程：

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -q
```

## 本地配置与边界

- 研究可在无画像时运行。需要自定义画像时，在仓外建立一个方法论目录，复制两份指南与 `report_schema.json`，参照 `methodology/candidate_profile.example.md` 新建 `candidate_profile.md`，并用 `--methodology-dir` 指向该目录。传给模型的证据和画像应经过本地审核。
- 招聘与社媒浏览器接入需要 Orca CLI 和本地浏览器配置。企查查依赖用户已有的 MCP 配置。登录、验证码或访问限制会使相应来源降级。
- 守护进程与部署命令需显式运行。macOS 截图 OCR 需要 `sips` 及装有中文和英文语言包的 Tesseract。飞书通知需要用户本地授权与 webhook。
- 报告、采集内容、截图、数据库、运行状态及凭据应保存在本地。开发配置见 `.env.example`。
