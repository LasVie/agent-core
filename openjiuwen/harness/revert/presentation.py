# coding: utf-8
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Descriptions of revert actions shared by confirmations and results."""
from __future__ import annotations

import json
import re

from openjiuwen.harness.revert.models import ActionKind, RevertAction
from openjiuwen.harness.revert.planning import FINAL_REVERT, INTERRUPTED

MODEL_GIVEN = "given by the model"
FROM_LISTS = "built from the package lists"


def action_text(action: RevertAction, cn: bool, *, done: bool = True) -> str:
    """One action as the model is told it: what was done, or with ``done=False`` what was to be done."""
    verbs = {
        ActionKind.STOP: ("已停止进程", "停止进程", "stopped process", "stop process"),
        ActionKind.COMMAND: ("已执行", "执行", "ran", "run"),
        ActionKind.REMOVE_ENV: ("已删除环境", "删除环境", "deleted environment", "delete environment"),
        ActionKind.RESTORE_ENV: ("已恢复依赖", "恢复依赖", "restored packages of", "restore packages of"),
        ActionKind.WRITE: ("已写回", "写回", "wrote back", "write back"),
        ActionKind.DELETE: ("已删除", "删除", "deleted", "delete"),
        ActionKind.EXTERNAL: ("已写回", "写回", "put back", "put back"),
    }
    if action.kind == ActionKind.MODE:  # e.g. 已恢复 work/archive/ 权限：0700 → 0755
        if cn:
            return f"{'已恢复' if done else '恢复'} {action.target}/ 权限：{action.detail}"
        return f"{'restored' if done else 'restore'} the permissions of {action.target}/: {action.detail}"
    verb = verbs[action.kind][(0 if done else 1) if cn else (2 if done else 3)]
    text = f"{verb} {action.target}"
    if action.kind == ActionKind.COMMAND and action.detail and not action.detail.startswith((MODEL_GIVEN, FROM_LISTS)):
        text += f" {action.detail}"  # A revert tool's arguments, e.g. cron_delete_job {"job_id": "…"}.
    if action.kind == ActionKind.RESTORE_ENV and action.detail:  # Which packages went back, e.g. foo 1.1 → 1.0.
        return f"{text}（{action.detail}）" if cn else f"{text} ({action.detail})"
    if action.kind == ActionKind.WRITE and done:
        return f"{text}（回到 #{action.op_id} 之前的内容）" if cn else f"{text} (as before #{action.op_id})"
    if action.kind == ActionKind.COMMAND and done and action.message:  # What confirmed it, e.g. status = deleted.
        return f"{text}（{action.message}）" if cn else f"{text} ({action.message})"
    return text


def plan_action(action: RevertAction, cn: bool) -> str:
    """Name the effect being approved, including the actual target of a cron deletion."""
    if action.kind == ActionKind.COMMAND:
        if action.target in ("cron", "cron_delete_job") and action.detail.startswith("{"):
            args = json.loads(action.detail)  # _actions serializes the reverse tool's arguments.
            job_id = args.get("job_id") if action.target == "cron_delete_job" else (
                args.get("jobId") if args.get("action") == "remove" else None)
            if job_id:
                return f"删除定时任务 {job_id}" if cn else f"Delete scheduled job {job_id}"
        prefix = f"{MODEL_GIVEN}; runs in "
        if action.detail.startswith(prefix):
            cwd = action.detail[len(prefix):]
            return f"在 {cwd} 执行 {action.target}" if cn else f"Run in {cwd}: {action.target}"
        if action.detail == f"{MODEL_GIVEN}; the directory it ran in was not recorded":
            return (f"原工作目录未知，无法执行 {action.target}" if cn
                    else f"Cannot run {action.target}: original directory unknown")
    if action.kind == ActionKind.RESTORE_ENV and cn and action.detail:
        detail = re.sub(r"^the whole environment, as before the call", "恢复整个环境", action.detail)
        detail = re.sub(r"(^|[:,] )uninstall ", r"\1卸载 ", detail)
        detail = re.sub(r"(^|[:,] )reinstall ", r"\1重新安装 ", detail)
        return f"恢复 {action.target} 的依赖（{detail}）"
    return action_text(action, cn, done=False)


# Stored blockers are also machine-facing diagnostics. Translate known templates
# only for display; keep targets and unfamiliar provider diagnostics verbatim.
_BLOCKERS_ZH = {
    FINAL_REVERT: "撤销不能再撤",
    INTERRUPTED: "执行中断，改动结果未知，无法安全撤销",
    "it acts outside the workspace in a way that cannot be reverted": "工作区外的效果仍然有效",
    "no revert command was given for its effect outside the workspace": "工作区外的改动缺少反向命令",
    "no side_effect was declared": "工具未声明外部效果",
    "an MCP tool its server does not mark read-only": "MCP 服务未将该工具标为只读",
    "it changed a cron job whose earlier settings were not recorded": "定时任务的原设置未记录",
    "it deleted a cron job, which cannot be brought back": "已删除的定时任务无法恢复",
    "it started a run of a cron job, which cannot be taken back": "已触发的定时任务无法撤回",
    "it sent a message into the session, which cannot be taken back": "已发送的会话消息无法撤回",
    "it holds the workspace": "路径包含工作区",
    "it overlaps the revert storage": "路径与撤销存储目录重叠",
    "the workspace runs in a sandbox, outside this machine": "工作区位于沙箱内，无法在本机备份",
}
_BLOCKER_PATTERNS_ZH = (
    (r"the earlier content of (.+) was not stored", r"未备份 \1 的原内容"),
    (r"the environment (.+) was deleted; recreate it by hand", r"环境 \1 已被删除，需要手动重建"),
    (r"larger than (\d+) bytes", r"超过 \1 字节"),
    (r"more than (\d+) entries", r"条目数超过 \1"),
    (r"cannot back up (.+): (.+)", r"无法备份 \1：\2"),
    (r"the (.+) global package list could not be read before the call, so what the call "
     r"installed, removed or changed with \1 is unknown and is not reverted", r"调用前无法读取 \1 的全局包清单，相关包变动无法撤销"),
    (r"the (.+) global package list could not be read after the call, so what the call "
     r"installed, removed or changed with \1 is unknown and is not reverted", r"调用后无法读取 \1 的全局包清单，相关包变动无法撤销"),
    (r"it ran the unknown cron action (.+)", r"无法识别定时任务动作 \1"),
    (r"declared without effect, but `git push` publishes commits", "git push 已发布提交"),
    (r"declared without effect, but `(.+)` acts outside the workspace", r"\1 的效果发生在工作区外"),
    (r"declared without effect, but `(.+)` sends a request that writes", r"\1 已发送写入请求"),
)


def blocker_text(reason: str, cn: bool) -> str:
    if not cn:
        return reason
    if reason in _BLOCKERS_ZH:
        return _BLOCKERS_ZH[reason]
    for pattern, translation in _BLOCKER_PATTERNS_ZH:
        match = re.fullmatch(pattern, reason, re.DOTALL)
        if match:
            return match.expand(translation)
    outside = re.fullmatch(r"the call (created|wrote) (.+), but its state after the call could not be recorded "
                           r"\((.+)\), so it cannot be checked or put back safely; it is left as it is", reason, re.DOTALL)
    if outside:
        verb, path, error = outside.groups()
        return f"已{'创建' if verb == 'created' else '写入'} {path}，调用后状态采集失败（{blocker_text(error, cn)}），保留原状"
    path, sep, error = reason.partition(" was not backed up: ")
    return f"未备份 {path}（{blocker_text(error, cn)}）" if sep else reason
