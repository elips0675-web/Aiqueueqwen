#!/usr/bin/env python3
"""Тонкая CLI-обёртка над функциями ui.py для раундов Google <-> OpenCode.

Примеры:
  python round.py --root D:\\ai-queue step --project "Ai queue" --round 2 --base 2 --text-file answer.txt --run
  python round.py chat --project "Ai queue" --round 1 --base 1 --copy prompt
  python round.py chat --project "Ai queue" --round 1 --base 1 --model deepseek --text-file analysis.txt
  python round.py --root D:\\ai-queue auto --project "Ai queue" --round 1 --base 1 --max-rounds 1
  python round.py --root D:\\ai-queue dialog --question "как связать opencode и Режим ИИ Google"
  python round.py --root D:\\ai-queue sync --json
"""
from pathlib import Path
import argparse
import base64
import json
import os
import subprocess
import sys
import time

ROOT_ARG = None
# P4.006: потолок ожидания фоновой задачи в _wait_job (секунды); переопределяется
# флагом step --timeout. Без него зависшая задача вешала CLI навсегда.
JOB_WAIT_TIMEOUT = 1800


def _extract_root(argv):
    global ROOT_ARG
    if "--root" in argv:
        i = argv.index("--root")
        if i + 1 >= len(argv):
            raise SystemExit("--root требует путь")
        ROOT_ARG = argv[i + 1]
        argv = argv[:i] + argv[i + 2:]
    return argv


def _clipboard_env():
    """Окружение для powershell.exe (Windows PowerShell 5.1).

    Из окружения pwsh в PSModulePath попадают каталоги модулей PowerShell 7,
    и Set-Clipboard/Get-Clipboard (Microsoft.PowerShell.Utility) не находятся.
    """
    env = os.environ.copy()
    keep = []
    for p in env.get("PSModulePath", "").split(os.pathsep):
        if not p:
            continue
        low = p.lower()
        if low.endswith("\\documents\\powershell\\modules"):
            continue
        if low.endswith("\\program files\\powershell\\modules"):
            continue
        if "windowsapps\\microsoft.powershell" in low:
            continue
        keep.append(p)
    keep += [
        str(Path.home() / "Documents" / "WindowsPowerShell" / "Modules"),
        os.path.expandvars(r"%ProgramFiles%\WindowsPowerShell\Modules"),
        os.path.expandvars(r"%SystemRoot%\system32\WindowsPowerShell\v1.0\Modules"),
    ]
    seen, unique = set(), []
    for p in keep:
        if p.lower() not in seen:
            seen.add(p.lower())
            unique.append(p)
    env["PSModulePath"] = os.pathsep.join(unique)
    return env


def _clipboard_ps(script: str) -> bytes:
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Sta", "-ExecutionPolicy", "Bypass",
             "-EncodedCommand", encoded],
            capture_output=True, timeout=30, env=_clipboard_env(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"Буфер обмена недоступен: {exc}") from exc
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Буфер обмена: код {proc.returncode}: {err}")
    return proc.stdout


def clipboard_set(text: str):
    payload = base64.b64encode(str(text).encode("utf-8")).decode("ascii")
    script = (
        "$t=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('" + payload + "')); "
        "Set-Clipboard -Value $t"
    )
    _clipboard_ps(script)


def clipboard_get() -> str:
    script = (
        "$t = Get-Clipboard -Raw; if ($null -eq $t) { $t = '' }; "
        "[Console]::Out.Write([Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($t)))"
    )
    raw = _clipboard_ps(script).decode("ascii", errors="strict").strip()
    text = base64.b64decode(raw).decode("utf-8")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _read_text_source(path: str, from_clipboard: bool = False) -> str:
    # P4.006: источник текста — файл/stdin (--text-file) или буфер обмена
    # (--from-clipboard, clipboard_get()).
    if from_clipboard:
        text = clipboard_get()
    elif not path:
        raise ValueError("Укажите --text-file или --from-clipboard")
    elif path == "-":
        text = sys.stdin.buffer.read().decode("utf-8-sig")
    else:
        text = Path(path).read_bytes().decode("utf-8-sig")
    if not text.strip():
        raise ValueError("Пустой текст")
    return text


