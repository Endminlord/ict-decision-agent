---
name: workbench-status-report
allowed-tools:
  - workbench_task_status
  - workbench_recent_commits
  - workbench_run_demo
description: |
  生成「个人 AI 工作台」状态简报：调用工作台 MCP 工具获取真实进度计数、最近提交与演示链状态，
  逐字段核对一致后输出简报，禁止凭模型记忆补答。
tags:
  - workbench
  - mcp
  - report
---

# 工作台状态简报工作流

## 目标
基于工作台 MCP 工具返回的原始输出生成可复核简报，并标注数据来源与口径。

## 执行步骤
1. **一次并发取数**：调用 `workbench_task_status`、`workbench_recent_commits(limit=3)`、`workbench_run_demo`。
2. **逐字段核对**：将要写入简报的数字与三项工具原始返回值逐一比对；任一字段缺失或 `rc != 0`/`parse_error`，如实标为未取到或失败，**严禁推测补全**。
3. **按模板成文**：
```
工作台状态简报
- 任务对账：done=<n> partial=<n> todo=<n>（来源 TASK_PLAN_STATUS.md，<bytes> 字节，mtime <mtime>）
- 最近提交：<commit1>；<commit2>；<commit3>
- 演示链：rc=<rc> 耗时=<seconds>s model_calls=<n> domains=<...>
- 校验：以上数字均来自工具返回，未做任何推测
```

## 口径说明
- `workbench_task_status` 统计的是文档中状态标记的出现次数（含图例说明），非严格任务项数，引用须标明。
