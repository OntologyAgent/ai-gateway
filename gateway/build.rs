//! 构建期把 git 提交号嵌进二进制，供 `GET /admin/version`（规划 M0.1）与运维对账。
//!
//! 取值顺序：
//! 1. 环境变量 `GATEWAY_BUILD_COMMIT`——容器构建必须走这条：`gateway/.dockerignore` 把 `.git`
//!    排除在上下文外，build.rs 在镜像里跑不了 git，提交号只能由 Dockerfile 的构建参数传进来；
//! 2. 本地 `git rev-parse HEAD`。构建输入（Cargo.toml / Cargo.lock / build.rs / src）与 HEAD
//!    不一致时加 `-dirty` 后缀——「带脏改动的构建」和一个干净的提交不是同一份代码，不能冒充；
//!    只看这几项已跟踪的构建输入，改设计文档不算脏；
//! 3. 都拿不到就是 `unknown`。宁可明说不知道，也不编一个。
//!
//! 何时重跑：Cargo 默认只看包内文件的修改时间，而 `git commit` 不动工作区文件——
//! 不显式盯住 `.git` 里的引用，提交之后重新构建会继续报上一个提交号并带着 `-dirty`。
//! 所以这里自己声明要盯的文件：构建输入、HEAD、HEAD 指向的引用文件与 packed-refs。
//!
//! 只用标准库，不引入依赖（原则 12：Cargo.toml 是权威依赖图，这里不加项）。

use std::path::PathBuf;
use std::process::Command;

/// 决定二进制内容的已跟踪文件；它们与 HEAD 不一致即 `-dirty`。
const BUILD_INPUTS: [&str; 4] = ["Cargo.toml", "Cargo.lock", "build.rs", "src"];

fn main() {
    println!("cargo:rerun-if-changed=build.rs");
    println!("cargo:rerun-if-env-changed=GATEWAY_BUILD_COMMIT");

    let commit = match overridden_commit() {
        Some(commit) => commit,
        None => {
            watch_git_state();
            git_commit()
        }
    };
    println!("cargo:rustc-env=GATEWAY_BUILD_COMMIT={commit}");
}

/// 外部传入的提交号（空串视为没传）。
fn overridden_commit() -> Option<String> {
    std::env::var("GATEWAY_BUILD_COMMIT")
        .ok()
        .map(|v| v.trim().to_string())
        .filter(|v| !v.is_empty())
}

/// 告诉 Cargo 哪些文件变了就得重跑本脚本。
///
/// 没有外部覆盖时提交号来自仓库，所以除了构建输入，还要盯住会随提交变化的 git 文件。
/// HEAD 通常是「ref: refs/heads/<分支>」，真正随提交改写的是那个引用文件；
/// 引用也可能被收进 packed-refs，两处都盯。拿不到 git 目录就只盯构建输入。
fn watch_git_state() {
    for path in BUILD_INPUTS {
        println!("cargo:rerun-if-changed={path}");
    }
    let Some(dir) = git_dir() else {
        return;
    };
    let head = dir.join("HEAD");
    if !head.is_file() {
        return;
    }
    rerun_if_exists(&head);
    if let Ok(text) = std::fs::read_to_string(&head) {
        if let Some(reference) = text.trim().strip_prefix("ref: ") {
            rerun_if_exists(&dir.join(reference));
        }
    }
    rerun_if_exists(&dir.join("packed-refs"));
}

fn rerun_if_exists(path: &std::path::Path) {
    if path.is_file() {
        println!("cargo:rerun-if-changed={}", path.display());
    }
}

/// 仓库的 git 目录（worktree 里 `.git` 是个文件，不能直接拼路径，得问 git）。
fn git_dir() -> Option<PathBuf> {
    let out = Command::new("git")
        .args(["rev-parse", "--absolute-git-dir"])
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    let path = String::from_utf8_lossy(&out.stdout).trim().to_string();
    (!path.is_empty()).then(|| PathBuf::from(path))
}

/// 本地提交号；拿不到（没有 git、不是仓库、git 出错）返回 `unknown`。
fn git_commit() -> String {
    let Ok(out) = Command::new("git").args(["rev-parse", "HEAD"]).output() else {
        return "unknown".into();
    };
    if !out.status.success() {
        return "unknown".into();
    }
    let sha = String::from_utf8_lossy(&out.stdout).trim().to_string();
    if sha.len() < 7 || !sha.bytes().all(|b| b.is_ascii_hexdigit()) {
        return "unknown".into();
    }
    if build_inputs_dirty() {
        format!("{sha}-dirty")
    } else {
        sha
    }
}

/// 构建输入里是否有与 HEAD 不一致的已跟踪改动。git 不可用时按「不脏」处理，
/// 此时提交号已经是 `unknown`，脏不脏没有意义。
fn build_inputs_dirty() -> bool {
    let mut args = vec!["status", "--porcelain", "-uno", "--"];
    args.extend(BUILD_INPUTS);
    Command::new("git")
        .args(args)
        .output()
        .map(|out| out.status.success() && !out.stdout.is_empty())
        .unwrap_or(false)
}
