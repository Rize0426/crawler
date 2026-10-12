# 迁移前基线结果

- 日期：2026-10-12（Asia/Shanghai）。
- 后端命令：.\.venv\Scripts\python.exe -m pytest tests -q。
- 结果：265 个测试通过，30 个 subtests 通过，0 个失败。
- 已有警告：Starlette BlockingPortal 别名弃用；FastAPI on_event 弃用。
- 工作区原有改动：.pwsh_probe.txt 与 .replace_src.txt 已删除，本次不恢复。

此结果用于区分迁移回归与既有警告；外部 PostgreSQL、Redis、模型服务、OSS 和真实站点链路
仍需在对应运行环境验证。
