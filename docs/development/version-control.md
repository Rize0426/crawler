# 版本管理范围与忽略规则

记录日期：2026-11-05。规则以仓库根目录 `.gitignore` 为准。

## 归档范围

源码、测试、依赖清单、配置样例、`docs/` 与 `execution-checklists/` 用于复现实现和回顾建设过程，纳入 Git。文档目录中的 Markdown、TXT、Word 和参考图片都可以提交。

Git 忽略规则仅影响尚未跟踪的文件，不会让已经提交的文件自动退出版本管理。例如，根目录部分检查单此前已经被跟踪，旧的目录忽略规则只阻止新增检查单进入常规暂存流程。本次取消该限制。

## 继续忽略的内容

| 规则 | 用途与忽略原因 |
| --- | --- |
| `.env` | 本机和服务器真实配置，可能包含模型服务、数据库、OSS 等凭据；配置字段参考已跟踪的样例 |
| `secrets/` | 密钥和其他敏感材料，保留在受控环境 |
| `.venv/` | Python 本地虚拟环境，可按依赖清单重建 |
| `__pycache__/`、`*.pyc` | Python 自动生成的字节码缓存 |
| `.pytest_cache/` | pytest 的运行缓存与失败记录 |
| `node_modules/` | Node 依赖安装目录，包括前端依赖，可按锁文件重建 |
| `frontend/dist/` | 前端编译产物，由构建生成 |
| `.tmp_rarfile/` | RAR 解压相关的本地临时文件 |
| `.review-artifacts/` | 验收截图、临时诊断脚本、测试报告、部署备份和开发服务日志；需长期保存的结论整理到文档，必要图片另存到对应文档目录 |
| `.VSCodeCounter/` | 编辑器代码统计结果 |
| `output/`、`outputs/` | 本地任务生成的结果、报告或导出文件，具体内容随运行变化 |
| `storage/batches/` | 批次上传、商品素材、生成图片、导出文件和任务诊断等运行数据 |
| `storage/runtime-logs/` | 服务运行日志，随环境和时间变化 |
| `storage/taobao-auth/` | 淘宝登录或认证相关文件，可能含有效登录状态 |
| `storage/taobao-login-profile/` | 淘宝浏览器持久化用户目录，可能含 Cookie、缓存和登录状态 |
| `storage/rule_versions.sqlite3` | 规则中心抓取与版本记录的本地 SQLite 数据库 |
| `storage/*.log`、`storage/*.err.log` | `storage` 顶层运行及错误日志；前一条已覆盖以 `.err.log` 结尾的文件 |
| `storage/rule_center_*.json` | 规则中心运行生成的本地快照或结果文件 |
| `%SystemDrive%/` | 保护性忽略项，排除 Windows 环境变量未展开时可能产生的同名字面量目录 |
| `rename_probe_old.txt` | 本地文件重命名探针残留，不属于产品源码或建设记录 |

部分规则当前没有匹配文件，保留它们是为了避免以后运行时误提交。忽略运行数据不会删除本地数据，也不替代服务器备份。

## 保存建设证据

将问题背景、脱敏错误摘要、原因、处理决定、对应提交和验证结论写入 `docs/` 或 `execution-checklists/`。需要长期保存截图时，把筛选过的必要图片放进文档的素材子目录，并使用相对链接；不要直接解除整个运行目录的忽略规则。

原始商品数据、有效凭据、浏览器会话和服务日志仍由运行环境管理。对这些数据做备份与访问控制，应使用独立的存储或运维流程。

可用以下命令核对规则：

```powershell
git status --short --untracked-files=all -- docs execution-checklists
git ls-files --others --ignored --exclude-standard --directory
git check-ignore -v .env frontend/dist storage/batches
```
