"""Command line: init, check, scan, run, serve."""

from __future__ import annotations

import argparse
import re
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import List, Optional

from .config import REPO_ROOT, Config, ConfigError, load_config
from .engine import Engine, WorkerLock
from .profile import ProfileError, load_profile
from .server import make_server
from .telegram import TelegramBot


def cmd_init(workspace: Path, profile: str) -> int:
    root = REPO_ROOT / "profiles" / profile
    loaded = load_profile(root)
    workspace.mkdir(parents=True, exist_ok=True)
    for name, target in (("config.example.yaml", "config.yaml"), (".env.example", ".env")):
        dest = workspace / target
        if dest.exists():
            print(f"[ATLANDI] {dest} zaten var")
            continue
        text = (REPO_ROOT / name).read_text(encoding="utf-8")
        dest.write_text(re.sub(r'(?m)^profile: "[^"]*"', f'profile: "{profile}"', text), encoding="utf-8")
        print(f"[TAMAM] {dest}")
    for jt in loaded.job_types:
        (workspace / jt.watch).mkdir(parents=True, exist_ok=True)
        print(f"[TAMAM] {jt.title}: materyali buraya koy → {workspace / jt.watch}")
    print(f'\nSonraki adım: python ake.py --config "{workspace / "config.yaml"}" check')
    return 0


def cmd_check(cfg: Config) -> int:
    print(f"Profil: {cfg.profile.title}\nÇalışma alanı: {cfg.workspace}")
    problems = 0
    providers = cfg.data["models"]["providers"]
    for jt in cfg.profile.job_types:
        print(f"\n{jt.title}  [{jt.watch} → {jt.output}]")
        for number, stage in enumerate(jt.stages, 1):
            notes = [f"{t} kurulu değil" for t in stage.requires if not shutil.which(t)]
            if stage.type == "agent":
                chain = cfg.chain(stage.model)
                usable = []
                for spec in chain:
                    provider = spec.partition(":")[0]
                    command = [provider] if provider in ("claude", "agy") else \
                        (providers.get(provider) or {}).get("command") or []
                    if command and shutil.which(str(command[0])):
                        usable.append(spec)
                if not usable:
                    notes.append(f"{stage.model} zincirindeki hiçbir model aracı kurulu değil")
            elif stage.type == "command" and "{" not in stage.command[0] and not shutil.which(stage.command[0]):
                notes.append(f"{stage.command[0]} kurulu değil")
            problems += len(set(notes))
            approval = " + onay" if stage.approval else ""
            print(f"  {number}. {stage.title} ({stage.type}{approval})" + "".join(f"\n     ! {n}" for n in set(notes)))
    print(f"\n{problems} eksik var" if problems else "\nHer şey hazır")
    return 1 if problems else 0


def cmd_run(cfg: Config) -> int:
    engine = Engine(cfg)
    lock = WorkerLock(cfg.state_dir / "worker.lock")
    if not lock.acquire():
        print("Bu çalışma alanında başka bir motor çalışıyor", file=sys.stderr)
        return 1
    try:
        engine.store.recover()
        print(f"{len(engine.scan())} yeni iş, {engine.run_ready()} iş yürütüldü")
        for job in engine.store.jobs(limit=20):
            print(f"  #{job['id']} {job['status']:<10} {job['title']}" + (f"  {job['error']}" if job["error"] else ""))
        return 0
    finally:
        lock.release()


def cmd_serve(cfg: Config) -> int:
    engine = Engine(cfg)
    lock = WorkerLock(cfg.state_dir / "worker.lock")
    if not lock.acquire():
        print("Bu çalışma alanında başka bir motor çalışıyor", file=sys.stderr)
        return 1
    stop = threading.Event()
    recovered = engine.store.recover()
    if recovered:
        engine.store.log(f"Yarım kalan {recovered} iş kuyruğa geri alındı")
    server = make_server(engine, str(cfg.data["panel"]["host"]), int(cfg.data["panel"]["port"]))

    def scan_loop() -> None:
        while not stop.is_set():
            try:
                engine.scan()
            except Exception as exc:  # e.g. a cloud drive that is briefly offline
                engine.store.log(f"Tarama hatası: {type(exc).__name__}: {exc}", level="error")
            stop.wait(float(cfg.data["scan_interval_sec"]))

    threads = [threading.Thread(target=scan_loop, daemon=True),
               threading.Thread(target=server.serve_forever, daemon=True)]
    if cfg.data["telegram"]["enabled"]:
        threads.append(threading.Thread(target=TelegramBot(engine).run, args=(stop,), daemon=True))
    for thread in threads:
        thread.start()
    print(f"Panel: http://{server.server_address[0]}:{server.server_address[1]}   (durdurmak için Ctrl+C)", flush=True)
    try:
        while True:
            engine.run_ready(stop)
            time.sleep(1)
    except KeyboardInterrupt:
        print("Durduruluyor")
    finally:
        stop.set()
        server.shutdown()
        lock.release()
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(prog="ake", description="Profille çalışan otomasyon motoru")
    parser.add_argument("--config", default="workspace/config.yaml", help="çalışma alanındaki config.yaml")
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="yeni çalışma alanı kur")
    init.add_argument("--workspace", default="workspace")
    init.add_argument("--profile", default="example-video")
    sub.add_parser("check", help="ayarları, profili ve gerekli araçları denetle")
    sub.add_parser("run", help="bir kez tara, hazır işleri yürüt ve çık")
    sub.add_parser("serve", help="sürekli çalış: izleyici + işler + panel + Telegram")
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            return cmd_init(Path(args.workspace).resolve(), args.profile)
        cfg = load_config(Path(args.config))
        return {"check": cmd_check, "run": cmd_run, "serve": cmd_serve}[args.command](cfg)
    except (ConfigError, ProfileError) as exc:
        print(f"HATA: {exc}", file=sys.stderr)
        return 2
