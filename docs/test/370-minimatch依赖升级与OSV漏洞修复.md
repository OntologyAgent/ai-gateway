# #370 minimatch 依赖升级与 OSV 漏洞修复测试方案

## 基本信息

- 关联议题：#370（技术债，P2，v0.2.2；GHSA-p9q2-3w37-w9wr / CVE-2026-162207 阻断必需检查「依赖漏洞扫描（OSV-Scanner）」）
- 分支：`OntologyAgent/issue-370`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-370`
- 设计文档：不需要设计（需求设计QA 确认，审核记录 https://github.com/OntologyAgent/ai-gateway/issues/370#issuecomment-8206140871 ）
- 测试范围：只覆盖 #370 的 AC-1 至 AC-3 中可核对的依赖锁定、依赖约束与门禁守卫，以及 PR 必需检查结果与差异的人工核对。管理面 `aigateway-admin/package-lock.json` 中 `minimatch` 升至 11.0.25 且无低于该版本的受影响副本；`@ts-morph/common` 的 `minimatch ^11.0.1` 依赖范围仍满足；`osv-scanner.toml` 未忽略该漏洞；CI 的 OSV 扫描仍按原配置扫描三份锁文件；OSV 检查在 PR 完整 head 上恢复通过且日志不再出现该漏洞编号。
- 不测范围：不改调用方式或业务行为，不重复业务功能回归（由管理面/数据面既有全量测试与三项必需检查覆盖）；不测 `gateway/Cargo.lock`、`aigateway-admin/uv.lock` 中其它依赖（minimatch 仅存在于管理面 npm 锁文件）；不测 OSV-Scanner 版本升级或其它漏洞；不测其它依赖升级（除重新生成锁文件连带更新并已在 PR 说明核对的条目）。
- 测试框架与模拟(Mock)策略：`aigateway-admin/tests/backend/test_dependency_minimatch_upgrade.py`（Python `unittest`）直接读取并解析仓库内的 `aigateway-admin/package-lock.json`（JSON）、`osv-scanner.toml`（TOML）、`.github/workflows/ci.yml`（文本），不联网、不调用外部扫描器、不依赖额外库。OSV 实际扫描结果以 PR 必需检查 job 的结果与日志为准（人工验收步骤 1）；「未夹带其它改动」以 PR 完整差异核对为准（人工验收步骤 3）。本议题不涉及页面或管理面接口操作，不需要 `verify-app` / `docs/feature-map.md` 功能编号，也不需要测试环境与验收账号。

## 逐条 AC 覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | `test_lockfile_pins_minimatch_to_fixed_version_11_0_25`、`test_no_locked_minimatch_copy_stays_below_fixed_version`；OSV job 结果 | 自动化锁定版本断言（修复版本 11.0.25、无低于 11.0.25 的 minimatch 副本）+ 人工验收步骤 1（PR 必需检查「依赖漏洞扫描（OSV-Scanner）」结论与日志） | 实现前运行见失败证据：`11.0.12 != 11.0.25`、`{'node_modules/minimatch': '11.0.12'} != {}` | 见人工验收步骤 1 |
| AC-2 | `test_ts_morph_common_minimatch_range_is_satisfied`、`test_lockfile_pins_minimatch_to_fixed_version_11_0_25`；三项必需检查与差异 | 自动化锁文件版本与依赖范围断言（11.0.25 满足 `@ts-morph/common` 的 `minimatch ^11.0.1`）+ 人工验收步骤 2（三项必需检查全绿、锁文件差异与行为未改核对） | 版本断言实现前失败（见失败证据）；依赖范围断言与门禁守卫实现前通过，升级后仍应通过 | 见人工验收步骤 2 |
| AC-3 | `test_osv_config_does_not_ignore_the_vulnerability`、`test_ci_dependency_scan_still_scans_three_lockfiles_with_config` | 自动化门禁守卫（`osv-scanner.toml` 无该漏洞忽略条目；CI 依赖扫描仍使用 `--config /src/osv-scanner.toml` 扫描三份锁文件）+ 人工验收步骤 3（PR 全部差异核对） | 以下两条守卫在实现前当前通过（防绕过回归）；PR 完整差异由人工核对 | 见人工验收步骤 3 |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-370`；分支 `OntologyAgent/issue-370`（基于 main `24757486`）；本地提交范围：本分支本地提交（仅新增本测试方案与 `aigateway-admin/tests/backend/test_dependency_minimatch_upgrade.py`，未改实现，未推送）。

