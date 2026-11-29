# Starlight 接手入口

## 当前接手指引（2026-11-28）

项目处于阶段性归档，暂停新功能开发。先读 [当前状态](CURRENT_STATE.md) 与 [已知问题](KNOWN_ISSUES.md)，再看 [产品维护记录](PRODUCT_ROADMAP.md)、[恢复开发起点](NEXT_STEPS.md) 和根目录 [AGENTS.md](../../AGENTS.md)。接手时必须重新查询实际分支、提交、暂存与工作区状态；后续旧阶段记录按各自日期理解，不作为当前事实。

星芒以 Windows 音乐与影视为核心，保留已有游戏辅助。恢复开发后从音乐底座复核开始，优先取得搜索、可用音质及下载的可复现证据。

## 交接文档阅读顺序

1. 本文（START_HERE.md）
2. [CURRENT_STATE.md](CURRENT_STATE.md)（最新状态快照）
3. [KNOWN_ISSUES.md](KNOWN_ISSUES.md)（已知问题）
4. [PRODUCT_ROADMAP.md](PRODUCT_ROADMAP.md)（产品维护记录与优先级）
5. [NEXT_STEPS.md](NEXT_STEPS.md)（下一步工作）
6. [PROJECT_OVERVIEW.md](PROJECT_OVERVIEW.md)（架构概览）
7. [WORK_LOG.md](WORK_LOG.md)（工作历史）
8. [DECISIONS.md](DECISIONS.md)（已确认方向）
9. [MAINTENANCE_RULES.md](MAINTENANCE_RULES.md)（维护规则）

## 接手检查流程

1. 先读本文与 CURRENT_STATE.md、NEXT_STEPS.md。
2. 重新检查 `git rev-parse HEAD` 和 `git status --short`，确认工作区状态。
3. 任务相关代码以当前实际文件为准，不凭文档记忆。

## Git 操作约束

- 禁止 `git reset`、`git clean`、`git stash`、`git checkout`、`git restore`。
- 禁止 `git add .`、`git add -A`；只暂存本次明确授权的文件。
- 禁止未经授权提交、推送、构建安装包。
- 禁止修改已安装版本和用户真实数据。
- 不把 mock 测试说成真机验证。
