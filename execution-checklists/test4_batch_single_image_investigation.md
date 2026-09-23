# 测试4 批次与单图生图调查看板

> 范围：核对当前批次与单图参考图片判断逻辑、读取 Docker volume 中测试4日志、分析 SPU-001/SPU-002 根因、并发边界和文案 API key 重构影响面。暂不修改业务逻辑，不修改两个 image_prompt_template 中文提示词主体。

## 进度

- [x] 定位并记录批次与单图入口及图片候选判断调用链
- [x] 对比两条流程的输入、候选过滤、下载、失败回退和状态写入逻辑
- [ ] 从 Docker volume 定位测试4运行日志及关联任务审计文件
- [ ] 确认 SPU-001 失败的直接证据与根本原因
- [ ] 确认 SPU-002 文案生成停留过久的等待/重试/锁竞争原因
- [ ] 分析多商品批次并发边界、隔离性、幂等性和资源限制
- [ ] 整理文案生成 API key 重构需要修改的代码文件集合
- [ ] 整理解决办法、残余风险与无法从现有证据判断的事项
- [ ] 完成相关校验并更新本看板

## 证据记录

- 调查开始：2026-09-23。
- 用户明确约束：不修改 `image_prompt_template` 与 `image_prompt_template_Chinese` 中的中文提示词主体；暂不处理中文版淘宝源问题。
- [x] 单图链路定位：`app/single_image_generation/workflow.py` 中 `run_single_image_generation()` (549)、`_description_queries()` (119)、`_candidate_shortlist()` (219)、`collect_top_product()` (259)、`download_reference_candidates()` (412)；视觉输入描述在 `app/importers/vision.py:647`。
- [x] 单图网页任务入口 `app/single_image_generation/service.py:90` 调用同一组 `collect_top_product()` / `download_reference_candidates()`，并将 description、Top1、selection 和参考图路径保存在 `stage_snapshot`。
- [x] 批次旧入口 `run_pipeline.py:417` 生成文本查询、走 `strict_relevance()` (135)、调用 `rank_products()` (280)、输出 Top10 (566-578)；worker 阶段另有 `app/pipeline/stages.py` 的 `collect_candidates()` (114)、`rank_candidates()` (268)、`generate_images()` (349)。
- [x] 批次与单图只共享后段参考图处理：`app/vision/reference_service.py:20` 给 `run_pipeline.py:601` 与 `app/pipeline/stages.py:356` 使用；该服务复用 `workflow.py` 下载器和本地多样性降级。批次候选召回与 Top1 排名没有复用单图候选流程。
- [x] 已发现“LLM 复核/LLM 选图”命名与运行实现不一致：`app/importers/vision.py:713` 是 retrieval-only 本地评分，`select_generation_references()` (727) 调本地角色分类；建议计划中明确替换能力与审计名，勿误判为已有模型能力。
- [x] 现有批次过滤只保留所有核心词都匹配的严格候选；单图已有 strict-or-broad 并集和硬排除，但来源收集、审计契约、Top1 排名仍独立，且评分命中 `_reference_review_score` 时绕过 `rank_products()`。
- [ ] 未检查 Docker volume / 测试4运行日志；不据此声称当前批次 Top10 会自动稳定提供三张详情参考图。现有共用服务在“无显式参考图”分支会从 Top10 首个有图片 URL 的记录轮换下载，是否满足具体批次场景需补跑验证。
- [ ] 尚未实现候选召回、双路文本+图片向量融合、详情两阶段复核和 Top1 规则改造；本文件当前是计划阶段状态，不代表业务代码已改。