def _wait_job(ui, timeout=None):
    """Ждать завершения фоновой задачи, но не дольше timeout секунд (P4.006).

    По умолчанию лимит JOB_WAIT_TIMEOUT (1800 с). При превышении бросает
    RuntimeError — CLI завершается кодом 1 с сообщением, а не висит вечно.
    """
    limit = JOB_WAIT_TIMEOUT if timeout is None else float(timeout)
    deadline = time.monotonic() + max(0.0, limit)
    while True:
        with ui.JOB_LOCK:
            job = dict(ui.CURRENT_JOB)
        if not job.get("running"):
            return job
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Задача не завершилась за {limit:g} с")
        time.sleep(0.2)


def _print_chat(res: dict, saved_analysis: dict = None):
    print(f"Проект: {res.get('project', '')}")
    print(f"Дата: {res.get('dateKey', '')}")
    print(f"Раунд: {res.get('round', '')}")
    print(f"Файл: {res.get('base', '')}")
    print(f"Статус: {res.get('status', '')}")
    print(f"Вердикт: {res.get('verdict_short', '')}")
    print(f"Вердикт opencode: {res.get('verdict_path', '')}")
    print(f"Промт Google: {res.get('google_prompt_path', '')}")
    if res.get("log_path"):
        print(f"Лог: {res.get('log_path')}")
    if saved_analysis:
        print(f"Анализ сохранён: {saved_analysis.get('path', '')}")


def cmd_step(args, ui):
    text = _read_text_source(args.text_file, args.from_clipboard)
    code, result = ui.save_round_prompt(
        args.project, args.date_key, args.round, args.base, text, run=bool(args.run)
    )
    if code not in (200, 202):
        print(result.get("message") or f"HTTP {code}")
        return 1
    print(result.get("message") or f"HTTP {code}")
    if not args.run:
        if result.get("path"):
            print(f"Сохранено: {result['path']}")
        return 0
    job = _wait_job(ui, args.timeout)
    output = job.get("output") or ""
    res = job.get("result")
    if res is None:
        try:
            base = result.get("base") or args.base or str(args.round)
            res = ui.round_result(args.project, result.get("dateKey") or args.date_key,
                                  result.get("round") or args.round, base)
        except (OSError, ValueError, TypeError):
            res = None
    if output:
        print(output)
    if res:
        _print_chat(res)
    if args.copy:
        value = (res or {}).get("google_prompt" if args.copy == "prompt" else "verdict") or ""
        if not value:
            print(f"Нет текста для буфера обмена: {args.copy}")
            return 1
        clipboard_set(value)
        print(f"Скопировано в буфер обмена: {args.copy}")
    return 0 if "exit=0" in output else 1


def cmd_auto(args, ui):
    code, result = ui.start_round_auto(
        args.project, args.date_key, args.round,
        args.base or args.round, args.max_rounds,
    )
    if code not in (200, 202):
        print(result.get("message") or f"HTTP {code}")
        return 1
    print(result.get("message") or f"HTTP {code}")
    job = _wait_job(ui, args.timeout)
    output = job.get("output") or ""
    res = job.get("result")
    if res is None:
        try:
            res = ui.round_result(
                args.project, result.get("dateKey") or args.date_key,
                result.get("round") or args.round,
                result.get("base") or args.base or str(args.round),
            )
        except (OSError, ValueError, TypeError):
            res = None
    if args.json:
        print(json.dumps({
            "job": job,
            "round": res,
            "auto": (res or {}).get("auto"),
        }, ensure_ascii=False, indent=2))
    else:
        if output:
            print(output)
        if res:
            _print_chat(res)
            auto = res.get("auto") or {}
            if auto:
                print(f"Авто: {'готово' if auto.get('ok') else 'ошибка'} — "
                      f"{auto.get('stopReason', '')}")
    return 0 if bool(((res or {}).get("auto") or {}).get("ok")) else 1


