from __future__ import annotations

import argparse
import asyncio
import dataclasses
import hashlib
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .adapter import MediaCrawlerAdapter, live_dependencies
from .browser_selection import browser_menu
from .config import Config
from .control import RequestGate, SessionManager
from .engine import Engine
from .errors import CollectorError, NetworkFailure, ProtocolError, RiskBlocked, SetupError, StopRun
from .export import export_data
from .platform_env import environment_issues
from .runtime import Clock, keep_awake, local_day, process_lock, set_private_umask
from .schedule import create_schedule, scheduled_slot
from .store import Store
from .total import total_note_ids
from .promotion import classify_all
from .promotion_review import review_export, review_import, review_menu


def notify(message):
    print(message, flush=True)
    if sys.platform == "darwin":
        # argv is used, never interpolate a URL, cookie, or notification into shell code.
        script = 'on run argv\ndisplay notification (item 1 of argv) with title "小红书研究采集"\nend run'
        try:
            subprocess.run(["osascript", "-e", script, message], capture_output=True, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass
    elif sys.platform.startswith("linux") and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        notifier = shutil.which("notify-send")
        if notifier:
            try:
                subprocess.run([notifier, "小红书研究采集", message], capture_output=True, timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass


def verify_snapshot(root):
    lock_path = root / "upstream.lock.json"
    if not lock_path.is_file():
        return ["缺少 upstream.lock.json。"]
    try:
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
        issues = []
        for filename, expected in lock["local_sha256"].items():
            path = root / filename
            if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                issues.append("适配器快照已变化：" + filename)
        return issues
    except (OSError, KeyError, ValueError):
        return ["上游快照记录无效。"]


def doctor(config):
    issues = environment_issues(config.browser_channel, config.timezone) + live_dependencies() + verify_snapshot(Path(__file__).resolve().parents[1])
    if config.total_research_file is not None:
        from .total import read_research
        try:
            read_research(config.total_research_file)
        except SetupError as exc:
            issues.append(str(exc))
    result = {"core_ready": True, "live_ready": not issues, "platform": sys.platform,
              "python": sys.version.split()[0],
              "stage": config.stage, "keywords": config.keywords, "target_notes": config.target_notes,
              "quota_mode": config.quota_mode,
              "continuous_daily": config.continuous_daily,
              "daily_notes": config.daily_notes if config.quota_mode == "daily" else None,
              "daily_business_requests": config.daily_requests if config.quota_mode == "daily" else None,
              "notes_per_run": None if config.continuous_daily else config.notes_per_run,
              "requests_per_run": None if config.continuous_daily else config.requests_per_run,
              "rolling_requests_limit": config.rolling_requests_limit if config.quota_mode == "rolling" else None,
              "interval_seconds": config.request_interval_seconds,
              "comment_pages_per_note": config.comment_pages_per_note,
              "session_pacing": config.session_pacing,
              "active_hours": config.active_hours,
              "browser_channel": config.browser_channel,
              "browser_proxy_mode": config.browser_proxy_mode,
              "monthly_sampling": config.monthly_sampling,
              "browser_profile": str(config.browser_profile), "issues": issues}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if not issues else 2


def quota_report(store, config, now):
    report = store.quota_status(now, config)
    report["automatic_batches"] = store.get("automatic_batches")
    if config.monthly_sampling is not None:
        from .monthly import summary, check_task
        check_task(store, config)
        report['monthly_sampling'] = summary(store)
    release = report["next_release_at"]
    report["next_release_local"] = (datetime.fromtimestamp(release, ZoneInfo(config.timezone)).isoformat()
                                    if release is not None else None)
    return report


RISK_HALT_MESSAGE = ("平台已发出风控信号（%s）。采集已停止，不会自动恢复。"
                     "请勿更换账号或网络继续运行；确认账号状态后，才能用 resume --acknowledge-risk 解除。")
RISK_ACK_PHRASE = "我已确认账号状态"


def acknowledge_risk_resume(store, now, read=None):
    if read is None:
        read = input
    halt = store.risk_halt_state()
    if halt:
        print("风控停止记录：" + json.dumps(halt, ensure_ascii=False))
        print("平台已经发出过风控或违规信号。继续采集可能导致账号被封禁。")
        try:
            typed = read("如已确认账号状态、仍要解除，请输入「%s」：" % RISK_ACK_PHRASE)
        except EOFError:
            typed = ""
        if typed.strip() != RISK_ACK_PHRASE:
            raise StopRun("risk_acknowledgement_mismatch")
    store.resume(now, acknowledge_risk=True)


def stop_description(reason):
    if reason.startswith("risk_halt:"):
        return ("平台曾发出风控信号（%s），采集已停止且不会自动恢复。请勿更换账号或网络继续运行；"
                "确认账号状态后，才能用 resume --acknowledge-risk 解除" % reason.split(":", 1)[1])
    return {
        "risk_halt_requires_acknowledgement": "存在平台风控停止记录，普通 resume 不能解除。确认账号状态后请使用 resume --acknowledge-risk",
        "risk_acknowledgement_mismatch": "确认短语不一致，风控停止状态未解除",
        "cooldown_not_finished": "冷却时间尚未结束，请稍后再解除",
        "per_run_note_limit": "本批笔记处理名额已用完",
        "per_run_request_limit": "本批请求额度已用完",
        "rolling_request_limit": "最近24小时请求额度已用完",
        "daily_note_limit": "当天笔记额度已用完",
        "daily_request_limit": "当天请求额度已用完",
        "no_pending_candidates": "没有可继续处理的候选笔记；当前搜索结果已耗尽",
        "pilot_review_required": "尚未满足正式采集条件：需完成配置要求的试采数量，并至少人工核对10篇；新数据目录请先设置 stage 为 pilot",
        "pilot_complete_review_required": "试采目标已完成，请导出核对后手动切换正式阶段",
        "target_reached": "总采集目标已完成",
        "monthly_sampling_complete": "月度抽样任务结束；请查看月度覆盖表中的缺口和评论完整性",
        "monthly_comments_needs_review": "入选帖评论存在异常，保留原样本与断点，请核对状态后处理",
        "monthly_link_refresh_needs_review": "月度候选或入选帖链接刷新失败，请核查后处理；没有自动换样本",
        "run_window_finished": "本次运行时间已结束",
        "outside_active_hours": "当前处于夜间休眠时段（active_hours 之外），待次日活跃窗口自动继续",
        "another_process_is_running": "已有采集进程正在运行，请先结束原窗口中的任务",
        "waiting_for_login: run login": "正在等待人工登录，请使用 login 继续",
        "login_wait_timeout": "等待网页完成登录超时，进度已保存。准备好扫码时使用 login 继续",
        "login_not_confirmed": "网页已显示登录，服务端尚未确认。请检查登录状态后使用 login 继续",
    }.get(reason, reason)


def protocol_error_description(diagnostic):
    kind = diagnostic.get("request_kind")
    code = diagnostic.get("code")
    fields = [kind] if kind else []
    if code == "platform_business_error":
        summary = "登录校验未通过" if kind == "auth_check" else "小红书返回业务错误"
    else:
        summary = "采集协议异常"
        if code:
            fields.append(code)
    if diagnostic.get("http_status") is not None:
        fields.append(f"HTTP {diagnostic['http_status']}")
    if diagnostic.get("platform_code") is not None:
        fields.append(f"小红书业务码 {diagnostic['platform_code']}")
    if kind == "auth_check" and diagnostic.get("web_login_observed") is True:
        summary = "网页已显示登录。" + summary
    return summary + ("（" + "，".join(fields) + "）" if fields else "")


def saved_protocol_pause_description(store, config):
    since = (store.get("pause") or {}).get("since")
    summary = "沿用上次协议异常暂停"
    if since is not None:
        local_time = datetime.fromtimestamp(since, ZoneInfo(config.timezone))
        summary += f"（{local_time.isoformat(sep=' ', timespec='seconds')}）"
    diagnostic = store.get("last_protocol_error") or {}
    at = diagnostic.get("at")
    # Older collectors wrote the diagnostic just before setting the pause. A
    # diagnostic retained across a manual resume belongs to an earlier incident.
    if at is not None and since is not None and at <= since:
        resumed = store.db.execute("SELECT 1 FROM events WHERE code='manual_resume' AND at>? AND at<=? LIMIT 1",
                                   (at, since)).fetchone()
        if not resumed:
            return summary + "。" + protocol_error_description(diagnostic)
    return summary + "。此次暂停缺少原始错误诊断"


async def collect(config, store, command, scheduled=False):
    clock = Clock()
    gate = RequestGate(store, config, clock)
    adapter = MediaCrawlerAdapter(config, store, clock)
    session = SessionManager(adapter, gate, store, config, clock, notify)
    engine = Engine(config, store, session, clock)
    initial_complete_ids = {row[0] for row in store.db.execute("SELECT note_id FROM notes WHERE state='complete'")}
    reason = "本批正常结束"
    saved_pause = None
    store.start_run(clock.now(), command)
    print("本批开始（配额模式见 quota_mode，today 字段为自然日统计）：" + json.dumps(quota_report(store, config, clock.now()), ensure_ascii=False))
    try:
        if store.get("synthetic_demo"):
            raise SetupError("模拟数据库不能用于实采，请使用独立的 data_dir。")
        engine.check_monthly_mode()
        if config.monthly_sampling is not None:
            engine.prepare_monthly()
        elif config.total_research_file is not None:
            ids = total_note_ids(config.total_research_file)
            store.load_external_note_ids(ids)
            print("已读取外部总表：%s；跳过其中 %d 个帖子 ID。" % (config.total_research_file, len(ids)))
        if scheduled and config.quota_mode == "rolling":
            raise StopRun("滚动配额模式仅支持手动开启批次；已有定时任务不会执行采集")
        if config.monthly_sampling is None:
            store.prepare_comment_backfill(clock.now(), config)
        ready_complete_ids = {row[0] for row in store.db.execute("SELECT note_id FROM notes WHERE state='complete'")}
        reopened = len(initial_complete_ids - ready_complete_ids)
        if reopened:
            print("原已完成的 %d 篇旧帖已转入评论补采；已有正文和评论保留，当前完整完成数会暂时下降。" % reopened)
        initial_complete_ids = ready_complete_ids
        if config.monthly_sampling is None:
            store.prepare_identity_backfill(clock.now())
        engine.preflight()
        if scheduled:
            scheduled_slot(clock.now(), config, store)
        if command == "login":
            await session.ensure_ready(manual=True)
            await engine.run(already_ready=True)
        else:
            await engine.run()
        reason = "pilot_complete_review_required" if config.stage == "pilot" else "target_reached"
    except StopRun as exc:
        reason = str(exc)
        if reason == "paused:protocol_error":
            saved_pause = saved_protocol_pause_description(store, config)
            if gate.run_requests == 0:
                saved_pause += "。本批在发送受控请求前停止"
        print("任务已保存：" + (saved_pause or stop_description(reason)))
    except RiskBlocked as exc:
        reason = "访问受限：" + str(exc)
        store.halt_for_risk(clock.now(), str(exc), clock.now() + exc.cooldown)
        notify(RISK_HALT_MESSAGE % str(exc))
    except NetworkFailure:
        reason = "网络或浏览器连接中断"
        store.set("network_until", max(store.get("network_until", 0), clock.now() + config.network_retry_seconds))
        print("网络或浏览器连接中断，已保存进度；不会因此重复触发登录。")
    except ProtocolError as exc:
        reason = protocol_error_description(exc.diagnostic)
        store.pause_protocol_error(clock.now(), exc.diagnostic)
        print("采集已暂停。" + reason)
        print("错误诊断：" + json.dumps(exc.diagnostic, ensure_ascii=False))
    except (KeyboardInterrupt, asyncio.CancelledError):
        reason = "user_interrupted"
        raise
    except BaseException as exc:
        reason = "unexpected_error:" + type(exc).__name__
        raise
    finally:
        store.finish_run(clock.now(), reason)
        try:
            await session.close()
        finally:
            final_complete_ids = {row[0] for row in store.db.execute("SELECT note_id FROM notes WHERE state='complete'")}
            if config.monthly_sampling is not None:
                from .monthly import progress_description, settled_count
                monthly_text = progress_description(store) or ""
                print("本批结束：受控请求 %d 次；本批完成新帖 %d 篇；本组已完成样本 %d 篇；%s原因：%s。" % (
                    gate.run_requests, len(final_complete_ids - initial_complete_ids),
                    settled_count(store), (monthly_text + " ") if monthly_text else "",
                    saved_pause or stop_description(reason)))
            else:
                print("本批结束：处理笔记 %d 篇；本批完成 %d 篇（含旧帖补采完成）；受控请求 %d 次；当前完整完成 %d 篇；原因：%s。" % (
                    len(gate.run_notes), len(final_complete_ids - initial_complete_ids), gate.run_requests,
                    len(final_complete_ids), saved_pause or stop_description(reason)))
            print("当前配额与异常状态：" + json.dumps(quota_report(store, config, clock.now()), ensure_ascii=False))
            if config.continuous_daily:
                print("持续运行模式会自动等待每日额度；本次已因上述原因结束。审核、登录或异常处理后需手动运行；额度释放不会解除暂停。")
            elif not config.auto_restart_batches:
                print("额度释放时间不代表可以解除暂停；下一批需手动运行，并继续遵守等待与冷却。")

    return reason


async def demo(config):
    from .demo import DemoAdapter, FakeClock
    directory = config.root / "demo_output" / datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    directory.mkdir(parents=True, mode=0o700)
    config = dataclasses.replace(config, root=directory, keywords=["模拟研究关键词"], stage="pilot",
                                 data_dir="data", export_dir="exports", continuous_daily=False, auto_restart_batches=False,
                                 total_research_path=None, monthly_sampling=None, active_hours=None,
                                 comment_pages_per_note=None, session_pacing=None)
    clock = FakeClock()
    with process_lock(config.state_dir):
        store = Store(config.state_dir, migration_locked=True)
        store.set("synthetic_demo", True)
        adapter = DemoAdapter(clock)
        gate = RequestGate(store, config, clock)
        session = SessionManager(adapter, gate, store, config, clock)
        try:
            await Engine(config, store, session, clock).run()
        except StopRun as exc:
            print("模拟任务结束：" + str(exc))
        finally:
            await session.close()
        result = export_data(store, config, clock.now(), demo=True)
        print(json.dumps(store.status(local_day(clock.now(), config.timezone)), ensure_ascii=False, indent=2))
        print("模拟数据导出：" + str(result))
        store.close()


def promote(path, config, store, reviewed):
    from .monthly import settled_count
    completed = max(store.complete_count(), settled_count(store)) if config.monthly_sampling is not None else store.complete_count()
    if completed < config.pilot_notes or reviewed < 10:
        raise SetupError("需要完成50篇试采，并填写实际人工核对篇数（至少10篇）。")
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(stage="formal", reviewed_notes=reviewed)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)
    store.event(Clock().now(), "pilot_review_recorded")
    print("已记录人工核对，切换为正式阶段；历史请求继续计入当前配额，不会清零。")


def main(argv=None):
    set_private_umask()
    parser = argparse.ArgumentParser(description="小红书低频研究采集：跨平台本地会话、全局配额、跨日续采")
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="执行一次低频采集")
    run.add_argument("--scheduled", action="store_true", help="由定时任务调用，跳过错过的时段")
    for name, help_text in [("login", "手动打开登录流程，成功后自动续采"), ("status", "查看任务与配额"),
                            ("export", "导出CSV、Excel和采样说明"), ("doctor", "检查环境，不访问小红书"),
                            ("demo", "执行隔离的离线模拟，不访问网络"),
                            ("halt", "账号收到违规预警时登记并停止采集（不访问小红书）"),
                            ("browser", "选择 Chrome、Edge 或 Chromium，保留采集进度")]:
        sub.add_parser(name, help=help_text)
    resume = sub.add_parser("resume", help="人工检查后解除暂停，不清除未结束的冷却")
    resume.add_argument("--acknowledge-risk", action="store_true",
                        help="确认已知晓平台风控/违规信号后解除风控停止（需输入确认短语）")
    schedule = sub.add_parser("schedule", help="生成本地定时配置（macOS launchd）")
    schedule.add_argument("--install", action="store_true", help="依赖就绪后加载到用户定时会话")
    sub.add_parser('classify', help='离线初筛商业推广线索')
    sub.add_parser('review-menu', help='商业推广人工复核菜单')
    review_out = sub.add_parser('review-export', help='导出推广复核 CSV')
    review_out.add_argument('--all', action='store_true')
    review_in = sub.add_parser('review-import', help='导入人工复核 CSV')
    review_in.add_argument('path', type=Path)
    promotion = sub.add_parser("promote", help="试采验收后手动切换正式阶段")
    promotion.add_argument("--reviewed-notes", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        config = Config.load(args.config)
        if args.command == "browser":
            return browser_menu(args.config)
        if args.command == "review-menu":
            return review_menu(args.config)
        if args.command == "doctor":
            return doctor(config)
        if args.command == "demo":
            asyncio.run(demo(config))
            return 0
        if args.command == "schedule":
            print(create_schedule(args.config, config, args.install))
            return 0
        if args.command in {"run", "login"}:
            problems = environment_issues(config.browser_channel, config.timezone) + live_dependencies() + verify_snapshot(Path(__file__).resolve().parents[1])
            if problems:
                raise SetupError(" ".join(problems))
        if args.command == "halt":
            store = Store(config.state_dir)
            try:
                store.halt_for_risk(Clock().now(), "manual_account_warning")
            finally:
                store.close()
            from .batches import wake_existing
            wake_existing(config.state_dir, "halt")
            print("已登记账号违规预警，采集已停止。正在运行的批次会在下一次请求前停下，不会再开始新批次。")
            print("请勿更换账号或网络继续运行。")
            return 0
        if args.command in {"status", "export"}:
            store = Store(config.state_dir)
            try:
                if args.command == "status":
                    print(json.dumps(quota_report(store, config, Clock().now()), ensure_ascii=False, indent=2))
                else:
                    print(export_data(store, config, Clock().now(), store.get("synthetic_demo", False)))
            finally:
                store.close()
            return 0
        from .batches import wake_existing, automatic_collect
        if args.command == "run" and not args.scheduled and wake_existing(config.state_dir):
            return 0
        with process_lock(config.state_dir):
            current = Config.load(args.config)
            if current.state_dir != config.state_dir:
                raise SetupError("配置目录已改变，请重新运行。")
            config = current
            store = Store(config.state_dir, migration_locked=True)
            try:
                if args.command == 'classify':
                    print(json.dumps(classify_all(store, Clock().now()), ensure_ascii=False))
                elif args.command == 'review-export':
                    print(review_export(store, config, Clock().now(), args.all))
                elif args.command == 'review-import':
                    print('已更新%d篇人工复核。' % review_import(store, args.path, Clock().now()))
                elif args.command == "resume":
                    if args.acknowledge_risk:
                        acknowledge_risk_resume(store, Clock().now())
                    else:
                        store.resume(Clock().now())
                    next_command = "login" if store.get("auth_waiting", False) else "run"
                    print(f"暂停已解除，使用 {next_command} 从已保存的进度继续。")
                elif args.command == "promote":
                    promote(args.config.resolve(), config, store, args.reviewed_notes)
                else:
                    with keep_awake(notify):
                        if config.auto_restart_batches and not getattr(args, "scheduled", False):
                            asyncio.run(automatic_collect(config, store, args.command, collect))
                        else:
                            asyncio.run(collect(config, store, args.command, getattr(args, "scheduled", False)))
            finally:
                store.close()
        return 0
    except StopRun as exc:
        print("任务未启动：" + stop_description(str(exc)))
        return 2 if args.command in {"classify", "review-export", "review-import", "review-menu"} else 0
    except ZoneInfoNotFoundError:
        print("缺少时区数据，请运行 python scripts/setup_live.py 安装 tzdata。", file=sys.stderr)
        return 2
    except OSError as exc:
        print("文件操作失败，请检查权限及目录占用：" + str(exc), file=sys.stderr)
        return 2
    except CollectorError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("已停止，已提交的数据和配额保留。", file=sys.stderr)
        return 130

