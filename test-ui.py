#!/usr/bin/env python3
"""HTTP-проверки ui.py без LLM: временный AI_QUEUE_ROOT, подменный opencode.cmd.

Запуск: python -B test-ui.py
Ничего не меняет в рабочем корне очереди; по завершении удаляет временный каталог.
"""
import contextlib
import hashlib
import http.client
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHECKS = 0

FAKE_CMD = """@echo off
if "%FAKE_OPENCODE_MODE%"=="fail" (
  echo fake opencode failure 1>&2
  exit /b 1
)
if "%FAKE_OPENCODE_MODE%"=="slow" (
  ping -n 4 127.0.0.1 >nul
)
if "%FAKE_OPENCODE_MODE%"=="dialog" (
  echo %~3 %~5 >> "%FAKE_DIALOG_LOG%"
  echo turn %~3 said: keep going
  echo ===STATUS=== CONTINUE
  exit /b 0
)
if "%FAKE_OPENCODE_MODE%"=="dialog-accept" (
  echo %~3 %~5 >> "%FAKE_DIALOG_LOG%"
  echo ===STATUS=== ACCEPT
  exit /b 0
)
if "%FAKE_OPENCODE_MODE%"=="dialog-google-fail" (
  type "%~7" >> "%FAKE_DIALOG_LOG%"
  if "%~3"=="google-ai" (
    echo captcha detected 1>&2
    exit /b 1
  )
  echo turn %~3 said: keep going
  echo ===STATUS=== CONTINUE
  exit /b 0
)
if "%FAKE_OPENCODE_MODE%"=="dialog-junk" (
  echo %~3 %~5 >> "%FAKE_DIALOG_LOG%"
  type "%FAKE_JUNK_FILE%"
  exit /b 0
)
if "%FAKE_OPENCODE_MODE%"=="dialog-child" (
  powershell -NoProfile -Command "$p = Start-Process -FilePath ping.exe -ArgumentList '-n','30','127.0.0.1' -PassThru -WindowStyle Hidden; $p.Id | Out-File -FilePath $env:FAKE_CHILD_PID -Encoding ascii; Start-Sleep -Seconds 30"
  exit /b 0
)
if "%FAKE_OPENCODE_MODE%"=="prompt" (
  echo ```text
  echo ===VERDICT===
  echo CLARIFY - test verdict
  echo ===GOOGLE_PROMPT===
  echo Ask google prompt text
  echo ===END===
  echo ```
  exit /b 0
)
echo ```text
echo ===VERDICT===
echo ACCEPT - test verdict
echo ===GOOGLE_PROMPT===
echo -
echo ===END===
echo ```
exit /b 0
"""

SLOW_FEED = """$p = Start-Process -FilePath ping.exe -ArgumentList '-n','30','127.0.0.1' -PassThru -WindowStyle Hidden
$p.Id | Out-File -FilePath (Join-Path $PSScriptRoot 'child.pid') -Encoding ascii
Start-Sleep -Seconds 30
"""


def ok(cond, msg):
    global CHECKS
    CHECKS += 1
    if not cond:
        raise AssertionError(msg)