def cmd_chat(args, ui):
    n = ui.parse_round_no(args.round)
    base = ui.sanitize_base(args.base, n)
    if not base:
        raise ValueError("Укажите имя файла раунда")
    res = ui.round_result(args.project, args.date_key, n, base)
    saved = None
    if args.from_clipboard and not args.model:
        raise ValueError("--from-clipboard в chat используется вместе с --model")
    if args.model:
        text = _read_text_source(args.text_file, args.from_clipboard)
        code, info = ui.save_round_analysis(
            args.project, res.get("dateKey") or args.date_key, n, base, args.model, text
        )
        if code != 200:
            print(info.get("message") or f"HTTP {code}")
            return 1
        saved = info
    if args.copy:
        value = res.get("google_prompt" if args.copy == "prompt" else "verdict") or ""
        if not value:
            print(f"Нет текста для буфера обмена: {args.copy}")
            return 1
        clipboard_set(value)
    if args.json:
        print(json.dumps({"round": res, "analysis": saved, "copied": args.copy or ""},
                         ensure_ascii=False, indent=2))
    else:
        _print_chat(res, saved)
        if args.copy:
            print(f"Скопировано в буфер обмена: {args.copy}")
    return 0


def _print_dialog(state: dict):
    print(f"Тема: {state.get('question', '')}")
    print(f"Порядок: {' -> '.join(state.get('labels') or [])}")
    print(f"Ходов: {state.get('turn')} из {state.get('max_turns')}")
    for h in state.get("history") or []:
        print()
        print(f"--- Ход {h.get('n')}: {h.get('label')} ({h.get('model')}) ---")
        if h.get("ok"):
            print(h.get("text"))
            if h.get("status_missing"):
                print("[нет маркера ===STATUS===]")
        elif h.get("skipped"):
            print(f"ПРОПУЩЕНО: {h.get('error')}")
        else:
            print(f"ОШИБКА: {h.get('error')}")
    print()
    print(f"Стоп: {state.get('stop_reason', '')}")


def _parse_dialog_models(raw):
    """P4.021: 'google=model,deepseek=model' -> {участник: модель}."""
    if not raw:
        return None
    models = {}
    for part in str(raw).split(","):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise ValueError(f"models: ожидается участник=модель, получено {part!r}")
        who, model = part.split("=", 1)
        who, model = who.strip().lower(), model.strip()
        if not who or not model:
            raise ValueError(f"models: пустой участник или модель в {part!r}")
        models[who] = model
    return models or None


def cmd_dialog(args, ui):
    order = None
    if args.order:
        order = [x.strip() for x in args.order.split(",") if x.strip()]
    models = _parse_dialog_models(getattr(args, "models", None))
    code, result = ui.start_dialog(
        args.question, args.max_turns, order, models,
        bool(getattr(args, "include_context", False)),
    )
    if code not in (200, 202):
        print(result.get("message") or f"HTTP {code}")
        return 1
    print(result.get("message") or f"HTTP {code}")
    deadline = time.time() + max(1, int(args.timeout))
    while True:
        state = ui.dialog_state()
        if not state["running"]:
            break
        if time.time() > deadline:
            ui.stop_dialog()
            print(f"Превышен лимит ожидания {args.timeout} с — диалог остановлен.")
            break
        time.sleep(0.5)
    state = ui.dialog_state()
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        _print_dialog(state)
    return 0


def cmd_sync(args, ui):
    """P3.012: подхватить консольный прогон feed.ps1 в архив Анализ\\.

    sync_archive_from_queue() берёт SAVE_LOCK и раскладывает вердикты/промты/
    логи как плоской схемы (Вход\\<name>), так и записей queue-map.json
    (Вердикт opencode\\<N>\\) — ровно то же, что делает кнопка «Обновить».
    """
    ui.sync_archive_from_queue()
    payload = ui.archive_payload(light=True) or {}
    summary = {
        "synced": True,
        "root": str(ui.ROOT),
        "projects": len(payload.get("projects") or []),
        "rows": len(payload.get("rows") or []),
    }
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    else:
        print(
            f"Синхронизировано: {summary['root']} "
            f"(проектов: {summary['projects']}, строк архива: {summary['rows']})"
        )
    return 0


