"""命令行入口。先跑通全流程，界面只是同一条流水线的另一种操作方式。

    python -m app.cli status
    python -m app.cli add-source D:\\照片 --disk hdd
    python -m app.cli set-target E:\\整理
    python -m app.cli full --dry-run
    python -m app.cli full --strong          # 默认用 Gemma 视觉分类
    python -m app.cli full --no-vision       # 不加载模型，全部进待确认
    python -m app.cli undo
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import logutil, vision
from .analysis import classify, dedupe, livepair, vidclass
from .config import Config
from .db import Database
from .executor import Executor
from .pipeline import Pipeline
from .planner import Planner
from .version import APP_NAME, APP_VERSION


def _open(args) -> tuple[Config, Database, Pipeline]:
    cfg = Config(Path(args.config)) if args.config else Config()
    db = Database(Path(args.db)) if args.db else Database()

    def progress(done: int, total: int, note: str) -> None:
        if args.quiet or done <= 0:
            return
        pct = (done - total) * 100 // done if done else 0
        print(f"\r  {note}: {pct:3d}%", end="", flush=True)

    def stage(name: str, state: str) -> None:
        if not args.quiet:
            print(f"[{state}] {name}", flush=True)

    return cfg, db, Pipeline(cfg, db, progress, lambda: False, stage)


def _print_stats(cfg: Config, db: Database) -> None:
    s = db.stats()
    print(f"{APP_NAME} {APP_VERSION}")
    print(f"  来源：{len(cfg.sources)} 个　目标：{cfg.target or '未设置'}")
    for src in cfg.sources:
        print(f"    - {src['path']}　({'固态' if src['disk'] == 'ssd' else '机械'})")
    print(f"  文件：{s['total']:,} 个（照片 {s['photos']:,}，视频 {s['videos']:,}，"
          f"读不出 {s['failed']:,}，已删重复 {s.get('deleted', 0):,}）")
    print(f"  重复组：{s['dup_groups']:,}　实况配对：{s['live_pairs']:,}")
    print(f"  照片分类：{classify.label_stats(db)}")
    print(f"  视频分类：{vidclass.label_stats(db)}")
    print(f"  已整理：{db.scalar('SELECT COUNT(*) FROM files WHERE placed=1') or 0:,} 个")
    print(f"  {vision.status_text(cfg)}")
    unfinished = Executor.unfinished(db)
    if unfinished:
        print("  有没做完的批次：")
        for u in unfinished:
            print(f"    - {u['text']}（继续：resume {u['id']}，回滚：rollback {u['id']}）")
    else:
        print("  没有未完成的批次")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="lp", description="照片整理 LP 命令行")
    p.add_argument("--config", help="指定配置文件（自测用）")
    p.add_argument("--db", help="指定数据库文件（自测用）")
    p.add_argument("--quiet", action="store_true", help="不打印进度")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status", help="看当前进度和统计")

    a = sub.add_parser("add-source", help="添加来源文件夹")
    a.add_argument("path")
    a.add_argument("--disk", choices=["hdd", "ssd"], default="hdd")

    a = sub.add_parser("remove-source", help="移除来源文件夹")
    a.add_argument("path")

    a = sub.add_parser("set-target", help="设置整理目标目录")
    a.add_argument("path")

    a = sub.add_parser("scan", help="只扫描")
    a = sub.add_parser("dedupe", help="只做去重分析")
    a = sub.add_parser("pair", help="只做实况配对")
    a.add_argument("--visual", action="store_true", help="比对画面，慢一些")
    a = sub.add_parser("classify", help="只做照片分类（Ollama 视觉模型）")
    a.add_argument("--no-vision", action="store_true",
                   help="不加载视觉模型，判不准的全部进待确认")
    a = sub.add_parser("videos", help="只做视频四分类（拍摄/录屏/短视频/其他）")
    a.add_argument("--no-vision", action="store_true",
                   help="只按规则分，不调用视觉模型")

    a = sub.add_parser("confirm-live", help="确认实况配对（默认只确认百分百确信）")
    a.add_argument("--strong", action="store_true", help="连证据充分档一起确认（推断结果）")

    a = sub.add_parser("plan", help="看搬动计划，不动文件")
    a.add_argument("--what", choices=["stage", "live", "labels", "videos"], default="live")
    a.add_argument("--pending", action="store_true", help="连未确认的候选一起列")

    for name, helptext in (("step-stage", "把重复副本搬进暂存"),
                           ("step-live", "把已确认的实况搬走"),
                           ("step-classify", "按分类搬走照片和视频")):
        sub.add_parser(name, help=helptext)

    a = sub.add_parser("full", help="从扫描到搬完，一条龙")
    a.add_argument("--dry-run", action="store_true", help="只分析不动文件")
    a.add_argument("--strong", action="store_true", help="连证据充分档也批量确认")
    a.add_argument("--no-vision", action="store_true",
                   help="不加载视觉模型，判不准的全部进待确认")
    a.add_argument("--visual", action="store_true", help="实况配对时比对画面")

    sub.add_parser("undo", help="撤回最近一批")
    a = sub.add_parser("resume", help="继续没做完的批次")
    a.add_argument("batch_id", type=int)
    a = sub.add_parser("rollback", help="回滚整个批次")
    a.add_argument("batch_id", type=int)
    a = sub.add_parser("report", help="导出某批次的报告")
    a.add_argument("batch_id", type=int)
    a = sub.add_parser("preview-names", help="看改名模板效果")

    a = sub.add_parser("engines", help="列出可用的识别引擎")
    a = sub.add_parser("set-engine", help="切换识别引擎")
    a.add_argument("name")

    args = p.parse_args(argv)
    logutil.install_excepthook()
    cfg, db, pipe = _open(args)

    try:
        if args.cmd == "status":
            _print_stats(cfg, db)

        elif args.cmd == "add-source":
            ok = cfg.add_source(args.path, args.disk)
            print("已添加" if ok else "这个来源已经在列表里了")

        elif args.cmd == "remove-source":
            cfg.remove_source(args.path)
            print("已移除")

        elif args.cmd == "set-target":
            cfg.set_target(args.path)
            print(f"目标设为 {cfg.target}")

        elif args.cmd == "scan":
            print(pipe.scan().text)

        elif args.cmd == "dedupe":
            print(pipe.dedupe().text)
            n, size = dedupe.redundant_total(db)
            print(f"  多出 {n:,} 份，占 {size / 1024 ** 2:.1f} MB")

        elif args.cmd == "pair":
            print(pipe.pair(visual=args.visual).text)
            for tier, n in livepair.counts_by_tier(db).items():
                print(f"  {livepair.TIER_NAMES.get(tier, tier)}：{n:,} 组")

        elif args.cmd == "classify":
            print(pipe.classify(use_vision=not args.no_vision).text)
            print(f"  {classify.label_stats(db)}")
            groups = classify.cluster_unconfirmed(db, min_group=2)
            for g in groups[:5]:
                print(f"  待确认分组：{g['description']}　建议 {g['suggestion']}")

        elif args.cmd == "videos":
            r = pipe.videos(use_vision=not args.no_vision)
            print(r.text)
            print(f"  {vidclass.label_stats(db)}")

        elif args.cmd == "confirm-live":
            tiers = [livepair.TIER_CERTAIN, livepair.TIER_SINGLE]
            if args.strong:
                tiers.append(livepair.TIER_STRONG)
            q = ",".join("?" for _ in tiers)
            ids = [r["id"] for r in db.q(
                f"SELECT id FROM live_pairs WHERE tier IN ({q}) AND decision='pending'",
                tuple(tiers),
            )]
            n = pipe.confirm_live(ids)
            print(f"确认了 {n:,} 组" + ("（含推断结果，建议先抽看几组）" if args.strong else ""))

        elif args.cmd == "plan":
            planner = Planner(db, cfg)
            plan = {
                "stage": planner.plan_stage,
                "live": lambda: planner.plan_live(confirmed_only=not args.pending),
                "labels": planner.plan_labels,
                "videos": planner.plan_videos,
            }[args.what]()
            print(plan.summary())
            for it in plan.items[:20]:
                print(f"  {Path(it.src).name}  →  {it.dst}")
            if len(plan.items) > 20:
                print(f"  …… 还有 {len(plan.items) - 20:,} 个")
            problems = planner.precheck(plan)
            print("前置检查：" + ("通过" if not problems else "；".join(problems)))

        elif args.cmd == "step-stage":
            r = pipe.step_stage()
            print(r.text + (f"　批次 {r.batch_id}" if r.batch_id else ""))

        elif args.cmd == "step-live":
            r = pipe.step_live(auto_confirm=True)
            print(r.text + (f"　批次 {r.batch_id}" if r.batch_id else ""))

        elif args.cmd == "step-classify":
            r = pipe.step_classify()
            print(r.text + (f"　批次 {r.batch_id}" if r.batch_id else ""))

        elif args.cmd == "full":
            result = pipe.full(include_strong=args.strong,
                               use_vision=not args.no_vision,
                               dry_run=args.dry_run,
                               visual=bool(getattr(args, "visual", True)))
            print("\n—— 各阶段结果 ——")
            for s in result.stages:
                flag = "OK" if s.ok else "注意"
                extra = f"　批次 {s.batch_id}" if s.batch_id else ""
                print(f"  [{flag}] {s.name}：{s.text}{extra}")
            print("\n" + _brief(db))

        elif args.cmd == "undo":
            ex = Executor(db, cfg)
            print(ex.undo().summary())

        elif args.cmd == "resume":
            ex = Executor(db, cfg)
            print(ex.resume(args.batch_id).summary())

        elif args.cmd == "rollback":
            ex = Executor(db, cfg)
            print(ex.rollback_batch(args.batch_id).summary())

        elif args.cmd == "report":
            path = Executor(db, cfg).write_report(args.batch_id)
            print(f"报告已写到 {path}")

        elif args.cmd == "preview-names":
            for name in pipe.preview_names(10):
                print("  " + name)

        elif args.cmd == "engines":
            for info in vision.discover():
                print(f"  {info.name:<16} {info.display:<28} {info.note}")
            print("  CUDA 可用：" + ("是" if vision.cuda_available() else "否，将用 CPU"))

        elif args.cmd == "set-engine":
            cfg.set("vision_engine", args.name)
            print(f"已切换到 {args.name}　{vision.status_text(cfg)}")

        return 0
    finally:
        db.close()


def _brief(db: Database) -> str:
    s = db.stats()
    placed = db.scalar("SELECT COUNT(*) FROM files WHERE placed=1") or 0
    return (f"合计：文件 {s['total']:,}，已整理 {placed:,}，"
            f"重复组 {s['dup_groups']:,}，实况配对 {s['live_pairs']:,}")


if __name__ == "__main__":
    sys.exit(main())