def main():
    tmp = Path(tempfile.mkdtemp(prefix="ai-queue-ui-test-"))
    old_path = os.environ.get("PATH", "")
    old_mode = os.environ.get("FAKE_OPENCODE_MODE")
    old_root = os.environ.get("AI_QUEUE_ROOT")
    old_dialog_log = os.environ.get("FAKE_DIALOG_LOG")
    old_junk_file = os.environ.get("FAKE_JUNK_FILE")
    old_child_pid = os.environ.get("FAKE_CHILD_PID")
    old_total_timeout = os.environ.get("DIALOG_TOTAL_TIMEOUT")
    old_cdp_url = os.environ.get("DIALOG_GOOGLE_CDP_URL")
    old_cdp_search = os.environ.get("DIALOG_GOOGLE_SEARCH_BASE")
    # Лог аргументов фейка держим вне tmp: по нему проверяем, кого звал диалог,
    # и он не должен мешать сверке «диалог не создал ни одного файла».
    dialog_log = Path(tempfile.gettempdir()) / f"ai-queue-dialog-args-{os.getpid()}.log"
    # Логи ходов диалога тоже держим вне tmp и вне %TEMP%: сценарий 18 требует
    # чистого корня, а сами тесты не должны оставлять мусор в системном TEMP.
    old_dlg_log_dir = os.environ.get("DIALOG_LOG_DIR")
    dlg_log_dir = Path(tempfile.mkdtemp(prefix="ai-queue-dialog-logs-"))
    server = None
    try:
        shutil.copy2(HERE / "feed.ps1", tmp / "feed.ps1")
        shutil.copy2(HERE / "agent-prompt.txt", tmp / "agent-prompt.txt")
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "opencode.cmd").write_text(FAKE_CMD, encoding="ascii")
        os.environ["PATH"] = str(bin_dir) + os.pathsep + old_path
        os.environ["FAKE_OPENCODE_MODE"] = ""
        dialog_log.unlink(missing_ok=True)
        os.environ["FAKE_DIALOG_LOG"] = str(dialog_log)
        os.environ["DIALOG_LOG_DIR"] = str(dlg_log_dir)
        os.environ["AI_QUEUE_ROOT"] = str(tmp)
        sys.path.insert(0, str(HERE))
        import ui
        from http.server import ThreadingHTTPServer

        server = ThreadingHTTPServer(("127.0.0.1", 0), ui.Handler)
        port = server.server_address[1]
        ui.PORT = port
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def req(method, path, payload=None, headers=None, body=None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
            hdrs = {"Content-Type": "application/json"}
            if headers:
                hdrs.update(headers)
            if body is None and payload is not None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            try:
                conn.request(method, path, body=body, headers=hdrs)
                resp = conn.getresponse()
                raw = resp.read()
                status = resp.status
            finally:
                conn.close()
            try:
                return status, json.loads(raw.decode("utf-8"))
            except ValueError:
                return status, raw.decode("utf-8", errors="replace")

        def raw_http(raw_request, timeout=30):
            # Сырой HTTP по сокету: для 411 (POST без Content-Length / chunked)
            # и проверки заголовков безопасности ответов.
            with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
                sock.sendall(raw_request)
                chunks = []
                while True:
                    part = sock.recv(65536)
                    if not part:
                        break
                    chunks.append(part)
            raw = b"".join(chunks)
            head, _sep, body = raw.partition(b"\r\n\r\n")
            head_lines = head.split(b"\r\n")
            status = int(head_lines[0].split()[1])
            hdrs = {}
            for line in head_lines[1:]:
                if b":" in line:
                    key, value = line.split(b":", 1)
                    hdrs[key.strip().lower().decode("latin-1")] = value.strip().decode("latin-1")
            return status, hdrs, body

        def wait_job(timeout=90):
            # Без ok(): число опросов /api/job плавает, и счётчик проверок
            # становился недетерминированным.
            deadline = time.time() + timeout
            while time.time() < deadline:
                st, job = req("GET", "/api/job")
                if st != 200:
                    raise AssertionError(f"/api/job: HTTP {st}")
                if not job["running"]:
                    return job
                time.sleep(0.3)
            raise AssertionError("задача не завершилась за отведённое время")

        # 1. Экраны и пустой архив
        for path in ("/", "/queue", "/archive"):
            st, body = req("GET", path)
            ok(st == 200 and "<html" in body, f"GET {path}: HTTP {st}")
        st, data = req("GET", "/api/archive")
        ok(st == 200 and data["rows"] == [], f"пустой /api/archive: {st}")

        # 2. Чужой Origin и чужой Host -> 403, файл не создан
        st, _ = req("POST", "/api/save", {"slug": "evil", "text": "x", "run": False},
                    {"Origin": "http://evil.example"})
        ok(st == 403, f"чужой Origin: ожидался 403, получен {st}")
        st, _ = req("POST", "/api/save", {"slug": "evil", "text": "x", "run": False},
                    {"Host": "evil.example:8765"})
        ok(st == 403, f"чужой Host (POST): ожидался 403, получен {st}")
        st, _ = req("GET", "/api/state", headers={"Host": "evil.example:8765"})
        ok(st == 403, f"чужой Host (GET): ожидался 403, получен {st}")
        ok(not list((tmp / "inbox").glob("*.txt")), "запрещённые запросы создали файл в inbox")

        # 3. Content-Type / Content-Length / размер тела / битый JSON
        st, _ = req("POST", "/api/save", body=b"{}", headers={"Content-Type": "text/plain"})
        ok(st == 415, f"text/plain: ожидался 415, получен {st}")
        st, _ = req("POST", "/api/save", body=b"{}", headers={"Content-Length": "abc"})
        ok(st == 400, f"Content-Length abc: ожидался 400, получен {st}")
        st, _ = req("POST", "/api/run", body=None,
                    headers={"Content-Length": str(6 * 1024 * 1024)})
        ok(st == 413, f"тело 6 МБ: ожидался 413, получен {st}")
        st, _ = req("POST", "/api/save", body=b"{not json")
        ok(st == 400, f"битый JSON: ожидался 400, получен {st}")

        # 4. save run=false: файл целиком, строка 'не скормил', без .tmp
        st, data = req("POST", "/api/save", {"slug": "smoke", "text": "Тестовый текст", "run": False})
        ok(st == 200 and "exit=0" in data["message"], f"save run=false: {st} {data}")
        inbox_files = list((tmp / "inbox").glob("*.txt"))
        ok(len(inbox_files) == 1, "save run=false: файл не появился в inbox")
        ok(inbox_files[0].read_text(encoding="utf-8") == "Тестовый текст\n",
           "save run=false: содержимое файла неверно")
        st, rows = req("GET", "/api/state")
        ok(st == 200 and len(rows) == 1 and rows[0]["status"] == "не скормил",
           f"state после run=false: {rows}")

        # 5. save run=true: фоновая задача, вердикт, input_mode: file
        st, data = req("POST", "/api/save", {"slug": "runner", "text": "Текст для прогона", "run": True})
        ok(st == 202 and data.get("job_id"), f"save run=true: {st} {data}")
        job = wait_job()
        ok("exit=0" in job["output"], f"задача завершилась не с 0: {job['output']}")
        st, rows = req("GET", "/api/state")
        runner = [r for r in rows if "runner" in r["file"]]
        ok(len(runner) == 1 and runner[0]["status"] == "скормил", f"строка runner: {runner}")
        ok(runner[0]["verdict_short"] == "ACCEPT - test verdict", "verdict_short неверен")
        log_text = (tmp / runner[0]["log"]).read_text(encoding="utf-8")
        ok("input_mode: file" in log_text, "ожидался input_mode: file (всегда --file)")
        ok(list((tmp / "done").glob("*runner*.txt")), "runner не перенесён в done")

        # 6. FIFO-очередь фоновых задач (P3.013): второй запуск встаёт в
        # очередь (202 со следующим id), 409 — только при переполнении очереди,
        # save_archive откатывает копию inbox\
        os.environ["FAKE_OPENCODE_MODE"] = "slow"
        st, d1 = req("POST", "/api/run", {})
        ok(st == 202 and d1.get("job_id"), f"первый /api/run: {st} {d1}")
        st, d2 = req("POST", "/api/run", {})
        ok(st == 202 and d2.get("job_id") == d1["job_id"] + 1,
           f"второй /api/run: ожидался 202 со следующим id, получен {st} {d2}")
        st, job = req("GET", "/api/job")
        ok(st == 200 and job.get("queued", 0) >= 1,
           f"queued после второго запуска: {st} {job.get('queued')}")
        old_max_queue = ui.MAX_JOB_QUEUE
        try:
            ui.MAX_JOB_QUEUE = 1  # в очереди уже лежит d2 → переполнение
            st, data = req("POST", "/api/archive/save",
                           {"project": "P1", "slug": "busy", "text": "Текст при занятой задаче", "run": True})
            ok(st == 409, f"archive/save при переполненной очереди: ожидался 409, получен {st}")
            ok("очередь задач переполнена (лимит 1)" in (data.get("message") or "")
               and "feed.ps1 уже запущен" not in (data.get("message") or ""),
               f"переполненная очередь archive/save: причина не названа: {data.get('message')!r}")
            st_over, data_over = req("POST", "/api/run", {})
            ok(st_over == 409 and "очередь задач переполнена (лимит 1)" in (data_over.get("message") or "")
               and "feed.ps1 уже запущен" not in (data_over.get("message") or ""),
               f"/api/run при переполненной очереди: {st_over} {data_over}")
        finally:
            ui.MAX_JOB_QUEUE = old_max_queue
        today = time.strftime("%d%m%y")
        vhod = tmp / "Анализ" / today / "Проекты" / "P1" / "Вход"
        ok(len(list(vhod.glob("*.txt"))) == 1, "409: архивная копия в Вход должна остаться")
        ok(not list((tmp / "inbox").glob("*busy*.txt")), "409: копия inbox должна быть убрана")
        job = wait_job()
        ok(job.get("id") == d2["job_id"],
           f"после очереди id={job.get('id')}, ожидался {d2['job_id']}")
        ok(job.get("queued") == 0, f"очередь не опустела: {job.get('queued')}")
        ok(bool(job.get("last_output")), f"last_output пуст: {job}")
        ok("exit=0" in job["output"], f"slow-задача: {job['output']}")
        os.environ["FAKE_OPENCODE_MODE"] = ""

        # 7. /api/file: traversal закрыт, рабочий файл читается
        st, _ = req("GET", "/api/file?path=..%5Cagent-prompt.txt")
        ok(st == 404, f"traversal ..\\agent-prompt.txt: ожидался 404, получен {st}")
        st, _ = req("GET", "/api/file?path=state.tsv")
        ok(st == 404, f"state.tsv через /api/file: ожидался 404, получен {st}")
        from urllib.parse import quote
        st, data = req("GET", "/api/file?path=" + quote(runner[0]["verdict_file"]))
        ok(st == 200 and "ACCEPT - test verdict" in data["content"], "чтение вердикта через /api/file")

        # 8. Раунды: prompt -> run -> next, раскладка в Вердикт opencode\\1\\
        st, data = req("POST", "/api/round/prompt",
                       {"project": "Ai queue", "round": 1, "base": 1, "text": "Ответ Google 1"})
        ok(st == 200, f"round/prompt: {st} {data}")
        ok((tmp / "Анализ" / today / "Проекты" / "Ai queue" / "Промты гугл" / "1" / "1.txt").is_file(),
           "round/prompt: файл раунда не создан")
        st, data = req("POST", "/api/round/run", {"project": "Ai queue", "round": 1, "base": 1})
        ok(st == 202, f"round/run: {st} {data}")
        job = wait_job()
        ok("exit=0" in job["output"], f"round/run задача: {job['output']}")
        ok(job["result"] and job["result"]["verdict_short"] == "ACCEPT - test verdict",
           f"result раунда: {job['result']}")
        oc1 = tmp / "Анализ" / today / "Проекты" / "Ai queue" / "Вердикт opencode" / "1"
        ok((oc1 / "1.verdict.txt").is_file() and (oc1 / "1.log").is_file(),
           "round/run: вердикт/лог не разложены в Вердикт opencode\\1")
        qmap = json.loads((tmp / "queue-map.json").read_text(encoding="utf-8"))
        ok(qmap == {}, f"queue-map.json не очищен: {qmap}")
        st, data = req("POST", "/api/round/next",
                       {"project": "Ai queue", "fromRound": 1, "text": "Ответ Google 2"})
        ok(st == 200, f"round/next: {st} {data}")
        ok((tmp / "Анализ" / today / "Проекты" / "Ai queue" / "Промты гугл" / "2" / "2.txt").is_file(),
           "round/next: файл 2\\2.txt не создан")

        # 9. Анализы моделей по раундам не перезаписывают друг друга
        st, d1 = req("POST", "/api/round/analysis",
                     {"project": "Ai queue", "round": 1, "base": 1, "model": "deepseek",
                      "text": "Анализ раунда 1"})
        ok(st == 200 and "\\1\\" in d1["path"], f"анализ раунда 1: {st} {d1}")
        st, d2 = req("POST", "/api/round/analysis",
                     {"project": "Ai queue", "round": 2, "base": 1, "model": "deepseek",
                      "text": "Анализ раунда 2"})
        ok(st == 200 and "\\2\\" in d2["path"], f"анализ раунда 2: {st} {d2}")
        # строку архива создаёт вход раунда, а не файл анализа
        st, _ = req("POST", "/api/round/prompt",
                    {"project": "Ai queue", "round": 2, "base": 1, "text": "Ответ Google раунд 2 base 1"})
        ok(st == 200, f"вход раунда 2 base=1: {st}")
        chat = tmp / "Анализ" / today / "Проекты" / "Ai queue" / "Анализ ИИ чатов" / "Анализ deepseek"
        ok((chat / "1" / "1.txt").read_text(encoding="utf-8").strip() == "Анализ раунда 1",
           "анализ раунда 1 перезаписан")
        ok((chat / "2" / "1.txt").read_text(encoding="utf-8").strip() == "Анализ раунда 2",
           "анализ раунда 2 не сохранён отдельно")
        st, data = req("GET", "/api/archive")
        rows = {(r["round"], r["base"]): r for r in data["rows"] if r["project"] == "Ai queue"}
        ok(rows[(1, "1")]["models"]["deepseek"]["text"] == "Анализ раунда 1",
           "архив: анализ раунда 1 base=1 неверен")
        ok(rows[(2, "1")]["models"]["deepseek"]["text"] == "Анализ раунда 2",
           "архив: анализ раунда 2 base=1 неверен")
        st, d3 = req("POST", "/api/round/analysis",
                     {"project": "Ai queue", "base": "note", "model": "qwen", "text": "Плоский анализ"})
        ok(st == 200 and "\\Анализ qwen\\note.txt" in d3["path"],
           f"плоский анализ без раунда: {st} {d3}")
        st, _ = req("POST", "/api/round/analysis",
                    {"project": "Ai queue", "round": 1, "model": "gpt", "text": "x"})
        ok(st == 400, f"неизвестная модель: ожидался 400, получен {st}")
        st, _ = req("POST", "/api/round/prompt", {"project": "Ai queue", "round": 0, "text": "x"})
        ok(st == 400, f"раунд 0: ожидался 400, получен {st}")

        # 9б. P3.010: облегчённый архив, пагинация и detail по требованию
        st, full = req("GET", "/api/archive")
        ok(st == 200 and full["rows"], f"полный /api/archive: {st}")
        total = len(full["rows"])
        st, light = req("GET", "/api/archive?light=1")
        ok(st == 200 and len(light["rows"]) == total,
           f"light: rows={len(light['rows'])} full={total}")
        frow = next((r for r in full["rows"]
                     if r["project"] == "Ai queue" and r["round"] == 1 and r["base"] == "1"), None)
        lrow = next((r for r in light["rows"]
                     if r["project"] == "Ai queue" and r["round"] == 1 and r["base"] == "1"), None)
        ok(frow is not None and lrow is not None, "строки раунда 1 base=1 не найдены")
        ok(frow["models"]["deepseek"]["text"] == "Анализ раунда 1", "полный архив потерял текст анализа")
        ok(lrow["models"]["deepseek"].get("verdict") == "Анализ раунда 1"
           and "text" not in lrow["models"]["deepseek"], "light-анализ должен отдавать только вердикт")
        ok(lrow["input"] is None and lrow["inputExists"] is True, "light: input не читается, inputExists=true")
        ok(all("text" not in o for o in lrow["opencode"]), "light: тексты вердиктов не должны отдаваться")
        ok(isinstance(lrow["prompt"].get("exists"), bool) and "text" not in lrow["prompt"],
           "light: промт без текста")
        st, page1 = req("GET", "/api/archive?light=1&page=1&pageSize=2")
        ok(st == 200 and len(page1["rows"]) == 2 and page1["total"] == total and page1["page"] == 1,
           f"страница 1: {st} {len(page1.get('rows', []))}")
        st, page99 = req("GET", f"/api/archive?light=1&page={total + 5}&pageSize=2")
        ok(st == 200 and page99["rows"] == [], f"страница за границей: {st}")
        st, _ = req("GET", "/api/archive?pageSize=0")
        ok(st == 400, f"pageSize=0: ожидался 400, получен {st}")
        st, _ = req("GET", "/api/archive?page=abc")
        ok(st == 400, f"page=abc: ожидался 400, получен {st}")
        st, det = req("GET", "/api/archive/detail?project=" + quote("Ai queue")
                      + "&dateKey=" + today + "&round=1&base=1")
        ok(st == 200 and det["row"]["input"] == "Ответ Google 1"
           and det["row"]["models"]["deepseek"]["text"] == "Анализ раунда 1",
           f"detail раунда: {st} {det}")
        flat = next((r for r in full["rows"] if r["project"] == "P1"), None)
        ok(flat is not None, "плоская строка P1 не найдена")
        st, det = req("GET", "/api/archive/detail?project=P1&dateKey=" + today
                      + "&base=" + quote(flat["base"]))
        ok(st == 200 and det["row"]["input"] == "Текст при занятой задаче",
           f"detail плоской строки: {st} {det}")
        st, _ = req("GET", "/api/archive/detail?project=P1&base=net-takogo")
        ok(st == 404, f"detail несуществующей строки: ожидался 404, получен {st}")
        st, _ = req("GET", "/api/archive/detail?project=P1")
        ok(st == 400, f"detail без base: ожидался 400, получен {st}")

        # 10. Карантин: confirm, только ПРИНЯТЬ, дубль по SHA-256
        qproj = tmp / "Анализ" / today / "Проекты" / "Q"
        (qproj / "Промты гугл" / "1").mkdir(parents=True)
        (qproj / "Вердикт opencode" / "1").mkdir(parents=True)
        qinput = qproj / "Промты гугл" / "1" / "1.txt"
        qinput.write_text("Вход карантина\n", encoding="utf-8", newline="\n")
        qverdict = qproj / "Вердикт opencode" / "1" / "1.verdict.txt"
        qverdict.write_text("ПРИНЯТЬ — тестовый итог\n", encoding="utf-8", newline="\n")
        payload = {"project": "Q", "round": 1, "base": 1}
        st, _ = req("POST", "/api/quarantine/export", payload)
        ok(st == 400, f"карантин без confirm: ожидался 400, получен {st}")
        st, data = req("POST", "/api/quarantine/export", {**payload, "confirm": True})
        ok(st == 200, f"карантин ПРИНЯТЬ: {st} {data}")
        sha = hashlib.sha256(qinput.read_bytes()).hexdigest()
        ok((tmp / "quarantine" / (sha + ".md")).is_file(), "карточка карантина не создана")
        st, _ = req("POST", "/api/quarantine/export", {**payload, "confirm": True})
        ok(st == 409, f"повтор карантина: ожидался 409, получен {st}")
        qverdict.write_text("УТОЧНИТЬ — тестовый итог\n", encoding="utf-8", newline="\n")
        st, _ = req("POST", "/api/quarantine/export", {**payload, "confirm": True})
        ok(st == 400, f"карантин не-ПРИНЯТЬ: ожидался 400, получен {st}")

        # 11. Зарезервированные имена Windows не роняют сохранение
        st, data = req("POST", "/api/round/analysis",
                       {"project": "CON", "base": "NUL", "model": "qwen", "text": "x"})
        ok(st == 200 and "CON_" in data["path"] and "NUL_" in data["path"],
           f"CON/NUL: {st} {data}")

        # 12. Ошибка чтения state.tsv -> 500 JSON, а не обрыв соединения
        state = tmp / "state.tsv"
        backup = tmp / "state.tsv.bak"
        state.rename(backup)
        state.mkdir()
        try:
            st, data = req("GET", "/api/state")
            ok(st == 500 and "message" in data, f"state.tsv-каталог: ожидался 500 JSON, получен {st}")
        finally:
            state.rmdir()
            backup.rename(state)

        # 12б. P4.003: verdict_short, начинающийся с непарной двойной кавычки
        # (цитата модели), не должен склеивать соседние строки state.tsv —
        # read_state() читает с QUOTE_NONE
        state_bak_bytes = state.read_bytes()
        header = ("sha256\tstatus\tupdated_at\tfile\tverdict_short\t"
                  "verdict_file\tgoogle_prompt_file\tlog")
        row_quote = ('h1\tскормил\t2026-12-26 00:00:01\tquote.txt\t'
                     '"ПРИНЯТЬ — цитата модели\t\t\t')
        row_after = ("h2\tскормил\t2026-12-26 00:00:02\tafter.txt\t"
                     "ACCEPT - после кавычки\t\t\t")
        try:
            state.write_text(header + "\n" + row_quote + "\n" + row_after + "\n",
                             encoding="utf-8", newline="\n")
            st, rows = req("GET", "/api/state")
            ok(st == 200 and len(rows) == 2,
               f"непарная кавычка склеила строки state.tsv: {st} {rows}")
            ok(rows[0]["file"] == "quote.txt" and rows[0]["verdict_short"].startswith('"'),
               f"verdict_short с кавычкой потерян: {rows[0]}")
            ok(rows[1]["file"] == "after.txt"
               and rows[1]["verdict_short"] == "ACCEPT - после кавычки",
               f"строка после непарной кавычки повреждена: {rows[1]}")
        finally:
            state.write_bytes(state_bak_bytes)

        # 13. Подбор лога: точный суффикс, а не подстрока
        proj = tmp / "logproj"
        ld = proj / "Вердикт opencode" / "1"
        ld.mkdir(parents=True)
        (ld / "2026-12-25_001__other.log").write_text("чужой лог", encoding="utf-8")
        _v, _p, lf = ui.round_artifact_paths(proj, 1, "1")
        ok(lf is None, f"подстрока не должна матчить чужой лог: {lf}")
        (ld / "2026-12-25_002__1.log").write_text("мой лог", encoding="utf-8")
        _v, _p, lf = ui.round_artifact_paths(proj, 1, "1")
        ok(lf is not None and lf.name.endswith("__1.log"), f"точный суффикс не найден: {lf}")

        # 14. Таймаут run_feed убивает дерево процессов (powershell + ping)
        slow = tmp / "slow-feed.ps1"
        slow.write_text(SLOW_FEED, encoding="utf-8")
        old_feed = ui.FEED
        ui.FEED = slow
        try:
            out = ui.run_feed(sync_only=True, timeout=3)
            ok(out.startswith("exit=timeout"), f"ожидался exit=timeout: {out}")
            child_pid = (tmp / "child.pid").read_text(encoding="ascii").strip()
            ok(child_pid.isdigit(), f"child.pid не записан: {child_pid!r}")
            time.sleep(0.5)
            tl = subprocess.run(["tasklist", "/FI", f"PID eq {child_pid}", "/NH", "/FO", "CSV"],
                                capture_output=True, text=True, errors="replace")
            ok(f'"{child_pid}"' not in tl.stdout,
               f"дочерний ping PID {child_pid} пережил таймаут: {tl.stdout}")
        finally:
            ui.FEED = old_feed

        # 15. JS обоих экранов синтаксически валиден (node --check)
        node = shutil.which("node")
        if node:
            for name, html in (("archive", ui.HTML_ARCHIVE), ("queue", ui.HTML_QUEUE)):
                scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
                ok(scripts, f"{name}: <script> не найден")
                js = tmp / f"{name}.js"
                js.write_text("\n".join(scripts), encoding="utf-8")
                r = subprocess.run([node, "--check", str(js)], capture_output=True, text=True)
                ok(r.returncode == 0, f"node --check {name}: {r.stderr}")
        else:
            print("ПРЕДУПРЕЖДЕНИЕ: node не найден, проверка JS пропущена.")

        # 16. Диалог Google <-> deepseek <-> mimo: история в памяти, ни одного txt-файла
        def wait_dialog(timeout=60):
            deadline = time.time() + timeout
            while True:
                st, d = req("GET", "/api/dialog")
                if st != 200:
                    raise AssertionError(f"/api/dialog: HTTP {st}")
                if not d["running"]:
                    return d
                if time.time() > deadline:
                    raise AssertionError("диалог не завершился за отведённое время")
                time.sleep(0.2)

        def snapshot():
            return {str(p.relative_to(tmp)) for p in tmp.rglob("*")
                    if p.is_file() and p.suffix != ".tmp" and "__pycache__" not in p.parts}

        st, d = req("GET", "/api/dialog")
        ok(st == 200 and d["running"] is False and d["history"] == [],
           f"пустой диалог: {st} {d}")
        st, _ = req("POST", "/api/dialog/start", {"question": "   "})
        ok(st == 400, f"диалог без вопроса: ожидался 400, получен {st}")
        st, _ = req("POST", "/api/dialog/start", {"question": "тема", "order": ["google", "gpt"]})
        ok(st == 400, f"неизвестный участник: ожидался 400, получен {st}")
        st, _ = req("POST", "/api/dialog/start", {"question": "тема", "maxTurns": 0})
        ok(st == 400, f"maxTurns=0: ожидался 400, получен {st}")
        st, _ = req("POST", "/api/dialog/stop", {})
        ok(st == 409, f"стоп без запущенного диалога: ожидался 409, получен {st}")

        # 17. Пока диалог идёт — второй старт 409; «Стоп» доводит до конца
        os.environ["FAKE_OPENCODE_MODE"] = "slow"
        st, data = req("POST", "/api/dialog/start", {"question": "медленный ход", "maxTurns": 5})
        ok(st == 202 and data["running"], f"старт медленного диалога: {st} {data}")
        st, _ = req("POST", "/api/dialog/start", {"question": "второй"})
        ok(st == 409, f"повторный старт: ожидался 409, получен {st}")
        st, data = req("POST", "/api/dialog/stop", {})
        ok(st == 202, f"стоп: ожидался 202, получен {st}")
        d = wait_dialog()
        ok("остановлено" in d["stop_reason"], f"причина остановки: {d['stop_reason']}")
        ok(d["turn"] <= 1, f"после стопа не должно быть лишних ходов: {d['turn']}")
        os.environ["FAKE_OPENCODE_MODE"] = ""

        # 18. Полный цикл до лимита: порядок, агенты, модели, файлы не тронуты
        os.environ["FAKE_OPENCODE_MODE"] = "dialog"
        before = snapshot()
        st, data = req("POST", "/api/dialog/start",
                       {"question": "связать opencode и Режим ИИ Google", "maxTurns": 4})
        ok(st == 202 and data["running"], f"старт диалога: {st} {data}")
        d = wait_dialog()
        ok(d["turn"] == 4 and len(d["history"]) == 4,
           f"ожидалось 4 хода: turn={d['turn']} history={len(d['history'])}")
        ok([h["who"] for h in d["history"]] == ["google", "deepseek", "mimo", "google"],
           f"порядок ходов: {[h['who'] for h in d['history']]}")
        ok([h["agent"] for h in d["history"]]
           == ["google-ai", "queue-readonly", "queue-readonly", "google-ai"],
           f"агенты: {[h['agent'] for h in d['history']]}")
        ok(d["history"][1]["model"].endswith("deepseek-v4.1-flash-free"),
           f"модель deepseek: {d['history'][1]['model']}")
        ok(d["history"][2]["model"].endswith("mimo-v2.6-flash-free"),
           f"модель mimo: {d['history'][2]['model']}")
        ok("лимит ходов" in d["stop_reason"], f"причина остановки: {d['stop_reason']}")
        ok(all(h["ok"] for h in d["history"]), f"есть неудачные ходы: {d['history']}")
        after = snapshot()
        ok(after == before, f"диалог создал/изменил файлы: {sorted(after - before)}")
        args_lines = [ln.split() for ln in
                      dialog_log.read_text(encoding="utf-8", errors="replace").splitlines()
                      if ln.strip()]
        ok(len(args_lines) == 4, f"фейк должен получить 4 вызова, получил {len(args_lines)}")
        ok([a[0] for a in args_lines]
           == ["google-ai", "queue-readonly", "queue-readonly", "google-ai"],
           f"агенты в вызове фейка: {args_lines}")
        os.environ["FAKE_OPENCODE_MODE"] = ""

        # 19. Согласие: ===STATUS=== ACCEPT останавливает петлю до лимита
        os.environ["FAKE_OPENCODE_MODE"] = "dialog-accept"
        st, data = req("POST", "/api/dialog/start", {"question": "итог", "maxTurns": 9})
        ok(st == 202, f"старт согласия: {st} {data}")
        d = wait_dialog()
        ok(len(d["history"]) == 2, f"ожидалось 2 хода (google + deepseek): {len(d['history'])}")
        ok([h["who"] for h in d["history"]] == ["google", "deepseek"],
           f"ходы согласия: {[h['who'] for h in d['history']]}")
        ok("согласие" in d["stop_reason"] and "ACCEPT" in d["stop_reason"],
           f"причина остановки: {d['stop_reason']}")
        ok(d["turn"] < 9, f"лимит не должен быть исчерпан: {d['turn']}")
        os.environ["FAKE_OPENCODE_MODE"] = ""

        # 20. Сбой хода (exit=1): google пропускается, останавливается deepseek (P4.024)
        os.environ["FAKE_OPENCODE_MODE"] = "fail"
        st, data = req("POST", "/api/dialog/start", {"question": "сбой", "maxTurns": 9})
        ok(st == 202, f"старт сбоя: {st} {data}")
        d = wait_dialog()
        ok(len(d["history"]) == 2, f"ожидалось 2 хода (пропущенный google + deepseek): {len(d['history'])}")
        ok(d["history"][0]["ok"] is False and d["history"][0]["skipped"] is True,
           f"сбойный google должен быть пропущен: {d['history'][0]}")
        ok(d["history"][1]["ok"] is False and d["history"][1]["skipped"] is False,
           f"сбой deepseek останавливает петлю: {d['history'][1]}")
        ok("не выполнен" in d["stop_reason"], f"причина остановки: {d['stop_reason']}")
        os.environ["FAKE_OPENCODE_MODE"] = ""

        # 20б. P4.030 + P4.023 + P4.024: --file сохраняет %PATH%/кавычки,
        # роли разные, падение google-ai не останавливает совещание
        dialog_log.unlink(missing_ok=True)
        before_prompt = {p for p in Path(tempfile.gettempdir()).glob("ai-queue-dialog-*.prompt")}
        os.environ["FAKE_OPENCODE_MODE"] = "dialog-google-fail"
        st, data = req("POST", "/api/dialog/start",
                       {"question": 'вариант %PATH% и "кавычки" не ломаются', "maxTurns": 3})
        ok(st == 202, f"старт google-fail: {st} {data}")
        d = wait_dialog()
        ok(d["turn"] == 3 and len(d["history"]) == 3, f"ожидалось 3 хода: {d}")
        ok(not d["history"][0]["ok"] and d["history"][0]["skipped"] is True,
           f"ход google должен быть помечен skipped: {d['history'][0]}")
        ok(d["history"][1]["ok"] and d["history"][2]["ok"],
           f"после пропуска google ходы deepseek/mimo должны пройти: {d['history']}")
        ok("лимит ходов" in d["stop_reason"],
           f"после пропуска петля должна дойти до лимита: {d['stop_reason']}")
        captured = dialog_log.read_text(encoding="utf-8", errors="replace")
        ok('вариант %PATH% и "кавычки" не ломаются' in captured,
           "в --file промте исказились %PATH% или кавычки")
        ok("You are the implementer (deepseek flash)." in captured
           and "You are the reviewer without file-edit rights (MiMo)." in captured,
           "в промтах отсутствуют разделённые роли участников")
        ok("documentation and facts channel (Google AI Mode)" in captured,
           "в промте google отсутствует роль канала документации")
        ok("Always write the response content in Russian." in captured
           and "Тема: " in captured
           and "===STATUS=== ПРИНЯТЬ" in captured
           and "===STATUS=== ПРОДОЛЖИТЬ" in captured,
           "P4.036: нет требования русского ответа или русских заголовков/меток")
        # Временный .prompt не остаётся в %TEMP% и не попадает в корень очереди
        tmp_dir = Path(tempfile.gettempdir())
        after_prompt = {p for p in tmp_dir.glob("ai-queue-dialog-*.prompt")}
        ok(after_prompt <= before_prompt,
           f"остались временные промты: {sorted(after_prompt - before_prompt)}")
        os.environ["FAKE_OPENCODE_MODE"] = ""

        # 20в. P4.029 + P4.026: лог каждого хода в DIALOG_LOG_DIR (вне ROOT)
        # и сжатие ранней истории в промте
        dlg_logs = Path(tempfile.mkdtemp(prefix="ai-queue-dlg-logs-"))
        old_dlg_dir = os.environ.get("DIALOG_LOG_DIR")
        os.environ["DIALOG_LOG_DIR"] = str(dlg_logs)
        try:
            long_hist = [
                {"n": i, "who": "deepseek", "label": "deepseek flash",
                 "ok": True, "text": f"Первая строка хода {i}\n" + ("Я" * 5000)}
                for i in range(1, 7)
            ]
            built = ui.dialog_prompt("mimo", "проверка сжатия", long_hist)
            ok("Always write the response content in Russian." in built
               and "You are the reviewer without file-edit rights (MiMo)." in built,
               "P4.036: в промте mimo нет английской роли или требования русского ответа")
            ok("Тема: проверка сжатия" in built
               and "===STATUS=== ПРИНЯТЬ" in built
               and "===STATUS=== ПРОДОЛЖИТЬ" in built,
               "P4.036: в промте потеряны русская тема или метки статуса")
            ok("Краткая сводка ранних ходов:" in built, "нет сводки ранних ходов")
            ok("- Ход 1 (deepseek flash): Первая строка хода 1" in built,
               f"ход 1 не свёрнут: {built[:300]}")
            ok("--- Ход 2: deepseek flash ---" not in built,
               "ход 2 не должен идти целиком")
            ok("--- Ход 6: deepseek flash ---" in built and "…[обрезано]" in built,
               "последний ход не включён или не обрезан по лимиту")
            ok(len(built) < 20000, f"промт не сжался: {len(built)} симв.")

            ui.dialog_turn("deepseek", "лог-тест", long_hist[-1:], turn_no=7)
            log_files = list(dlg_logs.glob("*_t07_deepseek.log"))
            ok(len(log_files) == 1, f"ожидался 1 лог хода 7, найдено {len(log_files)}")
            ltxt = log_files[0].read_text(encoding="utf-8")
            for marker in ("turn: 7", "who: deepseek", "agent: queue-readonly",
                           "model: ", "duration_s: ", "exit_code: 0",
                           "--- prompt ---", "--- output ---", "--- stderr ---"):
                ok(marker in ltxt, f"в логе хода отсутствует {marker!r}")
            ok("лог-тест" in ltxt, "в логе нет промта хода")
            ok("You are the implementer (deepseek flash)." in ltxt,
               "в логе промта нет роли участника")

            # Доделка к 6.txt: лог пишется и при таймауте (с частичным выводом)
            os.environ["FAKE_OPENCODE_MODE"] = "slow"
            t_ok, _t_text, t_err = ui.dialog_turn("mimo", "таймаут-тест", [],
                                                  timeout=2, turn_no=8)
            os.environ["FAKE_OPENCODE_MODE"] = ""
            ok(t_ok is False and "не завершился" in t_err, f"таймаут хода: {t_err}")
            t_logs = list(dlg_logs.glob("*_t08_mimo.log"))
            ok(len(t_logs) == 1, f"лог таймаута не создан: {t_logs}")
            t_txt = t_logs[0].read_text(encoding="utf-8")
            ok("exit_code: timeout" in t_txt, f"нет exit_code: timeout: {t_txt[:200]}")
            ok("--- output ---" in t_txt, "в логе таймаута нет секции output")

            # Логи и промты не попадают в корень очереди (инвариант сценария 18)
            ok(not list(tmp.glob("ai-queue-dialog-*")),
               f"логи диалога попали в корень: {list(tmp.glob('ai-queue-dialog-*'))}")
        finally:
            if old_dlg_dir is None:
                os.environ.pop("DIALOG_LOG_DIR", None)
            else:
                os.environ["DIALOG_LOG_DIR"] = old_dlg_dir
            shutil.rmtree(dlg_logs, ignore_errors=True)

        # 20в2. P4.015: ротация логов диалога по DIALOG_LOG_MAX_FILES —
        # после записи нового лога самые старые *.log сверх лимита удаляются
        rot_logs = Path(tempfile.mkdtemp(prefix="ai-queue-dlg-rot-"))
        old_dlg_dir2 = os.environ.get("DIALOG_LOG_DIR")
        old_dlg_max = os.environ.get("DIALOG_LOG_MAX_FILES")
        os.environ["DIALOG_LOG_DIR"] = str(rot_logs)
        os.environ["DIALOG_LOG_MAX_FILES"] = "2"
        try:
            old1 = rot_logs / "2000-01-01_00-00-00_000__1_t01_deepseek.log"
            old2 = rot_logs / "2000-01-02_00-00-00_000__1_t02_deepseek.log"
            old1.write_text("old1\n", encoding="utf-8")
            old2.write_text("old2\n", encoding="utf-8")
            os.utime(old1, (946684800, 946684800))
            os.utime(old2, (946771200, 946771200))
            new_log = ui.write_dialog_log(3, "mimo", "queue-readonly", "m", 0.1, 0,
                                          "p", "o", "", "")
            ok(bool(new_log) and Path(new_log).is_file(),
               f"лог диалога не записан: {new_log!r}")
            remaining = sorted(rot_logs.glob("*.log"))
            ok([p.name for p in remaining] == [old2.name, Path(new_log).name],
               f"ротация логов диалога: осталось {[p.name for p in remaining]}")
            ok(not old1.exists(), "самый старый лог диалога не удалён")
            ok("turn: 3" in Path(new_log).read_text(encoding="utf-8"),
               "новый лог диалога повреждён")
        finally:
            if old_dlg_dir2 is None:
                os.environ.pop("DIALOG_LOG_DIR", None)
            else:
                os.environ["DIALOG_LOG_DIR"] = old_dlg_dir2
            if old_dlg_max is None:
                os.environ.pop("DIALOG_LOG_MAX_FILES", None)
            else:
                os.environ["DIALOG_LOG_MAX_FILES"] = old_dlg_max
            shutil.rmtree(rot_logs, ignore_errors=True)

        # 20г. P3.012: CLI `round.py sync` подхватывает консольный прогон
        # feed.ps1 (ui.py при этом не запускался) и раскладывает артефакты
        cli_proj = tmp / "Анализ" / today / "Проекты" / "CliSync" / "Вход"
        cli_proj.mkdir(parents=True, exist_ok=True)
        cli_in = cli_proj / "2026-12-26_099__cli-sync.txt"
        cli_text = "Вход консольного прогона\n"
        cli_in.write_text(cli_text, encoding="utf-8", newline="\n")
        (tmp / "inbox" / cli_in.name).write_text(cli_text, encoding="utf-8", newline="\n")
        r_feed = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", str(tmp / "feed.ps1"), "-Root", str(tmp),
             "-OnlyFile", cli_in.name],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        ok(r_feed.returncode == 0,
           f"консольный feed.ps1: {r_feed.returncode} {r_feed.stderr} {r_feed.stdout[-400:]}")
        ok(not (tmp / "Анализ" / today / "Проекты" / "CliSync"
                / "Вердикт opencode" / "1" / (cli_in.stem + ".verdict.txt")).is_file(),
           "вердикт не должен появиться до sync — его раскладывает round.py")
        r_sync = subprocess.run(
            [sys.executable, "-B", str(HERE / "round.py"), "--root", str(tmp),
             "sync", "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        ok(r_sync.returncode == 0,
           f"round.py sync: {r_sync.returncode} {r_sync.stderr} {r_sync.stdout[-400:]}")
        sync_info = json.loads(r_sync.stdout)
        ok(sync_info.get("synced") is True and sync_info.get("root") == str(tmp),
           f"неожиданный ответ round.py sync: {sync_info}")
        synced_verdict = (tmp / "Анализ" / today / "Проекты" / "CliSync"
                          / "Вердикт opencode" / "1" / (cli_in.stem + ".verdict.txt"))
        ok(synced_verdict.is_file(),
           f"round.py sync не разложил вердикт: {synced_verdict}")
        ok("ACCEPT - test verdict" in synced_verdict.read_text(encoding="utf-8"),
           "в разложенном вердикте нет ожидаемого итога")
        synced_log = synced_verdict.with_name(cli_in.stem + ".log")
        ok(synced_log.is_file(), f"round.py sync не разложил лог: {synced_log}")

        # 22. P4.005: заголовки безопасности, Sec-Fetch-Site, 411 на POST без
        # Content-Length/chunked, stored XSS в вердикте не исполняется
        host = f"127.0.0.1:{port}"
        for path in ("/", "/queue", "/api/state", "/api/nope"):
            st, hdrs, _body = raw_http(
                f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode("ascii"))
            csp = hdrs.get("content-security-policy", "")
            ok(st in (200, 404), f"P4.005 GET {path}: статус {st}")
            ok("default-src 'self'" in csp and "script-src 'self'" in csp
               and "style-src 'self'" in csp, f"P4.005 CSP {path}: {csp!r}")
            ok("http://" not in csp and "https://" not in csp and "*" not in csp,
               f"P4.005 CSP {path} содержит сторонние источники: {csp!r}")
            ok("object-src 'none'" in csp and "base-uri 'none'" in csp
               and "frame-ancestors 'none'" in csp, f"P4.005 CSP {path} неполный: {csp!r}")
            ok(hdrs.get("x-content-type-options") == "nosniff",
               f"P4.005 nosniff {path}: {hdrs.get('x-content-type-options')!r}")
        inbox_before = {p.name for p in (tmp / "inbox").glob("*.txt")}
        st, _ = req("POST", "/api/save", {"slug": "sfs-evil", "text": "x", "run": False},
                    {"Sec-Fetch-Site": "cross-site"})
        ok(st == 403, f"P4.005 Sec-Fetch-Site cross-site: ожидался 403, получен {st}")
        ok({p.name for p in (tmp / "inbox").glob("*.txt")} == inbox_before,
           "P4.005 cross-site POST создал файл в inbox")
        st, _ = req("POST", "/api/dialog/stop", {}, {"Sec-Fetch-Site": "same-site"})
        ok(st == 403, f"P4.005 Sec-Fetch-Site same-site: ожидался 403, получен {st}")
        st, _ = req("POST", "/api/save", {"slug": "sfs-ok", "text": "ok", "run": False},
                    {"Sec-Fetch-Site": "same-origin"})
        ok(st == 200 and list((tmp / "inbox").glob("*__sfs-ok.txt")),
           f"P4.005 Sec-Fetch-Site same-origin: ожидался 200, получен {st}")
        st, _ = req("POST", "/api/save", {"slug": "sfs-none", "text": "ok", "run": False},
                    {"Sec-Fetch-Site": "none"})
        ok(st == 200 and list((tmp / "inbox").glob("*__sfs-none.txt")),
           f"P4.005 Sec-Fetch-Site none: ожидался 200, получен {st}")
        xss_body = json.dumps({"slug": "chunked-evil", "text": "x", "run": False}).encode("utf-8")
        chunked = (
            f"POST /api/save HTTP/1.1\r\nHost: {host}\r\nContent-Type: application/json\r\n"
            f"Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
            f"{len(xss_body):x}\r\n".encode("ascii") + xss_body + b"\r\n0\r\n\r\n"
        )
        st, hdrs, _ = raw_http(chunked)
        ok(st == 411, f"P4.005 chunked POST: ожидался 411, получен {st}")
        ok(hdrs.get("x-content-type-options") == "nosniff", "P4.005 ответ 411 без nosniff")
        nocl = (
            f"POST /api/save HTTP/1.1\r\nHost: {host}\r\nContent-Type: application/json\r\n"
            f"Connection: close\r\n\r\n".encode("ascii") + xss_body
        )
        st, _, _ = raw_http(nocl)
        ok(st == 411, f"P4.005 POST с телом без Content-Length: ожидался 411, получен {st}")
        ok(not list((tmp / "inbox").glob("*chunked-evil.txt")), "P4.005 411-запрос создал файл")
        stop_body = b"{}"
        raw_ok = (
            f"POST /api/round/prompt HTTP/1.1\r\nHost: {host}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(stop_body)}\r\nConnection: close\r\n\r\n".encode("ascii") + stop_body
        )
        st, _, _ = raw_http(raw_ok)
        ok(st == 400, f"P4.005 сырой POST с Content-Length: ожидался 400 (пустой текст), получен {st}")
        xss = '<script>window.__xss=1</script><img src=x onerror="window.__xss=2">'
        xss_dir = (tmp / "Анализ" / today / "Проекты" / "Ai queue"
                   / "Вердикт opencode" / "2")
        xss_dir.mkdir(parents=True, exist_ok=True)
        (xss_dir / "1.verdict.txt").write_text(xss + " — вердикт\n", encoding="utf-8", newline="\n")
        st, arch = req("GET", "/api/archive")
        xrow = next((r for r in arch["rows"]
                     if r["project"] == "Ai queue" and r["round"] == 2 and r["base"] == "1"), None)
        ok(st == 200 and xrow is not None, f"P4.005 XSS-строка не попала в архив: {st}")
        ok(xrow is not None and any(xss in (o.get("text") or "") for o in xrow["opencode"]),
           "P4.005 XSS-вердикт не сохранился как данные")
        st, det = req("GET", "/api/archive/detail?project=" + quote("Ai queue")
                      + "&dateKey=" + today + "&round=2&base=1")
        ok(st == 200 and any(xss in (o.get("text") or "") for o in det["row"]["opencode"]),
           f"P4.005 XSS-вердикт в detail: {st}")
        for path in ("/", "/queue"):
            st, _hdrs, page = raw_http(
                f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode("ascii"))
            ok(st == 200 and xss.encode("utf-8") not in page and b"<script>window.__xss" not in page,
               f"P4.005 {path} встроил XSS-вердикт в HTML")
        if node:
            esc_line = next(l for l in ui.HTML_ARCHIVE.splitlines() if l.startswith("const esc = "))
            pre_line = next(l for l in ui.HTML_ARCHIVE.splitlines() if l.startswith("const pre = "))
            xss_js = (
                esc_line + "\n" + pre_line + "\n"
                "const out = pre(process.env.XSS_PAYLOAD || '');\n"
                "if (/<script|<img|onerror=\"/i.test(out)) { console.error(out); process.exit(2); }\n"
                "console.log(out);\n"
            )
            r_xss = subprocess.run([node, "-e", xss_js], capture_output=True, text=True,
                                   encoding="utf-8", env={**os.environ, "XSS_PAYLOAD": xss})
            ok(r_xss.returncode == 0 and "&lt;script&gt;" in r_xss.stdout
               and "&lt;img" in r_xss.stdout,
               f"P4.005 esc()/pre() не экранируют XSS: {r_xss.returncode} {r_xss.stderr} {r_xss.stdout[:200]}")
            queue_scripts = "\n".join(re.findall(r"<script>(.*?)</script>", ui.HTML_QUEUE, re.S))
            queue_inner = queue_scripts.replace("tb.innerHTML = '';", "")
            ok(queue_scripts and "innerHTML" not in queue_inner
               and "textContent = row[k]" in ui.HTML_QUEUE,
               "P4.005 очередь выводит данные state.tsv не через textContent")
        else:
            queue_scripts = "\n".join(re.findall(r"<script>(.*?)</script>", ui.HTML_QUEUE, re.S))
            queue_inner = queue_scripts.replace("tb.innerHTML = '';", "")
            ok("const esc =" in ui.HTML_ARCHIVE and "const pre =" in ui.HTML_ARCHIVE
               and "innerHTML" not in queue_inner,
               "P4.005 экранирование archive/queue не найдено")

        # 23. P4.006: round.py — таймаут _wait_job и --from-clipboard для step/chat
        import round as round_mod
        help_env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
        r_help = subprocess.run([sys.executable, "-B", str(HERE / "round.py"), "step", "--help"],
                                capture_output=True, text=True, encoding="utf-8",
                                errors="replace", env=help_env)
        ok(r_help.returncode == 0 and "--from-clipboard" in r_help.stdout
           and "--timeout" in r_help.stdout,
           f"P4.006 round.py step --help: {r_help.returncode} {r_help.stderr} {r_help.stdout[:300]}")
        r_help2 = subprocess.run([sys.executable, "-B", str(HERE / "round.py"), "chat", "--help"],
                                 capture_output=True, text=True, encoding="utf-8",
                                 errors="replace", env=help_env)
        ok(r_help2.returncode == 0 and "--from-clipboard" in r_help2.stdout,
           f"P4.006 round.py chat --help: {r_help2.returncode} {r_help2.stderr} {r_help2.stdout[:300]}")
        r_bad = subprocess.run([sys.executable, "-B", str(HERE / "round.py"), "step",
                                "--project", "X", "--round", "1"],
                               capture_output=True, text=True, encoding="utf-8",
                               errors="replace", env=help_env)
        ok(r_bad.returncode != 0 and "--from-clipboard" in r_bad.stderr,
           f"P4.006 step без источника текста: {r_bad.returncode} {r_bad.stderr[:200]}")

        class _FakeUi:
            JOB_LOCK = threading.Lock()
            CURRENT_JOB = {"running": True, "id": 7}

        wait_result = {}

        def _run_wait_job():
            try:
                wait_result["job"] = round_mod._wait_job(_FakeUi, timeout=0.3)
            except Exception as exc:  # noqa: BLE001 - тест проверяет сам таймаут
                wait_result["error"] = exc

        t0 = time.monotonic()
        wait_thread = threading.Thread(target=_run_wait_job, daemon=True)
        wait_thread.start()
        wait_thread.join(4)
        wait_elapsed = time.monotonic() - t0
        ok(not wait_thread.is_alive(), "P4.006 _wait_job висит без таймаута")
        ok(isinstance(wait_result.get("error"), RuntimeError)
           and "не завершилась" in str(wait_result.get("error"))
           and 0.25 <= wait_elapsed < 4,
           f"P4.006 _wait_job таймаут: {wait_result.get('error')!r}, elapsed={wait_elapsed:.2f}")
        _FakeUi.CURRENT_JOB = {"running": False, "id": 8}
        ok(round_mod._wait_job(_FakeUi, timeout=1).get("id") == 8,
           "P4.006 _wait_job не вернул завершённую задачу")
        old_cg = round_mod.clipboard_get
        round_mod.clipboard_get = lambda: "Ответ из буфера обмена\n"
        out_step, err_step = io.StringIO(), io.StringIO()
        out_chat, err_chat = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out_step), contextlib.redirect_stderr(err_step):
                rc_step = round_mod.main([
                    "--root", str(tmp), "step", "--project", "ClipProj",
                    "--round", "1", "--base", "clip", "--from-clipboard",
                ])
            clip_file = (tmp / "Анализ" / today / "Проекты" / "ClipProj"
                         / "Промты гугл" / "1" / "clip.txt")
            ok(rc_step == 0 and clip_file.is_file()
               and clip_file.read_text(encoding="utf-8").strip() == "Ответ из буфера обмена",
               f"P4.006 step --from-clipboard: rc={rc_step} {err_step.getvalue()} {out_step.getvalue()[:200]}")
            with contextlib.redirect_stdout(out_chat), contextlib.redirect_stderr(err_chat):
                rc_chat = round_mod.main([
                    "--root", str(tmp), "chat", "--project", "ClipProj",
                    "--round", "1", "--base", "clip", "--model", "deepseek",
                    "--from-clipboard", "--json",
                ])
            clip_an = (tmp / "Анализ" / today / "Проекты" / "ClipProj"
                       / "Анализ ИИ чатов" / "Анализ deepseek" / "1" / "clip.txt")
            ok(rc_chat == 0 and clip_an.is_file()
               and clip_an.read_text(encoding="utf-8").strip() == "Ответ из буфера обмена",
               f"P4.006 chat --from-clipboard: rc={rc_chat} {err_chat.getvalue()} {out_chat.getvalue()[:200]}")
        finally:
            round_mod.clipboard_get = old_cg

        # 24. P4.007: dateKey — только реальная дата ДДММГГ (parse_date_key)
        for bad_key in ("999999", "321226", "310226"):
            st, _ = req("POST", "/api/round/prompt",
                        {"project": "BadDate", "dateKey": bad_key, "round": 1, "base": 1, "text": "x"})
            ok(st == 400, f"P4.007 dateKey={bad_key}: ожидался 400, получен {st}")
            ok(not (tmp / "Анализ" / bad_key).exists(),
               f"P4.007 dateKey={bad_key} создал папку в Анализ")
        st, _ = req("POST", "/api/round/analysis",
                    {"project": "BadDate", "dateKey": "999999", "round": 1, "base": 1,
                     "model": "qwen", "text": "x"})
        ok(st == 400, f"P4.007 round/analysis dateKey=999999: ожидался 400, получен {st}")
        st, data = req("POST", "/api/round/prompt",
                       {"project": "GoodDate", "dateKey": "010125", "round": 1, "base": 1, "text": "x"})
        ok(st == 200 and data.get("dateKey") == "010125"
           and (tmp / "Анализ" / "010125" / "Проекты" / "GoodDate"
                / "Промты гугл" / "1" / "1.txt").is_file(),
           f"P4.007 корректный dateKey 010125: {st} {data}")

        # 25. P4.008: карантин нормализует первую строку вердикта
        # (BOM/пробелы + регистр: «Принять» → «ПРИНЯТЬ»)
        qn = tmp / "Анализ" / today / "Проекты" / "Qnorm"
        (qn / "Промты гугл" / "1").mkdir(parents=True)
        (qn / "Вердикт opencode" / "1").mkdir(parents=True)
        qn_in = qn / "Промты гугл" / "1" / "1.txt"
        qn_in.write_text("Вход нормализации карантина\n", encoding="utf-8", newline="\n")
        qn_v = qn / "Вердикт opencode" / "1" / "1.verdict.txt"
        qn_v.write_bytes("   Принять — смешанный регистр\n\nподробности\n".encode("utf-8-sig"))
        st, data = req("POST", "/api/quarantine/export",
                       {"project": "Qnorm", "round": 1, "base": 1, "confirm": True})
        ok(st == 200, f"P4.008 карантин «Принять»: ожидался 200, получен {st} {data}")
        qn_sha = hashlib.sha256(qn_in.read_bytes()).hexdigest()
        qn_card = tmp / "quarantine" / (qn_sha + ".md")
        ok(qn_card.is_file(), "P4.008 карточка карантина для «Принять» не создана")
        card_text = qn_card.read_text(encoding="utf-8") if qn_card.is_file() else ""
        ok(card_text.startswith("# Карантин — Qnorm — ПРИНЯТЬ — СМЕШАННЫЙ РЕГИСТР"),
           f"P4.008 первая строка карточки не нормализована: {card_text.splitlines()[:1]}")
        qn_v.write_bytes("  Отклонить — не итог\n".encode("utf-8-sig"))
        st, _ = req("POST", "/api/quarantine/export",
                    {"project": "Qnorm", "round": 1, "base": 1, "confirm": True})
        ok(st == 400, f"P4.008 карантин «Отклонить»: ожидался 400, получен {st}")

        # 26. P4.012: общие cleanPastedText/clearBody/pasteFromClipboard —
        # одна константа COMMON_PASTE_JS, подставленная в оба экрана
        shared = ui.COMMON_PASTE_JS
        ok("__NOTE__" in shared and "function cleanPastedText" in shared
           and "function clearBody" in shared and "async function pasteFromClipboard" in shared,
           "P4.012 COMMON_PASTE_JS: нет общих функций/метки __NOTE__")
        for name, html, note in (("archive", ui.HTML_ARCHIVE, "setMsg"),
                                 ("queue", ui.HTML_QUEUE, "setOut")):
            ok(shared.replace("__NOTE__", note).strip() in html,
               f"P4.012 {name}: общий JS не вставлен из COMMON_PASTE_JS")
            ok(html.count("function cleanPastedText") == 1
               and html.count("function clearBody") == 1
               and html.count("async function pasteFromClipboard") == 1,
               f"P4.012 {name}: функции очистки продублированы")
        if node:
            clean_js = (
                shared + "\n"
                "const out = cleanPastedText('a\\r\\n\\r\\n\\r\\n\\r\\nb\\n"
                "Используйте код с осторожностью.\\nUse code with caution.\\n', {st:0});\n"
                "process.stdout.write(JSON.stringify(out));\n"
            )
            r_clean = subprocess.run([node, "-e", clean_js], capture_output=True, text=True,
                                     encoding="utf-8")
            ok(r_clean.returncode == 0 and json.loads(r_clean.stdout) == "a\n\n\nb",
               f"P4.012 cleanPastedText из COMMON_PASTE_JS: "
               f"{r_clean.returncode} {r_clean.stdout!r} {r_clean.stderr[:200]}")

        # 27. P4.035/P4.013: компактный agent-prompt.txt (маркеры/фразы) и
        # deny-by-default allowlist в opencode.jsonc (mcp-kb изолирован от google-ai)
        ap_raw = (HERE / "agent-prompt.txt").read_bytes()
        ap_text = ap_raw.decode("utf-8")
        ap_lines = ap_text.splitlines()
        ok(not ap_raw.startswith(b"\xef\xbb\xbf")
           and "Always write the response content in Russian." in ap_text
           and all(m in ap_lines for m in ("===VERDICT===", "===GOOGLE_PROMPT===", "===END===")),
           "P4.035 agent-prompt.txt: нет английской инструкции или строк-маркеров")
        ok("«поиск по базе не вызывался»" in ap_text
           and "«не проверено»" in ap_text
           and "«теория»" in ap_text,
           "P4.035 agent-prompt.txt: потеряны обязательные русские фразы")
        cfg = json.loads((HERE / "opencode.jsonc").read_text(encoding="utf-8"))
        agents = cfg.get("agents") or {}
        q_rules = agents["queue-readonly"]["permissions"]
        g_rules = agents["google-ai"]["permissions"]
        ok(q_rules[0] == {"action": "*", "resource": "*", "effect": "deny"}
           and g_rules[0] == {"action": "*", "resource": "*", "effect": "deny"},
           "P4.013: политика агентов не начинается с deny *")
        q_allow = {r["action"] for r in q_rules if r["effect"] == "allow"}
        ok({"read", "glob", "grep", "mcp-kb_search_docs", "mcp-kb_get_doc",
            "mcp-kb_list_docs", "mcp-kb_related_docs", "mcp-kb_check_project"} <= q_allow
           and "edit" not in q_allow and "shell" not in q_allow,
           f"P4.035 queue-readonly allowlist: {sorted(q_allow)}")
        g_allow = {r["action"] for r in g_rules if r["effect"] == "allow"}
        g_deny = {(r["action"], r["resource"]) for r in g_rules if r["effect"] == "deny"}
        ok(g_allow == {"browser", "skill"}
           and ("mcp-kb_*", "*") in g_deny and ("mcp-kb", "*") in g_deny
           and ("read", "*") in g_deny and ("shell", "*") in g_deny,
           f"P4.013 google-ai allowlist: allow={sorted(g_allow)} deny={sorted(g_deny)}")
        g_agent = agents["google-ai"]
        g_text = g_agent.get("description", "") + "\n" + g_agent.get("system", "")
        ok("https://www.google.com/" in g_text and "«Режим ИИ»" in g_text
           and "udm=50" in g_text and "aimode" not in g_text,
           "P4.014: описание google-ai не про главную Google/Режим ИИ/udm=50")
        ok("https://www.google.com/search?q=" in g_text,
           "P4.014: в google-ai нет запасного перехода /search?q=...&udm=50")
        ok(all(x in g_text for x in ("file://", "chrome://", "localhost",
                                     "127.0.0.1", "https://www.google.com/*",
                                     "https://*.google.com/*")),
           "P4.013: в google-ai не описаны запреты схем/localhost или домены google.com")

        # 28. P4.018: очистка ответа google от служебных строк, пустой ответ
        # после очистки — ошибка хода, status_missing у deepseek/mimo
        junk_text = (
            "Ответ google: тема раскрыта.\n"
            "\n"
            "Используйте код с осторожностью.\n"
            "Use code with caution.\n"
            "[browse] навигация\n"
            "browse.search(\"запрос\")\n"
            "browser.open https://example.com\n"
            "[2026-12-26 10:00:00] debug line\n"
            "127.0.0.1 - - [26/Dec/2026 10:00:00] \"GET / HTTP/1.1\" 200 -\n"
            "tools.browse.navigate(x)\n"
            "\n"
            "Итог: два тезиса.\n"
        )
        junk_file = dlg_log_dir / "junk-response.txt"
        junk_file.write_text(junk_text, encoding="utf-8", newline="\n")
        junk_only_file = dlg_log_dir / "junk-only.txt"
        junk_only_file.write_text(
            "Используйте код с осторожностью.\n[browser] x\n"
            "tools.browse.open(1)\n127.0.0.1 - - [x] \"GET /\" 200 -\n",
            encoding="utf-8", newline="\n",
        )
        os.environ["FAKE_JUNK_FILE"] = str(junk_file)
        os.environ["FAKE_OPENCODE_MODE"] = "dialog-junk"
        dialog_log.unlink(missing_ok=True)
        st, data = req("POST", "/api/dialog/start", {"question": "очистка ответа", "maxTurns": 2})
        ok(st == 202 and data["running"], f"старт dialog-junk: {st} {data}")
        d = wait_dialog()
        ok(d["turn"] == 2 and [h["who"] for h in d["history"]] == ["google", "deepseek"],
           f"dialog-junk: ходы {[h.get('who') for h in d.get('history', [])]}")
        g_txt = d["history"][0]["text"]
        ok(d["history"][0]["ok"] and "Ответ google: тема раскрыта." in g_txt
           and "Итог: два тезиса." in g_txt,
           f"P4.018: потерян полезный текст google: {g_txt!r}")
        ok(all(x not in g_txt for x in (
               "Используйте код с осторожностью", "Use code with caution",
               "[browse]", "browse.search", "browser.open", "tools.browse",
               "[2026-12-26", "127.0.0.1 - -")),
           f"P4.018: служебные строки остались в ответе google: {g_txt!r}")
        ok(d["history"][0]["status_missing"] is False,
           "у google не должно быть status_missing")
        ok(d["history"][1]["ok"] and d["history"][1]["status_missing"] is True
           and d["history"][1]["status"] == "",
           f"P4.018: deepseek без ===STATUS=== должен иметь status_missing: {d['history'][1]}")
        os.environ["FAKE_JUNK_FILE"] = str(junk_only_file)
        ok_clean, txt_clean, err_clean = ui.dialog_turn("google", "только мусор", [])
        ok(ok_clean is False and txt_clean == "" and "после очистки" in err_clean,
           f"P4.018: пустой после очистки ответ не стал ошибкой: {ok_clean} {txt_clean!r} {err_clean!r}")
        ok(ui.dialog_clean_text("deepseek", "[browser] x\nИспользуйте код с осторожностью.")
           == "[browser] x\nИспользуйте код с осторожностью.",
           "P4.018: очистка не должна трогать ответы других участников")
        ok(ui.dialog_status_token("===STATUS=== ПРИНЯТЬ") == "ПРИНЯТЬ"
           and ui.dialog_status_token("===STATUS=== ACCEPT") == "ACCEPT",
           "dialog_status_token не распознаёт маркер статуса")

        # 29. P4.031: GET /api/dialog?since=N отдаёт только хвост истории
        st, full = req("GET", "/api/dialog")
        ok(st == 200 and full["history_total"] == 2 and len(full["history"]) == 2
           and full["partial"] is False,
           f"полный /api/dialog: {st} total={full.get('history_total')} partial={full.get('partial')}")
        st, tail = req("GET", "/api/dialog?since=1")
        ok(st == 200 and tail["partial"] is True and tail["reset"] is False
           and tail["since"] == 1 and tail["history_total"] == 2
           and [h["n"] for h in tail["history"]] == [2],
           f"since=1: {st} {tail.get('history')}")
        st, zero = req("GET", "/api/dialog?since=0")
        ok(st == 200 and len(zero["history"]) == 2 and zero["partial"] is True,
           f"since=0: {st} {len(zero.get('history', []))}")
        st, empty = req("GET", "/api/dialog?since=2")
        ok(st == 200 and empty["history"] == [] and empty["history_total"] == 2
           and empty["partial"] is True and empty["reset"] is False,
           f"since=2: {st} {empty.get('history')}")
        st, reset = req("GET", "/api/dialog?since=99")
        ok(st == 200 and reset["reset"] is True and len(reset["history"]) == 2,
           f"since=99 (сброс): {st} {reset.get('history') and len(reset['history'])}")
        ok(len(json.dumps(tail, ensure_ascii=False)) < len(json.dumps(full, ensure_ascii=False)),
           "ответ с since=1 не меньше полного")
        for bad_q in ("since=abc", "since=-1", "since=1.5"):
            st, _ = req("GET", "/api/dialog?" + bad_q)
            ok(st == 400, f"{bad_q}: ожидался 400, получен {st}")
        archive_html = ui.HTML_ARCHIVE
        ok("'?since=' + since" in archive_html and "DLG_RENDERED" in archive_html
           and "Object.assign({}, DLG_LAST, s, {history: hist})" in archive_html,
           "P4.031: в UI нет инкрементального since-опроса/дописывания ходов")

        # 30. P4.019/P4.032: диалог и фоновые задачи очереди взаимно исключаются
        def wait_idle_job(timeout=40):
            deadline = time.time() + timeout
            while time.time() < deadline:
                st_j, job_j = req("GET", "/api/job")
                if st_j == 200 and not job_j["running"] and not job_j.get("queued"):
                    return job_j
                time.sleep(0.25)
            raise AssertionError("очередь задач не освободилась за отведённое время")

        wait_idle_job()
        os.environ["FAKE_OPENCODE_MODE"] = "slow"
        st, data = req("POST", "/api/dialog/start", {"question": "взаимоисключение", "maxTurns": 3})
        ok(st == 202 and data["running"], f"старт диалога для блокировки очереди: {st} {data}")
        job = {}
        deadline = time.time() + 10
        while time.time() < deadline:
            st, job = req("GET", "/api/job")
            if st == 200 and job.get("dialog_running"):
                break
            time.sleep(0.2)
        ok(job.get("dialog_running") is True and job.get("running") is False,
           f"P4.032: /api/job не показывает dialog_running: {job}")
        st, run_res = req("POST", "/api/run", {})
        ok(st == 409 and "диалог" in (run_res.get("message") or "").lower(),
           f"P4.019: /api/run во время диалога: {st} {run_res}")
        inbox_dir = tmp / "inbox"
        inbox_before = {p.name for p in inbox_dir.glob("*")} if inbox_dir.is_dir() else set()
        st, save_res = req("POST", "/api/archive/save",
                           {"project": "DlgBusy", "slug": "busy",
                            "text": "Текст во время диалога", "run": True})
        ok(st == 409 and "диалог" in (save_res.get("message") or "").lower()
           and "сохранён в архиве" in (save_res.get("message") or ""),
           f"P4.019: /api/archive/save run во время диалога: {st} {save_res}")
        inbox_after = {p.name for p in inbox_dir.glob("*")} if inbox_dir.is_dir() else set()
        ok(inbox_after == inbox_before,
           f"P4.019: копия inbox не откатилась при 409: {sorted(inbox_after - inbox_before)}")
        busy_arch = list((tmp / "Анализ").glob("*/Проекты/DlgBusy/Вход/*busy*.txt"))
        ok(len(busy_arch) == 1, f"архивная копия при 409 не найдена: {busy_arch}")
        st, pr = req("POST", "/api/round/prompt",
                     {"project": "DlgBusy", "round": 1, "base": "1",
                      "text": "Промт раунда", "run": False})
        ok(st == 200, f"сохранение промта раунда: {st} {pr}")
        st, rr = req("POST", "/api/round/prompt",
                     {"project": "DlgBusy", "round": 1, "base": "1",
                      "text": "Промт раунда", "run": True})
        ok(st == 409 and "диалог" in (rr.get("message") or "").lower(),
           f"P4.019: запуск раунда во время диалога: {st} {rr}")
        st, ar = req("POST", "/api/round/auto",
                     {"project": "DlgBusy", "round": 1, "base": "1",
                      "maxRounds": 1})
        ok(st == 409 and "диалог" in (ar.get("message") or "").lower(),
           f"P4.019: авто-этапы во время диалога: {st} {ar}")
        inbox_after2 = {p.name for p in inbox_dir.glob("*")} if inbox_dir.is_dir() else set()
        ok(inbox_after2 == inbox_before,
           f"P4.019: раунд/авто оставили копию в inbox при 409: {sorted(inbox_after2 - inbox_before)}")
        st, stop_res = req("POST", "/api/dialog/stop", {})
        ok(st == 202, f"стоп диалога: {st} {stop_res}")
        d = wait_dialog()
        ok("остановлено" in d["stop_reason"], f"причина остановки диалога: {d['stop_reason']}")
        st, job = req("GET", "/api/job")
        ok(st == 200 and job.get("dialog_running") is False,
           f"P4.032: dialog_running не сброшен после диалога: {job.get('dialog_running')}")
        st, run_res = req("POST", "/api/run", {})
        ok(st == 202 and run_res.get("job_id"), f"запуск фоновой задачи: {st} {run_res}")
        st, dlg_res = req("POST", "/api/dialog/start", {"question": "во время очереди", "maxTurns": 2})
        ok(st == 409 and "задача очереди" in (dlg_res.get("message") or ""),
           f"P4.019: диалог во время задачи очереди: {st} {dlg_res}")
        st, job = req("GET", "/api/job")
        ok(job.get("dialog_running") is False and job.get("running") is True,
           f"P4.032: во время задачи очереди dialog_running={job.get('dialog_running')} "
           f"running={job.get('running')}")
        wait_job()
        wait_idle_job()
        os.environ["FAKE_OPENCODE_MODE"] = ""

        # 30б. AQ-036–AQ-038: монотонный NEXT_JOB_ID, резервация слота до
        # записи в inbox и атомарный снимок /api/job + /api/health под JOB_LOCK.
        with ui.JOB_LOCK:
            ui.NEXT_JOB_ID = max(ui.NEXT_JOB_ID, 100)
            ui.CURRENT_JOB["id"] = 7  # старый расчёт дал бы id=8
            expected_mono = ui.NEXT_JOB_ID + 1
        st, mono1 = req("POST", "/api/run", {})
        ok(st == 202 and mono1.get("job_id") == expected_mono,
           f"AQ-036: job_id не от монотонного счётчика: {st} {mono1}, "
           f"ожидался {expected_mono}")
        job = wait_job()
        wait_idle_job()
        ok(job.get("id") == expected_mono,
           f"AQ-036: CURRENT_JOB.id={job.get('id')}, ожидался {expected_mono}")
        with ui.JOB_LOCK:
            next_mono = ui.NEXT_JOB_ID + 1
        st, mono2 = req("POST", "/api/run", {})
        ok(st == 202 and mono2.get("job_id") == next_mono,
           f"AQ-036: следующий job_id не монотонный: {st} {mono2}, "
           f"ожидался {next_mono}")
        wait_job()
        wait_idle_job()

        reserved_ok, reserved_reason = ui.reserve_background_job()
        ok(reserved_ok, f"AQ-037: слот не зарезервирован: {reserved_reason}")
        try:
            st, dlg_res = req("POST", "/api/dialog/start",
                              {"question": "резерв слота", "maxTurns": 1})
            ok(st == 409 and "задача очереди" in (dlg_res.get("message") or ""),
               f"AQ-037: диалог не видит зарезервированный слот: {st} {dlg_res}")
        finally:
            ui.release_job_reservation()
        with ui.JOB_LOCK:
            ok(ui.JOB_RESERVED == 0,
               f"AQ-037: утечка резервации JOB_RESERVED={ui.JOB_RESERVED}")

        os.environ["FAKE_OPENCODE_MODE"] = "slow"
        st, busy1 = req("POST", "/api/run", {})
        st2, busy2 = req("POST", "/api/run", {})
        ok(st == 202 and st2 == 202
           and busy2.get("job_id") == busy1.get("job_id", 0) + 1,
           f"AQ-036/037: очередь не набрана: {st} {busy1} / {st2} {busy2}")
        old_max37 = ui.MAX_JOB_QUEUE
        inbox_writes37 = []
        orig_atomic_write = ui.atomic_write

        def spy_atomic_write(path, content):
            try:
                p = Path(path)
                if p.parent == ui.INBOX:
                    inbox_writes37.append(p.name)
            except TypeError:
                pass
            return orig_atomic_write(path, content)

        ui.atomic_write = spy_atomic_write
        try:
            ui.MAX_JOB_QUEUE = 1  # running=1 + queue=1 → новые запуски 409
            inbox_dir37 = tmp / "inbox"
            inbox_before37 = ({p.name for p in inbox_dir37.glob("*")}
                              if inbox_dir37.is_dir() else set())
            qmap_path37 = tmp / "queue-map.json"
            qmap_before37 = (qmap_path37.read_bytes()
                             if qmap_path37.is_file() else None)
            st_a, data_a = req("POST", "/api/archive/save", {
                "project": "Lock37", "slug": "busy37",
                "text": "Текст AQ-037 archive", "run": True,
            })
            st_p, data_p = req("POST", "/api/round/prompt", {
                "project": "Lock37", "round": 1, "base": "1",
                "text": "Промт AQ-037", "run": False,
            })
            st_r, data_r = req("POST", "/api/round/prompt", {
                "project": "Lock37", "round": 1, "base": "1",
                "text": "Промт AQ-037", "run": True,
            })
            st_s, data_s = req("POST", "/api/save", {
                "slug": "busy37save", "text": "Текст AQ-037 save", "run": True,
            })
            inbox_after37 = ({p.name for p in inbox_dir37.glob("*")}
                             if inbox_dir37.is_dir() else set())
            qmap_after37 = (qmap_path37.read_bytes()
                            if qmap_path37.is_file() else None)
        finally:
            ui.atomic_write = orig_atomic_write
            ui.MAX_JOB_QUEUE = old_max37
        ok(st_a == 409 and "переполнена" in (data_a.get("message") or "")
           and "сохранён в архиве" in (data_a.get("message") or "")
           and "не создана" in (data_a.get("message") or ""),
           f"AQ-037: archive/save не отклонил запуск до inbox: {st_a} {data_a}")
        ok(st_p == 200, f"AQ-037: подготовка промта: {st_p} {data_p}")
        ok(st_r == 409 and "переполнена" in (data_r.get("message") or ""),
           f"AQ-037: round/prompt run=true: {st_r} {data_r}")
        ok(st_s == 409 and "переполнена" in (data_s.get("message") or ""),
           f"AQ-037: /api/save run=true: {st_s} {data_s}")
        ok(not inbox_writes37 and inbox_after37 == inbox_before37,
           f"AQ-037: отклонённый запуск писал в inbox: {inbox_writes37} "
           f"{sorted(inbox_after37 - inbox_before37)}")
        ok(qmap_after37 == qmap_before37,
           "AQ-037: отклонённый round/run изменил queue-map.json")
        arch37 = list((tmp / "Анализ").glob("*/Проекты/Lock37/Вход/*busy37*.txt"))
        ok(len(arch37) == 1,
           f"AQ-037: архивная копия при 409 не сохранена: {arch37}")
        with ui.JOB_LOCK:
            ok(ui.JOB_RESERVED == 0,
               f"AQ-037: JOB_RESERVED после отказов = {ui.JOB_RESERVED}")
        wait_job()
        wait_idle_job()
        os.environ["FAKE_OPENCODE_MODE"] = ""

        lock_seen38 = []
        orig_dialog_is_running = ui.dialog_is_running

        def spy_dialog_is_running():
            lock_seen38.append(ui.JOB_LOCK.locked())
            return orig_dialog_is_running()

        ui.dialog_is_running = spy_dialog_is_running
        try:
            hp38 = ui.health_payload()
            st_j38, job_snap38 = req("GET", "/api/job")
        finally:
            ui.dialog_is_running = orig_dialog_is_running
        ok(st_j38 == 200 and lock_seen38 and all(lock_seen38),
           f"AQ-038: dialog_is_running читается вне JOB_LOCK: "
           f"st={st_j38} lock_seen={lock_seen38}")
        ok("dialogRunning" in hp38 and job_snap38.get("dialog_running") is False,
           f"AQ-038: /api/health или /api/job без состояния диалога: "
           f"{hp38.get('dialogRunning')!r} {job_snap38.get('dialog_running')!r}")

        # 31. P4.020: общий дедлайн диалога и завершение дерева процесса при «Стоп»
        os.environ["DIALOG_TOTAL_TIMEOUT"] = "2"
        os.environ["FAKE_OPENCODE_MODE"] = "slow"
        t0 = time.time()
        st, data = req("POST", "/api/dialog/start", {"question": "общий дедлайн", "maxTurns": 5})
        ok(st == 202, f"старт диалога с дедлайном: {st} {data}")
        d = wait_dialog(timeout=30)
        elapsed = time.time() - t0
        ok("общий дедлайн" in d["stop_reason"],
           f"P4.020: ожидался общий дедлайн, получено {d['stop_reason']!r}")
        ok(d["turn"] == 1 and elapsed < 8,
           f"P4.020: дедлайн не остановил петлю вовремя: turn={d['turn']} elapsed={elapsed:.1f}s")
        ok(d["history"][0]["ok"] is False and d["history"][0]["skipped"] is True,
           f"P4.020: ход по дедлайну должен быть пропущен: {d['history'][0]}")
        if old_total_timeout is None:
            os.environ.pop("DIALOG_TOTAL_TIMEOUT", None)
        else:
            os.environ["DIALOG_TOTAL_TIMEOUT"] = old_total_timeout
        ok(abs(ui.dialog_total_timeout() - float(ui.DIALOG_TOTAL_TIMEOUT)) < 0.01,
           "dialog_total_timeout не возвращается к DIALOG_TOTAL_TIMEOUT без env")
        child_pid_file = dlg_log_dir / "dialog-child.pid"
        child_pid_file.unlink(missing_ok=True)
        os.environ["FAKE_CHILD_PID"] = str(child_pid_file)
        os.environ["FAKE_OPENCODE_MODE"] = "dialog-child"
        st, data = req("POST", "/api/dialog/start",
                       {"question": "убить дерево", "maxTurns": 1, "order": ["deepseek"]})
        ok(st == 202, f"старт dialog-child: {st} {data}")
        child_pid = ""
        deadline = time.time() + 25
        while time.time() < deadline:
            if child_pid_file.is_file():
                child_pid = child_pid_file.read_text(encoding="ascii", errors="replace").strip()
                if child_pid.isdigit():
                    break
            time.sleep(0.2)
        ok(child_pid.isdigit(), f"дочерний ping не запустился/не записал PID: {child_pid!r}")
        t0 = time.time()
        st, stop_res = req("POST", "/api/dialog/stop", {})
        ok(st == 202 and "прерван" in (stop_res.get("message") or ""),
           f"P4.020: stop_dialog не сообщил о прерывании хода: {st} {stop_res}")
        d = wait_dialog(timeout=15)
        ok(time.time() - t0 < 8, "P4.020: остановка диалога ждала завершения дочернего процесса")
        ok("остановлено" in d["stop_reason"] and d["history"]
           and d["history"][0]["ok"] is False,
           f"P4.020: ход после стопа: {d['stop_reason']} {d['history']}")
        gone = False
        deadline = time.time() + 8
        while time.time() < deadline:
            tl = subprocess.run(["tasklist", "/FI", f"PID eq {child_pid}", "/NH", "/FO", "CSV"],
                                capture_output=True, text=True, errors="replace")
            if f'"{child_pid}"' not in tl.stdout:
                gone = True
                break
            time.sleep(0.3)
        ok(gone, f"P4.020: дочерний ping PID {child_pid} пережил stop_dialog")
        os.environ["FAKE_OPENCODE_MODE"] = ""
        os.environ.pop("FAKE_CHILD_PID", None)
        child_pid_file.unlink(missing_ok=True)

        # 32. P4.021/P4.028: модели участников, порядок и локальный ollama
        os.environ["FAKE_OPENCODE_MODE"] = "dialog"
        dialog_log.unlink(missing_ok=True)
        st, data = req("POST", "/api/dialog/start", {
            "question": "модели", "maxTurns": 2, "order": ["deepseek", "google"],
            "models": {"deepseek": "opencode/test-model-ds",
                       "google": "opencode/test-model-g"},
        })
        ok(st == 202 and data["models"] == ["opencode/test-model-ds", "opencode/test-model-g"],
           f"P4.021: старт с моделями: {st} {data.get('models')}")
        d = wait_dialog()
        ok([h["who"] for h in d["history"]] == ["deepseek", "google"],
           f"P4.021: порядок ходов: {[h['who'] for h in d['history']]}")
        ok([h["model"] for h in d["history"]]
           == ["opencode/test-model-ds", "opencode/test-model-g"],
           f"P4.021: модели ходов: {[h['model'] for h in d['history']]}")
        logged = [ln.split() for ln in
                  dialog_log.read_text(encoding="utf-8", errors="replace").splitlines()
                  if ln.strip()]
        ok(logged == [["queue-readonly", "opencode/test-model-ds"],
                      ["google-ai", "opencode/test-model-g"]],
           f"P4.021: фейк получил других агента/модель: {logged}")
        for bad_models in ([], {"deepseek": 123}, {"deepseek": ""},
                           {"deepseek": "bad model"}, {"gpt": "opencode/x"},
                           {"": "opencode/x"}):
            st, _ = req("POST", "/api/dialog/start", {"question": "тема", "models": bad_models})
            ok(st == 400, f"P4.021: models={bad_models!r}: ожидался 400, получен {st}")
        ok(ui.DIALOG_ORDER == ("google", "deepseek", "mimo") and "ollama" not in ui.DIALOG_ORDER,
           f"P4.028: ollama не должен входить в порядок по умолчанию: {ui.DIALOG_ORDER}")
        dialog_log.unlink(missing_ok=True)
        st, data = req("POST", "/api/dialog/start", {
            "question": "локальный запасной", "maxTurns": 1, "order": ["ollama"]})
        ok(st == 202, f"P4.028: старт с ollama: {st} {data}")
        d = wait_dialog()
        h0 = d["history"][0]
        ok(h0["who"] == "ollama" and h0["agent"] == "queue-readonly"
           and h0["model"] == ui.DIALOG_MODELS["ollama"]
           and "ollama" in h0["label"].lower(),
           f"P4.028: ход ollama: {h0}")
        logged = [ln.split() for ln in
                  dialog_log.read_text(encoding="utf-8", errors="replace").splitlines()
                  if ln.strip()]
        ok(logged == [["queue-readonly", ui.DIALOG_MODELS["ollama"]]],
           f"P4.028: фейк получил {logged}")
        st, data = req("POST", "/api/dialog/start", {"question": "умолчания", "maxTurns": 1})
        ok(st == 202, f"старт с умолчаниями: {st} {data}")
        d = wait_dialog()
        ok(d["history"][0]["who"] == "google"
           and d["history"][0]["model"] == ui.DIALOG_MODELS["google"]
           and d["order"] == ["google", "deepseek", "mimo"]
           and d["models"] == [ui.DIALOG_MODELS[x] for x in ui.DIALOG_ORDER],
           f"P4.021: модели/порядок не сбросились к умолчаниям: {d['order']} {d['models']}")
        ok(ui.DIALOG["models"] == {}, f"P4.021: DIALOG['models'] не очищен: {ui.DIALOG['models']}")
        os.environ["FAKE_OPENCODE_MODE"] = ""
        for needle in ('id="dlg-order"', 'id="dlg-model-google"', 'id="dlg-model-deepseek"',
                       'id="dlg-model-mimo"', 'id="dlg-model-ollama"', 'id="dlg-context"',
                       "const payload = {question: q, maxTurns: mt ? Number(mt) : null,",
                       "if (order.length) payload.order = order;"):
            ok(needle in archive_html, f"P4.021/P4.025: в HTML_ARCHIVE нет {needle!r}")
        # P4.021: value пустой, дефолты — в placeholder из Python-констант
        order_tag = (f'<input id="dlg-order" value="" '
                     f'placeholder="{",".join(ui.DIALOG_ORDER)}"')
        ok(order_tag in archive_html,
           f"dlg-order: ожидался пустой value и placeholder из DIALOG_ORDER: {order_tag}")
        for w, m in ui.DIALOG_MODELS.items():
            model_tag = f'<input id="dlg-model-{w}" value="" placeholder="{m}"'
            ok(model_tag in archive_html,
               f"dlg-model-{w}: ожидался пустой value и placeholder из DIALOG_MODELS: {model_tag}")
        ok('value="opencode/' not in archive_html and 'value="ollama/' not in archive_html
           and "__DLG_" not in archive_html,
           "P4.021: в HTML_ARCHIVE остались захардкоженные value моделей или неподставленный плейсхолдер")

        # 32б. round.py dialog: --models, --order ollama, --include-context (CLI)
        cli_env = os.environ.copy()
        cli_env["FAKE_OPENCODE_MODE"] = "dialog"
        cli_log_dir = Path(tempfile.mkdtemp(prefix="ai-queue-cli-dlg-logs-"))
        try:
            cli_env["DIALOG_LOG_DIR"] = str(cli_log_dir)
            r_cli = subprocess.run(
                [sys.executable, "-B", str(HERE / "round.py"), "--root", str(tmp),
                 "dialog", "--question", "cli-модели", "--max-turns", "1",
                 "--order", "ollama", "--models", "ollama=ollama/test-cli:1",
                 "--include-context", "--timeout", "60", "--json"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", env=cli_env,
            )
            ok(r_cli.returncode == 0,
               f"round.py dialog: rc={r_cli.returncode} {r_cli.stderr[:300]}")
            out_txt = r_cli.stdout
            jtxt = out_txt[out_txt.index("{"):] if "{" in out_txt else ""
            cli_state = json.loads(jtxt) if jtxt else {}
            ch0 = (cli_state.get("history") or [{}])[0]
            ok(ch0.get("who") == "ollama" and ch0.get("model") == "ollama/test-cli:1"
               and cli_state.get("include_context") is True,
               f"P4.021/P4.025: JSON round.py dialog: {cli_state.get('models')} {ch0}")
            cli_logs = sorted(cli_log_dir.glob("*_t01_ollama.log"))
            ok(len(cli_logs) == 1,
               f"P4.025: лог CLI-хода не найден: {[p.name for p in cli_log_dir.glob('*')]}")
            if cli_logs:
                cli_log_txt = cli_logs[0].read_text(encoding="utf-8")
                ok("Контекст проекта (снимок на старте диалога" in cli_log_txt
                   and "- agent-prompt.txt" in cli_log_txt
                   and "Reliability rules" in cli_log_txt,
                   "P4.025: в промте CLI-диалога нет контекста проекта или правил достоверности")
                ok("- inbox/" not in cli_log_txt and "Анализ/" not in cli_log_txt,
                   "P4.025: в контекст проекта попали runtime-каталоги")
        finally:
            shutil.rmtree(cli_log_dir, ignore_errors=True)

        # 33. P4.025/P4.034: includeContext только читает ROOT; правила достоверности
        built_plain = ui.dialog_prompt("deepseek", "тема", [])
        ok("Reliability rules:" in built_plain and "«не проверено»" in built_plain
           and "«теория»" in built_plain and "«поиск по базе не вызывался»" in built_plain,
           "P4.034: в промте нет блока правил достоверности/русских пометок")
        ok("Контекст проекта" not in built_plain,
           "P4.025: контекст проекта попал в промт без includeContext")
        ctx = ui.dialog_project_context()
        ok("Файлы (относительно корня очереди):" in ctx and "- agent-prompt.txt" in ctx
           and "- feed.ps1" in ctx,
           f"P4.025: снимок проекта без файлов ROOT: {ctx[:300]}")
        ok("- inbox/" not in ctx and "Анализ/" not in ctx and "feed.lock" not in ctx,
           f"P4.025: в снимок проекта попали runtime-файлы/каталоги: {ctx[:500]}")
        ok(len(ctx) <= ui.DIALOG_CONTEXT_MAX_CHARS + 32,
           f"P4.025: контекст проекта не ограничен по размеру: {len(ctx)}")
        before_ctx = snapshot()
        os.environ["FAKE_OPENCODE_MODE"] = "dialog-google-fail"
        dialog_log.unlink(missing_ok=True)
        st, data = req("POST", "/api/dialog/start", {
            "question": "контекст проекта", "maxTurns": 1,
            "order": ["deepseek"], "includeContext": True})
        ok(st == 202 and data.get("include_context") is True,
           f"P4.025: старт с includeContext: {st} {data.get('include_context')}")
        d = wait_dialog()
        ok(d["include_context"] is True and d["history"][0]["ok"],
           f"P4.025: ход с контекстом не прошёл: {d['history']}")
        captured_ctx = dialog_log.read_text(encoding="utf-8", errors="replace")
        ok("Контекст проекта (снимок на старте диалога" in captured_ctx
           and "- agent-prompt.txt" in captured_ctx,
           "P4.025: контекст проекта не попал в промт хода")
        ok("Reliability rules:" in captured_ctx and "«не проверено»" in captured_ctx,
           "P4.034: в промте хода нет правил достоверности")
        after_ctx = snapshot()
        ok(after_ctx == before_ctx,
           f"P4.025: includeContext изменил файлы ROOT: {sorted(after_ctx - before_ctx)}")
        dialog_log.unlink(missing_ok=True)
        st, data = req("POST", "/api/dialog/start", {
            "question": "без контекста", "maxTurns": 1, "order": ["deepseek"]})
        ok(st == 202, f"старт без includeContext: {st} {data}")
        d = wait_dialog()
        captured_noctx = dialog_log.read_text(encoding="utf-8", errors="replace")
        ok("Контекст проекта (снимок на старте диалога" not in captured_noctx,
           "P4.025: контекст проекта попал в промт без includeContext")
        ok(d.get("include_context") is False,
           f"include_context не сброшен: {d.get('include_context')}")
        os.environ["FAKE_OPENCODE_MODE"] = ""
        after_noctx = snapshot()
        ok(after_noctx == before_ctx,
           f"P4.025: диалог без контекста изменил файлы ROOT: {sorted(after_noctx - before_ctx)}")

        # 34. P4.022/P4.033/P4.031/P4.032: UI — экспорт на клиенте, confirm,
        # инкрементальное дописывание ходов, индикатор dialog_running на /queue
        archive_html = ui.HTML_ARCHIVE
        queue_html = ui.HTML_QUEUE
        part_export = archive_html[archive_html.index("// P4.022"):
                                   archive_html.index("function dialogRender")]
        part_render = archive_html[archive_html.index("function dialogRender"):
                                   archive_html.index("async function dialogRefresh")]
        ok(all(x in part_export for x in ("new Blob(", "URL.createObjectURL(",
                                         "URL.revokeObjectURL(", "a.download", "a.click()",
                                         "dialogTranscript(")),
           "P4.022: в UI нет клиентского экспорта через Blob/<a download>")
        ok("fetch(" not in part_export and "/api/" not in part_export,
           "P4.022: экспорт транскрипта не должен обращаться к серверу")
        start_src = archive_html[archive_html.index("async function dialogStart"):
                                 archive_html.index("async function dialogStop")]
        ok("confirm(" in start_src
           and start_src.index("confirm(") < start_src.index("fetch('/api/dialog/start'"),
           "P4.033: нет confirm() перед повторным стартом диалога")
        ok(archive_html.count("dialogExport('md')") == 1
           and archive_html.count("dialogExport('txt')") == 1
           and "Скачать .md" in archive_html and "Скачать .txt" in archive_html,
           "P4.022: нет кнопок скачивания .md/.txt")
        ok("'/api/round/auto'].indexOf(url) >= 0" in archive_html,
           "AQ-034: postJson не вызывает clearDraft() после успешного /api/round/auto")
        ok('id="dlg-state"' in queue_html and "dialog_running" in queue_html
           and "refreshActivity" in queue_html
           and "setInterval(refreshActivity, 3000)" in queue_html,
           "P4.032: на /queue нет индикатора dialog_running")
        node = shutil.which("node")
        if node:
            export_js = r'''
let DLG_LAST = {question: 'Тема экспорта', turn: 1, max_turns: 1, labels: ['deepseek flash'], stop_reason: 'лимит ходов', history: [{n: 1, who: 'deepseek', label: 'deepseek flash', model: 'opencode/m', ok: true, text: 'Ответ модели', status_missing: true}]};
let DLG_RENDERED = 0;
let saved = {};
const blobs = [];
let clicked = null;
function setMsg(t){ saved.msg = t; }
global.Blob = class { constructor(parts, opts){ this.text = parts.join(''); this.type = opts && opts.type; blobs.push(this); } };
global.URL = { createObjectURL: b => 'blob:test', revokeObjectURL: u => { saved.revoked = u; } };
global.document = {
  getElementById: () => null,
  createElement: tag => ({ tag, click(){ clicked = this; }, remove(){ saved.removed = true; } }),
  body: { appendChild(a){ saved.appended = a; } }
};
global.setTimeout = (fn) => { fn(); };
''' + part_export + r'''
dialogExport('md');
if (!blobs[0] || blobs[0].type !== 'text/markdown;charset=utf-8') throw new Error('md blob');
const md = blobs[0].text;
if (!md.startsWith('# Диалог: Тема экспорта') || md.split('--- Ход 1: deepseek flash (opencode/m) ---').length !== 2
    || !md.includes('Ответ модели') || !md.includes('[нет маркера ===STATUS===]')) throw new Error('md content: ' + md);
if (!clicked || clicked.href !== 'blob:test' || !/^dialog-.*\.md$/.test(clicked.download)) throw new Error('md anchor: ' + JSON.stringify(clicked));
if (!saved.msg.includes('сохранён на клиенте')) throw new Error('md msg');
dialogExport('txt');
if (!blobs[1] || !blobs[1].type.startsWith('text/plain') || !/^dialog-.*\.txt$/.test(clicked.download)) throw new Error('txt export');
if (!blobs[1].text.startsWith('Диалог: Тема экспорта')) throw new Error('txt content');
console.log('EXPORT_OK');
'''
            render_js = r'''
let DLG_LAST = null;
let DLG_RENDERED = 0;
const outEl = { textContent: '' };
const stEl = { textContent: '' };
global.document = { getElementById: id => id === 'dlg-out' ? outEl : (id === 'dlg-status' ? stEl : null) };
''' + part_export + part_render + r'''
const mk = (n) => ({n: n, who: 'deepseek', label: 'deepseek flash', model: 'opencode/m', ok: true, text: 'текст-хода-' + n});
dialogRender({partial: true, reset: false, running: true, question: 'q', turn: 2, max_turns: 9, labels: ['deepseek flash'], history: [mk(1), mk(2)], history_total: 2});
if ((outEl.textContent.match(/текст-хода-1/g) || []).length !== 1 || !outEl.textContent.includes('текст-хода-2')) throw new Error('render1: ' + outEl.textContent);
dialogRender({partial: true, reset: false, running: false, question: 'q', turn: 3, max_turns: 9, labels: ['deepseek flash'], history: [mk(3)], history_total: 3, stop_reason: 'лимит ходов'});
const txt = outEl.textContent;
if ((txt.match(/текст-хода-1/g) || []).length !== 1 || (txt.match(/текст-хода-2/g) || []).length !== 1
    || !txt.includes('текст-хода-3') || txt.indexOf('текст-хода-1') > txt.indexOf('текст-хода-3')) throw new Error('render2: ' + txt);
if (!stEl.textContent.includes('Стоп: лимит ходов')) throw new Error('status: ' + stEl.textContent);
console.log('INCREMENTAL_OK');
'''
            part_draft = archive_html[archive_html.index("function normBaseClient"):
                                      archive_html.index("function saveRoundPrompt")]
            part_copy = archive_html[archive_html.index("function attachPreCopyButtons"):
                                     archive_html.index("const modal = document.getElementById('modal')")]
            part_scroll = archive_html[archive_html.index("function dialogEntryText"):
                                       archive_html.index("async function dialogRefresh")]
            draft_js = r'''
const els = {
  project: {value: 'P'}, round: {value: '1'}, base: {value: 'note.txt'},
  model: {value: 'qwen'}, body: {value: ''}, 'path-preview': {textContent: ''}
};
global.document = {getElementById: id => els[id] || null};
const store = {};
global.localStorage = {
  getItem: k => Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null,
  setItem: (k, v) => { store[k] = String(v); },
  removeItem: k => { delete store[k]; }
};
const MODELS = [{key: 'qwen', folder: 'Анализ qwen'}];
let DATA = [{project: 'P', round: 3}, {project: 'P', round: 5}, {project: 'Other', round: 9}];
let ROUND_TOUCHED = false;
let ACTIVE_DRAFT_KEY = '';
''' + part_draft + r'''
if (draftKey() !== 'ai-queue:draft:P|1|note') throw new Error('draftKey: ' + draftKey());
els.body.value = 'Черновик ответа';
saveDraft();
if (store['ai-queue:draft:P|1|note'] !== 'Черновик ответа') throw new Error('saveDraft');
els.body.value = '';
restoreDraft();
if (els.body.value !== 'Черновик ответа') throw new Error('restoreDraft: ' + els.body.value);
clearDraft();
if (Object.keys(store).length !== 0) throw new Error('clearDraft');
els.body.value = '';
saveDraft();
if (Object.keys(store).length !== 0) throw new Error('saveDraft empty must remove');
els.round.value = '1';
els.base.value = '1.TXT';
suggestNextRound();
if (els.round.value !== '6') throw new Error('suggestNextRound max+1: ' + els.round.value);
const bs = String.fromCharCode(92);
const wantPath = 'Промты гугл' + bs + '6' + bs + '1.txt';
if (!els['path-preview'].textContent.includes(wantPath)
    || !els['path-preview'].textContent.includes('Анализ qwen' + bs + '6' + bs + '1.txt'))
  throw new Error('path-preview: ' + els['path-preview'].textContent);
ROUND_TOUCHED = true;
els.round.value = '7';
suggestNextRound();
if (els.round.value !== '7') throw new Error('ROUND_TOUCHED ignored');
els.project.value = 'P';
els.round.value = '1';
els.base.value = '1';
ACTIVE_DRAFT_KEY = draftKey();
els.body.value = 'Черновик P раунд 1';
store['ai-queue:draft:Other|2|2'] = 'Черновик Other раунд 2';
els.project.value = 'Other';
els.round.value = '2';
els.base.value = '2';
switchDraftContext();
if (store['ai-queue:draft:P|1|1'] !== 'Черновик P раунд 1')
  throw new Error('switchDraftContext did not save previous key');
if (els.body.value !== 'Черновик Other раунд 2')
  throw new Error('switchDraftContext did not restore next key: ' + els.body.value);
els.round.value = '3';
els.base.value = '3';
switchDraftContext();
if (store['ai-queue:draft:Other|2|2'] !== 'Черновик Other раунд 2')
  throw new Error('switchDraftContext overwrote Other|2|2');
if (els.body.value !== '')
  throw new Error('switchDraftContext did not clear body for empty key: ' + els.body.value);
console.log('UX_HELPERS_OK');
'''
            copy_js = r'''
let copied = null;
Object.defineProperty(global, 'navigator', {
  value: {clipboard: {writeText: t => { copied = t; }}},
  configurable: true
});
function makeEl(tag){
  const el = {tag, className: '', textContent: '', listeners: {}, children: [],
    classList: {contains: c => el.className.split(/\s+/).includes(c)},
    addEventListener: (ev, fn) => { el.listeners[ev] = fn; },
    appendChild: c => {
      if (c.parentNode && c.parentNode !== el && c.parentNode.children) {
        const old = c.parentNode.children.indexOf(c);
        if (old >= 0) c.parentNode.children.splice(old, 1);
      }
      el.children.push(c);
      c.parentNode = el;
    },
    insertBefore: (n, ref) => {
      if (n.parentNode && n.parentNode !== el && n.parentNode.children) {
        const old = n.parentNode.children.indexOf(n);
        if (old >= 0) n.parentNode.children.splice(old, 1);
      }
      const i = el.children.indexOf(ref);
      el.children.splice(i < 0 ? el.children.length : i, 0, n);
      n.parentNode = el;
    }
  };
  return el;
}
global.document = {createElement: tag => makeEl(tag)};
''' + part_copy + r'''
const parent = makeEl('div');
const pre = makeEl('pre');
pre.textContent = 'Текст <pre> & "кавычки"';
parent.children.push(pre);
pre.parentNode = parent;
const container = {querySelectorAll: () => [pre]};
attachPreCopyButtons(container);
if (parent.children.length !== 1 || parent.children[0].className !== 'pre-wrap')
  throw new Error('pre-wrap not inserted');
const wrap = parent.children[0];
const btn = wrap.children.find(c => c.className === 'pre-copy');
if (!btn || btn.textContent !== 'Копировать' || typeof btn.listeners.click !== 'function')
  throw new Error('copy button missing');
btn.listeners.click();
if (copied !== pre.textContent) throw new Error('copied text mismatch: ' + copied);
attachPreCopyButtons(container);
if (parent.children.length !== 1) throw new Error('double wrap');
console.log('COPY_OK');
'''
            scroll_js = r'''
let DLG_LAST = null;
let DLG_RENDERED = 0;
const outEl = {textContent: '', scrollHeight: 1000, scrollTop: 0, clientHeight: 200};
const stEl = {textContent: ''};
global.document = {getElementById: id => id === 'dlg-out' ? outEl
  : (id === 'dlg-status' ? stEl : null)};
''' + part_scroll + r'''
const mk = n => ({n: n, who: 'deepseek', label: 'deepseek flash', model: 'm', ok: true, text: 'т-' + n});
dialogRender({partial: false, reset: true, running: true, question: 'q', turn: 1,
              max_turns: 9, labels: ['x'], history: [mk(1)]});
if (outEl.scrollTop !== 0) throw new Error('initial scroll jumped: ' + outEl.scrollTop);
outEl.scrollTop = outEl.scrollHeight - outEl.clientHeight;
dialogRender({partial: true, running: true, turn: 1, max_turns: 9,
              labels: ['x'], history: [mk(2)]});
if (outEl.scrollTop !== outEl.scrollHeight) throw new Error('bottom scroll: ' + outEl.scrollTop);
outEl.scrollTop = 100;
dialogRender({partial: true, running: true, turn: 1, max_turns: 9,
              labels: ['x'], history: [mk(3)]});
if (outEl.scrollTop !== 100) throw new Error('scrolled while reading: ' + outEl.scrollTop);
console.log('SCROLL_OK');
'''
            for hname, hsrc, marker in (("ui-export-harness.js", export_js, "EXPORT_OK"),
                                        ("ui-render-harness.js", render_js, "INCREMENTAL_OK"),
                                        ("ui-draft-harness.js", draft_js, "UX_HELPERS_OK"),
                                        ("ui-copy-harness.js", copy_js, "COPY_OK"),
                                        ("ui-scroll-harness.js", scroll_js, "SCROLL_OK")):
                hfile = dlg_log_dir / hname
                hfile.write_text(hsrc, encoding="utf-8", newline="\n")
                r_h = subprocess.run([node, str(hfile)], capture_output=True, text=True,
                                     encoding="utf-8", errors="replace")
                ok(r_h.returncode == 0 and marker in r_h.stdout,
                   f"{hname}: rc={r_h.returncode} {r_h.stdout.strip()} {r_h.stderr[:400]}")
            part_post = archive_html[archive_html.index("async function postJson"):
                                      archive_html.index("async function exportQuarantine")]
            post_js = r'''
let cleared = 0;
let fetchedStatus = 200;
let pollTimer = null;
function setMsg(t){}
function clearDraft(){ cleared += 1; }
async function loadArchive(){}
global.fetch = async (url, opts) => ({
  status: fetchedStatus,
  ok: fetchedStatus >= 200 && fetchedStatus < 300,
  json: async () => ({message: 'ok'})
});
''' + part_post + r'''
(async () => {
  for (const url of ['/api/archive/save', '/api/save', '/api/round/prompt',
                     '/api/round/analysis', '/api/round/next', '/api/round/auto']) {
    fetchedStatus = 200;
    await postJson(url, {});
  }
  if (cleared !== 6) throw new Error('clearDraft not called for success: ' + cleared);
  fetchedStatus = 200;
  await postJson('/api/other', {});
  if (cleared !== 6) throw new Error('clearDraft called for unknown URL');
  fetchedStatus = 400;
  await postJson('/api/round/auto', {});
  if (cleared !== 6) throw new Error('clearDraft called for failed /api/round/auto');
  console.log('DRAFT_AUTO_OK');
})().catch(e => { console.error(e); process.exit(2); });
'''
            hfile = dlg_log_dir / "ui-draft-auto-harness.js"
            hfile.write_text(post_js, encoding="utf-8", newline="\n")
            r_h = subprocess.run([node, str(hfile)], capture_output=True, text=True,
                                 encoding="utf-8", errors="replace")
            ok(r_h.returncode == 0 and "DRAFT_AUTO_OK" in r_h.stdout,
               f"AQ-034 ui-draft-auto-harness.js: rc={r_h.returncode} "
               f"{r_h.stdout.strip()} {r_h.stderr[:400]}")

        # 35. Понятная ошибка при отсутствии каталога ROOT вместо [WinError 267]
        missing_root = tmp / "no-such-queue-root"
        ok(not missing_root.exists(), "тестовый отсутствующий ROOT внезапно существует")
        r_missing = subprocess.run(
            [sys.executable, "-B", str(HERE / "round.py"),
             "--root", str(missing_root), "dialog",
             "--question", "нет корня", "--max-turns", "1", "--json"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
        )
        ok(r_missing.returncode == 1,
           f"round.py с отсутствующим ROOT: rc={r_missing.returncode} "
           f"{r_missing.stderr[:300]}")
        ok("Каталог очереди не найден: " in r_missing.stderr
           and str(missing_root) in r_missing.stderr,
           f"round.py: нет понятной ошибки: {r_missing.stderr[:300]}")
        ok("WinError 267" not in (r_missing.stdout + r_missing.stderr),
           "round.py: остался сырой WinError 267")
        miss_log_dir = Path(tempfile.mkdtemp(prefix="ai-queue-miss-root-logs-"))
        old_miss_log_dir = os.environ.get("DIALOG_LOG_DIR")
        old_ui_root = ui.ROOT
        os.environ["DIALOG_LOG_DIR"] = str(miss_log_dir)
        ui.ROOT = missing_root
        try:
            m_ok, m_text, m_err = ui.dialog_turn("google", "нет корня", [], turn_no=41)
        finally:
            ui.ROOT = old_ui_root
            if old_miss_log_dir is None:
                os.environ.pop("DIALOG_LOG_DIR", None)
            else:
                os.environ["DIALOG_LOG_DIR"] = old_miss_log_dir
        try:
            ok(m_ok is False and m_text == ""
               and m_err == f"Каталог очереди не найден: {missing_root}",
               f"dialog_turn без ROOT: {m_ok!r} {m_text!r} {m_err!r}")
            miss_logs = list(miss_log_dir.glob("*_t41_google.log"))
            ok(len(miss_logs) == 1,
               f"dialog_turn без ROOT: ожидался 1 лог хода, найдено {len(miss_logs)}")
            if miss_logs:
                miss_log_txt = miss_logs[0].read_text(encoding="utf-8")
                ok(f"Каталог очереди не найден: {missing_root}" in miss_log_txt
                   and "WinError 267" not in miss_log_txt,
                   f"лог хода без ROOT не содержит понятной ошибки: {miss_log_txt[:400]}")
        finally:
            shutil.rmtree(miss_log_dir, ignore_errors=True)

        # 38. AQ-009/AQ-010/AQ-012: срез .txt, защита от молчаливой
        # перезаписи (200/409/overwrite) и превью пути в форме архива
        ok(ui.sanitize_base("note.txt") == "note",
           f"AQ-009: sanitize_base('note.txt')={ui.sanitize_base('note.txt')!r}")
        ok(ui.sanitize_base("1.TXT") == "1" and ui.sanitize_base("A.TxT") == "A",
           "AQ-009: sanitize_base не срезает .txt без учёта регистра")
        archive_html = ui.HTML_ARCHIVE
        ok('id="path-preview"' in archive_html
           and "function normBaseClient" in archive_html
           and "function updatePathPreview" in archive_html
           and "function suggestNextRound" in archive_html,
           "AQ-012: в HTML_ARCHIVE нет #path-preview или JS-помощников")
        st, data = req("POST", "/api/round/prompt", {
            "project": "Round38", "round": 1, "base": "note.txt",
            "text": "Первый текст раунда",
        })
        ok(st == 200 and data.get("base") == "note"
           and data["path"].endswith("\\Промты гугл\\1\\note.txt")
           and not data["path"].endswith(".txt.txt"),
           f"AQ-009 prompt: {st} {data}")
        p38 = tmp / "Анализ" / today / "Проекты" / "Round38" / "Промты гугл" / "1" / "note.txt"
        ok(p38.is_file() and p38.read_text(encoding="utf-8").strip() == "Первый текст раунда",
           "AQ-009: файл промта note.txt не создан или неверен")
        st_same, data_same = req("POST", "/api/round/prompt", {
            "project": "Round38", "round": 1, "base": "note.txt",
            "text": "Первый текст раунда",
        })
        ok(st_same == 200, f"AQ-010: одинаковый текст должен быть 200: {st_same} {data_same}")
        st_conf, data_conf = req("POST", "/api/round/prompt", {
            "project": "Round38", "round": 1, "base": "note.txt",
            "text": "Другой текст без подтверждения",
        })
        ok(st_conf == 409 and data_conf.get("conflict") is True
           and "Подтвердите перезапись" in (data_conf.get("message") or ""),
           f"AQ-010 prompt conflict: {st_conf} {data_conf}")
        ok(p38.read_text(encoding="utf-8").strip() == "Первый текст раунда",
           "AQ-010: файл изменён при 409 без overwrite")
        st_ow, data_ow = req("POST", "/api/round/prompt", {
            "project": "Round38", "round": 1, "base": "note.txt",
            "text": "Перезаписанный текст", "overwrite": True,
        })
        ok(st_ow == 200 and p38.read_text(encoding="utf-8").strip() == "Перезаписанный текст",
           f"AQ-010 prompt overwrite: {st_ow} {data_ow}")

        st, da = req("POST", "/api/round/analysis", {
            "project": "Round38", "round": 1, "base": "analyze.txt",
            "model": "qwen", "text": "Анализ первый",
        })
        ok(st == 200 and da.get("base") == "analyze"
           and da["path"].endswith("\\Анализ qwen\\1\\analyze.txt"),
           f"AQ-009 analysis: {st} {da}")
        a38 = (tmp / "Анализ" / today / "Проекты" / "Round38"
               / "Анализ ИИ чатов" / "Анализ qwen" / "1" / "analyze.txt")
        st_same, _ = req("POST", "/api/round/analysis", {
            "project": "Round38", "round": 1, "base": "analyze.txt",
            "model": "qwen", "text": "Анализ первый",
        })
        ok(st_same == 200 and a38.is_file(),
           f"AQ-010 analysis: одинаковый текст должен быть 200: {st_same}")
        st_conf, data_conf = req("POST", "/api/round/analysis", {
            "project": "Round38", "round": 1, "base": "analyze.txt",
            "model": "qwen", "text": "Другой анализ",
        })
        ok(st_conf == 409 and data_conf.get("conflict") is True
           and a38.read_text(encoding="utf-8").strip() == "Анализ первый",
           f"AQ-010 analysis conflict: {st_conf} {data_conf}")
        st_ow, _ = req("POST", "/api/round/analysis", {
            "project": "Round38", "round": 1, "base": "analyze.txt",
            "model": "qwen", "text": "Другой анализ", "overwrite": True,
        })
        ok(st_ow == 200 and a38.read_text(encoding="utf-8").strip() == "Другой анализ",
           f"AQ-010 analysis overwrite: {st_ow}")

        # AQ-026: /api/round/next — overwrite после 409 conflict не зацикливает
        n38 = tmp / "Анализ" / today / "Проекты" / "Round38" / "Промты гугл" / "2" / "2.txt"
        st_n1, dn1 = req("POST", "/api/round/next", {
            "project": "Round38", "fromRound": 1, "text": "Следующий раунд версия 1",
        })
        ok(st_n1 == 200 and n38.is_file()
           and n38.read_text(encoding="utf-8").strip() == "Следующий раунд версия 1",
           f"round/next первичный: {st_n1} {dn1}")
        st_n_same, _ = req("POST", "/api/round/next", {
            "project": "Round38", "fromRound": 1, "text": "Следующий раунд версия 1",
        })
        ok(st_n_same == 200, f"round/next идемпотентность: {st_n_same}")
        st_n_conf, dn_conf = req("POST", "/api/round/next", {
            "project": "Round38", "fromRound": 1, "text": "Следующий раунд версия 2",
        })
        ok(st_n_conf == 409 and dn_conf.get("conflict") is True
           and n38.read_text(encoding="utf-8").strip() == "Следующий раунд версия 1",
           f"round/next conflict: {st_n_conf} {dn_conf}")
        st_n_ow, dn_ow = req("POST", "/api/round/next", {
            "project": "Round38", "fromRound": 1,
            "text": "Следующий раунд версия 2", "overwrite": True,
        })
        ok(st_n_ow == 200
           and n38.read_text(encoding="utf-8").strip() == "Следующий раунд версия 2",
           f"round/next overwrite: {st_n_ow} {dn_ow}")

        node = shutil.which("node")
        if node:
            part_path = archive_html[archive_html.index("function normBaseClient"):
                                     archive_html.index("function draftKey")]
            path_js = r'''
const els = {
  project: {value: 'P'}, round: {value: '1'}, base: {value: 'note.txt'},
  model: {value: 'qwen'}, body: {value: ''}, 'path-preview': {textContent: ''}
};
global.document = {getElementById: id => els[id] || null};
const MODELS = [{key: 'deepseek', folder: 'Анализ deepseek'},
                {key: 'qwen', folder: 'Анализ qwen'}];
let DATA = [{project: 'P', round: 2}, {project: 'P', round: 5},
            {project: 'Other', round: 9}];
let ROUND_TOUCHED = false;
function restoreDraft(){}
''' + part_path + r'''
if (normBaseClient('note.txt', '3') !== 'note') throw new Error('normBaseClient .txt');
if (normBaseClient(' 1.TXT ', '9') !== '1') throw new Error('normBaseClient case');
if (normBaseClient('', '4') !== '4') throw new Error('normBaseClient fallback');
suggestNextRound();
if (els.round.value !== '6') throw new Error('next round: ' + els.round.value);
const bs = String.fromCharCode(92);
if (!els['path-preview'].textContent.includes('Промты гугл' + bs + '6' + bs + 'note.txt')
    || !els['path-preview'].textContent.includes('Анализ qwen' + bs + '6' + bs + 'note.txt'))
  throw new Error('preview: ' + els['path-preview'].textContent);
ROUND_TOUCHED = true;
els.round.value = '1';
suggestNextRound();
if (els.round.value !== '1') throw new Error('touched round overwritten');
console.log('PATH_OK');
'''
            hfile = dlg_log_dir / "ui-path-harness.js"
            hfile.write_text(path_js, encoding="utf-8", newline="\n")
            r_h = subprocess.run([node, str(hfile)], capture_output=True, text=True,
                                 encoding="utf-8", errors="replace")
            ok(r_h.returncode == 0 and "PATH_OK" in r_h.stdout,
               f"ui-path-harness.js: rc={r_h.returncode} {r_h.stdout.strip()} {r_h.stderr[:400]}")

        # 36. P4.037: ход google напрямую через Chrome DevTools Protocol —
        # локальный mock CDP (HTTP + WebSocket RFC 6455) без интернета,
        # без реального Chrome и без облачной квоты.
        import base64 as _b64
        import struct as _struct
        from urllib.parse import unquote as _unquote

        # 36а. Фильтры адресов: CDP только loopback, цель только Google AI Mode.
        ok(ui.dialog_cdp_base_ok("http://127.0.0.1:9222")[:2]
           == (True, "http://127.0.0.1:9222"),
           "36: cdp_base_ok не принял http://127.0.0.1:9222")
        ok(ui.dialog_cdp_base_ok("http://localhost:9222")[:2]
           == (True, "http://localhost:9222"),
           "36: cdp_base_ok не принял http://localhost:9222")
        for bad_base in ("http://evil.example:9222", "https://127.0.0.1:9222",
                         "http://127.0.0.1", "http://127.0.0.1:9222/json"):
            b_ok, _b_norm, b_err = ui.dialog_cdp_base_ok(bad_base)
            ok(b_ok is False and bool(b_err),
               f"36: cdp_base_ok должен отклонить {bad_base!r}")
        os.environ.pop("DIALOG_GOOGLE_SEARCH_BASE", None)
        ok(ui.dialog_google_url_ok("https://www.google.com/search?q=FIFO&udm=50")
           == (True, ""), "36: google_url_ok не принял стандартный URL")
        ok(ui.dialog_google_url_ok("https://sub.google.com/search?q=FIFO&udm=50")[0]
           is True, "36: google_url_ok не принял поддомен google.com")
        for bad_url in ("file:///C:/secret.txt?q=x", "chrome://settings?q=x",
                        "https://evil.example/search?q=x",
                        "https://www.google.com/search?q="):
            ok(ui.dialog_google_url_ok(bad_url)[0] is False,
               f"36: google_url_ok должен отклонить {bad_url!r}")
        long_q = ui.parse_qs(ui.urlsplit(
            ui.dialog_google_target_url("я" * 1500)).query)["q"][0]
        ok(len(long_q) == 1000,
           f"36: вопрос в URL не обрезан до 1000 символов: {len(long_q)}")

        # 36б. Mock CDP-сервер: /json/new, WebSocket Runtime.evaluate, /json/close/<id>.
        cdp_state = {"mode": "ok", "polls": 0}
        cdp_events = {"new": [], "closed": [], "evaluate": 0, "tabs": 0,
                      "ws_masked": True, "bad": []}
        cdp_srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        cdp_srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        cdp_srv.bind(("127.0.0.1", 0))
        cdp_srv.listen(16)
        cdp_port = cdp_srv.getsockname()[1]
        cdp_stop = threading.Event()

        def _cdp_recv_exact(conn, n):
            buf = b""
            while len(buf) < n:
                chunk = conn.recv(n - len(buf))
                if not chunk:
                    raise ConnectionError("mock CDP: соединение закрыто")
                buf += chunk
            return buf

        def _cdp_ws_send(conn, data, opcode=1):
            if isinstance(data, str):
                data = data.encode("utf-8")
            n = len(data)
            hdr = bytearray([0x80 | (opcode & 0x0F)])
            if n < 126:
                hdr.append(n)
            elif n < 65536:
                hdr.append(126)
                hdr += _struct.pack(">H", n)
            else:
                hdr.append(127)
                hdr += _struct.pack(">Q", n)
            conn.sendall(bytes(hdr) + data)

        def _cdp_eval_page():
            if cdp_state["mode"] == "captcha":
                return {"url": "https://www.google.com/sorry/index?continue=test",
                        "answer": "",
                        "text": "Our systems have detected unusual traffic from your computer network."}
            cdp_state["polls"] += 1
            nav_text = ("Перейти к основному контенту\n"
                        "Справка по использованию специальных возможностей\n"
                        "Режим ИИ\nВсе\nКартинки\nВидео\nНовости\nЕщё\nВойти")
            if cdp_state["mode"] == "echo":
                header = ("Режим ИИ Google\n"
                          "Ответ в режиме ИИ, исходный запрос: FIFO")
                if cdp_state["polls"] <= 3:
                    # Эхо-шапка запроса уже стабильна, но это не ответ:
                    # после очистки служебных строк текста меньше порога.
                    return {"url": "https://www.google.com/search?q=FIFO&udm=50",
                            "text": nav_text + "\n" + header, "answer": header}
                answer_text = (header + "\n"
                               "FIFO: первый пришёл — первый ушёл.\n"
                               "[Начало выделения]\n"
                               "Стек: последний пришёл — первый ушёл.\n"
                               "[Конец выделения]\n"
                               "Ещё 2\n"
                               "Источники:\n"
                               "https://example.invalid/source")
                return {"url": "https://www.google.com/search?q=FIFO&udm=50",
                        "text": nav_text + "\n" + answer_text,
                        "answer": answer_text}
            if cdp_state["polls"] <= 3:
                # Шапка Google стабилизировалась раньше ответа: контейнер
                # ответа AI Mode ещё пуст, это не готовый ход.
                return {"url": "https://www.google.com/search?q=FIFO&udm=50",
                        "text": nav_text, "answer": ""}
            answer_text = ("Режим ИИ Google\n"
                           "FIFO: первый пришёл — первый ушёл.\n"
                           "Используйте код с осторожностью\n"
                           "Стек: последний пришёл — первый ушёл.")
            return {"url": "https://www.google.com/search?q=FIFO&udm=50",
                    "text": nav_text + "\n" + answer_text,
                    "answer": answer_text}

        def _cdp_handle_conn(conn):
            try:
                conn.settimeout(10)
                raw = b""
                while b"\r\n\r\n" not in raw:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    raw += chunk
                    if len(raw) > 65536:
                        cdp_events["bad"].append("too-big-head")
                        return
                head = raw.split(b"\r\n\r\n", 1)[0].decode("latin-1", errors="replace")
                lines = head.split("\r\n")
                method, path, _ver = lines[0].split(" ", 2)
                hdrs = {}
                for line in lines[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        hdrs[k.strip().lower()] = v.strip()
                if hdrs.get("upgrade", "").lower() == "websocket":
                    key = hdrs.get("sec-websocket-key", "")
                    if not key or hdrs.get("sec-websocket-version") != "13":
                        cdp_events["bad"].append("ws-handshake")
                        conn.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                        return
                    accept = _b64.b64encode(hashlib.sha1(
                        (key + ui.WS_GUID).encode("ascii")).digest()
                    ).decode("ascii")
                    conn.sendall((
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii"))
                    while not cdp_stop.is_set():
                        try:
                            b1, b2 = _cdp_recv_exact(conn, 2)
                        except (ConnectionError, OSError):
                            break
                        opcode = b1 & 0x0F
                        masked = bool(b2 & 0x80)
                        if not masked:
                            # Клиентские кадры RFC 6455 обязаны быть маскированы.
                            cdp_events["ws_masked"] = False
                        ln = b2 & 0x7F
                        try:
                            if ln == 126:
                                ln = _struct.unpack(">H", _cdp_recv_exact(conn, 2))[0]
                            elif ln == 127:
                                ln = _struct.unpack(">Q", _cdp_recv_exact(conn, 8))[0]
                            mask = _cdp_recv_exact(conn, 4) if masked else b""
                            data = _cdp_recv_exact(conn, ln) if ln else b""
                        except (ConnectionError, OSError):
                            break
                        if masked:
                            data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
                        if opcode == 8:
                            break
                        if opcode == 9:
                            _cdp_ws_send(conn, data, opcode=10)
                            continue
                        if opcode != 1:
                            continue
                        try:
                            msg = json.loads(data.decode("utf-8"))
                        except ValueError:
                            cdp_events["bad"].append("ws-json")
                            continue
                        if msg.get("method") == "Runtime.evaluate":
                            cdp_events["evaluate"] += 1
                            params = msg.get("params") or {}
                            if params.get("returnByValue") is not True:
                                cdp_events["bad"].append("returnByValue")
                            resp = {"id": msg.get("id"), "result": {"result": {
                                "type": "object", "value": _cdp_eval_page()}}}
                            _cdp_ws_send(conn, json.dumps(resp, ensure_ascii=False))
                    return
                if path == "/json/version":
                    body = json.dumps({"Browser": "MockChrome/1.0",
                                       "Protocol-Version": "1.3"}).encode("utf-8")
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                        b"Content-Length: " + str(len(body)).encode("ascii")
                        + b"\r\nConnection: close\r\n\r\n" + body
                    )
                    return
                if path.startswith("/json/new?"):
                    cdp_events["new"].append((method, path))
                    cdp_events["tabs"] += 1
                    tab_id = f"tab-{cdp_events['tabs']}"
                    body = json.dumps({
                        "id": tab_id,
                        "webSocketDebuggerUrl":
                            f"ws://127.0.0.1:{cdp_port}/devtools/page/{tab_id}",
                    }).encode("utf-8")
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                        b"Content-Length: " + str(len(body)).encode("ascii")
                        + b"\r\nConnection: close\r\n\r\n" + body
                    )
                    return
                if path.startswith("/json/close/"):
                    cdp_events["closed"].append(path[len("/json/close/"):])
                    body = b"Target is closing"
                    conn.sendall(
                        b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n"
                        b"Content-Length: " + str(len(body)).encode("ascii")
                        + b"\r\nConnection: close\r\n\r\n" + body
                    )
                    return
                cdp_events["bad"].append(f"unexpected {method} {path[:60]}")
                conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except Exception as exc:
                cdp_events["bad"].append(f"handler {type(exc).__name__}: {exc}")
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

        def _cdp_accept_loop():
            while not cdp_stop.is_set():
                try:
                    conn, _addr = cdp_srv.accept()
                except OSError:
                    break
                threading.Thread(target=_cdp_handle_conn, args=(conn,),
                                 daemon=True).start()

        threading.Thread(target=_cdp_accept_loop, daemon=True).start()
        cdp_base = f"http://127.0.0.1:{cdp_port}"
        try:
            # 36в. Нормальный ответ: очистка служебных строк, закрытие вкладки,
            # лог хода (agent: chrome-cdp) и ноль файлов в корне очереди.
            os.environ["DIALOG_GOOGLE_CDP_URL"] = cdp_base
            os.environ["DIALOG_GOOGLE_SEARCH_BASE"] = cdp_base + "/search"
            before_cdp = snapshot()
            dialog_log.unlink(missing_ok=True)
            r_ok, r_text, r_err = ui.dialog_turn(
                "google", "чем отличается FIFO-очередь от стека", [],
                timeout=15, turn_no=61)
            ok(r_ok is True and r_err == "",
               f"36: CDP-ход google не прошёл: {r_ok!r} {r_err!r}")
            expected_text = ("Режим ИИ Google\n"
                             "FIFO: первый пришёл — первый ушёл.\n"
                             "Стек: последний пришёл — первый ушёл.")
            ok(r_text == expected_text
               and "Используйте код с осторожностью" not in r_text
               and "Перейти к основному контенту" not in r_text,
               f"36: очистка ответа CDP: {r_text!r}")
            ok(cdp_events["closed"] == ["tab-1"],
               f"36: вкладка CDP не закрыта: {cdp_events['closed']}")
            ok(cdp_events["ws_masked"] is True and not cdp_events["bad"],
               f"36: mock CDP замечания: masked={cdp_events['ws_masked']} {cdp_events['bad']}")
            new_req = cdp_events["new"][-1] if cdp_events["new"] else ("", "")
            new_url_dec = _unquote(new_req[1])
            target_dec = _unquote(new_url_dec.split("?", 1)[1]) if "?" in new_url_dec else ""
            ok(new_req[0] == "PUT"
               and target_dec == cdp_base + "/search?q=чем отличается FIFO-очередь от стека&udm=50",
               f"36: /json/new не с целевым URL: {new_req} -> {target_dec!r}")
            ok(cdp_events["evaluate"] >= 2,
               f"36: опросов Runtime.evaluate меньше двух: {cdp_events['evaluate']}")
            cdp_logs = sorted(dlg_log_dir.glob("*_t61_google.log"))
            ok(len(cdp_logs) == 1,
               f"36: ожидался 1 лог хода CDP, найдено {len(cdp_logs)}")
            if cdp_logs:
                ltxt = cdp_logs[0].read_text(encoding="utf-8")
                ok("agent: chrome-cdp\n" in ltxt
                   and f"model: {cdp_base}\n" in ltxt
                   and "exit_code: 0\n" in ltxt
                   and expected_text in ltxt,
                   f"36: лог хода CDP неполный: {ltxt[:500]}")
            ok(not dialog_log.exists(),
               "36: при CDP-ходе google вызывался opencode")
            ok(snapshot() == before_cdp,
               f"36: CDP-ход создал файлы в ROOT: {sorted(snapshot() ^ before_cdp)}")

            # 36г. Капча/согласие: понятная ошибка, вкладка тоже закрыта.
            cdp_state["mode"] = "captcha"
            c_ok, c_text, c_err = ui.dialog_turn(
                "google", "капча-тест", [], timeout=15, turn_no=62)
            ok(c_ok is False and c_text == ""
               and c_err == "Google запросил капчу или подтверждение согласия",
               f"36: CDP-капча: {c_ok!r} {c_text!r} {c_err!r}")
            ok(cdp_events["closed"] == ["tab-1", "tab-2"],
               f"36: вкладка с капчей не закрыта: {cdp_events['closed']}")
            cap_logs = sorted(dlg_log_dir.glob("*_t62_google.log"))
            ok(len(cap_logs) == 1,
               f"36: ожидался 1 лог хода с капчей, найдено {len(cap_logs)}")
            if cap_logs:
                captxt = cap_logs[0].read_text(encoding="utf-8")
                ok("agent: chrome-cdp\n" in captxt
                   and "exit_code: cdp_error\n" in captxt
                   and "Google запросил капчу или подтверждение согласия" in captxt,
                   f"36: лог хода с капчей неполный: {captxt[:500]}")

            # 36д. В диалоге сбой google (капча) помечается skipped, а диалог
            # продолжается к следующему участнику (deepseek через фейк opencode).
            os.environ["FAKE_OPENCODE_MODE"] = "dialog"
            dialog_log.unlink(missing_ok=True)
            before_worker = snapshot()
            st, data = req("POST", "/api/dialog/start", {
                "question": "капча и продолжение", "maxTurns": 2,
                "order": ["google", "deepseek"],
            })
            ok(st == 202, f"36: диалог с CDP google не стартовал: {st} {data}")
            d = wait_dialog(40)
            hist = d["history"]
            ok(len(hist) == 2 and hist[0]["who"] == "google"
               and hist[0]["ok"] is False and hist[0]["skipped"] is True
               and "капчу" in hist[0]["error"],
               f"36: ход google с капчей не помечен skipped: {hist[:1]}")
            ok(len(hist) == 2 and hist[0]["agent"] == "chrome-cdp"
               and hist[0]["model"] == cdp_base,
               f"36: history[0] не отражает CDP-транспорт: {hist[:1]}")
            ok(len(hist) == 2 and hist[1]["who"] == "deepseek"
               and hist[1]["ok"] is True
               and d["stop_reason"] == "достигнут лимит ходов (2)",
               f"36: диалог не продолжился к deepseek: {hist[1:2]} / {d['stop_reason']!r}")
            ok(cdp_events["closed"] == ["tab-1", "tab-2", "tab-3"],
               f"36: вкладка диалога не закрыта: {cdp_events['closed']}")
            after_worker = snapshot()
            ok(after_worker == before_worker,
               f"36: CDP-диалог создал файлы в ROOT: {sorted(after_worker ^ before_worker)}")

            # 36е. Не-loopback CDP URL отклоняется до любого сетевого запроса.
            os.environ["DIALOG_GOOGLE_CDP_URL"] = "http://evil.example:9222"
            evals_before = cdp_events["evaluate"]
            news_before = len(cdp_events["new"])
            orig_conn = socket.create_connection

            def _forbid_conn(*a, **k):
                raise AssertionError("36: сетевое соединение до проверки loopback CDP")

            socket.create_connection = _forbid_conn
            try:
                t0 = time.monotonic()
                e_ok, e_text, e_err = ui.dialog_turn(
                    "google", "внешний CDP", [], timeout=15, turn_no=63)
                elapsed = time.monotonic() - t0
            finally:
                socket.create_connection = orig_conn
            ok(e_ok is False and e_text == "" and "loopback" in e_err
               and elapsed < 2.0,
               f"36: не-loopback CDP не отклонён до сети: {e_ok!r} {e_text!r} "
               f"{e_err!r} {elapsed:.2f}s")
            ok(len(cdp_events["new"]) == news_before
               and cdp_events["evaluate"] == evals_before,
               "36: при не-loopback CDP был сетевой запрос")

            # 37. Авто-этапы раунда: OpenCode -> Google AI Mode (CDP) -> следующий раунд.
            os.environ["DIALOG_GOOGLE_CDP_URL"] = cdp_base
            os.environ["DIALOG_GOOGLE_SEARCH_BASE"] = cdp_base + "/search"
            os.environ["FAKE_OPENCODE_MODE"] = "prompt"
            st, data = req("POST", "/api/round/prompt", {
                "project": "Auto", "round": 1, "base": 1,
                "text": "Исходный ответ Google для авто",
            })
            ok(st == 200, f"37: подготовка промта Auto: {st} {data}")
            for bad_payload, why in (
                ({"project": "Auto", "round": 1, "base": "нет-файла"}, "нет файла раунда"),
                ({"project": "Auto", "round": 1, "maxRounds": 0}, "maxRounds=0"),
                ({"project": "Auto", "round": 1, "maxRounds": 21}, "maxRounds=21"),
                ({"project": "", "round": 1, "base": 1}, "пустой проект"),
            ):
                st_bad, data_bad = req("POST", "/api/round/auto", bad_payload)
                ok(st_bad == 400 and data_bad.get("message"),
                   f"37: {why}: ожидался 400, получен {st_bad} {data_bad}")

            cdp_state["mode"] = "ok"
            cdp_state["polls"] = 0
            news_before_auto = len(cdp_events["new"])
            closed_before_auto = len(cdp_events["closed"])
            st, data = req("POST", "/api/round/auto", {
                "project": "Auto", "round": 1, "base": 1, "maxRounds": 1,
            })
            ok(st == 202 and data.get("job_id"), f"37: старт авто-этапов: {st} {data}")
            job = wait_job(120)
            auto = (job.get("result") or {}).get("auto") or {}
            ok(auto.get("ok") is True and auto.get("nextRound") == 2
               and auto.get("nextBase") == "2",
               f"37: итог авто-этапов: {auto}")
            ok(auto.get("stopReason", "").startswith("достигнут лимит раундов (1)"),
               f"37: причина остановки: {auto.get('stopReason')!r}")
            ok(len(auto.get("processed") or []) == 1
               and auto["processed"][0]["opencodeStarted"] is True
               and auto["processed"][0]["googleCalled"] is True,
               f"37: обработанные раунды: {auto.get('processed')}")
            auto_root = tmp / "Анализ" / today / "Проекты" / "Auto"
            v1 = auto_root / "Вердикт opencode" / "1" / "1.verdict.txt"
            g1 = auto_root / "Вердикт opencode" / "1" / "1.google.txt"
            l1 = auto_root / "Вердикт opencode" / "1" / "1.log"
            next_prompt = auto_root / "Промты гугл" / "2" / "2.txt"
            ok(v1.is_file() and "CLARIFY" in v1.read_text(encoding="utf-8"),
               "37: вердикт OpenCode не создан")
            ok(g1.is_file() and "Ask google prompt text" in g1.read_text(encoding="utf-8")
               and l1.is_file(), "37: промт/лог Google не созданы")
            saved_answer = next_prompt.read_text(encoding="utf-8") if next_prompt.is_file() else ""
            ok("FIFO: первый пришёл — первый ушёл." in saved_answer
               and "Стек: последний пришёл — первый ушёл." in saved_answer,
               f"37: ответ Google не сохранён в раунд 2: {saved_answer[:200]!r}")
            ok(len(cdp_events["new"]) == news_before_auto + 1
               and len(cdp_events["closed"]) == closed_before_auto + 1,
               f"37: CDP вкладка: new={len(cdp_events['new']) - news_before_auto} "
               f"closed={len(cdp_events['closed']) - closed_before_auto}")
            new_req = cdp_events["new"][-1]
            target_dec = _unquote(_unquote(new_req[1]).split("?", 1)[1])
            ok("Ask google prompt text" in target_dec,
               f"37: в Google ушёл не .google.txt: {target_dec[:200]!r}")
            ok(not list((tmp / "inbox").glob("*.txt"))
               and not any(k.startswith("Auto-") for k in
                           json.loads((tmp / "queue-map.json").read_text(encoding="utf-8"))),
               "37: inbox/queue-map не очищены после авто-этапов")
            auto_logs = sorted(dlg_log_dir.glob("*_t01_google.log"))
            ok(any("Ask google prompt text" in p.read_text(encoding="utf-8")
                   for p in auto_logs),
               f"37: лог CDP-хода авто-этапов не найден: {[p.name for p in auto_logs]}")
            # Длинный промт (как реальный .google.txt > 1000 симв.) не обрезается.
            long_prompt = ("Длинный вопрос " + "я" * 1200 + " конец")[:1104]
            ok(len(ui.dialog_google_target_url(
                long_prompt, max_len=ui.ROUND_GOOGLE_QUESTION_MAX, truncate=False)) > 1000,
                "37: авто-режим обрезает длинный промт Google")
            ok(ui.dialog_google_target_url("я" * 1500).count("%D1%8F") == 1000,
               "37: диалоговый лимит 1000 симв. не сохранён")

            # 37б. Вердикт ACCEPT/ОТКЛОНИТЬ не требует Google: следующий раунд не создаётся.
            os.environ["FAKE_OPENCODE_MODE"] = ""
            st, data = req("POST", "/api/round/prompt", {
                "project": "AutoAccept", "round": 1, "base": 1,
                "text": "Вход для ACCEPT",
            })
            ok(st == 200, f"37б: подготовка AutoAccept: {st} {data}")
            cdp_new_before_accept = len(cdp_events["new"])
            st, data = req("POST", "/api/round/auto", {
                "project": "AutoAccept", "round": 1, "base": 1, "maxRounds": 1,
            })
            ok(st == 202, f"37б: старт AutoAccept: {st} {data}")
            job = wait_job()
            auto = (job.get("result") or {}).get("auto") or {}
            ok(auto.get("ok") is True and auto.get("nextRound") is None
               and "ACCEPT" in auto.get("stopReason", ""),
               f"37б: ACCEPT должен остановить авто-этапы: {auto}")
            ok(len(cdp_events["new"]) == cdp_new_before_accept,
               "37б: при ACCEPT был вызов Google AI Mode")
            ok(not (tmp / "Анализ" / today / "Проекты" / "AutoAccept"
                    / "Промты гугл" / "2" / "2.txt").exists(),
               "37б: при ACCEPT создан следующий раунд")

            # 37в. maxRounds=2: цепочка раунд 1 -> промт 2 -> OpenCode 2 -> промт 3.
            os.environ["FAKE_OPENCODE_MODE"] = "prompt"
            cdp_state["polls"] = 0
            st, data = req("POST", "/api/round/prompt", {
                "project": "AutoChain", "round": 1, "base": 1,
                "text": "Вход цепочки",
            })
            ok(st == 200, f"37в: подготовка AutoChain: {st} {data}")
            cdp_new_before_chain = len(cdp_events["new"])
            st, data = req("POST", "/api/round/auto", {
                "project": "AutoChain", "round": 1, "base": 1, "maxRounds": 2,
            })
            ok(st == 202, f"37в: старт цепочки: {st} {data}")
            job = wait_job(180)
            auto = (job.get("result") or {}).get("auto") or {}
            ok(auto.get("ok") is True and len(auto.get("processed") or []) == 2
               and auto.get("nextRound") == 3,
               f"37в: цепочка раундов не прошла: {auto}")
            chain_root = tmp / "Анализ" / today / "Проекты" / "AutoChain"
            ok((chain_root / "Вердикт opencode" / "1" / "1.verdict.txt").is_file()
               and (chain_root / "Вердикт opencode" / "2" / "2.verdict.txt").is_file()
               and (chain_root / "Промты гугл" / "2" / "2.txt").is_file()
               and (chain_root / "Промты гугл" / "3" / "3.txt").is_file(),
               "37в: артефакты цепочки раундов неполны")
            ok(len(cdp_events["new"]) == cdp_new_before_chain + 2,
               f"37в: ожидалось 2 CDP-хода, было "
               f"{len(cdp_events['new']) - cdp_new_before_chain}")

            # 37г. Без DIALOG_GOOGLE_CDP_URL — понятная ошибка, вердикт остаётся.
            os.environ.pop("DIALOG_GOOGLE_CDP_URL", None)
            os.environ.pop("DIALOG_GOOGLE_SEARCH_BASE", None)
            st, data = req("POST", "/api/round/prompt", {
                "project": "AutoNoCdp", "round": 1, "base": 1,
                "text": "Вход без CDP",
            })
            ok(st == 200, f"37г: подготовка AutoNoCdp: {st} {data}")
            st, data = req("POST", "/api/round/auto", {
                "project": "AutoNoCdp", "round": 1, "base": 1, "maxRounds": 1,
            })
            ok(st == 202, f"37г: старт без CDP: {st} {data}")
            job = wait_job()
            auto = (job.get("result") or {}).get("auto") or {}
            ncdp_root = tmp / "Анализ" / today / "Проекты" / "AutoNoCdp"
            ok(auto.get("ok") is False and "CDP URL не задан" in auto.get("stopReason", ""),
               f"37г: ошибка отсутствия CDP: {auto}")
            ok((ncdp_root / "Вердикт opencode" / "1" / "1.verdict.txt").is_file()
               and not (ncdp_root / "Промты гугл" / "2" / "2.txt").exists(),
               "37г: вердикт должен остаться, следующий раунд не создан")

            # 37г2. Капча Google в авто-этапах: ошибка с понятным текстом,
            # вердикт остаётся, следующий раунд не создан, вкладка закрыта.
            os.environ["DIALOG_GOOGLE_CDP_URL"] = cdp_base
            os.environ["DIALOG_GOOGLE_SEARCH_BASE"] = cdp_base + "/search"
            st, data = req("POST", "/api/round/prompt", {
                "project": "AutoCaptcha", "round": 1, "base": 1,
                "text": "Вход для капчи",
            })
            ok(st == 200, f"37г2: подготовка AutoCaptcha: {st} {data}")
            cdp_state["mode"] = "captcha"
            closed_before_cap = len(cdp_events["closed"])
            auto_logs_before = {p.name for p in dlg_log_dir.glob("*.log")}
            st, data = req("POST", "/api/round/auto", {
                "project": "AutoCaptcha", "round": 1, "base": 1, "maxRounds": 1,
            })
            ok(st == 202, f"37г2: старт AutoCaptcha: {st} {data}")
            job = wait_job()
            auto = (job.get("result") or {}).get("auto") or {}
            cap_root = tmp / "Анализ" / today / "Проекты" / "AutoCaptcha"
            ok(auto.get("ok") is False and "капчу" in auto.get("stopReason", ""),
               f"37г2: капча должна остановить авто-этапы: {auto}")
            ok((cap_root / "Вердикт opencode" / "1" / "1.verdict.txt").is_file()
               and not (cap_root / "Промты гугл" / "2" / "2.txt").exists(),
               "37г2: при капче вердикт должен остаться, следующий раунд не создан")
            ok(len(cdp_events["closed"]) == closed_before_cap + 1,
               "37г2: вкладка с капчей не закрыта")
            cap_logs = sorted(p for p in dlg_log_dir.glob("*_t01_google.log")
                              if p.name not in auto_logs_before)
            ok(any("exit_code: cdp_error" in p.read_text(encoding="utf-8", errors="replace")
                   and "капчу" in p.read_text(encoding="utf-8", errors="replace")
                   for p in cap_logs),
               f"37г2: лог капчи авто-этапов неполный: {[p.name for p in cap_logs]}")
            cdp_state["mode"] = "ok"
            os.environ.pop("DIALOG_GOOGLE_CDP_URL", None)
            os.environ.pop("DIALOG_GOOGLE_SEARCH_BASE", None)

            # 37д. CLI round.py auto с реальным feed.ps1 и mock CDP.
            os.environ["FAKE_OPENCODE_MODE"] = "prompt"
            cdp_state["polls"] = 0
            st, data = req("POST", "/api/round/prompt", {
                "project": "AutoCli", "round": 1, "base": 1,
                "text": "Вход CLI авто",
            })
            ok(st == 200, f"37д: подготовка AutoCli: {st} {data}")
            cli_env = os.environ.copy()
            cli_env["DIALOG_GOOGLE_CDP_URL"] = cdp_base
            cli_env["DIALOG_GOOGLE_SEARCH_BASE"] = cdp_base + "/search"
            cli_env["DIALOG_LOG_DIR"] = str(dlg_log_dir)
            r_auto = subprocess.run(
                [sys.executable, "-B", str(HERE / "round.py"), "--root", str(tmp),
                 "auto", "--project", "AutoCli", "--round", "1", "--base", "1",
                 "--max-rounds", "1", "--timeout", "60", "--json"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                env=cli_env,
            )
            ok(r_auto.returncode == 0,
               f"37д: round.py auto rc={r_auto.returncode} {r_auto.stderr[:300]}")
            jtxt = r_auto.stdout[r_auto.stdout.index("{"):] if "{" in r_auto.stdout else ""
            cli_json = json.loads(jtxt) if jtxt else {}
            ok((cli_json.get("auto") or {}).get("ok") is True
               and (cli_json.get("auto") or {}).get("nextRound") == 2,
               f"37д: JSON round.py auto: {cli_json.get('auto')}")
            ok((tmp / "Анализ" / today / "Проекты" / "AutoCli"
                / "Промты гугл" / "2" / "2.txt").is_file(),
               "37д: round.py auto не сохранил следующий раунд")
            os.environ["FAKE_OPENCODE_MODE"] = ""

            # 39. AQ-013/AQ-014: свежесть вердикта по SHA-256 входа раунда,
            # повтор без перезапуска OpenCode, перезапуск после правки входа,
            # GET /api/health и #health-bar в HTML_ARCHIVE.
            os.environ["DIALOG_GOOGLE_CDP_URL"] = cdp_base
            os.environ["DIALOG_GOOGLE_SEARCH_BASE"] = cdp_base + "/search"
            os.environ["FAKE_OPENCODE_MODE"] = "prompt"
            cdp_state["mode"] = "ok"
            cdp_state["polls"] = 0
            st, data = req("POST", "/api/round/prompt", {
                "project": "Sha39", "round": 1, "base": 1,
                "text": "Вход SHA версия 1",
            })
            ok(st == 200, f"39: подготовка Sha39: {st} {data}")
            st, data = req("POST", "/api/round/auto", {
                "project": "Sha39", "round": 1, "base": 1, "maxRounds": 1,
            })
            ok(st == 202, f"39: старт Sha39: {st} {data}")
            job = wait_job(120)
            auto = (job.get("result") or {}).get("auto") or {}
            sha_root = tmp / "Анализ" / today / "Проекты" / "Sha39"
            sha_in = sha_root / "Промты гугл" / "1" / "1.txt"
            sha_file = sha_root / "Вердикт opencode" / "1" / "1.input.sha256"
            first_sha = hashlib.sha256(sha_in.read_bytes()).hexdigest()
            ok(auto.get("ok") is True and len(auto.get("processed") or []) == 1
               and auto["processed"][0]["opencodeStarted"] is True,
               f"39: первый авто-прогон: {auto}")
            ok(sha_file.is_file() and sha_file.read_text(encoding="utf-8").strip() == first_sha,
               f"39: .input.sha256 не записан: "
               f"{sha_file.read_text(encoding='utf-8') if sha_file.is_file() else 'нет файла'!r}")

            st, data = req("POST", "/api/round/auto", {
                "project": "Sha39", "round": 1, "base": 1, "maxRounds": 1,
            })
            ok(st == 202, f"39: повторный старт Sha39: {st} {data}")
            job = wait_job(120)
            auto = (job.get("result") or {}).get("auto") or {}
            ok(auto.get("ok") is True and len(auto.get("processed") or []) == 1
               and auto["processed"][0]["opencodeStarted"] is False,
               f"39: повтор не должен перезапускать OpenCode: {auto}")
            ok("SHA-256" in (job.get("output") or ""),
               f"39: в выводе повтора нет причины SHA-256: {job.get('output', '')[:400]!r}")
            ok(sha_file.read_text(encoding="utf-8").strip() == first_sha,
               "39: SHA-256 изменился без изменения входа")

            st, data = req("POST", "/api/round/prompt", {
                "project": "Sha39", "round": 1, "base": 1,
                "text": "Вход SHA версия 2", "overwrite": True,
            })
            ok(st == 200, f"39: правка входа Sha39: {st} {data}")
            second_sha = hashlib.sha256(sha_in.read_bytes()).hexdigest()
            ok(second_sha != first_sha, "39: хеш входа не изменился после правки")
            st, data = req("POST", "/api/round/auto", {
                "project": "Sha39", "round": 1, "base": 1, "maxRounds": 1,
            })
            ok(st == 202, f"39: старт после правки Sha39: {st} {data}")
            job = wait_job(120)
            auto = (job.get("result") or {}).get("auto") or {}
            ok(auto.get("ok") is True and len(auto.get("processed") or []) == 1
               and auto["processed"][0]["opencodeStarted"] is True,
               f"39: изменённый вход должен перезапустить OpenCode: {auto}")
            ok(sha_file.read_text(encoding="utf-8").strip() == second_sha,
               "39: SHA-256 не обновлён после перезапуска")

            # AQ-028: ручной POST /api/round/run записывает .input.sha256, и
            # последующий /api/round/auto не перезапускает OpenCode.
            st, data = req("POST", "/api/round/prompt", {
                "project": "ShaManual", "round": 1, "base": 1,
                "text": "Вход ручного запуска",
            })
            ok(st == 200, f"AQ-028: подготовка ShaManual: {st} {data}")
            st, data = req("POST", "/api/round/run", {
                "project": "ShaManual", "round": 1, "base": 1,
            })
            ok(st == 202 and data.get("job_id"), f"AQ-028: ручной round/run: {st} {data}")
            wait_job(120)
            man_root = tmp / "Анализ" / today / "Проекты" / "ShaManual"
            man_sha = hashlib.sha256(
                (man_root / "Промты гугл" / "1" / "1.txt").read_bytes()
            ).hexdigest()
            man_sha_file = man_root / "Вердикт opencode" / "1" / "1.input.sha256"
            ok(man_sha_file.is_file()
               and man_sha_file.read_text(encoding="utf-8").strip() == man_sha,
               "AQ-028: ручной round/run не записал .input.sha256")
            st, data = req("POST", "/api/round/auto", {
                "project": "ShaManual", "round": 1, "base": 1, "maxRounds": 1,
            })
            job = wait_job(120) if st == 202 else {}
            auto_man = (job.get("result") or {}).get("auto") or {}
            ok(st == 202 and auto_man.get("ok") is True
               and len(auto_man.get("processed") or []) == 1
               and auto_man["processed"][0]["opencodeStarted"] is False,
               f"AQ-028: round/auto перезапустил OpenCode после ручного запуска: {st} {auto_man}")

            st, health = req("GET", "/api/health")
            ok(st == 200 and isinstance(health, dict)
               and all(k in health for k in (
                   "opencode", "agentPrompt", "cdpConfigured", "cdpReachable",
                   "cdpUrl", "cdpError", "jobRunning", "jobQueued", "dialogRunning")),
               f"39: /api/health неполный: {st} {health}")
            ok(health.get("opencode") is True and health.get("agentPrompt") is True
               and health.get("cdpConfigured") is True
               and health.get("cdpReachable") is True
               and health.get("cdpUrl") == cdp_base
               and health.get("jobRunning") is False
               and health.get("dialogRunning") is False,
               f"39: /api/health с mock CDP: {health}")
            ok('id="health-bar"' in archive_html and "/api/health" in archive_html
               and "function loadHealth" in archive_html,
               "39: в HTML_ARCHIVE нет #health-bar или вызова /api/health")
            ok(health.get("jobQueued") == 0,
               f"39: после job очередь должна быть пуста: {health.get('jobQueued')}")
            os.environ["DIALOG_GOOGLE_CDP_URL"] = "http://evil.example:9222"
            st, health_bad = req("GET", "/api/health")
            ok(st == 200 and health_bad.get("cdpConfigured") is False
               and health_bad.get("cdpReachable") is False
               and health_bad.get("cdpUrl") == ""
               and "loopback" in (health_bad.get("cdpError") or ""),
               f"39: /api/health с внешним CDP: {st} {health_bad}")
            os.environ["DIALOG_GOOGLE_CDP_URL"] = cdp_base

            # 40. AQ-017: save_archive(..., run=True) гоняет только свой файл
            # через -OnlyFile, соседний .txt в inbox\ не тронут.
            neighbor = tmp / "inbox" / "neighbor-40.txt"
            neighbor.parent.mkdir(parents=True, exist_ok=True)
            neighbor.write_text("Соседний файл не трогать\n", encoding="utf-8", newline="\n")
            neighbor_bytes = neighbor.read_bytes()
            st, data = req("POST", "/api/archive/save", {
                "project": "Iso40", "slug": "mine40",
                "text": "Свой текст для изоляции", "run": True,
            })
            ok(st == 202 and data.get("job_id"),
               f"40: старт archive/save run=true: {st} {data}")
            job = wait_job(120)
            ok("exit=0" in (job.get("output") or ""),
               f"40: задача изоляции: {job.get('output', '')[:300]!r}")
            ok(neighbor.is_file() and neighbor.read_bytes() == neighbor_bytes,
               "40: соседний файл в inbox изменён или удалён")
            done_40 = list((tmp / "done").glob("*mine40*.txt"))
            ok(len(done_40) == 1,
               f"40: свой файл не обработан/не перенесён в done: {done_40}")
            ok(not list((tmp / "done").glob("*neighbor-40*")),
               "40: соседний файл попал в done")
            st, rows40 = req("GET", "/api/state")
            ok(not any("neighbor-40" in (r.get("file") or "") for r in rows40),
               "40: соседний файл попал в state.tsv")
            neighbor.unlink(missing_ok=True)

            # 40б. AQ-011/AQ-016/AQ-031: очистка эхо-шапки, выделений и
            # хвоста Источники/Sources; содержательная строка «Ещё 2»
            # сохраняется; сводка последних ходов в CDP и логе
            # t81; явная пометка усечения в логе t82.
            cleaned_src = ui.dialog_clean_text(
                "google", "Полезный ответ\nИсточники:\nhttps://a.invalid\nhttps://b.invalid")
            ok(cleaned_src == "Полезный ответ",
               f"40б: хвост Источники не отсечён: {cleaned_src!r}")
            cleaned_first = ui.dialog_clean_text(
                "google", "Sources:\nhttps://a.invalid\nПолезный ответ")
            ok("Sources:" in cleaned_first and "Полезный ответ" in cleaned_first,
               f"40б: Источники первой строкой не должны срезать ответ: {cleaned_first!r}")
            cleaned_junk = ui.dialog_clean_text(
                "google",
                "Ответ в режиме ИИ, исходный запрос: FIFO\n"
                "Полезный ответ\n"
                "[Начало выделения]\n"
                "Ещё кусок\n"
                "[Конец выделения]\n"
                "Ещё 3\n"
                "Источники:\n"
                "https://example.invalid/source")
            ok(cleaned_junk == "Полезный ответ\nЕщё кусок\nЕщё 3",
               f"40б: очистка служебных строк: {cleaned_junk!r}")
            cleaned_eshcho_2 = ui.dialog_clean_text(
                "google",
                "Ответ в режиме ИИ, исходный запрос: «Ещё 2»\n"
                "Ещё 2\n"
                "Проверка фильтра AQ-031")
            ok(cleaned_eshcho_2 == "Ещё 2\nПроверка фильтра AQ-031",
               f"AQ-031: содержательная строка «Ещё 2» удалена фильтром: "
               f"{cleaned_eshcho_2!r}")

            os.environ["DIALOG_GOOGLE_CDP_URL"] = cdp_base
            os.environ["DIALOG_GOOGLE_SEARCH_BASE"] = cdp_base + "/search"
            cdp_state["mode"] = "echo"
            cdp_state["polls"] = 0
            echo_hist = [
                {"n": 1, "who": "deepseek", "label": "deepseek flash",
                 "ok": True, "text": "Первый успешный\nхвост"},
                {"n": 2, "who": "google", "label": "google",
                 "ok": False, "text": "", "error": "skip"},
                {"n": 3, "who": "deepseek", "label": "deepseek flash",
                 "ok": True, "text": "Второй успешный ответ"},
                {"n": 4, "who": "mimo", "label": "mimo",
                 "ok": True, "text": "Третий успешный ответ"},
            ]
            e_ok, e_txt, e_err = ui.dialog_turn(
                "google", "эхо-вопрос", echo_hist, timeout=20, turn_no=81)
            expected_echo = ("Режим ИИ Google\n"
                             "FIFO: первый пришёл — первый ушёл.\n"
                             "Стек: последний пришёл — первый ушёл.\n"
                             "Ещё 2")
            ok(e_ok is True and e_err == "" and e_txt == expected_echo,
               f"40б: эхо-шапка/мусор в ответе CDP: ok={e_ok!r} err={e_err!r} text={e_txt!r}")
            new_echo = cdp_events["new"][-1]
            target_echo = _unquote(_unquote(new_echo[1]).split("?", 1)[1])
            ok("эхо-вопрос" in target_echo
               and "Контекст:" in target_echo
               and "Второй успешный ответ" in target_echo
               and "Третий успешный ответ" in target_echo
               and "Первый успешный" not in target_echo,
               f"40б: сводка ходов не попала в /json/new: {target_echo[:400]!r}")
            logs_t81 = sorted(dlg_log_dir.glob("*_t81_google.log"))
            ok(len(logs_t81) == 1, f"40б: лог t81 не найден: {[p.name for p in logs_t81]}")
            if logs_t81:
                l81 = logs_t81[0].read_text(encoding="utf-8")
                ok("--- prompt ---\nэхо-вопрос\nКонтекст: deepseek flash: "
                   "Второй успешный ответ; mimo: Третий успешный ответ\n"
                   "--- output ---" in l81,
                   f"40б: в логе t81 не фактический CDP-запрос: {l81[:600]!r}")
                ok("Второй успешный ответ" in l81 and "Третий успешный ответ" in l81
                   and "Первый успешный" not in l81
                   and "You are the channel" not in l81,
                   f"40б: лог t81 содержит не тот промт: {l81[:600]!r}")

            cdp_state["mode"] = "ok"
            cdp_state["polls"] = 0
            ok_len_ok, _len_txt, len_err = ui.dialog_turn(
                "google", "Ж" * 1100, [], timeout=20, turn_no=82)
            trunc_note = "[усечено до 1000 симв. для URL Google AI Mode]"
            ok(ok_len_ok is True and trunc_note in (len_err or ""),
               f"40б: пометка усечения не в error: ok={ok_len_ok!r} err={len_err!r}")
            logs_t82 = sorted(dlg_log_dir.glob("*_t82_google.log"))
            ok(len(logs_t82) == 1, f"40б: лог t82 не найден: {[p.name for p in logs_t82]}")
            if logs_t82:
                l82 = logs_t82[0].read_text(encoding="utf-8")
                ok(trunc_note in l82 and f"error: {trunc_note}" in l82
                   and "Ж" * 1001 not in l82,
                   f"40б: лог t82 без явной пометки усечения: {l82[:800]!r}")
            new_t82 = cdp_events["new"][-1]
            target_t82 = _unquote(_unquote(new_t82[1]).split("?", 1)[1])
            q_t82 = target_t82.split("q=", 1)[1].split("&udm=50", 1)[0]
            ok(len(q_t82) == 1000,
               f"40б: в URL Google ушло {len(q_t82)} симв. вместо 1000")

            # 40б. AQ-033: Node-харнесс исполняет фактический eval_expr из
            # ui.py на модельном DOM: вложенные aria-hidden «Ещё N»/«More N»,
            # английские кнопки Show all/Collapse, дедупликация вложенных
            # узлов, сохранение содержательного «Ещё 2» и точное
            # восстановление дерева (включая соседние удалённые узлы).
            if node:
                ui_src = (HERE / "ui.py").read_text(encoding="utf-8")
                m_expr = re.search(
                    r"eval_expr\s*=\s*\(\s*(.*?)\s*\)\s*\n\s*while True:",
                    ui_src,
                    re.S,
                )
                ok(m_expr is not None,
                   "AQ-033: не найден eval_expr в dialog_google_cdp_turn")
                if m_expr is not None:
                    expr_code = eval(
                        "(" + m_expr.group(1) + ")",
                        {
                            "json": json,
                            "DIALOG_GOOGLE_ANSWER_SELECTOR":
                                ui.DIALOG_GOOGLE_ANSWER_SELECTOR,
                        },
                    )
                    dom_js = (r'''
function syncSiblings(p){
  for (let i = 0; i < p.children.length; i++){
    p.children[i].nextSibling = p.children[i + 1] || null;
  }
}
function mk(tag, attrs, text, children){
  const n = {
    tag, attrs: attrs || {}, _text: text || '', children: [],
    parentNode: null, nextSibling: null,
    getAttribute(k){ return Object.prototype.hasOwnProperty.call(this.attrs, k) ? this.attrs[k] : null; },
    contains(other){
      if (other === this) return true;
      return this.children.some(c => c.contains(other));
    },
    removeChild(child){
      const i = this.children.indexOf(child);
      if (i >= 0) { this.children.splice(i, 1); child.parentNode = null; syncSiblings(this); }
    },
    insertBefore(child, ref){
      if (child.parentNode) child.parentNode.removeChild(child);
      const i = ref ? this.children.indexOf(ref) : -1;
      this.children.splice(i < 0 ? this.children.length : i, 0, child);
      child.parentNode = this;
      syncSiblings(this);
    },
    get textContent(){
      return this._text + this.children.map(c => c.textContent).join('');
    },
    get innerText(){
      if (!this.children.length) return this._text;
      return this.children.map(c => c.innerText).filter(Boolean).join('\n');
    },
    querySelectorAll(sel){
      const parts = sel.split(',').map(s => s.trim());
      const out = [];
      const walk = node => {
        for (const c of node.children){
          const hit = parts.some(p => {
            if (p === '.eFSEae') return (c.attrs.class || '').split(/\s+/).includes('eFSEae');
            if (p === 'ul.hJYS7c') return c.tag === 'ul' && (c.attrs.class || '').split(/\s+/).includes('hJYS7c');
            if (p === 'button') return c.tag === 'button';
            if (p === '[role="button"]') return c.attrs.role === 'button';
            if (p === '[aria-hidden="true"]') return c.attrs['aria-hidden'] === 'true';
            return false;
          });
          if (hit) out.push(c);
          walk(c);
        }
      };
      walk(this);
      return out;
    }
  };
  for (const c of (children || [])){ n.children.push(c); c.parentNode = n; }
  syncSiblings(n);
  return n;
}
function snap(n){
  return {tag: n.tag, attrs: n.attrs, text: n._text,
          children: n.children.map(snap)};
}
const root = mk('div', {class: 'answer'}, '', [
  mk('p', {}, 'Ещё 2'),
  mk('p', {}, 'Проверка фильтра AQ-031'),
  mk('span', {'aria-hidden': 'true'}, '', [
    mk('span', {}, 'Ещё\u00a04')
  ]),
  mk('span', {'aria-hidden': 'true'}, '', [
    mk('span', {'aria-hidden': 'true'}, 'More 5')
  ]),
  mk('button', {}, '', [mk('span', {}, 'Show all')]),
  mk('div', {role: 'button'}, 'Collapse'),
  mk('button', {}, 'Показать все'),
  mk('div', {class: 'eFSEae'}, '', [
    mk('ul', {class: 'hJYS7c'}, '', [mk('li', {}, 'карточка источника')])
  ]),
  mk('p', {}, 'Хвост ответа')
]);
const before = JSON.stringify(snap(root));
const countBefore = root.children.length;
global.location = {href: 'https://google.com'};
global.document = {
  body: {innerText: 'body'},
  querySelector: sel => sel === '__ANSWER_SELECTOR__' ? root : null
};
const res = ''' + expr_code + r''';
const expected = 'Ещё 2\nПроверка фильтра AQ-031\nХвост ответа';
if (res.answer !== expected)
  throw new Error('bad answer: ' + JSON.stringify(res.answer));
if (root.children.length !== countBefore)
  throw new Error('DOM nodes not restored: ' + root.children.length + ' vs ' + countBefore);
if (JSON.stringify(snap(root)) !== before)
  throw new Error('DOM structure/order changed: ' + JSON.stringify(snap(root)));
const kids = root.children;
if (kids.some((c, i) => c.nextSibling !== (kids[i + 1] || null)))
  throw new Error('nextSibling chain broken');
console.log('AQ031_DOM_OK');
''').replace("__ANSWER_SELECTOR__", json.dumps(ui.DIALOG_GOOGLE_ANSWER_SELECTOR)[1:-1])
                    dom_file = dlg_log_dir / "ui-aq031-dom-harness.js"
                    dom_file.write_text(dom_js, encoding="utf-8", newline="\n")
                    r_dom = subprocess.run(
                        [node, str(dom_file)],
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    )
                    ok(
                        r_dom.returncode == 0 and "AQ031_DOM_OK" in r_dom.stdout,
                        f"AQ-033 ui-aq031-dom-harness.js: rc={r_dom.returncode} "
                        f"{r_dom.stdout.strip()} {r_dom.stderr[:400]}",
                    )
            os.environ["FAKE_OPENCODE_MODE"] = ""
        finally:
            cdp_stop.set()
            try:
                cdp_srv.close()
            except OSError:
                pass
            os.environ.pop("DIALOG_GOOGLE_CDP_URL", None)
            os.environ.pop("DIALOG_GOOGLE_SEARCH_BASE", None)

        # 21. Временные файлы не остались
        leftovers = [str(p.relative_to(tmp)) for p in tmp.rglob("*.tmp")]
        ok(not leftovers, f"остались временные файлы: {leftovers}")

        print(f"OK: test-ui.py прошёл все проверки ({CHECKS}).")
        return 0
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        os.environ["PATH"] = old_path
        if old_mode is None:
            os.environ.pop("FAKE_OPENCODE_MODE", None)
        else:
            os.environ["FAKE_OPENCODE_MODE"] = old_mode
        if old_root is None:
            os.environ.pop("AI_QUEUE_ROOT", None)
        else:
            os.environ["AI_QUEUE_ROOT"] = old_root
        if old_dialog_log is None:
            os.environ.pop("FAKE_DIALOG_LOG", None)
        else:
            os.environ["FAKE_DIALOG_LOG"] = old_dialog_log
        if old_dlg_log_dir is None:
            os.environ.pop("DIALOG_LOG_DIR", None)
        else:
            os.environ["DIALOG_LOG_DIR"] = old_dlg_log_dir
        for key, old_val in (("FAKE_JUNK_FILE", old_junk_file),
                             ("FAKE_CHILD_PID", old_child_pid),
                             ("DIALOG_TOTAL_TIMEOUT", old_total_timeout),
                             ("DIALOG_GOOGLE_CDP_URL", old_cdp_url),
                             ("DIALOG_GOOGLE_SEARCH_BASE", old_cdp_search)):
            if old_val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_val
        dialog_log.unlink(missing_ok=True)
        shutil.rmtree(dlg_log_dir, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError as exc:
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        sys.exit(1)