实现前运行（基线 = 最新 main `24757486`，`aigateway-admin/package-lock.json` 中 `node_modules/minimatch` 为 11.0.12）：

```bash
cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_dependency_minimatch_upgrade -v
```

结果：5 个用例，2 失败、0 错误、3 通过：

- `test_lockfile_pins_minimatch_to_fixed_version_11_0_25` 失败：`AssertionError: '11.0.12' != '11.0.25' : minimatch 应升级到修复版本 11.0.25，实际 11.0.12（受影响范围 11.0.0 至 <11.0.25）`。
- `test_no_locked_minimatch_copy_stays_below_fixed_version` 失败：`AssertionError: {'node_modules/minimatch': '11.0.12'} != {} : 仍锁定低于 11.0.25 的受影响 minimatch 版本：{'node_modules/minimatch': '11.0.12'}`。
- 通过（实现前守卫）：`test_ts_morph_common_minimatch_range_is_satisfied`（当前 11.0.12 也满足 `^11.0.1`，升级后 11.0.25 仍须满足）、`test_osv_config_does_not_ignore_the_vulnerability`（当前 `osv-scanner.toml` 无忽略条目）、`test_ci_dependency_scan_still_scans_three_lockfiles_with_config`（当前 CI 扫描命令齐全）。

实现后（开发把 `package-lock.json` 中 minimatch 锁到 11.0.25 且未绕过门禁）预期 5 个用例全部通过，并由 PR 必需检查中的 OSV 扫描确认不再报告 GHSA-p9q2-3w37-w9wr / CVE-2026-162207。

## 人工验收步骤

不需要测试环境、验收账号或页面操作；需要访问 GitHub 上本议题 PR 的必需检查结果与完整差异。

1. **AC-1：OSV 依赖漏洞扫描恢复通过**
   - 前提：本议题 PR 已在最新 head 上运行三项必需检查。
   - 操作：打开 PR「Checks」中的「依赖漏洞扫描（OSV-Scanner）」job，查看结论与扫描日志。
   - 期望：该检查成功（退出码 0）；扫描输出不再出现 `GHSA-p9q2-3w37-w9wr` 或 `CVE-2026-162207`，无忽略配置掩盖。
   - 通过标准与证据：CI run / job 链接、结论与日志摘录（无上述漏洞编号）。
2. **AC-2：minimatch 实际版本 11.0.25、约束满足、行为不变**
   - 操作：查看 PR 差异中 `aigateway-admin/package-lock.json` 的 `node_modules/minimatch` 条目，以及 `node_modules/@ts-morph/common` 的 `dependencies.minimatch` 范围；查看 PR 最新完整 head 的三项必需检查（管理面、数据面、依赖漏洞扫描）。
   - 期望：`minimatch` 由 `11.0.12` 变为 `11.0.25`，锁文件中不再有 11.0.12 或低于 11.0.25 的 minimatch 副本；`@ts-morph/common` 的依赖范围仍为 `^11.0.1` 且被 11.0.25 满足；三项必需检查全绿；除依赖锁定变化（及若连带更新的条目须在 PR 正文逐项说明并核对）与本议题按流程新增的测试方案/测试文件外，业务代码与既有测试未改、测试行为不变。
   - 通过标准与证据：锁文件差异摘要、依赖范围行、三项必需检查结论链接。
3. **AC-3：未绕过/放宽门禁、未夹带其它改动**
   - 操作：核对 PR 全部差异与 `osv-scanner.toml` 内容。
   - 期望：`osv-scanner.toml` 未新增忽略条目（至少不含本漏洞的忽略项）；`.github/workflows`、分支规则、门禁阈值/检查项未改；无其它依赖升级、重构、业务代码或测试改动（本议题按流程新增的测试方案与测试文件除外）；若重新生成依赖锁定连带更新其它包，PR 正文已说明原因并逐项核对，不静默扩大变更；未把 #368 的 PR #369 改动并入本议题。
   - 通过标准与证据：PR 文件清单与关键差异摘录、`osv-scanner.toml` 与 CI 工作流未改的证据。