def build_parser():
    parser = argparse.ArgumentParser(description="CLI раундов Google <-> OpenCode (через ui.py)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add_common(p):
        p.add_argument("--project", required=True)
        p.add_argument("--round", required=True)
        p.add_argument("--base", default=None)
        p.add_argument("--date-key", dest="date_key", default=None)

    step = sub.add_parser("step", help="сохранить ответ Google и при --run запустить OpenCode")
    add_common(step)
    step_src = step.add_mutually_exclusive_group(required=True)
    step_src.add_argument("--text-file", dest="text_file", default=None, help="файл или - (stdin)")
    step_src.add_argument("--from-clipboard", dest="from_clipboard", action="store_true",
                          help="взять текст из буфера обмена")
    step.add_argument("--timeout", type=float, default=JOB_WAIT_TIMEOUT,
                      help=f"сколько ждать завершения задачи, с (по умолчанию {JOB_WAIT_TIMEOUT})")
    step.add_argument("--run", action="store_true")
    step.add_argument("--copy", choices=("prompt", "verdict"), default=None)
    step.set_defaults(func=cmd_step)

    chat = sub.add_parser("chat", help="показать итог раунда, сохранить анализ модели, скопировать в буфер")
    add_common(chat)
    chat.add_argument("--copy", choices=("prompt", "verdict"), default=None)
    chat.add_argument("--model", default=None, help="deepseek|qwen|kimi|claude")
    chat_src = chat.add_mutually_exclusive_group()
    chat_src.add_argument("--text-file", dest="text_file", default=None, help="текст анализа модели")
    chat_src.add_argument("--from-clipboard", dest="from_clipboard", action="store_true",
                          help="взять текст анализа из буфера обмена (с --model)")
    chat.add_argument("--json", action="store_true")
    chat.set_defaults(func=cmd_chat)

    auto = sub.add_parser(
        "auto",
        help="автоматически: OpenCode -> Google AI Mode (CDP) -> следующий раунд",
    )
    add_common(auto)
    auto.add_argument("--max-rounds", dest="max_rounds", type=int, default=1,
                      help="сколько раундов пройти за запуск (1..20; 1 = текущий раунд)")
    auto.add_argument("--timeout", type=float, default=JOB_WAIT_TIMEOUT,
                      help=f"сколько ждать завершения задачи, с (по умолчанию {JOB_WAIT_TIMEOUT})")
    auto.add_argument("--json", action="store_true")
    auto.set_defaults(func=cmd_auto)

    dialog = sub.add_parser(
        "dialog", help="диалог Google <-> deepseek <-> mimo в памяти, без txt-файлов"
    )
    dialog.add_argument("--question", required=True, help="тема совещания")
    dialog.add_argument("--max-turns", dest="max_turns", type=int, default=None,
                        help="лимит ходов (по умолчанию 9)")
    dialog.add_argument("--order", default=None,
                        help="через запятую: google,deepseek,mimo (по умолчанию так); ollama — только явно")
    dialog.add_argument("--models", default=None,
                        help="переопределение моделей: google=...,deepseek=...,mimo=...,ollama=...")
    dialog.add_argument("--include-context", dest="include_context", action="store_true",
                        help="добавить в промт список файлов проекта и git status --short")
    dialog.add_argument("--timeout", type=int, default=1800,
                        help="сколько ждать завершения, с")
    dialog.add_argument("--json", action="store_true")
    dialog.set_defaults(func=cmd_dialog)

    sync = sub.add_parser(
        "sync", help="синхронизировать архив Анализ\\ из state.tsv и queue-map.json"
    )
    sync.add_argument("--json", action="store_true")
    sync.set_defaults(func=cmd_sync)
    return parser


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    argv = list(sys.argv[1:] if argv is None else argv)
    explicit_root = "--root" in argv
    argv = _extract_root(argv)
    if ROOT_ARG:
        os.environ["AI_QUEUE_ROOT"] = str(Path(ROOT_ARG).resolve())
    args = build_parser().parse_args(argv)
    script_dir = str(Path(__file__).resolve().parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    import ui  # noqa: E402 - после установки AI_QUEUE_ROOT
    try:
        if explicit_root:
            root_path = Path(ROOT_ARG).resolve()
            if not root_path.is_dir():
                raise RuntimeError(f"Каталог очереди не найден: {root_path}")
        return args.func(args, ui)
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
