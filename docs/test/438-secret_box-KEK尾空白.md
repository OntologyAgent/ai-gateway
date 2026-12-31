# #438 secret_box 解析 AGW_KEK 尾空白裁剪缺陷测试方案

## 基本信息

- 关联议题：#438（缺陷，P2，v0.3.0）
- 分支：`OntologyAgent/issue-438-design`；工作树：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-193-design`（基线 `origin/main` `b4392141`）
- 设计文档：不需要设计（设计审核 PASS 复审第 2 轮，评论 https://github.com/OntologyAgent/ai-gateway/issues/438#issuecomment-8266005265；被审正文前 10 位 `5fe830afeb`）；本测试方案只约束行为，不指定实现路径
- 测试范围：覆盖 AC-1 至 AC-3。总钥匙解析/校验边界（`AGW_KEK` 十六进制文本与 `AGW_KEK_FILE` 十六进制文本文件；原始二进制 32 字节密钥文件末字节空白按 AC-2 保留去尾空白、不纳入 AC-1）：六类 ASCII 空白末字节（空格、制表、换行、回车、垂直制表、换页）的合法 32 字节总钥匙被接受、保持完整 32 字节、可经 `admin apply` 受控写入路径（`provider.set_secret`）加密保存并被网关加载与使用；既有末字节非空白合法总钥匙与固定既有密文样本兼容、文本/文件尾部装饰空白仍正确去除；长度不足/超长/奇数位/非法编码/空值失败关闭、不截短、不回显总钥匙；`aigateway-admin/scripts/test-init-env.sh` 生成测试总钥匙时规避末字节 ASCII 空白（测试侧缓解）。
- 不测范围：不改加解密算法、密钥派生、密文格式、库表/迁移、接口协议、权限或审计（既有测试回归）；不支持且不要求原始二进制 32 字节密钥文件末字节空白（设计审核边界，另行设计）；不测生产总钥匙核实/轮换/存量密文重加密；不测 `dev-init-env.sh`（本机联调初始化，未列入 AC-3）；不测 #431 前端与 #426 回归脚本；不测页面与 ChatUI 新增能力（双线不适用，人工验收复用既有 `FM-08` 写密钥路径）；自动化不启动 docker 测试环境（AC-3 的启动与写密钥成功证据在 UAT 人工步骤补齐）。
- 测试框架与模拟(Mock)策略：
  - Rust 单元测试：`gateway/src/secret_box.rs` 的 `mod tests` 追加用例，直接验证 `SecretBox::from_key_text`、`SecretBox::from_key_bytes` 与独立 XChaCha20-Poly1305 加解密夹具（不经过 `SecretBox::seal`）。
  - Rust 集成测试：新增 `gateway/tests/kek_whitespace_boundary.rs`，以子进程黑盒调用真实网关二进制：`admin migrate` 在独占临时目录生成最新登记库、`admin apply --registry` 经 `provider.set_secret` 受控写入、`common::spawn_gateway` 从系统分配空闲端口启动网关（进程内端口租约，不写死端口）并加载保存的凭据、`wiremock` 假上游校验请求头 `x-api-key` 为解密后的凭据；独立 `chacha20poly1305` 用完整 32 字节总钥匙解开库内密文以证明未被裁剪；所有临时库、总钥匙文件与网关日志都在 `std::env::temp_dir()` 下按 uuid 独占的临时目录，结束删除；所有密钥与凭据均为测试夹具值，断言消息只报末字节类别、不打印密钥样本；静态既有密文样本由固定测试夹具密钥与固定 nonce 预生成（明显测试专用值，仅测试环境），不依赖当前时间。
  - Python 测试：新增 `aigateway-admin/tests/backend/test_test_env_kek_tail.py`（`unittest`），独占临时 `AGW_LOCAL_DIR` 与临时 `PATH` 中的假 `openssl` 桩，逐类构造末字节为六类空白（且连续两次）的总钥匙候选验证重采样；另以真实 `openssl` 生成 40 组样本检查末字节类别并核对初始化输出不含任何口令/总钥匙明文；不占端口、不联网、不调用 docker。
- 密钥卫生（COO 2026-12-31 硬规）：测试方案、测试代码、证据与报告只记录总钥匙长度、末字节类别名称（空格/制表/换行/回车/垂直制表/换页）与是否 ASCII 空白等非敏感描述，不打印或记录任何总钥匙字节值、hex 片段、前后缀或可还原特征；测试夹具只用明显测试专用值且仅测试环境，不基于真实密钥构造。
- 关键口径（设计审核边界）：AC-1 覆盖经十六进制文本（`AGW_KEK` 或十六进制文本文件，允许尾随装饰空白/换行）构造的末字节六类空白总钥匙——先去装饰空白再解码，解码出的 32 字节末字节空白属密钥数据，不得再裁剪；恰为 32 字节的原始二进制密钥文件仍按 AC-2 去除尾部空白，**末字节空白的原始二进制 32 字节密钥文件不纳入 AC-1、当前范围失败关闭（如需支持另行设计）**；非 32 字节原始内容且无法按 64 位十六进制解码的内容（如 31/33 字节、奇数位、非十六进制字符、空值）一律拒绝，不得截短成其他长度；错误文案只细化静态类别/长度，不回显总钥匙内容。

## 逐条验收条件（AC）覆盖

| 验收条件 | 测试名 | 验证方式 | 失败证据 | 人工验收步骤 |
| --- | --- | --- | --- | --- |
| AC-1 | Rust 单元 `whitespace_last_byte_key_from_text_keeps_full_32_bytes_and_decrypts`；Rust 集成 `six_whitespace_last_byte_kek_text_saves_credential_decrypts_and_is_used_by_gateway`、`hex_kek_file_with_newline_accepts_whitespace_last_byte` | 自动化单元测试 + 集成测试（六类末字节逐一（十六进制文本环境变量与十六进制文本文件带结尾换行）：`admin apply` 经 `provider.set_secret` 保存成功、完整 32 字节独立解密、网关启动加载诊断为空、假上游收到解密凭据、日志/响应/错误零明文；原始二进制 32 字节密钥末字节空白按 AC-2 保留去尾空白语义、不纳入 AC-1（不支持，另行设计）） | 见失败证据 1）：空格/制表/换行/回车/换页五类文本总钥匙当前在 `admin apply` 退出码 4 报总钥匙形状不对；垂直制表类别当前已通过，十六进制文本文件形式为既有能力守卫当前通过 | 见人工验收步骤 1（`FM-08` 新建接入方并保存密钥、`FM-04` 接入方清单核对掩码/状态；证据路径 `aigateway-admin/.local/verify-app/<run-id>/FM-08/`） |
| AC-2 | Rust 单元 `hex_text_and_file_trailing_whitespace_trim_but_decoded_whitespace_tail_is_data`、`static_legacy_ciphertext_and_non_whitespace_key_stay_compatible_in_secret_box`、`invalid_kek_shapes_fail_closed_without_echoing_key_material`；Rust 集成 `gateway_loads_non_whitespace_kek_and_legacy_ciphertext_unchanged`、`text_and_file_kek_with_trailing_whitespace_are_trimmed_and_usable`、`invalid_kek_samples_fail_closed_without_echoing_or_writing`、`import_credentials_cli_keeps_exit_codes_and_error_prefix_for_valid_and_invalid_kek` | 自动化单元测试 + 集成测试（固定既有密文样本在非空白末字节总钥匙下解密与网关转发不变；文本/文件尾随空白先去除后可用；长度不足/超长/奇数位/非法编码/空值及原始二进制 32 字节密钥末字节为空格/制表/换行/回车/换页按 AC-2 去尾空白后失败关闭、不写库、不回显（原始文件垂直制表不设断言，避免锁死未纳入范围行为）；既有 `secret_box.rs` 的 `key_text_must_be_hex_32_bytes` 与 `import_credentials.rs` 导入/跳过用例、`admin import-credentials` 退出码 0/4 与 JSON 前缀回归） | 见失败证据 2）：带尾随空白的文本总钥匙在解码末字节为空白的五类上失败（垂直制表与十六进制文件形式当前通过）；非空白、非法样本与 `admin import-credentials` 退出码/前缀为历史守卫当前通过（变异见 3)） | 见人工验收步骤 2（`FM-08` 保存密钥、`FM-04`/`FM-05` 核对既有接入方密钥状态；证据路径 `aigateway-admin/.local/verify-app/<run-id>/FM-08/`、`FM-04/`、`FM-05/`） |
| AC-3 | Python `test_ac3_init_env_resamples_whitespace_ending_kek_for_all_six_ascii_whitespace_bytes`、`test_ac3_real_generation_groups_have_non_whitespace_last_byte_without_printing_secrets` | 自动化脚本单测（假 `openssl` 逐类构造空白末字节候选验证重采样；真实 `openssl` 40 组样本检查末字节非空白且输出无明文）+ UAT 启动测试环境与写密钥成功证据 | 见失败证据 4）：确定性桩六类候选均被直接写进 `AGW_KEK`；真实 40 组样本为概率样本（以往复跑曾出现 1 组空白末字节，本次 0 组），失败样本如实计数 | 见人工验收步骤 3（`FM-08` 新建接入方并保存密钥；证据路径 `aigateway-admin/.local/verify-app/<run-id>/FM-08/` 与末字节类别检查记录） |

## 失败证据

工作树路径：`/Users/luofisher/orca/workspaces/AI-Gateway/issue-193-design`；分支 `OntologyAgent/issue-438-design`；基线 `origin/main` `b4392141`；本地提交范围：`b4392141..HEAD`（只含测试方案、失败测试与测试夹具，未改产品实现、需求正文或设计；未推送）。所有测试输出已脱敏，只记录总钥匙长度与末字节类别名称（空格/制表/换行/回车/垂直制表/换页），不记录任何总钥匙字节值或 hex 片段。

基线命令与结果（实现缺失，预期失败；Rust 使用外置目标目录 `/Volumes/AI ToolsChain/agw-target/issue-438-design` 与 `CARGO_BUILD_JOBS=2`，启动前确认无其他 worker 的 cargo/全量回归并发）：
- `cd gateway && CARGO_TARGET_DIR="/Volumes/AI ToolsChain/agw-target/issue-438-design" cargo test --locked --bin ai-gateway-passthrough secret_box::tests`：8 个用例，2 失败、6 通过（既有 `key_text_must_be_hex_32_bytes`、`roundtrip_and_tamper_detection`、`nonce_is_random_per_call`、`fingerprint_and_hint_never_leak_the_secret` 与新增历史守卫 `static_legacy_ciphertext_and_non_whitespace_key_stay_compatible_in_secret_box`、`invalid_kek_shapes_fail_closed_without_echoing_key_material` 通过）。
  - `whitespace_last_byte_key_from_text_keeps_full_32_bytes_and_decrypts`：失败，以下末字节类别的合法 32 字节总钥匙未被接受（共 5 类）：空格、制表、换行、回车、换页（垂直制表当前因既有 Rust 空白判定不含该字节而通过；修复后六类统一按解码后 32 字节原样使用）。
  - `hex_text_and_file_trailing_whitespace_trim_but_decoded_whitespace_tail_is_data`：失败，以下尾随空白文本样本未被接受（共 20 个）：空格、制表、换行、回车、换页各自 4 种尾随空白组合（文件十六进制形式与垂直制表文本当前通过）。
- `cd gateway && CARGO_TARGET_DIR="/Volumes/AI ToolsChain/agw-target/issue-438-design" cargo test --locked --test kek_whitespace_boundary`：6 个用例，2 失败、4 通过（`hex_kek_file_with_newline_accepts_whitespace_last_byte`、`gateway_loads_non_whitespace_kek_and_legacy_ciphertext_unchanged`、`invalid_kek_samples_fail_closed_without_echoing_or_writing`、`import_credentials_cli_keeps_exit_codes_and_error_prefix_for_valid_and_invalid_kek` 通过）。
  - `six_whitespace_last_byte_kek_text_saves_credential_decrypts_and_is_used_by_gateway`：在首个类别（空格）失败，`admin apply` 退出码 4（期望 0），脱敏错误摘要「总钥匙形状不对：文件里要么是 32 字节原始钥匙，要么是 64 位十六进制」。
  - `text_and_file_kek_with_trailing_whitespace_are_trimmed_and_usable`：在首个类别（空格）的文本尾随空白样本失败，退出码 4（期望 0），脱敏错误摘要同上。
- `cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_test_env_kek_tail -v`：2 个用例，确定性假 `openssl` 桩的 6 个类别子用例全部失败（空格/制表/换行/回车/垂直制表/换页的空白末字节候选均被直接选为 `AGW_KEK`）；真实 `openssl` 40 组样本本次 0 组空白末字节（此前一次预跑出现 1 组，类别为换页），失败样本如实计数、不丢弃。
- 既有回归：`cargo test --locked --bin ai-gateway-passthrough import_credentials::tests` → 2 个用例通过。
- 可满足性预检（临时原型修改实现验证后还原，按 SHA-256 核对）：Rust 单元 8/8 通过、集成 6/6 通过；`test-init-env.sh` 原型改动下 Python 2/2 通过；还原后 `gateway/src/secret_box.rs` 指纹 `f0a3d1ef40e8b2b9ae8de468a92c4517d553acfa093eb6f5ae36a99400256c28`、`aigateway-admin/scripts/test-init-env.sh` 指纹 `30a4e658e401c858a941d2d3e0a50d3529d8dd243041dcbe7e7447d8ae521a10` 与基线一致。

历史能力变异验证（每次临时改实现→对应守卫失败→按原字节还原并核对 SHA-256；完成后 `git status --short` 仅余本方案测试文件）：
- M1 `gateway/src/secret_box.rs`：`open()` 临时恒定返回 `Open` → 单元 `static_legacy_ciphertext_and_non_whitespace_key_stay_compatible_in_secret_box` 与集成 `gateway_loads_non_whitespace_kek_and_legacy_ciphertext_unchanged` 均失败（退出码 101）；还原后指纹 `f0a3d1ef40e8b2b9ae8de468a92c4517d553acfa093eb6f5ae36a99400256c28`。
- M2 `gateway/src/import_credentials.rs`：`admin import-credentials` 非法总钥匙分支退出码 4 临时改为 2 → 集成 `import_credentials_cli_keeps_exit_codes_and_error_prefix_for_valid_and_invalid_kek` 失败（退出码 101）；还原后指纹 `d52b5c446678a9a9a354147767448b928aca32a4196c2034c1c8b54b5c2f13e2`。
- M3 `gateway/src/secret_box.rs`：`from_key_text` 临时去掉 `trim()` 不裁剪尾空白 → 单元 `static_legacy_ciphertext_and_non_whitespace_key_stay_compatible_in_secret_box` 失败（退出码 101）；还原后指纹同上 `f0a3d1ef…`。
- M4 `gateway/src/secret_box.rs`：`from_key_text` 临时把超长十六进制截到 32 字节 → 单元 `invalid_kek_shapes_fail_closed_without_echoing_key_material` 失败（退出码 101）；还原后指纹同上 `f0a3d1ef…`。
- 原型可满足性修改与上述变异均已按原字节还原；`git status --short` 只显示测试方案、`gateway/src/secret_box.rs` 测试模块追加、`gateway/tests/kek_whitespace_boundary.rs`、`aigateway-admin/tests/backend/test_test_env_kek_tail.py`，`gateway/src/import_credentials.rs` 与 `aigateway-admin/scripts/test-init-env.sh` 无改动。

## 人工验收步骤

需要环境：测试环境 slot（地址与镜像以运维交付评论为准）；验收账号按 [environments.md](../environments.md) 对应流程 `grep -E '^UAT_ADMIN_(LOGIN|PASSWORD)=' aigateway-admin/.local/test.env` 在启动测试环境的同一检出执行，只放环境变量与登录框；口令、总钥匙与凭据明文不写入证据、日志、截图、评论或提交。证据输出到 `aigateway-admin/.local/verify-app/<run-id>/`（含 `summary.md`、`manifest.json` 与 `FM-xx/` 目录），设置 `AGW_ADMIN_BASE`/`AGW_GATEWAY_BASE` 为交付评论的 slot 地址。总钥匙轮换、网关重启与恢复只在测试环境 slot 由运维按流程执行，不碰生产；不覆盖现有 `aigateway-admin/.local/test.env`。

1. **AC-1 末字节空白总钥匙保存并能使用凭据**（`FM-08` 向导预览并提交新建接入方；`FM-04` 查看接入方清单）
   - 自动化证据：本工作树运行 `cd gateway && CARGO_TARGET_DIR="/Volumes/AI ToolsChain/agw-target/issue-438-design" cargo test --locked --test kek_whitespace_boundary six_whitespace_last_byte`（及 `hex_kek_file_with_newline`）与 `cargo test --locked --bin ai-gateway-passthrough secret_box::tests`，保存输出到证据目录 `manual/AC-1/`（输出仅含测试名与末字节类别，不含总钥匙明文）。
   - 人工操作（测试环境测试侧）：运维在测试 slot 用末字节为 ASCII 空白的合法 32 字节十六进制测试总钥匙覆盖网关 `AGW_KEK` 并重启（只改测试 slot，临时值，记录原配置待恢复；六类可逐一由运维用自动化脚本夹具验证，人工至少用其中一类做页面核对），确认 `GET <slot网关地址>/healthz` 返回 200 且无总钥匙形状错误；登录管理面，按 `FM-08` 新建测试接入方（测试专用编号/名称/测试密钥），预览并确认应用，观察结果提示「已落库」；按交付评论给出的可控假上游方式发起一次对话请求，核对假上游请求日志收到该测试凭据（不复制明文进证据）；核对 `FM-04` 清单与接入方详情只显示掩码/指纹、不显示凭据明文，网关与管理面日志、接口响应、错误不含总钥匙或凭据明文。
   - 通过标准与证据：自动化六类末字节全部通过且日志/响应零明文；页面保存成功、假上游请求成功；截图与脱敏接口返回存 `FM-08/`、`FM-04/` 与 `manual/AC-1/`；清理测试接入方并恢复测试 slot 原总钥匙与网关配置。
2. **AC-2 既有合法总钥匙/密文与文本尾随空白不回归、非法值失败关闭**（`FM-08` 保存密钥；`FM-04` 接入方清单、`FM-05` 接入方详情核对密钥状态）
   - 自动化证据：本工作树运行 `cd gateway && CARGO_TARGET_DIR="/Volumes/AI ToolsChain/agw-target/issue-438-design" cargo test --locked --test kek_whitespace_boundary` 全部用例与 `cargo test --locked --bin ai-gateway-passthrough secret_box::tests`、`import_credentials::tests`（含既有 `key_text_must_be_hex_32_bytes` 与 `import_credentials` 导入/跳过用例），保存输出到 `manual/AC-2/`。
   - 人工操作：确认测试 slot 用既有末字节非空白的测试总钥匙启动后，既有接入方密钥状态正常（无跳过/解不开诊断），既有已保存凭据的请求仍可用；用带结尾换行的 64 位十六进制测试总钥匙文本（不打印值）按运维/自动化方式验证 `admin apply` 可用且无明文回显；非法样本（31 字节、33 字节、奇数位、非十六进制、空值）用独占临时登记库与临时总钥匙文件、以 `admin apply --registry <临时库>` 单独验证（不写测试 slot 共享登记库，命令与样本占位由自动化用例给出，不把总钥匙样本写进证据），核对退出码非 0、错误指出总钥匙但不含样本内容、库内无新密文。
   - 通过标准与证据：既有密文解密与请求不变、带尾随空白文本可用、全部非法样本被拒且零写库零回显；接口返回与命令脱敏输出存 `FM-08/`、`FM-04/`、`FM-05/` 与 `manual/AC-2/`。
3. **AC-3 测试环境初始化生成规避末字节空白**（`FM-08` 新建接入方并保存密钥）
   - 自动化证据：`cd aigateway-admin && .venv/bin/python -m unittest tests.backend.test_test_env_kek_tail -v` 保存输出到 `manual/AC-3/`；多组末字节类别检查在独占临时目录用 `AGW_LOCAL_DIR=<临时目录> bash aigateway-admin/scripts/test-init-env.sh` 生成（不覆盖现有 `.local/test.env`），只记录解码后末字节类别（空白/非空白），不打印总钥匙。
   - 人工操作：按运维交付的测试 slot（其 `.local/test.env` 由 `test-init-env.sh` 生成、总钥匙末字节非空白）启动测试环境，核对网关 `/healthz` 200；登录管理面按 `FM-08` 新建测试接入方并填写测试密钥，确认应用出现「已落库」，无需手工替换总钥匙；核对页面、接口与日志无总钥匙或凭据明文；清理测试接入方。
   - 通过标准与证据：40 组真实生成末字节全部非空白且无明文输出（失败样本如实计数，不得丢弃）；测试环境无需修改总钥匙即完成密钥保存；末字节类别记录、`FM-08/` 截图与接口返回存 `manual/AC-3/`；该规避仅作测试侧缓解，不替代 AC-1/AC-2 产品修复。

## 检索证据

- gh | `gh issue view 438 --repo OntologyAgent/ai-gateway --comments` | GitHub Issue #438 | 缺陷故事、AC-1 至 AC-3、不做什么、风险与设计审核 PASS 评论 #issuecomment-8266005265（不需要设计理由；修复范围 `secret_box.rs` 总钥匙解码/校验边界 + `test-init-env.sh` 测试侧生成规避；六类空白末字节经十六进制文本/文件输入构造；原始二进制 32 字节密钥文件末字节空白按 AC-2 保留去尾空白、不纳入 AC-1）；生产总钥匙核实结论为末字节非 ASCII 空白（未记录任何字节值） | 2027-01-01
- git | `git fetch origin`、`git rev-parse HEAD`、`git log --oneline -1 origin/main` | 本工作树 | 基线 `origin/main` `b4392141`；从 `origin/main` 新建 `OntologyAgent/issue-438-design` | 2027-01-01
- rg/读文件 | `gateway/src/secret_box.rs`、`gateway/src/registry.rs`、`gateway/src/admin_apply/{apply,validate,model,mod}.rs`、`gateway/src/migrate/{spec,engine,store}.rs`、`gateway/tests/common/mod.rs`、`gateway/tests/admin_reload_skipped.rs`、`gateway/tests/startup_config_boundary.rs`、`aigateway-admin/scripts/test-init-env.sh`、`aigateway-admin/tests/backend/test_test_env_init.py` | 仓库 gateway/ 与 aigateway-admin/ | 根因：`from_key_text` 解码 32 字节后调用 `from_key_bytes`，后者用 `is_ascii_whitespace` 裁掉末字节空白；`provider.set_secret` 经 `admin apply` 加密落库，网关加载用 `SecretBox::from_env`；`test-init-env.sh` 现仅做 `openssl rand -hex 32` 与令牌去重；测试夹具可复用 `spawn_gateway`/`mock_upstream`/`admin migrate` | 2027-01-01
- 读文件 | `/Users/luofisher/.orca/process-rules/test-plan.md`、`workflow.md`、`environments.md`、`feature-map.md`（`FM-04`、`FM-05`、`FM-08`）、`docs/conventions/README.md`、`rust.md`、`clean-code.md` | 流程规则与工程规范 | 测试方案格式、防漂移、相对时间、失败样本、端口隔离与人工验收引用功能编号；`/tmp/uat431-new/evidence/kek-defect/repro.md` 本机不存在，未读取 | 2027-01-01
- 参考实现 | 未使用外部参考实现或网络检索（`docs/references/README.md` 的 LiteLLM、cc-switch、new-api 与本缺陷无关），未核对外部项目 | 参考实现 | 缺陷依据仓库代码、Issue #438 与既有测试定位；静态既有密文样本由 Python `cryptography` + HChaCha20 按 XChaCha20-Poly1305 规范生成并校验 HChaCha20 已知向量 | 2027-01-01
