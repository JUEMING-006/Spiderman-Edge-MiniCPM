"""Run from the checkout root. Capture and upload each require explicit flags."""
import argparse
from contextlib import nullcontext
import sqlite3
import json
import sys
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from .app.controller import Controller, now_ms
from .mocks.device import MockDevice
from .mocks.fixtures import DemoPolicy, FixtureAgent
from .protocol import message, validate


def read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def output(value: dict) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def main() -> int:
    parser = argparse.ArgumentParser(description="Spiderman-Edge inspection tools")
    subs = parser.add_subparsers(dest="mode", required=True)
    for name in ("validate", "observe", "device"):
        sub = subs.add_parser(name)
        sub.add_argument("file", type=Path)
        if name == "device":
            sub.add_argument("--device-id", default="desk-1")
            sub.add_argument("--now-ms", type=int, help="Override mock clock for replay")
    command = subs.add_parser("command", help="Generate a mock device command")
    command.add_argument("--device-id", default="desk-1")
    demo = subs.add_parser("demo", help="Run the in-memory protocol demo")
    demo.add_argument("--database",type=Path)
    demo.add_argument("--task", type=Path, default=Path("examples/task.json"))
    lamp = subs.add_parser("lamp-replay", help="Replay a synthetic lamp inspection and human recheck")
    lamp.add_argument("--database", type=Path, help="Optionally save the synthetic workflow to SQLite")
    host = subs.add_parser("lamp-check", allow_abbrev=False, help="Check local settings, offline by default")
    host.add_argument("--config", type=Path, default=Path(".spiderman/lamp.local.json"))
    host.add_argument("--allow-capture", action="store_true", help="Take a new photo and save locally unless uploading")
    host.add_argument("--allow-map", action="store_true", help="Upload this capture to MAP for billable inference")
    host.add_argument("--label", choices=("on", "off", "occluded"), help="Independent ground truth")
    host.add_argument("--phase", choices=("sample", "before", "after"), default="sample")
    host.add_argument("--round-id", help="Group before/after measurements")
    report = subs.add_parser("lamp-report", help="Summarize saved checks without network access")
    report.add_argument("folder", type=Path, nargs="?", default=Path(".spiderman/lamp"))
    subs.add_parser("lamp-rehearsal", help="Run nine synthetic samples and three comparisons in a temporary folder")
    audit = subs.add_parser("acceptance", help="Run offline trials and print a Markdown acceptance report")
    audit.add_argument("--reports", type=Path, help="Optionally summarize a local lamp measurement folder")
    audit.add_argument("--database", type=Path, help="Optionally summarize a local Feishu workflow database")
    audit.add_argument("--output", type=Path, help="Write a new Markdown file without replacing an existing report")
    chat = subs.add_parser("feishu-replay", help="Process one synthetic private message offline")
    chat.add_argument("command", choices=("拍照", "检查", "状态", "接手", "处理完成", "复查"))
    chat.add_argument("--database", type=Path, default=Path(".spiderman/feishu-replay.sqlite"))
    chat.add_argument("--case-id", default="lamp", help="Synthetic case suffix")
    chat.add_argument("--at-ms", required=True, type=int, help="Synthetic event time and message identity")
    chat.add_argument("--lamp", choices=("on", "off", "occluded"), help="Fixture response for 检查 or 复查")
    chat.add_argument("--platform", choices=("accepted", "failed", "unknown"), default="accepted")
    bot = subs.add_parser("feishu-bot", allow_abbrev=False, help="Validate local settings without connecting")
    bot.add_argument("--config", type=Path, default=Path(".spiderman/feishu.local.json"))
    bot.add_argument("--host-config", type=Path, default=Path(".spiderman/lamp.local.json"))
    bot.add_argument("--serve", action="store_true", help="Connect to Feishu and send authorized private replies")
    bot.add_argument("--allow-capture", action="store_true", help="Permit new shots on request")
    bot.add_argument("--allow-map", action="store_true", help="Enable checks using billable MAP image uploads")
    bot.add_argument("--allow-photo", action="store_true", help="Enable sending new images in the configured chat")
    receipts = subs.add_parser("feishu-receipts", allow_abbrev=False, help="Inspect local reply records")
    receipts.add_argument("case_id")
    confirm = subs.add_parser("feishu-received", allow_abbrev=False, help="Manually record a verified phone receipt")
    confirm.add_argument("reply_id")
    confirm.add_argument("--received-at-ms", type=int, required=True, help="Observed phone receipt time, Unix ms")
    for sub in (bot, receipts, confirm):
        sub.add_argument("--database", type=Path, default=Path(".spiderman/feishu.sqlite"))
    decide = subs.add_parser("decide", help="Replay local decision inputs without models or hardware")
    decide.add_argument("file", type=Path)
    decide.add_argument("--database",type=Path)
    decide.add_argument("--simulate", action="store_true", help="Execute only on in-memory devices")
    runs=subs.add_parser("runs",help="Inspect persisted tasks without executing or recovering them")
    runs.add_argument("--database",required=True,type=Path)
    flow=subs.add_parser('workflow-replay',help='Replay a persistent human verification workflow offline')
    flow.add_argument('file',type=Path)
    flow.add_argument('--database',required=True,type=Path)
    show=subs.add_parser('workflow-show',help='Read saved workflow state without progressing it')
    show.add_argument('case_id')
    show.add_argument('--database',required=True,type=Path)
    checklist=subs.add_parser('checklist',help='Evaluate local multi-item observations without device execution')
    checklist.add_argument('--scene',required=True,type=Path)
    checklist.add_argument('--deployment',required=True,type=Path)
    checklist.add_argument('--input',required=True,type=Path)
    checklist.add_argument('--now-ms',type=int)
    quick = subs.add_parser("quick", help="Open the local checklist or process one observation file")
    quick.add_argument("--input", type=Path, help="Evaluate a desktop batch without the GUI")
    quick.add_argument("--output-dir", type=Path, default=Path(".spiderman/checks"))

    args = parser.parse_args()
    if args.mode == "acceptance":
        from .app.acceptance import acceptance_report
        report, passed = acceptance_report(reports=args.reports, database=args.database)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf-8") as stream:
                stream.write(report)
        else:
            print(report, end="")
        return 0 if passed else 1
    elif args.mode == "feishu-bot":
        from asyncio import Runner
        from .app.feishu_service import run_service
        # The optional SDK binds to the current event loop at import time.
        with Runner() if args.serve else nullcontext():
            output(run_service(args.host_config, args.config, args.database, serve=args.serve,
                               allow_capture=args.allow_capture, allow_map=args.allow_map,
                               allow_photo=args.allow_photo))
    elif args.mode == "feishu-receipts":
        from .app.lamp_receipts import list_replies
        output({"replies": list_replies(args.database, args.case_id)})
    elif args.mode == "feishu-received":
        from .app.lamp_receipts import confirm_received
        output(confirm_received(args.database, args.reply_id, received_at_ms=args.received_at_ms))
    elif args.mode == "feishu-replay":
        from .mocks.feishu_replay import replay_message
        output(replay_message(args.database, args.command, case_id=args.case_id, at_ms=args.at_ms,
                              lamp=args.lamp, platform=args.platform))
    elif args.mode == "lamp-check":
        from .app.lamp_host import run_check
        output(run_check(args.config, allow_capture=args.allow_capture, allow_map=args.allow_map,
                         label=args.label, phase=args.phase, round_id=args.round_id))
    elif args.mode == "lamp-report":
        from .app.lamp_report import summarize
        output(summarize(args.folder))
    elif args.mode == "lamp-rehearsal":
        from .mocks.lamp_replay import rehearse
        output(rehearse())
    elif args.mode == "lamp-replay":
        from .mocks.lamp_replay import replay_lamp
        output(replay_lamp(args.database or ":memory:"))
    elif args.mode == "quick":
        from .app.quick import QuickCheck, summary
        checks = QuickCheck(args.output_dir)
        if args.input:
            print(summary(checks.load(args.input)))
        else:
            from .app.quick_window import launch
            launch(checks)
    elif args.mode == 'checklist':
        from .app.checklist import evaluate
        output(evaluate(read(args.scene),read(args.deployment),read(args.input),
                        now_ms=now_ms() if args.now_ms is None else args.now_ms))
    elif args.mode in ('workflow-replay','workflow-show'):
        from .app.workflow import SqliteWorkflowStore
        from .app.workflow_replay import replay_workflow
        with SqliteWorkflowStore(args.database,readonly=args.mode=='workflow-show') as store:
            output(store.get(args.case_id) if args.mode=='workflow-show' else replay_workflow(read(args.file),store))
    elif args.mode == "runs":
        from .app.run_store import SqliteRunStore
        with SqliteRunStore(args.database,readonly=True) as store:
            output({'runs':[asdict(run) for run in store.load()]})
    elif args.mode == "decide":
        from .decision.replay import replay
        from .app.run_store import SqliteRunStore
        if args.database and not args.simulate:
            parser.error('--database requires --simulate for decision replay')
        with (SqliteRunStore(args.database) if args.database else nullcontext(None)) as store:
            output(replay(read(args.file), simulate=args.simulate, store=store))
    elif args.mode == "validate":
        output(validate(read(args.file)))
    elif args.mode == "observe":
        output(validate(FixtureAgent().observe(validate(read(args.file), "task")), "observation"))
    elif args.mode == "command":
        output(message("command", task_id="bench", device_id=args.device_id,
                       assignment_id=uuid4().hex, command_id=uuid4().hex,
                       action="indicator.on", expires_at_ms=now_ms() + 30_000))
    elif args.mode == "device":
        clock = now_ms if args.now_ms is None else lambda: args.now_ms
        device = MockDevice(args.device_id, ["indicator.on", "indicator.off", "indicator.read"], clock=clock)
        receipt = device.submit(read(args.file))
        output(receipt)
        return 0 if receipt["status"] == "succeeded" else 1
    else:
        from .app.run_store import SqliteRunStore
        with (SqliteRunStore(args.database) if args.database else nullcontext(None)) as store:
            controller = Controller([MockDevice("desk-1", ["indicator.on", "indicator.off"])],store=store)
            run = controller.start(read(args.task), FixtureAgent(), DemoPolicy())
        output(asdict(run))
        return 0 if run.state == "succeeded" else 1
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    try:
        sys.exit(main())
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)
