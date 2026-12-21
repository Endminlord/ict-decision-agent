---
name: workbench-status-report
allowed-tools:
  - workbench_task_status
  - workbench_recent_commits
  - workbench_run_demo
description: |
  需要查看开发工作台时，按任务行、提交或演示记录报告进度；与政策问答的检索工具组分开。
tags:
  - workbench
  - mcp
  - report
---

# 开发工作台状态简报

这是开发辅助模板，政策问答不需要它。先明确要看的是任务表、代码提交还是演示结果，只调用与问题有关的工具。

- **任务表：** `workbench_task_status()` 统计能识别的任务行，并按实际状态列分类。报告 `done`、`partial`、`todo`、`unclassified` 及 `status_rows`。目录不存在、读取失败或没有符合格式的任务行，均报告“未取得任务表”，不写成零项。
- **最近提交：** `workbench_recent_commits(limit=3)` 返回提交摘要。提交记录说明代码何时变动，不直接代表任务通过验收。
- **演示：** 只有用户明确要求运行开发工作台演示，且指定环境允许启动相应子进程时，才调用 `workbench_run_demo()`。核对 `rc`、`timed_out`、`error`、`parse_error`，只报告实际返回的字段。按 `model_mode` 区分离线演示和真实模型记录，不把二者合并。

用一段话说明“这次读取了什么、得到什么、哪些信息缺失”，不要把开发工作台、模型网关 WorkBuddy 和 Nexent 政策智能体当成同一个系统。
