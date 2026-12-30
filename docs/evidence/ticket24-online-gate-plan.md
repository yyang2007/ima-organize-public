# Ticket #24：在线门配置说明（仅文档，未启用）

日期：2026-12-14。关联：[spec #20](https://github.com/yyang2007/ima-organize/issues/20)、[ticket #24](https://github.com/yyang2007/ima-organize/issues/24)、[决策 #17](https://github.com/yyang2007/ima-organize/issues/17)。

## 结论

本票只新增 GitHub-hosted Linux 的离线工作流 `.github/workflows/offline-check.yml`。在线门**未启用**：没有新增在线 workflow，没有配置平台凭据，没有执行任何在线命令，也没有上传凭据或产生 API 调用证据。下面保留的是供人工审批的触发条件、分支/runner 边界与配置示例。

## 离线门已落地事实

- 触发：`push`（`integration/env-governance-spec20`、`ticket/**`）、`pull_request`、`workflow_dispatch`。
- runner：`ubuntu-latest`；权限仅 `contents: read`；checkout 使用 `persist-credentials: false`。
- 唯一命令：`python scripts/tools/check_all.py`，该命令不接收在线参数，不读取凭据。
- 不可信 PR 不会获得额外 secrets，也不会触发 self-hosted Windows runner。

## 在线门：仅配置示例（未启用）

以下 YAML 只作为审批材料保留在本文档中，不写入 `.github/workflows/`，当前状态为**未启用**。示例中的在线命令不在本票执行。

```yaml
name: Online gate (example only, not enabled)

on:
  workflow_dispatch:
  schedule:
    - cron: '0 18 * * 1'

permissions:
  contents: read

jobs:
  online:
    if: github.ref == 'refs/heads/integration/env-governance-spec20'
    runs-on: [self-hosted, windows, ima-online]
    environment: ima-online
    timeout-minutes: 20
    steps:
      - uses: actions/checkout@v4
        with:
          persist-credentials: false
      - name: Online verification (manual approval only)
        run: python scripts/tools/verify_pipeline.py --json
```

## 触发与权限边界

- 只保留 `workflow_dispatch` 与 `schedule` 两类在线触发；不接受 `pull_request` 或 fork 触发。
- 分支限制为受保护分支 `integration/env-governance-spec20`；`if` 条件阻止其它分支运行。
- runner 限定为专用 `self-hosted` + `windows` + `ima-online` 标签组；建议 JIT/ephemeral runner，且 runner group 仅授权本仓库。
- `environment: ima-online` 需配置必需审查人；凭据由平台环境注入，不写入仓库、工作流示例或证据文件。
- 触发前人工确认 API 配额；运行后人工核对 telemetry 与 API 日报。扫码登录与金标准标注仍在 CI 外。

## 本票保留的证据

- [x] 离线工作流已存在且无在线凭据引用：`test_linux_workflow_runs_offline_gate_without_online_credentials` 通过。
- [x] 在线工作流不存在，`docs/evidence/ticket24-online-gate-plan.md` 记录未启用状态：`test_online_gate_is_documentation_only` 通过。
- [x] 未执行在线命令，未调用 IMA API，未上传凭据，未上线 CI。
- [ ] 待人工确认：是否批准上述在线门模板并创建 environment、runner group 与审查人。
- [ ] 待人工确认：在线门启用前的专用凭据轮换、配额预算与 runner 维护责任。
