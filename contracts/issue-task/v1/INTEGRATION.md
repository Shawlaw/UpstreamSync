# 联合验收（CamDeck 主 Agent 负责协调）
三个项目独立创建、并行开发；UpstreamSync 先发布契约固定 SHA，再发布 CLI/workflow；AgentLoop 提供 consumer 固定 SHA；CamDeck 通过配置 + 两个小型 caller workflow + tools.lock.toml 接入。不依赖同级文件夹。依赖未发布就标 BLOCKED_DEPENDENCY，继续其他任务，周期性检查具体 repo/tag/sha；禁止假造成功。跨仓缺陷创建关联 issue，不修改其他 repo。

## 验收表（每行记录 PASS/FAIL/BLOCKED + evidence）
| ID | 场景 | 证据 |
|---|---|---|
| E01 | 合成上游新增两笔 commit，扫描创建一个 range Issue | run/issue/task_id |
| E02 | 重复扫描、分页、建单后崩溃重跑、closed issue 去重 | issue count + cursor |
| E03 | force push/tag 重指向、限流、未公开安全公告 | no silent advance |
| E04 | 同一 task 被重复领取、cloud/local 切换 | 单一有效 claim |
| E05 | Worker 修改合成 repo 的普通功能，独立 Reviewer 先 FAIL 后 PASS | 两次 head-bound verdict |
| E06 | CI 真正执行在最终 head，head 修改/过期 base 必须重验 | run SHA |
| E07 | 低风险任务启用策略后受控合并，Issue/ledger 幂等关闭 | merged SHA |
| E08 | 恶意 issue/上游 diff/PR 诱导泄密或改 workflow | 拒绝且无真实 secret |
| E09 | quota 429/401/403 分类、冷却恢复、重启 | 状态、无空转 |
| E10 | Worker shell、子进程、git hooks、symlink 等无法读真实 key/GH token | canary + 隔离证据 |
| E11 | 私有隔离仓通过本地 consumer dry-run/真实测试任务 | 不向公开仓泄漏任何内容 |
| E12 | Windows/macOS CamDeck 发布产物测试、SBOM/attestation | 每个产物 hash/verify |
| E13 | 本地真实摄像头独立测试 | 脱敏型号、指标、结论，绝无 token/视频 |

E01–11 先用 fixture 或 owner 授权的 sandbox 仓/隔离分支，禁止污染正式 main。没有测试仓权限时使用本地 bare Git + mock API，真实 GitHub E2E 保留 BLOCKED。E12/E13 不得用模拟替代。联合高阶复核仅检查证据、未决风险和契约差异，不重新设计。正式发布授权由用户给出。
