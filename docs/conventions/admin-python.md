# 管理面后端规范

适用于 `aigateway-admin/server/`（Python）。整合自归档 `refactor-prompts/20-admin-plane.md` 的仍有效约束。

## 改动约束

- 写入只走既有唯一入口：校验 → 变更计划(Change Plan) → 应用(Apply) → 审计(Audit)，同一事务。不另开旁路写库。
- 新接口、新写操作先挂权限动作与既有二次认证策略。审计分类、改前改后、数据范围、来源地址不得缺失或改写口径。
- 失败关闭(Fail Closed)：校验失败、缺列、结构不匹配、迁移未就绪时返回明确错误码和可操作提示。不静默降级。
- 写操作的幂等与变更计划链路不被破坏。不绕开结构校验直接写库。
- 读接口只读。管理面不直接写网关库；需要写网关库时交给网关二进制。
- 凭据只从环境变量读，不进日志、文件、提交或聊天。
- 按已审核设计实施；确需超出已审核设计（接口、权限、审计或库结构等）时停下，回 `已设计` 重新审核；重大范围变更交产品总监判断，产品总监判断不了再由产品总监找 owner 确认。涉及变更时同步更新 `tests/backend/` 单测与相关 `scripts/check-*.mjs` 回归。

## 验收命令

在仓库根目录执行：

```bash
bash aigateway-admin/scripts/test-backend.sh
bash aigateway-admin/scripts/coverage-backend.sh
cd aigateway-admin && npm run lint:gate && npm run build
```

涉及页面或接口时，按改动跑对应 `scripts/check-<name>.mjs`，完整回归跑 `aigateway-admin/scripts/run-checks.sh`（先起本机联调服务和前端开发服务）。涉及页面或接口的改动，按功能地图编号用统一验证工具自测并留证据：`node aigateway-admin/scripts/verify-app.mjs --feature FM-xx[,FM-yy]`（先按 `/Users/luofisher/.orca/process-rules/environments.md`「verify-app（统一验证工具）」设置目标地址与验收账号环境变量；证据在 `aigateway-admin/.local/verify-app/<run>/`，不入库；失败非零退出并指向失败步骤与证据）。现有 `check-*.mjs` 与 `run-checks.sh` 用法不变。
