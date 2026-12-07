# Issue Task Protocol 1.0.0 — 冻结版
权威发布方 UpstreamSync/contracts/issue-task/v1；其他项目只 vendoring。变更先提 UpstreamSync PR，高阶独立审核；破坏性变更新 major；v1 schema additionalProperties=false，因此任何新增字段也需协商并更新消费者，不承诺自动兼容。每次发布固定完整 commit SHA + 本目录 SHA256SUMS；不使用 latest/main 作为执行依赖。

## 信封与身份
Issue 正文仅一个 `<!-- issue-task:v1 -->` 标记紧接一个 fenced `json` 对象，再跟 `<!-- /issue-task -->`。正文其他内容只作展示；解析限制 64 KiB，拒绝重复 key、多个信封、非法 JSON、未知 schema、目标仓库不符。不得从 Issue、diff、评论、模型输出读取命令、权限、runner、secret 名称或 merge 授权。比较链接仅展示，实际抓取使用可信配置中 allowlist 的 repo/ref 和 SHA；不跟任意 URL。Issue 作者、创建来源、授权标签添加者及可信策略必须由 GitHub API/受保护账本验证；普通 contributor、伪造 bot 名称或标签无效。bot 自动任务须验证具体扫描 run、任务 ID 和可信扫描记录，不能只认 github-actions[bot]。人工需求由仓库 owner/明确 allowlist 授权，内容编辑后撤销原批准，重新核对 body digest。机器可读契约不等于授权。

## 幂等键
上游 task_id = `task-` + SHA256(UTF-8 compact JSON array [source,target_repo,upstream_repo,ref,from_sha,to_sha,event_kind,event_key])。repo 使用 GitHub API canonical full_name（大小写统一策略：使用 API 原值且固定配置），ref 完整 refs/heads/... 或 refs/tags/...；null baseline 保留 JSON null；ASCII 序列化 ensure_ascii=true，无空格。event_kind 如 commit-range/release/security/history-reset；event_key 如 range、release ID、GHSA ID+updated_at。upstream.event_id = event_kind + ':' + event_key。人工任务用独立 UUID 或 issue number 的稳定散列（不得覆盖现有 task ID）。重复执行查 ledger 和全状态 issue（含 closed），匹配精确 ID；相同 ID 内容不一致则 BLOCKED。

## 状态机
READY -> CLAIMED -> ANALYZING -> WORKING -> REVIEWING -> (REPAIR -> WORKING | CI) -> PR_OPEN -> APPROVAL -> DONE。允许受控 BLOCKED/DEFERRED/QUOTA_WAIT；保存 resume_state 于执行器内部账本，恢复前重验授权、base/head、lease。DONE 仅在已合并且 tracker 更新已验证，或明确不适用且处置记录已合并时写入。CI fail 回修复，计入共同 round budget；最多 5 轮，默认 3；相同 findings/diff 两次无进展即 BLOCKED。BLOCKED 后只允许明确授权恢复；禁止自动无限重试。状态 schema 是跨执行器可交换快照，非权限票据；labels 是展示投影。

## Claim 与证据
每仓库配置单一 execution_owner = cloud/local/disabled；默认 disabled。两种执行器不同时消费同仓队列。云端 concurrency group + 不可变 task branch/账本 CAS；本地 SQLite transaction + OS lock；多机共享锁未实现前禁止多实例。租约超时后核对活跃 run/进程/远端 branch 后才能回收。GitHub label 不具备原子锁语义。可信账本以 append-only event 或受控 CAS 更新，revision 单调，禁止 agent 自写批准；只发布脱敏状态，不上传原始 session/log/prompt。重启前保留候选 commit、base、head、PR、round、findings 和 next eligible。Review 必须绑定 base/head；任何 head/base 改变后重新 review + CI。PASS 不代表 merge 授权，审批与 CI 证据由控制层检查。

## 处置与关闭
每个上游 commit/event 记录 disposition: ported/equivalent/not-applicable/deferred/blocked，依据、下游 commit/PR、测试证据。扫描 cursor 与已移植 baseline 分离；deferred 不等于完成。历史重写创建专门任务，不自动推进或丢弃旧记录。安全问题公开 Issue 仅放已公开公告与引用；未公开漏洞转人工保密渠道。跨仓库任务不得自行改另一仓源码；以关联 Issue 协调。

## Fixture
fixtures 均为合成数据，不代表真实 GitHub ID。JSON Schema draft 2020-12；验证 format、negative fixtures、确定性 task_id 和边界测试。schemas 只保证形状，所有授权和状态转换另做 policy tests。
