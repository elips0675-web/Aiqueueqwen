from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse, urlsplit
import base64
import csv
import hashlib
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser

ROOT = Path(os.environ.get("AI_QUEUE_ROOT") or r"D:\ai-queue").resolve()
INBOX = ROOT / "inbox"
ARCHIVE = ROOT / "Анализ"
STATE = ROOT / "state.tsv"
FEED = ROOT / "feed.ps1"
QUEUE_MAP = ROOT / "queue-map.json"
QUARANTINE = ROOT / "quarantine"
ALLOWED_DIRS = {ROOT / "verdicts", ROOT / "prompts", ROOT / "logs", ROOT / "done", ROOT / "inbox", ROOT / "failed"}
HOST, PORT = "127.0.0.1", 8765
MAX_BODY_BYTES = 5 * 1024 * 1024
# P4.005: заголовки безопасности всех ответов UI-сервера. CSP разрешает только
# собственный origin (без сторонних источников); inline-скрипты/стили и
# onclick-обработчики экранов требуют 'unsafe-inline', а stored XSS закрывается
# экранированием esc()/textContent на клиенте. nosniff запрещает браузеру
# угадывать тип JSON/текста как HTML.
CSP_POLICY = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self'; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "frame-ancestors 'none'; "
    "form-action 'self'"
)
SECURITY_HEADERS = (
    ("Content-Security-Policy", CSP_POLICY),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
)
SAVE_LOCK = threading.Lock()
JOB_LOCK = threading.Lock()
# FIFO-очередь фоновых задач (P3.013): при занятой задаче новый запуск не
# отклоняется, а встаёт в очередь; 409 — только при переполнении.
MAX_JOB_QUEUE = 32
JOB_QUEUE = deque()
# AQ-036: монотонный счётчик id задач (не зависит от длины очереди).
NEXT_JOB_ID = 0
# AQ-037: слоты, зарезервированные под ещё не поставленную задачу.
JOB_RESERVED = 0
CURRENT_JOB = {
    "id": 0, "running": False, "mode": "",
    "started_at": "", "finished_at": "", "output": "Готово.",
    "project": "", "dateKey": "", "round": None, "base": "", "file": "", "result": None,
    "queued": 0, "last_output": "",
}
DATE_KEY_RE = re.compile(r"^\d{6}$")
MODELS = (
    ("deepseek", "deepseek", "Анализ deepseek"),
    ("qwen", "qwen", "Анализ qwen"),
    ("kimi", "kimi", "Анализ kimi"),
    ("claude", "Claude", "Анализ Claude"),
)
MODEL_FOLDERS = {key: folder for key, _label, folder in MODELS}
WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def atomic_write(path: Path, text: str):
    # feed.ps1 и парсер архива читают файлы без общей блокировки: tmp + replace
    # гарантирует, что файл не появится в недописанном виде.
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


def avoid_reserved(name: str) -> str:
    if name.split(".", 1)[0].upper() in WIN_RESERVED:
        return name + "_"
    return name

# P4.012: общий JS обоих экранов (очистка вставленного текста и работа с
# буфером обмена) — одна строковая константа; __NOTE__ заменяется на функцию
# вывода сообщения конкретного экрана (setMsg в архиве, setOut в очереди).
COMMON_PASTE_JS = """
function cleanPastedText(raw, stats){
  let text = String(raw == null ? '' : raw);
  text = text.split('\\r\\n').join('\\n').split('\\r').join('\\n');
  const lines = text.split('\\n');
  const kept = [];
  let removed = 0;
  for (const line of lines){
    const norm = line.trim().toLowerCase();
    if (norm === 'используйте код с осторожностью.' || norm === 'используйте код с осторожностью' ||
        norm === 'use code with caution.' || norm === 'use code with caution'){
      removed++;
      continue;
    }
    kept.push(line);
  }
  const outLines = [];
  let blankRun = 0;
  for (const line of kept){
    if (line.trim() === ''){
      blankRun++;
      if (blankRun <= 2) outLines.push(line);
    } else {
      blankRun = 0;
      outLines.push(line);
    }
  }
  if (stats) stats.removedServiceLines = removed;
  return outLines.join('\\n').trim();
}

function clearBody(){
  const el = document.getElementById('body');
  el.value = '';
  if (el.dispatchEvent) el.dispatchEvent(new Event('input'));
  el.focus();
}

async function pasteFromClipboard(){
  const body = document.getElementById('body');
  let raw;
  try {
    raw = await navigator.clipboard.readText();
  } catch (e) {
    __NOTE__('Не удалось прочитать буфер обмена. Вставьте текст вручную через Ctrl+V.');
    return;
  }
  const stats = {removedServiceLines: 0};
  const text = cleanPastedText(raw, stats);
  if (!text){
    __NOTE__('Буфер обмена пуст.');
    return;
  }
  body.value = text;
  if (body.dispatchEvent) body.dispatchEvent(new Event('input'));
  body.focus();
  __NOTE__('Вставлено из буфера: ' + text.length + ' симв., удалено служебных строк: ' + stats.removedServiceLines + '.');
}
"""

# P4.021/P4.028: порядок и модели участников диалога по умолчанию. Объявлены до
# HTML_ARCHIVE, чтобы placeholder-поля формы брали актуальные значения из Python:
# пустое поле отправляет серверный дефолт и не перебивает его при смене констант.
# Локальный запасной ollama в DIALOG_ORDER не входит (только явный order).
DIALOG_ORDER = ("google", "deepseek", "mimo")
DIALOG_MODELS = {
    "google": "opencode/deepseek-v4.1-flash-free",
    "deepseek": "opencode/deepseek-v4.1-flash-free",
    "mimo": "opencode/mimo-v2.6-flash-free",
    "ollama": "ollama/qwen2.5-coder:14b",
}

HTML_ARCHIVE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>ai-queue — архив разборов</title>
<style>
  :root{
    --bg:#f6f7f9; --card:#fff; --line:#e3e6ea; --text:#1d2125; --muted:#6b7280;
    --accent:#2563eb;
    --accept-bg:#e6f4ea; --accept-fg:#1e7e34; --accept-bd:#cbe6d2;
    --clarify-bg:#fff4e5; --clarify-fg:#b26a00; --clarify-bd:#f2d9b0;
    --reject-bg:#fdecea;  --reject-fg:#c62828; --reject-bd:#f3c4c0;
    --other-bg:#eef0f3;   --other-fg:#4b5563; --other-bd:#d9dde3;
  }
  *{box-sizing:border-box}
  body{margin:0;padding:24px;background:var(--bg);color:var(--text);
       font:15px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
  h1{font-size:20px;margin:0 0 4px}
  h1 code{background:#e8ecf1;padding:1px 6px;border-radius:5px;font-size:16px}
  .sub{color:var(--muted);margin:0 0 18px;font-size:13px}
  .sub a{color:var(--accent);text-decoration:none}
  .sub a:hover{text-decoration:underline}
  .composer{background:var(--card);border:1px solid var(--line);border-radius:10px;
            padding:14px;margin-bottom:18px}
  .row{display:flex;gap:12px;align-items:end;flex-wrap:wrap;margin-bottom:10px}
  .row:last-child{margin-bottom:0}
  label{display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--muted)}
  input,select,textarea{font:inherit;color:var(--text);padding:7px 10px;
    border:1px solid var(--line);border-radius:7px;background:#fff}
  input{width:220px} select{min-width:190px}
  textarea{width:100%;height:100px;margin:6px 0 10px;resize:vertical}
  button{font:inherit;cursor:pointer;padding:7px 12px;border-radius:7px;
    border:1px solid var(--line);background:#fff;color:var(--text)}
  button:hover{background:#f0f2f5}
  button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
  button.primary:hover{background:#1d4ed8}
  button.act{padding:4px 9px;font-size:12px}
  .muted{color:var(--muted);font-size:12px}
  .out{margin:10px 0 0;white-space:pre-wrap;font-size:12px;color:var(--muted)}
  .filters{display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-bottom:12px}
  .filters input{width:180px} .filters select{min-width:150px}
  .filters .count{color:var(--muted);font-size:12px;margin-left:auto}
  .table-wrap{background:var(--card);border:1px solid var(--line);border-radius:10px;overflow:auto}
  table{border-collapse:collapse;width:100%;min-width:1240px}
  th,td{border-bottom:1px solid var(--line);padding:9px 10px;text-align:left;vertical-align:top}
  thead th{position:sticky;top:0;z-index:1;background:#f0f3f7;font-size:12px;
    text-transform:uppercase;letter-spacing:.03em;color:#4b5563;white-space:nowrap}
  tbody tr:hover{background:#fafbfc}
  .proj-btn{all:unset;cursor:pointer;font-weight:600;color:var(--accent);background:none;border:0;padding:0}
  .proj-btn:hover{text-decoration:underline}
  .date{white-space:nowrap;font-variant-numeric:tabular-nums}
  .meta{font-size:11px;color:var(--muted);display:block;margin-top:3px;word-break:break-all}
  .status{display:block;font-size:11px;color:var(--muted);margin-top:2px}
  .badge{display:inline-block;padding:2px 7px;border-radius:999px;font-size:12px;
    line-height:1.4;cursor:pointer;border:1px solid transparent;white-space:normal}
  .b-accept{background:var(--accept-bg);color:var(--accept-fg);border-color:var(--accept-bd)}
  .b-clarify{background:var(--clarify-bg);color:var(--clarify-fg);border-color:var(--clarify-bd)}
  .b-reject{background:var(--reject-bg);color:var(--reject-fg);border-color:var(--reject-bd)}
  .b-other{background:var(--other-bg);color:var(--other-fg);border-color:var(--other-bd)}
  .empty{color:#9ca3af}
  .pill{display:inline-block;padding:1px 6px;border-radius:999px;font-size:11px;
    background:#eef0f3;color:#4b5563;margin-left:4px}
  .modal{position:fixed;inset:0;background:rgba(17,24,39,.45);display:flex;
    align-items:center;justify-content:center;padding:24px;z-index:10}
  .modal.hidden{display:none}
  .modal-card{background:var(--card);border-radius:12px;width:min(920px,100%);
    max-height:85vh;display:flex;flex-direction:column;overflow:hidden;
    box-shadow:0 20px 50px rgba(0,0,0,.25)}
  .modal-head{display:flex;align-items:center;justify-content:space-between;
    padding:14px 16px;border-bottom:1px solid var(--line)}
  .modal-head h3{margin:0;font-size:16px}
  .icon{border:0;background:none;cursor:pointer;font-size:18px;line-height:1;
    color:var(--muted);padding:4px 6px;border-radius:6px}
  .icon:hover{background:#f0f2f5}
  .modal-body{padding:14px 16px;overflow:auto;display:flex;flex-direction:column;gap:10px}
  details{border:1px solid var(--line);border-radius:8px;padding:8px 10px}
  summary{cursor:pointer;font-weight:600}
  pre{background:#f4f5f7;border-radius:7px;padding:10px;margin:8px 0 0;
    white-space:pre-wrap;word-break:break-word;font-size:12.5px;
    max-height:340px;overflow:auto}
  .pre-wrap{position:relative}
  .pre-copy{position:absolute;top:6px;right:6px;padding:2px 8px;font-size:11px}
  .tree{font-size:12px;color:var(--muted);margin:0 0 8px;font-family:ui-monospace,Consolas,monospace}
</style>
</head>
<body>

<header>
  <h1>Очередь <code>D:\\ai-queue</code> — архив разборов</h1>
  <p class="sub">Структура: <code>Анализ\\&lt;ДДММГГ&gt;\\Проекты\\&lt;проект&gt;\\{Вход, Вердикт opencode\\&lt;N&gt;, Промты гугл, Анализ ИИ чатов\\Анализ &lt;модель&gt;\\&lt;N&gt;}\\</code>. Данные читаются из реальных файлов. <a href="/queue">Очередь и state.tsv →</a></p>
  <div id="health-bar" class="sub"></div>
</header>

<section class="composer">
  <div class="row">
    <label>Папка проекта
      <select id="project"></select>
    </label>
    <label>Раунд
      <input id="round" type="number" min="1" value="1" style="width:90px">
    </label>
    <label>Файл (base)
      <input id="base" placeholder="= номеру раунда" style="width:140px">
    </label>
    <label>Модель анализа
      <select id="model">
        <option value="deepseek">deepseek</option>
        <option value="qwen">qwen</option>
        <option value="kimi">kimi</option>
        <option value="claude">claude</option>
      </select>
    </label>
    <label>Авто-раундов
      <input id="auto-rounds" type="number" min="1" max="20" value="1" style="width:90px">
    </label>
  </div>
  <div id="path-preview" class="muted"></div>
  <div class="row">
    <button type="button" onclick="pasteFromClipboard()">Вставить из буфера</button>
    <button type="button" onclick="clearBody()">Очистить</button>
  </div>
  <textarea id="body" placeholder="Вставьте сюда ответ из режима ИИ Google или анализ другой модели..."></textarea>
  <div class="row">
    <button onclick="saveRoundPrompt(false)">Ответ Google → Промты гугл</button>
    <button class="primary" onclick="saveRoundPrompt(true)">Ответ Google → OpenCode</button>
    <button onclick="saveRoundAnalysis()">Анализ модели → папка</button>
    <button onclick="saveNextRound(false)">Следующий раунд</button>
    <button onclick="saveNextRound(true)">Следующий раунд → OpenCode</button>
    <button class="primary" onclick="autoRoundForm()">Авто: OpenCode → Google → далее</button>
    <button onclick="loadArchive()">Обновить</button>
  </div>
  <pre id="msg" class="out"></pre>
</section>

<section class="composer">
  <details>
    <summary>Диалог Google ↔ deepseek ↔ mimo (без txt-файлов)</summary>
    <p class="sub">История живёт в памяти <code>ui.py</code> и на диск не пишется: ходы идут
      <code>google → deepseek → mimo → …</code>, каждый — отдельный вызов
      <code>opencode run --agent google-ai|queue-readonly</code>. Стоп: строка
      <code>===STATUS=== ПРИНЯТЬ</code> от модели, лимит ходов, общий дедлайн или кнопка «Стоп».
      Локальный <code>ollama</code> подключается, только если явно указан в порядке ходов.</p>
    <div class="row">
      <label>Ходов не больше
        <input id="dlg-turns" type="number" min="1" max="100" value="9" style="width:90px">
      </label>
      <label>Порядок (через запятую)
        <input id="dlg-order" value="" placeholder="__DLG_ORDER_DEFAULT__" style="width:250px">
      </label>
      <label style="flex-direction:row;align-items:center;gap:6px">
        <input id="dlg-context" type="checkbox" style="width:auto"> Контекст проекта (файлы и git status)
      </label>
    </div>
    <div class="row">
      <label>Модель google
        <input id="dlg-model-google" value="" placeholder="__DLG_MODEL_GOOGLE__" style="width:235px">
      </label>
      <label>Модель deepseek
        <input id="dlg-model-deepseek" value="" placeholder="__DLG_MODEL_DEEPSEEK__" style="width:235px">
      </label>
      <label>Модель mimo
        <input id="dlg-model-mimo" value="" placeholder="__DLG_MODEL_MIMO__" style="width:235px">
      </label>
      <label>Модель ollama
        <input id="dlg-model-ollama" value="" placeholder="__DLG_MODEL_OLLAMA__" style="width:235px">
      </label>
    </div>
    <div class="row">
      <button class="primary" onclick="dialogStart()">Старт диалога</button>
      <button onclick="dialogStop()">Стоп</button>
      <button onclick="dialogRefresh()">Обновить</button>
      <button onclick="dialogExport('md')">Скачать .md</button>
      <button onclick="dialogExport('txt')">Скачать .txt</button>
    </div>
    <textarea id="dlg-question" placeholder="Тема совещания: как связать opencode, deepseek flash, mimo и Режим ИИ Google без ручного копирования"></textarea>
    <div id="dlg-status" class="sub"></div>
    <pre id="dlg-out" class="out"></pre>
  </details>
</section>

<section class="composer">
  <details>
    <summary>Плоская схема и очередь inbox (старый режим)</summary>
    <div class="row" style="margin-top:10px">
      <label>slug
        <input id="slug" placeholder="audit-cache">
      </label>
    </div>
    <div class="row">
      <button onclick="saveArchive(false)">Сохранить .txt</button>
      <button class="primary" onclick="saveArchive(true)">Сохранить и скормить OpenCode</button>
      <button onclick="runQueue()">Скормить всю очередь inbox</button>
    </div>
  </details>
</section>

<section class="filters">
  <label style="flex-direction:row;align-items:center;gap:6px">
    Проект
    <select id="f-project" onchange="render()"><option value="">все</option></select>
  </label>
  <label style="flex-direction:row;align-items:center;gap:6px">
    Дата
    <select id="f-date" onchange="render()"><option value="">все</option></select>
  </label>
  <span class="count" id="count"></span>
</section>

<section class="table-wrap">
  <table>
    <thead>
      <tr>
        <th>Папка проекта</th>
        <th>Дата</th>
        <th>Вердикт Opencode</th>
        <th>Промт гугл</th>
        <th>Анализ deepseek</th>
        <th>Анализ qwen</th>
        <th>Анализ kimi</th>
        <th>Анализ Claude</th>
      </tr>
    </thead>
    <tbody id="rows"></tbody>
  </table>
</section>

<div id="modal" class="modal hidden" role="dialog" aria-modal="true">
  <div class="modal-card">
    <div class="modal-head">
      <h3 id="modal-title"></h3>
      <button class="icon" onclick="closeModal()" aria-label="Закрыть">✕</button>
    </div>
    <div id="modal-body" class="modal-body"></div>
  </div>
</div>

<script>
const MODELS = [
  { key:'deepseek', label:'deepseek', folder:'Анализ deepseek' },
  { key:'qwen',     label:'qwen',     folder:'Анализ qwen'     },
  { key:'kimi',     label:'kimi',     folder:'Анализ kimi'     },
  { key:'claude',   label:'Claude',   folder:'Анализ Claude'   }
];
let DATA = [];
let PROJECTS = [];
let DATES = [];
let pollTimer = null;
let ROUND_TOUCHED = false;
let ACTIVE_DRAFT_KEY = '';
// Полные тексты строк подгружаются по требованию (/api/archive/detail):
// таблица рисуется из облегчённого /api/archive?light=1.
let DETAIL_CACHE = {};

const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const verClass = t => {
  if (!t) return 'b-other';
  t = String(t).trim().toUpperCase();
  if (t.startsWith('ПРИНЯТЬ'))   return 'b-accept';
  if (t.startsWith('УТОЧНИТЬ'))  return 'b-clarify';
  if (t.startsWith('ОТКЛОНИТЬ')) return 'b-reject';
  return 'b-other';
};
const badgeHtml = (text, onclick) =>
  `<span class="badge ${verClass(text)}" onclick="${onclick}">${esc(text)}</span>`;
const pre = t => `<pre>${esc(t)}</pre>`;

function setMsg(text){ document.getElementById('msg').textContent = text || ''; }

// --- Диалог Google <-> deepseek <-> mimo: история в памяти ui.py ---
let dlgTimer = null;
let DLG_LAST = null;
let DLG_RENDERED = 0;

// P4.022: экспорт транскрипта на клиенте (Blob + <a download>), без записи в ROOT.
function dialogTranscript(kind){
  const s = DLG_LAST || {};
  const lines = [];
  const head = 'Диалог: ' + (s.question || '');
  lines.push(kind === 'md' ? '# ' + head : head, '');
  lines.push('Ходов: ' + (s.turn || 0) + ' из ' + (s.max_turns || 0) + ' · порядок: ' + (s.labels || []).join(' → '));
  if (s.stop_reason) lines.push('Стоп: ' + s.stop_reason);
  lines.push('');
  (s.history || []).forEach(h => {
    lines.push(dialogEntryText(h).replace(/\\n+$/, ''));
    lines.push('');
  });
  return lines.join('\\n').replace(/\\n+$/, '\\n');
}

function dialogExport(kind){
  if (!DLG_LAST){
    setMsg('Диалог: ещё нет данных для экспорта.');
    return;
  }
  const text = dialogTranscript(kind === 'md' ? 'md' : 'txt');
  const blob = new Blob([text], {type: kind === 'md' ? 'text/markdown;charset=utf-8' : 'text/plain;charset=utf-8'});
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = 'dialog-' + new Date().toISOString().slice(0, 19).replace(/[:T]/g, '-') + '.' + (kind === 'md' ? 'md' : 'txt');
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  setMsg('Транскрипт сохранён на клиенте (' + a.download + '), в корень очереди ничего не записано.');
}

function dialogEntryText(h){
  let text = h.ok ? h.text : (h.skipped ? 'ПРОПУЩЕНО: ' + h.error : 'ОШИБКА: ' + h.error);
  if (h.status_missing) text += '\\n[нет маркера ===STATUS===]';
  return '--- Ход ' + h.n + ': ' + h.label + ' (' + h.model + ') ---\\n' + text + '\\n\\n';
}

function dialogRender(s){
  const el = document.getElementById('dlg-out');
  const st = document.getElementById('dlg-status');
  if (!el || !s) return;
  // P4.031: сервер отдаёт только новые ходы (partial=true), клиент
  // дописывает их в <pre> инкрементально, не перерисовывая всю историю.
  if (!DLG_LAST || !s.partial || s.reset){
    DLG_LAST = Object.assign({}, s, {history: (s.history || []).slice()});
    el.textContent = '';
    DLG_RENDERED = 0;
  } else {
    const hist = (DLG_LAST.history || []).concat(s.history || []);
    DLG_LAST = Object.assign({}, DLG_LAST, s, {history: hist});
  }
  const hist = DLG_LAST.history || [];
  const lines = [];
  lines.push(DLG_LAST.running ? 'Идёт…' : (DLG_LAST.stop_reason ? 'Стоп: ' + DLG_LAST.stop_reason : 'Не запущен.'));
  if (DLG_LAST.question) lines.push('Тема: ' + DLG_LAST.question);
  lines.push('Ход ' + DLG_LAST.turn + ' из ' + DLG_LAST.max_turns + ' · порядок: ' + (DLG_LAST.labels || []).join(' → '));
  if (st) st.textContent = lines.join('\\n');
  if (DLG_RENDERED > hist.length){
    el.textContent = '';
    DLG_RENDERED = 0;
  }
  let chunk = '';
  for (let i = DLG_RENDERED; i < hist.length; i++) chunk += dialogEntryText(hist[i]);
  const nearBottom = (el.scrollHeight - el.scrollTop - el.clientHeight) <= 32;
  if (chunk) el.textContent += chunk;
  if (chunk && nearBottom) el.scrollTop = el.scrollHeight;
  DLG_RENDERED = hist.length;
}

async function dialogRefresh(){
  try {
    const since = DLG_LAST ? (DLG_LAST.history_total || 0) : 0;
    const r = await fetch('/api/dialog' + (since > 0 ? '?since=' + since : ''));
    const s = await r.json();
    if (!r.ok) throw new Error(s.message || 'HTTP ' + r.status);
    dialogRender(s);
    if (s.running){
      if (!dlgTimer) dlgTimer = setTimeout(() => { dlgTimer = null; dialogRefresh(); }, 1500);
    } else if (dlgTimer){
      clearTimeout(dlgTimer); dlgTimer = null;
    }
    return s;
  } catch (e) {
    setMsg('Диалог: ' + e.message);
    return null;
  }
}

async function dialogStart(){
  // P4.033: повторный старт обнуляет историю в памяти — спрашиваем confirm().
  if (DLG_LAST && (DLG_LAST.history || []).length > 0){
    if (!confirm('Начать новый диалог? История текущего (' + DLG_LAST.history.length + ' ход.) будет потеряна, если вы её не экспортировали.')) return;
  }
  const q = document.getElementById('dlg-question').value;
  const mt = document.getElementById('dlg-turns').value;
  // P4.021: порядок и модели участников задаются в UI и уходят в API. Пустые
  // поля не отправляются — сервер применит актуальные DIALOG_ORDER/DIALOG_MODELS.
  const orderRaw = document.getElementById('dlg-order').value.trim();
  const order = orderRaw ? orderRaw.split(',').map(x => x.trim().toLowerCase()).filter(Boolean) : [];
  const models = {};
  ['google', 'deepseek', 'mimo', 'ollama'].forEach(w => {
    const inp = document.getElementById('dlg-model-' + w);
    const v = inp ? inp.value.trim() : '';
    if (v) models[w] = v;
  });
  const ctxEl = document.getElementById('dlg-context');
  const includeContext = !!(ctxEl && ctxEl.checked);
  const payload = {question: q, maxTurns: mt ? Number(mt) : null,
                   models: models, includeContext: includeContext};
  if (order.length) payload.order = order;
  try {
    const r = await fetch('/api/dialog/start', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload)
    });
    const s = await r.json();
    setMsg(s.message || ('HTTP ' + r.status));
    if (r.ok) { DLG_LAST = null; DLG_RENDERED = 0; }
    await dialogRefresh();
  } catch (e) { setMsg('Диалог: ' + e.message); }
}

async function dialogStop(){
  try {
    const r = await fetch('/api/dialog/stop', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: '{}'
    });
    const s = await r.json();
    setMsg(s.message || ('HTTP ' + r.status));
    await dialogRefresh();
  } catch (e) { setMsg('Диалог: ' + e.message); }
}

__COMMON_PASTE_JS__

function fillProjectSelect(){
  const el = document.getElementById('project');
  const cur = el.value;
  el.innerHTML = '';
  const list = PROJECTS.length ? PROJECTS : ['Ai queue'];
  list.forEach(p => el.insertAdjacentHTML('beforeend', `<option>${esc(p)}</option>`));
  if (cur && list.includes(cur)) el.value = cur;
}

function fillFilters(){
  const fp = document.getElementById('f-project');
  const fd = document.getElementById('f-date');
  const oldP = fp.value, oldD = fd.value;
  fp.innerHTML = '<option value="">все</option>';
  fd.innerHTML = '<option value="">все</option>';
  PROJECTS.forEach(p => fp.insertAdjacentHTML('beforeend', `<option>${esc(p)}</option>`));
  DATES.forEach(d => fd.insertAdjacentHTML('beforeend', `<option value="${esc(d.key)}">${esc(d.label)}</option>`));
  fp.value = PROJECTS.includes(oldP) ? oldP : '';
  fd.value = DATES.some(d => d.key === oldD) ? oldD : '';
}

async function loadHealth(){
  const el = document.getElementById('health-bar');
  if (!el) return;
  try {
    const r = await fetch('/api/health');
    const h = await r.json();
    if (!r.ok) throw new Error(h.message || 'HTTP ' + r.status);
    const cdp = h.cdpReachable ? 'OK' : (h.cdpConfigured ? 'недоступен' : 'не настроен');
    el.textContent = [
      'OpenCode CLI: ' + (h.opencode ? 'OK' : 'нет'),
      'agent-prompt: ' + (h.agentPrompt ? 'OK' : 'нет'),
      'CDP: ' + cdp,
      'задача: ' + (h.jobRunning ? 'идёт' : 'нет') + (h.jobQueued ? ' (в очереди: ' + h.jobQueued + ')' : ''),
      'диалог: ' + (h.dialogRunning ? 'идёт' : 'нет')
    ].join(' · ');
  } catch (e) {
    el.textContent = 'Состояние: ' + e.message;
  }
}

async function loadArchive(){
  try {
    const r = await fetch('/api/archive?light=1');
    const data = await r.json();
    if (!r.ok) throw new Error(data.message || 'Ошибка загрузки архива');
    DATA = data.rows || [];
    PROJECTS = data.projects || [];
    DATES = data.dates || [];
    DETAIL_CACHE = {};
    fillProjectSelect();
    fillFilters();
    render();
    if (typeof suggestNextRound === 'function') suggestNextRound();
    if (typeof loadHealth === 'function') loadHealth();
  } catch (e) {
    DATA = []; render();
    setMsg(e.message);
  }
}

async function fullRow(i){
  const r = DATA[i];
  if (!r) throw new Error('Строка архива не найдена');
  const key = [r.project, r.dateKey, r.round || '', r.base].join('|');
  if (DETAIL_CACHE[key]) return DETAIL_CACHE[key];
  const q = new URLSearchParams({project: r.project, dateKey: r.dateKey, base: r.base});
  if (r.round) q.set('round', String(r.round));
  const resp = await fetch('/api/archive/detail?' + q.toString());
  const data = await resp.json();
  if (!resp.ok) throw new Error(data.message || 'HTTP ' + resp.status);
  DETAIL_CACHE[key] = data.row;
  return data.row;
}

function render(){
  const fp = document.getElementById('f-project').value;
  const fd = document.getElementById('f-date').value;
  const pairs = [];
  DATA.forEach((r, idx) => {
    if ((!fp || r.project === fp) && (!fd || r.dateKey === fd)) pairs.push({r, idx});
  });
  document.getElementById('count').textContent = `строк: ${pairs.length} из ${DATA.length}`;
  const tb = document.getElementById('rows');
  tb.innerHTML = '';
  if (!pairs.length){
    tb.innerHTML = `<tr><td colspan="8" class="empty" style="padding:22px">${DATA.length ? 'Нет записей под фильтр' : 'В архиве пока нет файлов. Добавьте .txt через форму выше.'}</td></tr>`;
    return;
  }
  pairs.forEach(({r, idx}) => {
    const tr = document.createElement('tr');
    tr.insertAdjacentHTML('beforeend', `
      <td>
        <button class="proj-btn" onclick="openDetail(${idx})">${esc(r.project)}</button>
        <span class="meta">${r.round ? 'раунд ' + esc(r.round) + ' · ' : ''}${esc(r.base)}</span>
      </td>`);
    tr.insertAdjacentHTML('beforeend', `
      <td class="date">${esc(r.date)}
        <span class="status">${esc(r.status || '')}</span>
      </td>`);
    let ocHtml = '<span class="empty">—</span>';
    const autoBtn = (r.round && (r.inputExists || r.input))
      ? ` <button class="act" onclick="autoRound(${idx})">Авто</button>` : '';
    if (r.opencode && r.opencode.length){
      const last = r.opencode[r.opencode.length - 1];
      const pills = r.opencode.length > 1 ? `<span class="pill">×${r.opencode.length}</span>` : '';
      ocHtml = `<span class="badge ${verClass(last.verdict)}" onclick="openOpencode(${idx})">${esc(last.verdict)}</span>${pills}${autoBtn}`;
    } else if (r.round && (r.inputExists || r.input)){
      ocHtml = `<button class="act" onclick="runRound(${idx})">Запустить Opencode</button>${autoBtn}`;
    }
    tr.insertAdjacentHTML('beforeend', `<td>${ocHtml}</td>`);
    const ph = r.prompt && r.prompt.exists
      ? `<button class="badge b-other" style="cursor:pointer;border:1px solid var(--other-bd)" onclick="openPrompt(${idx})">открыть</button>`
      : '<span class="empty">—</span>';
    tr.insertAdjacentHTML('beforeend', `<td>${ph}</td>`);
    MODELS.forEach(m => {
      const a = r.models ? r.models[m.key] : null;
      const cell = a ? badgeHtml(a.verdict, `openModel(${idx},'${m.key}')`) : '<span class="empty">—</span>';
      tr.insertAdjacentHTML('beforeend', `<td>${cell}</td>`);
    });
    tb.appendChild(tr);
  });
}

function attachPreCopyButtons(container){
  if (!container || !container.querySelectorAll) return;
  container.querySelectorAll('pre').forEach(p => {
    if (p.parentNode && p.parentNode.classList && p.parentNode.classList.contains('pre-wrap')) return;
    const wrap = document.createElement('div');
    wrap.className = 'pre-wrap';
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'pre-copy';
    btn.textContent = 'Копировать';
    btn.addEventListener('click', () => {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(p.textContent || '');
      }
    });
    p.parentNode.insertBefore(wrap, p);
    wrap.appendChild(p);
    wrap.appendChild(btn);
  });
}

const modal = document.getElementById('modal');
const modalTitle = document.getElementById('modal-title');
const modalBody = document.getElementById('modal-body');
function showModal(title, html){
  modalTitle.textContent = title;
  modalBody.innerHTML = html;
  attachPreCopyButtons(modalBody);
  modal.classList.remove('hidden');
}
function closeModal(){ modal.classList.add('hidden'); }
function archiveRoot(r){ return `Анализ\\\\${r.dateKey}\\\\Проекты\\\\${r.project}`; }

async function openDetail(i){
  let r;
  try { r = await fullRow(i); } catch (e) { setMsg(e.message); return; }
  const round = r.round || null;
  const ocDir = `Вердикт opencode\\\\${round || '<N>'}\\\\`;
  let html = `<p class="tree">${esc(archiveRoot(r))}\\\\</p>`;
  if (round){
    html += `<div class="row" style="margin-bottom:8px">
      <button class="primary act" onclick="runRound(${i})">Запустить Opencode</button>
      <button class="act" onclick="autoRound(${i})">Авто: OpenCode → Google → далее</button>
      ${r.prompt && r.prompt.exists ? `<button class="act" onclick="copyPrompt(${i})">Копировать промт для Google</button>` : ''}
    </div>`;
  }
  const lastOc = r.opencode && r.opencode.length ? r.opencode[r.opencode.length - 1] : null;
  if (lastOc && String(lastOc.verdict || '').trim().toUpperCase().startsWith('ПРИНЯТЬ')){
    html += `<div class="row" style="margin-bottom:8px">
      <button class="act" onclick="exportQuarantine(${i})">Экспорт в карантин</button>
    </div>`;
  }
  const inputLabel = round ? `Промты гугл\\\\${round}\\\\${r.base}.txt` : `Вход\\\\${r.base}.txt`;
  html += `<details open><summary>${esc(inputLabel)}</summary>${r.input ? pre(r.input) : '<p class="muted">файл не найден</p>'}</details>`;
  html += `<details><summary>${esc(ocDir)} (${r.opencode.length})</summary>`;
  if (r.opencode.length){
    r.opencode.forEach(o => {
      html += `<div style="margin:6px 0">
                 <span class="pill">N=${o.n}</span>
                 <span class="badge ${verClass(o.verdict)}">${esc(o.verdict)}</span>
                 ${pre(o.text)}
                 ${o.log ? `<p class="meta">лог: ${esc(o.log)}</p>` : ''}
               </div>`;
    });
  } else {
    html += '<p class="muted">Вердиктов нет.</p>';
  }
  html += '</details>';
  const promptLabel = round ? `${esc(ocDir)}${esc(r.base)}.google.txt` : 'Промты гугл\\\\';
  html += `<details><summary>${promptLabel}</summary>${r.prompt && r.prompt.exists ? pre(r.prompt.text) : '<p class="muted">промт не создан</p>'}</details>`;
  MODELS.forEach(m => {
    const a = r.models ? r.models[m.key] : null;
    html += `<details><summary>${esc(m.folder)}\\\\</summary>${a ? pre(a.text) : '<p class="muted">анализ не добавлен</p>'}</details>`;
  });
  showModal(`Все артефакты — ${r.project}`, html);
}

async function openOpencode(i){
  let r;
  try { r = await fullRow(i); } catch (e) { setMsg(e.message); return; }
  let html = `<p class="tree">${esc(archiveRoot(r))}\\\\Вердикт opencode\\\\</p>`;
  if (!r.opencode.length){ html += '<p class="muted">Вердиктов нет.</p>'; }
  r.opencode.forEach(o => {
    html += `<details ${o === r.opencode[r.opencode.length - 1] ? 'open' : ''}>
               <summary>N=${o.n} — ${esc(o.verdict)}</summary>
               ${pre(o.text)}
               ${o.log ? `<p class="meta">лог: ${esc(o.log)}</p>` : ''}
             </details>`;
  });
  showModal(`Вердикт Opencode — ${r.project}`, html);
}

async function openPrompt(i){
  let r;
  try { r = await fullRow(i); } catch (e) { setMsg(e.message); return; }
  if (!r.prompt || !r.prompt.exists) return;
  showModal(`Промт Google — ${r.project}`, pre(r.prompt.text));
}

async function openModel(i, key){
  let r;
  try { r = await fullRow(i); } catch (e) { setMsg(e.message); return; }
  const a = r.models ? r.models[key] : null;
  if (!a) return;
  const m = MODELS.find(x => x.key === key);
  showModal(`${m.label} — ${r.project}`,
    `<p class="tree">${esc(archiveRoot(r))}\\\\Анализ ИИ чатов\\\\${esc(m.folder)}\\\\${r.round ? esc(r.round) + '\\\\' : ''}${esc(r.base)}.txt</p>${pre(a.text)}`);
}

async function postJson(url, payload){
  setMsg('Выполняется...');
  try {
    const r = await fetch(url, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload || {})
    });
    const data = await r.json();
    if (r.status === 409 && data && data.conflict && !(payload && payload.overwrite)) {
      if (confirm((data.message || 'Файл уже существует и отличается.') + '\\nПерезаписать?')) {
        return await postJson(url, Object.assign({}, payload || {}, {overwrite: true}));
      }
      setMsg('Перезапись отменена.');
      return;
    }
    if (!r.ok) {
      setMsg(data.message || `HTTP ${r.status}`);
      return;
    }
    if (['/api/archive/save', '/api/save', '/api/round/prompt', '/api/round/analysis', '/api/round/next', '/api/round/auto'].indexOf(url) >= 0) {
      if (typeof clearDraft === 'function') clearDraft();
    }
    setMsg(data.message || JSON.stringify(data, null, 2));
    if (data.job_id) {
      if (!pollTimer) pollTimer = setTimeout(pollJob, 500);
    }
    await loadArchive();
  } catch (e) {
    setMsg('Ошибка: ' + e.message);
  }
}

async function exportQuarantine(i){
  const r = DATA[i];
  if (!r) return;
  const where = r.round ? `раунд ${r.round}, ${r.base}` : r.base;
  if (!confirm(`Экспортировать итог ПРИНЯТЬ «${r.project}» (${where}) в карантин?`)) return;
  await postJson('/api/quarantine/export', {
    project: r.project,
    dateKey: r.dateKey,
    round: r.round,
    base: r.base,
    confirm: true
  });
}

async function pollJob(){
  try {
    const r = await fetch('/api/job');
    const job = await r.json();
    if (!r.ok) throw new Error(job.message || `HTTP ${r.status}`);
    if (job.running) {
      let text = `Выполняется задача #${job.id} (${job.mode})...`;
      if (job.queued > 0) text += ` (в очереди: ${job.queued})`;
      if (job.last_output) text += '\\n' + job.last_output;
      setMsg(text);
      pollTimer = setTimeout(pollJob, 1500);
    } else {
      let text = job.output || job.last_output || 'Готово.';
      const res = job.result;
      if (res && res.auto) {
        text += '\\n' + (res.auto.ok ? 'Авто-этапы: готово' : 'Авто-этапы: ошибка')
          + (res.auto.stopReason ? ' — ' + res.auto.stopReason : '');
      }
      if (res && res.google_prompt) {
        try {
          await navigator.clipboard.writeText(res.google_prompt);
          text += '\\nПромт для Google скопирован в буфер.';
        } catch (e) {
          text += '\\nПромт для Google готов: ' + (res.google_prompt_path || 'в папке раунда') + ' (скопируйте вручную).';
        }
      } else if (res && res.verdict_short) {
        text += '\\nВердикт: ' + res.verdict_short;
      }
      setMsg(text);
      pollTimer = null;
      await loadArchive();
    }
  } catch (e) {
    setMsg('Ошибка опроса задачи: ' + e.message);
    pollTimer = null;
  }
}

function saveArchive(run){
  postJson('/api/archive/save', {
    project: document.getElementById('project').value,
    slug: document.getElementById('slug').value,
    text: document.getElementById('body').value,
    run: !!run
  });
}
function runQueue(){ postJson('/api/run', {}); }

function roundForm(){
  return {
    project: document.getElementById('project').value,
    round: document.getElementById('round').value,
    base: document.getElementById('base').value,
    model: document.getElementById('model').value,
    text: document.getElementById('body').value
  };
}
function normBaseClient(raw, fallback){
  let s = String(raw == null ? '' : raw).trim() || String(fallback || '');
  s = s.replace(/\\.txt$/i, '').trim();
  return s || '1';
}
function suggestNextRound(){
  if (!ROUND_TOUCHED){
    const projEl = document.getElementById('project');
    const proj = projEl ? projEl.value : '';
    let maxR = 0;
    (DATA || []).forEach(r => {
      if (r.project === proj && r.round && Number(r.round) > maxR) maxR = Number(r.round);
    });
    const roundEl = document.getElementById('round');
    if (roundEl) roundEl.value = String(maxR + 1);
  }
  updatePathPreview();
  if (typeof switchDraftContext === 'function') switchDraftContext();
  else if (typeof restoreDraft === 'function') restoreDraft();
}
function updatePathPreview(){
  const el = document.getElementById('path-preview');
  if (!el) return;
  const projEl = document.getElementById('project');
  const roundEl = document.getElementById('round');
  const baseEl = document.getElementById('base');
  const modelEl = document.getElementById('model');
  const proj = (projEl && projEl.value) || 'Ai queue';
  const rno = (roundEl && roundEl.value) || '1';
  const base = normBaseClient(baseEl && baseEl.value, rno);
  const m = (MODELS.find(x => x.key === (modelEl && modelEl.value)) || MODELS[0] || {folder: ''});
  const bs = String.fromCharCode(92);
  el.textContent =
    'Промт: Анализ' + bs + '<ДДММГГ>' + bs + 'Проекты' + bs + proj + bs + 'Промты гугл' + bs + rno + bs + base + '.txt · ' +
    'Анализ: Анализ' + bs + '<ДДММГГ>' + bs + 'Проекты' + bs + proj + bs + 'Анализ ИИ чатов' + bs + m.folder + bs + rno + bs + base + '.txt';
}
function draftKey(){
  const pEl = document.getElementById('project');
  const rEl = document.getElementById('round');
  const bEl = document.getElementById('base');
  const p = (pEl && pEl.value) || '';
  const r = (rEl && rEl.value) || '';
  const b = normBaseClient(bEl && bEl.value, r);
  return 'ai-queue:draft:' + p + '|' + r + '|' + b;
}
function saveDraft(keyOverride){
  try {
    const el = document.getElementById('body');
    if (!el) return;
    const key = keyOverride || draftKey();
    ACTIVE_DRAFT_KEY = key;
    if (el.value) localStorage.setItem(key, el.value);
    else localStorage.removeItem(key);
  } catch (e) {}
}
function restoreDraft(keyOverride){
  try {
    const el = document.getElementById('body');
    if (!el) return;
    const key = keyOverride || draftKey();
    ACTIVE_DRAFT_KEY = key;
    if (el.value) return;
    const saved = localStorage.getItem(key);
    if (saved) el.value = saved;
  } catch (e) {}
}
function switchDraftContext(){
  try {
    const el = document.getElementById('body');
    const prevKey = ACTIVE_DRAFT_KEY;
    const nextKey = draftKey();
    if (prevKey && prevKey !== nextKey) saveDraft(prevKey);
    ACTIVE_DRAFT_KEY = nextKey;
    if (el && prevKey && prevKey !== nextKey) {
      el.value = localStorage.getItem(nextKey) || '';
    } else {
      restoreDraft(nextKey);
    }
  } catch (e) {}
}
function clearDraft(){
  try { localStorage.removeItem(draftKey()); } catch (e) {}
}
function saveRoundPrompt(run){
  const f = roundForm();
  postJson('/api/round/prompt', {
    project: f.project, round: f.round, base: f.base || f.round,
    text: f.text, run: !!run
  });
}
function saveRoundAnalysis(){
  const f = roundForm();
  postJson('/api/round/analysis', {
    project: f.project, round: f.round, base: f.base || f.round,
    model: f.model, text: f.text
  });
}
function saveNextRound(run){
  const f = roundForm();
  postJson('/api/round/next', {
    project: f.project, fromRound: f.round, text: f.text, run: !!run
  });
}
function autoRoundForm(){
  const f = roundForm();
  const mr = Number(document.getElementById('auto-rounds').value || 1);
  postJson('/api/round/auto', {
    project: f.project, round: f.round, base: f.base || f.round, maxRounds: mr
  });
}
function autoRound(i){
  const r = DATA[i];
  if (!r || !r.round) return;
  const mrEl = document.getElementById('auto-rounds');
  const mr = Number((mrEl && mrEl.value) || 1);
  closeModal();
  postJson('/api/round/auto', {
    project: r.project, dateKey: r.dateKey, round: r.round, base: r.base, maxRounds: mr
  });
}
function runRound(i){
  const r = DATA[i];
  if (!r || !r.round) return;
  closeModal();
  postJson('/api/round/run', {
    project: r.project, dateKey: r.dateKey, round: r.round, base: r.base
  });
}
async function copyPrompt(i){
  let r;
  try { r = await fullRow(i); } catch (e) { setMsg('Не удалось скопировать: ' + e.message); return; }
  if (!r || !r.prompt || !r.prompt.exists) return;
  try {
    await navigator.clipboard.writeText(r.prompt.text);
    setMsg('Промт для Google скопирован в буфер.');
  } catch (e) {
    setMsg('Не удалось скопировать: ' + e.message);
  }
}

document.addEventListener('keydown', e => { if (e.key === 'Escape') closeModal(); });
modal.addEventListener('click', e => { if (e.target === modal) closeModal(); });
(function bindArchiveForm(){
  const rnd = document.getElementById('round');
  if (rnd) {
    const onRound = () => { ROUND_TOUCHED = true; updatePathPreview(); switchDraftContext(); };
    rnd.addEventListener('input', onRound);
    rnd.addEventListener('change', onRound);
  }
  ['project', 'base', 'model'].forEach(id => {
    const el = document.getElementById(id);
    if (!el) return;
    const onField = () => { updatePathPreview(); switchDraftContext(); };
    el.addEventListener('input', onField);
    el.addEventListener('change', onField);
  });
  const bodyEl = document.getElementById('body');
  if (bodyEl) bodyEl.addEventListener('input', () => saveDraft());
})();
window.addEventListener('beforeunload', e => {
  const body = document.getElementById('body');
  const dirty = !!(body && body.value.trim());
  const busy = (pollTimer !== null) || !!(DLG_LAST && DLG_LAST.running);
  if (dirty || busy) {
    e.preventDefault();
    e.returnValue = '';
  }
});
loadArchive();
</script>
</body>
</html>
""".replace("__COMMON_PASTE_JS__", COMMON_PASTE_JS.replace("__NOTE__", "setMsg")
).replace("__DLG_ORDER_DEFAULT__", ",".join(DIALOG_ORDER)
).replace("__DLG_MODEL_GOOGLE__", DIALOG_MODELS["google"]
).replace("__DLG_MODEL_DEEPSEEK__", DIALOG_MODELS["deepseek"]
).replace("__DLG_MODEL_MIMO__", DIALOG_MODELS["mimo"]
).replace("__DLG_MODEL_OLLAMA__", DIALOG_MODELS["ollama"])

HTML_QUEUE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>ai-queue — очередь</title>
<style>
  body { font-family: system-ui, sans-serif; max-width: 1080px; margin: 24px auto; padding: 0 16px; }
  input, textarea, button { font: inherit; padding: 7px 10px; box-sizing: border-box; }
  input { width: 320px; }
  textarea { width: 100%; height: 220px; margin: 8px 0; }
  button { cursor: pointer; margin-right: 6px; }
  .small { padding: 3px 7px; font-size: 12px; }
  pre { background: #f4f4f6; padding: 12px; white-space: pre-wrap; max-height: 320px; overflow: auto; }
  table { width: 100%; border-collapse: collapse; margin-top: 16px; font-size: 14px; }
  th, td { border: 1px solid #ddd; padding: 6px; text-align: left; vertical-align: top; }
  a { color: #2563eb; }
</style>
</head>
<body>
  <h2>Очередь D:\\ai-queue</h2>
  <p><a href="/archive">← Архив разборов</a></p>
  <div id="dlg-state" style="margin:6px 0;font-size:13px"></div>
  <div>
    <input id="slug" placeholder="короткая-тема (например audit-cache)">
    <button onclick="saveOnly()">Сохранить .txt и отметить в state.tsv</button>
    <button onclick="saveAndRun()">Сохранить и скормить OpenCode</button>
    <button onclick="runNext()">Скормить всю очередь inbox</button>
  </div>
  <div>
    <button type="button" onclick="pasteFromClipboard()">Вставить из буфера</button>
    <button type="button" onclick="clearBody()">Очистить</button>
  </div>
  <textarea id="body" placeholder="Вставьте сюда ответ из режима ИИ Google..."></textarea>
  <pre id="out">Готово.</pre>
  <table id="tbl">
    <thead><tr><th>Статус</th><th>Дата</th><th>Файл</th><th>Вердикт</th><th>Файлы</th></tr></thead>
    <tbody></tbody>
  </table>
<script>
let pollTimer = null;
function setOut(text){ document.getElementById('out').textContent = text || ''; }

__COMMON_PASTE_JS__

async function refresh() {
  const r = await fetch('/api/state');
  const rows = await r.json();
  const tb = document.querySelector('#tbl tbody');
  tb.innerHTML = '';
  for (const row of rows.reverse()) {
    const tr = document.createElement('tr');
    for (const k of ['status', 'updated_at', 'file', 'verdict_short']) {
      const td = document.createElement('td');
      td.textContent = row[k] || '';
      tr.appendChild(td);
    }
    const actions = document.createElement('td');
    if (row.verdict_file) {
      const b = document.createElement('button');
      b.className = 'small';
      b.textContent = 'Вердикт';
      b.onclick = () => showFile(row.verdict_file);
      actions.appendChild(b);
    }
    if (row.google_prompt_file) {
      const b = document.createElement('button');
      b.className = 'small';
      b.textContent = 'Копировать промт Google';
      b.onclick = () => copyFile(row.google_prompt_file);
      actions.appendChild(b);
    }
    if (row.log) {
      const b = document.createElement('button');
      b.className = 'small';
      b.textContent = 'Лог';
      b.onclick = () => showFile(row.log);
      actions.appendChild(b);
    }
    tr.appendChild(actions);
    tb.appendChild(tr);
  }
}
async function readArtifact(path) {
  const r = await fetch('/api/file?path=' + encodeURIComponent(path));
  const data = await r.json();
  if (!r.ok) throw new Error(data.message || 'Ошибка чтения');
  return data.content;
}
async function showFile(path) {
  try {
    document.getElementById('out').textContent = await readArtifact(path);
  } catch (e) {
    document.getElementById('out').textContent = e.message;
  }
}
async function copyFile(path) {
  try {
    const text = await readArtifact(path);
    await navigator.clipboard.writeText(text);
    document.getElementById('out').textContent = 'Скопирован промт Google:\\n\\n' + text;
  } catch (e) {
    document.getElementById('out').textContent = e.message;
  }
}
async function post(url, payload) {
  document.getElementById('out').textContent = 'Выполняется...';
  try {
    const r = await fetch(url, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload || {})
    });
    const data = await r.json();
    if (!r.ok) {
      document.getElementById('out').textContent = data.message || `HTTP ${r.status}`;
      return;
    }
    document.getElementById('out').textContent = data.message || JSON.stringify(data, null, 2);
    if (data.job_id) {
      if (!pollTimer) pollTimer = setTimeout(pollJob, 500);
    } else {
      await refresh();
    }
  } catch (e) {
    document.getElementById('out').textContent = 'Ошибка: ' + e.message;
  }
}
async function pollJob() {
  try {
    const r = await fetch('/api/job');
    const job = await r.json();
    if (!r.ok) throw new Error(job.message || `HTTP ${r.status}`);
    if (job.running) {
      let text = `Выполняется задача #${job.id} (${job.mode})...`;
      if (job.queued > 0) text += ` (в очереди: ${job.queued})`;
      if (job.last_output) text += '\\n' + job.last_output;
      document.getElementById('out').textContent = text;
      pollTimer = setTimeout(pollJob, 1500);
    } else {
      document.getElementById('out').textContent = job.output || job.last_output || 'Готово.';
      pollTimer = null;
      await refresh();
    }
  } catch (e) {
    document.getElementById('out').textContent = 'Ошибка опроса задачи: ' + e.message;
    pollTimer = null;
  }
}
function saveOnly() {
  post('/api/save', {slug: slug.value, text: body.value, run: false});
}
function saveAndRun() {
  post('/api/save', {slug: slug.value, text: body.value, run: true});
}
function runNext() {
  post('/api/run', {});
}
async function refreshActivity(){
  // P4.032: состояние диалога из GET /api/job (dialog_running) на /queue.
  try {
    const r = await fetch('/api/job');
    const job = await r.json();
    if (!r.ok) return;
    const el = document.getElementById('dlg-state');
    if (!el) return;
    if (job.dialog_running){
      el.textContent = 'Сейчас идёт диалог Google ↔ deepseek ↔ mimo (dialog_running). Новые задачи очереди не запускаются, пока он идёт. Консольный feed.ps1 диалог не блокирует — см. README, «Диалог».';
    } else if (job.running){
      el.textContent = 'Идёт задача очереди #' + job.id + ' (' + job.mode + ')...';
    } else {
      el.textContent = '';
    }
  } catch (e) { /* индикатор активности не критичен */ }
}
refresh();
refreshActivity();
setInterval(refreshActivity, 3000);
</script>
</body>
</html>
""".replace("__COMMON_PASTE_JS__", COMMON_PASTE_JS.replace("__NOTE__", "setOut"))


def allowed_origins():
    return {f"http://{HOST}:{PORT}", f"http://localhost:{PORT}"}


def allowed_hosts():
    return {f"{HOST}:{PORT}", f"localhost:{PORT}"}


def sanitize_project(name: str) -> str:
    clean = re.sub(r"[^0-9A-Za-zА-Яа-яЁё _.-]+", "-", str(name or "").strip())
    return avoid_reserved(clean.strip(" .-")[:80])


def parse_date_key(key: str):
    # P4.007: ключ даты — реальная дата ДДММГГ, а не просто 6 цифр
    # («999999» и «310226» не проходят).
    try:
        return datetime.strptime(str(key if key is not None else "").strip(), "%d%m%y")
    except (TypeError, ValueError):
        return None


def date_label(key: str) -> str:
    parsed = parse_date_key(key)
    return parsed.strftime("%d.%m.%Y") if parsed else key


def archive_date_sort_key(key: str):
    parsed = parse_date_key(key)
    return parsed or datetime.min


def rel_path(path: Path) -> str:
    try:
        return str(path.resolve().relative_to(ROOT))
    except (OSError, ValueError):
        return str(path)


def project_date_key(proj_dir: Path) -> str:
    try:
        if proj_dir.parent.name == "Проекты" and DATE_KEY_RE.match(proj_dir.parent.parent.name):
            return proj_dir.parent.parent.name
    except (AttributeError, IndexError):
        pass
    return datetime.now().strftime("%d%m%y")


def parse_round_no(raw) -> int:
    if isinstance(raw, bool):
        raise ValueError("Номер раунда должен быть целым числом")
    s = str(raw if raw is not None else "").strip()
    if not s.isdigit():
        raise ValueError("Номер раунда должен быть положительным целым числом")
    n = int(s)
    if n < 1 or n > 999999:
        raise ValueError("Номер раунда вне диапазона")
    return n


def sanitize_base(raw, default="") -> str:
    s = str(raw if raw is not None else "").strip() or str(default or "")
    s = re.sub(r"\.txt$", "", s, flags=re.IGNORECASE).strip()
    s = re.sub(r"[^0-9A-Za-zА-Яа-яЁё._-]+", "-", s).strip(" .-")
    return avoid_reserved(s[:80].strip(" .-"))


def resolve_project_dir(project: str, date_key=None) -> Path:
    project = sanitize_project(project)
    if not project:
        raise ValueError("Пустой проект")
    if date_key:
        dk = str(date_key).strip()
        if not DATE_KEY_RE.match(dk) or parse_date_key(dk) is None:
            raise ValueError("Некорректный ключ даты архива")
        return ARCHIVE / dk / "Проекты" / project
    matches = [(archive_date_sort_key(dk), pdir) for dk, pdir in iter_project_dirs() if pdir.name == project]
    if matches:
        matches.sort(key=lambda item: item[0])
        return matches[-1][1]
    return ARCHIVE / datetime.now().strftime("%d%m%y") / "Проекты" / project


def read_queue_map() -> dict:
    if not QUEUE_MAP.is_file():
        return {}
    try:
        data = json.loads(QUEUE_MAP.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_queue_map(data: dict):
    QUEUE_MAP.parent.mkdir(parents=True, exist_ok=True)
    tmp = QUEUE_MAP.with_name(QUEUE_MAP.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    tmp.replace(QUEUE_MAP)


def round_artifact_paths(proj_dir: Path, round_no, base: str):
    out_dir = proj_dir / "Вердикт opencode" / str(int(round_no))
    verdict = None
    for cand in (out_dir / (base + ".verdict.txt"), out_dir / (base + ".txt")):
        try:
            if cand.is_file() and cand.stat().st_size > 0:
                verdict = cand
                break
        except OSError:
            continue
    prompt = out_dir / (base + ".google.txt")
    if not (prompt.is_file() and prompt.stat().st_size > 0):
        prompt = None
    log = out_dir / (base + ".log")
    if not (log.is_file() and log.stat().st_size > 0):
        log = None
        if out_dir.is_dir():
            for lf in sorted(out_dir.glob("*.log")):
                if lf.name.endswith("__" + base + ".log"):
                    log = lf
                    break
    return verdict, prompt, log


def _round_sha_path(proj_dir: Path, round_no: int, base: str) -> Path:
    return proj_dir / "Вердикт opencode" / str(int(round_no)) / (base + ".input.sha256")


def _round_input_sha256(proj_dir: Path, round_no: int, base: str) -> str:
    prompt_path = proj_dir / "Промты гугл" / str(round_no) / (base + ".txt")
    return hashlib.sha256(prompt_path.read_bytes()).hexdigest()


def round_result(project: str, date_key, round_no, base: str, only_file: str = "") -> dict:
    proj_dir = resolve_project_dir(project, date_key)
    vf, pf, lf = round_artifact_paths(proj_dir, round_no, base)
    vtext = read_text(vf) if vf else None
    ptext = read_text(pf) if pf else None
    state_status = ""
    if only_file:
        for row in read_state():
            if (row.get("file") or "").strip() == only_file:
                state_status = (row.get("status") or "").strip()
                break
    status = state_status or ("скормил" if vtext else "ждёт Opencode")
    return {
        "project": proj_dir.name,
        "dateKey": project_date_key(proj_dir),
        "round": int(round_no),
        "base": base,
        "status": status,
        "verdict_path": rel_path(vf) if vf else "",
        "verdict": vtext or "",
        "verdict_short": first_line(vtext or ""),
        "google_prompt_path": rel_path(pf) if pf else "",
        "google_prompt": ptext or "",
        "log_path": rel_path(lf) if lf else "",
    }


def next_filename(slug: str) -> str:
    today = datetime.now().strftime("%Y-%m-%d")
    clean = re.sub(r"[^0-9A-Za-zА-Яа-яЁё_-]+", "-", slug.strip()).strip("-")
    clean = clean[:60].strip("-") or "note"
    pattern = re.compile(rf"^{today}_(\d{{3}})__")
    nums = []
    folders = [ROOT / folder for folder in ("inbox", "done", "failed")]
    if ARCHIVE.is_dir():
        folders.extend(ARCHIVE.glob("*/Проекты/*/Вход"))
    for p in folders:
        try:
            if not p.exists():
                continue
            for f in p.glob(f"{today}_*.txt"):
                m = pattern.match(f.name)
                if m:
                    nums.append(int(m.group(1)))
        except OSError:
            continue
    seq = max(nums, default=0) + 1
    return f"{today}_{seq:03d}__{clean}.txt"


def run_feed(sync_only: bool = False, only_file: str = "", timeout: int = 600) -> str:
    cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(FEED), "-Root", str(ROOT)]
    if sync_only:
        cmd.append("-SyncOnly")
    if only_file:
        cmd += ["-OnlyFile", only_file]
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace",
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        # Убить только powershell недостаточно: opencode продолжит работу,
        # feed.lock освободится, файл останется в inbox — следующий прогон
        # вызовет LLM повторно. taskkill /T завершает всё дерево.
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        try:
            proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        return f"exit=timeout\nПревышен лимит ожидания {timeout} секунд: feed.ps1 и дочерние процессы остановлены."
    return f"exit={proc.returncode}\n{stdout}{stderr}".strip()


def _job_reject_reason_locked():
    """Причина отказа новой задаче; вызывать только под JOB_LOCK (AQ-036/037)."""
    if dialog_is_running():
        return ("идёт диалог Google ↔ deepseek ↔ mimo — задача очереди "
                "не запускается одновременно с ним")
    total = ((1 if CURRENT_JOB["running"] else 0)
             + len(JOB_QUEUE) + JOB_RESERVED)
    if total >= 1 + MAX_JOB_QUEUE:
        return f"очередь задач переполнена (лимит {MAX_JOB_QUEUE})"
    return ""


def reserve_background_job():
    """AQ-037: зарезервировать слот очереди до записи файла в inbox.

    Возвращает (True, "") или (False, причина). Резервация не даёт другому
    запросу занять последний слот между записью inbox-файла и постановкой
    задачи, а start_dialog() видит её как занятую очередь.
    """
    global JOB_RESERVED
    with JOB_LOCK:
        reason = _job_reject_reason_locked()
        if reason:
            return False, reason
        JOB_RESERVED += 1
        return True, ""


def release_job_reservation():
    """Снять неиспользованную резервацию слота (AQ-037)."""
    global JOB_RESERVED
    with JOB_LOCK:
        if JOB_RESERVED > 0:
            JOB_RESERVED -= 1


def _begin_job_locked(entry):
    """Переключить CURRENT_JOB на задачу entry. Вызывать только под JOB_LOCK."""
    CURRENT_JOB.update({
        "id": entry["id"],
        "running": True,
        "mode": entry["mode"],
        "started_at": datetime.now().isoformat(timespec="seconds"),
        "finished_at": "",
        "output": f"{entry['prefix']}Выполняется...".strip(),
        "project": entry["meta"].get("project", ""),
        "dateKey": entry["meta"].get("dateKey", ""),
        "round": entry["meta"].get("round"),
        "base": entry["meta"].get("base", ""),
        "file": entry["only_file"] or "",
        "result": None,
        "queued": len(JOB_QUEUE),
    })


def _run_job(entry):
    """Выполнить одну задачу очереди: вернёт (итоговый текст, снимок раунда)."""
    if entry["mode"] == "auto":
        return _run_auto_job(entry)
    sync_only = entry["mode"] == "sync"
    only_file = entry["only_file"]
    meta = entry["meta"]
    prefix = entry["prefix"]

    def round_snapshot():
        if meta.get("round") is None:
            return None
        try:
            return round_result(
                str(meta.get("project") or ""),
                meta.get("dateKey"),
                meta.get("round"),
                str(meta.get("base") or ""),
                only_file,
            )
        except (OSError, ValueError, TypeError):
            return None

    result = prefix.strip()
    round_res = None
    try:
        feed_out = run_feed(sync_only=sync_only, only_file=only_file)
        result = (prefix + feed_out).strip()
        if not sync_only:
            sync_archive_from_queue()
            round_res = round_snapshot()
            if (meta.get("round") is not None and meta.get("input_sha256")
                    and _feed_output_ok(feed_out)
                    and round_res and round_res.get("verdict")):
                proj_dir = resolve_project_dir(
                    str(meta.get("project") or ""), meta.get("dateKey")
                )
                sha_file = _round_sha_path(
                    proj_dir, int(meta["round"]), str(meta.get("base") or "")
                )
                with SAVE_LOCK:
                    sha_file.parent.mkdir(parents=True, exist_ok=True)
                    atomic_write(sha_file, str(meta["input_sha256"]) + "\n")
    except Exception as exc:  # noqa: BLE001 - задача не должна оставлять running=True
        result = (result + f"\nОшибка: {exc}").strip()
        round_res = round_snapshot()
    return result, round_res


def _job_dispatcher(entry):
    """Единственный рабочий поток: выполняет задачу и берёт следующую из
    JOB_QUEUE.popleft(), пока очередь не опустеет (P3.013).

    Итог завершившейся задачи уходит в CURRENT_JOB["last_output"], чтобы UI
    не потерял его, когда следующая задача сразу затирает output; при
    опустошении очереди — running=False, queued=0 и обновлённые output и
    last_output.
    """
    while entry is not None:
        try:
            result, round_res = _run_job(entry)
        except Exception as exc:  # noqa: BLE001 - сбой round_snapshot не должен застрять в running
            result = (f"{entry['prefix']}Ошибка: {exc}").strip()
            round_res = None
        with JOB_LOCK:
            CURRENT_JOB["last_output"] = result
            if JOB_QUEUE:
                nxt = JOB_QUEUE.popleft()
                _begin_job_locked(nxt)
                entry = nxt
                continue
            CURRENT_JOB.update({
                "running": False,
                "finished_at": datetime.now().isoformat(timespec="seconds"),
                "output": result,
                "result": round_res,
                "last_output": result,
                "queued": 0,
            })
            entry = None


def start_background_job(sync_only: bool, prefix: str = "", only_file: str = "",
                        job_meta=None, mode=None, reserved: bool = False):
    """P3.013/P4.019: поставить задачу в FIFO-очередь или запустить сразу.

    Возвращает пару (job_id, reason): при успехе (job_id, ""), при отказе
    (None, причина) — причина фиксируется под JOB_LOCK, чтобы вызывающий код
    не угадывал её повторной проверкой после отпускания лока.
    mode="auto" — задача автоматических этапов раунда (OpenCode -> Google -> далее).
    reserved=True — слот уже зарезервирован reserve_background_job() (AQ-037):
    резервация снимается здесь независимо от исхода.
    """
    global NEXT_JOB_ID, JOB_RESERVED
    if mode is None:
        mode = "sync" if sync_only else "run"
    if mode not in ("sync", "run", "auto"):
        raise ValueError(f"Неизвестный режим задачи: {mode!r}")
    meta = job_meta if isinstance(job_meta, dict) else {}
    entry = {"mode": mode, "prefix": prefix, "only_file": only_file, "meta": meta}
    with JOB_LOCK:
        if reserved and JOB_RESERVED > 0:
            JOB_RESERVED -= 1
        # P4.019/AQ-036/037: диалог и переполнение очереди проверяются под
        # JOB_LOCK, лимит учитывает и зарезервированные слоты.
        reason = _job_reject_reason_locked()
        if reason:
            return None, reason
        NEXT_JOB_ID += 1
        entry["id"] = NEXT_JOB_ID
        if CURRENT_JOB["running"]:
            JOB_QUEUE.append(entry)
            CURRENT_JOB["queued"] = len(JOB_QUEUE)
            return entry["id"], ""
        _begin_job_locked(entry)
        job_id = entry["id"]

    threading.Thread(target=_job_dispatcher, args=(entry,), daemon=True).start()
    return job_id, ""


def _write_round_file(target: Path, content: str, overwrite: bool = False):
    """Записать файл раунда: одинаковый текст идемпотентен, другой без
    overwrite — конфликт (409). Возвращает (written, conflict)."""
    payload = content + "\n"
    with SAVE_LOCK:
        if target.is_file():
            existing = read_text(target)
            if existing is not None and existing.strip() == content.strip():
                return False, False
            if not overwrite:
                return False, True
        target.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(target, payload)
        return True, False


def save_round_prompt(project, date_key, round_no, base, text, run=False, overwrite=False):
    content = str(text or "").strip()
    if not content:
        raise ValueError("Пустой текст")
    n = parse_round_no(round_no)
    b = sanitize_base(base, n)
    if not b:
        raise ValueError("Укажите имя файла раунда")
    proj_dir = resolve_project_dir(project, date_key)
    dk = project_date_key(proj_dir)
    target = proj_dir / "Промты гугл" / str(n) / (b + ".txt")
    info = {"project": proj_dir.name, "dateKey": dk, "round": n, "base": b, "path": rel_path(target)}
    _written, conflict = _write_round_file(target, content, overwrite=bool(overwrite))
    if conflict:
        return 409, {
            "conflict": True,
            "message": f"Файл уже существует и отличается: {rel_path(target)}. Подтвердите перезапись.",
            **info,
        }
    if run:
        code, result = start_round_run(proj_dir.name, dk, n, b)
        return code, {**info, **result}
    return 200, {"message": f"Сохранено: {rel_path(target)}", **info}


def save_round_analysis(project, date_key, round_no, base, model, text, overwrite=False):
    content = str(text or "").strip()
    if not content:
        raise ValueError("Пустой текст")
    mkey = str(model or "").strip().lower()
    folder = MODEL_FOLDERS.get(mkey)
    if not folder:
        raise ValueError("Неизвестная модель (deepseek, qwen, kimi, claude)")
    n = parse_round_no(round_no) if str(round_no or "").strip() else None
    b = sanitize_base(base, n if n is not None else "")
    if not b:
        raise ValueError("Укажите имя файла (base) или раунд")
    proj_dir = resolve_project_dir(project, date_key)
    chat_dir = proj_dir / "Анализ ИИ чатов" / folder
    # С раундом — в подпапку <N>, иначе тот же base в следующем раунде
    # молча перезаписал бы анализ предыдущего.
    target = chat_dir / str(n) / (b + ".txt") if n is not None else chat_dir / (b + ".txt")
    info = {
        "project": proj_dir.name,
        "dateKey": project_date_key(proj_dir),
        "round": n,
        "base": b,
        "path": rel_path(target),
    }
    _written, conflict = _write_round_file(target, content, overwrite=bool(overwrite))
    if conflict:
        return 409, {
            "conflict": True,
            "message": f"Файл уже существует и отличается: {rel_path(target)}. Подтвердите перезапись.",
            **info,
        }
    return 200, {"message": f"Сохранено: {rel_path(target)}", **info}


def _round_prompt_content(proj_dir: Path, n: int, b: str) -> str:
    prompt_path = proj_dir / "Промты гугл" / str(n) / (b + ".txt")
    if not prompt_path.is_file():
        raise ValueError(f"Не найден файл раунда: {rel_path(prompt_path)}")
    content = read_text(prompt_path)
    if not content:
        raise ValueError(f"Пустой файл раунда: {rel_path(prompt_path)}")
    return content


def _round_inbox_add(proj_dir: Path, dk: str, n: int, b: str, content: str):
    """Положить вход раунда в inbox и связать его с проектом в queue-map.json."""
    with SAVE_LOCK:
        fname = next_filename(f"{proj_dir.name}-r{n}-{b}")
        INBOX.mkdir(parents=True, exist_ok=True)
        atomic_write(INBOX / fname, content + "\n")
        qmap = read_queue_map()
        qmap[fname] = {
            "project": proj_dir.name,
            "dateKey": dk,
            "round": n,
            "base": b,
        }
        write_queue_map(qmap)
    return fname


def _round_inbox_remove(fname: str):
    with SAVE_LOCK:
        try:
            (INBOX / fname).unlink()
        except OSError:
            pass
        qmap = read_queue_map()
        if qmap.pop(fname, None) is not None:
            write_queue_map(qmap)


def start_round_run(project, date_key, round_no, base):
    n = parse_round_no(round_no)
    b = sanitize_base(base, n)
    if not b:
        raise ValueError("Укажите имя файла раунда")
    proj_dir = resolve_project_dir(project, date_key)
    dk = project_date_key(proj_dir)
    content = _round_prompt_content(proj_dir, n, b)
    prompt_path = proj_dir / "Промты гугл" / str(n) / (b + ".txt")
    input_sha = _round_input_sha256(proj_dir, n, b)
    prefix = f"Раунд {n} ({b}) — {proj_dir.name}: {rel_path(prompt_path)}\n"
    meta = {"project": proj_dir.name, "dateKey": dk, "round": n, "base": b,
            "input_sha256": input_sha}
    # AQ-037: слот резервируется до записи в inbox, чтобы отклонённый запуск
    # не оставлял файл, который может подхватить уже идущий feed.ps1.
    reserved, busy = reserve_background_job()
    if not reserved:
        return 409, {"message": f"Не запущено: {busy}.", **meta}
    try:
        fname = _round_inbox_add(proj_dir, dk, n, b, content)
    except Exception:
        release_job_reservation()
        raise
    job_id, busy = start_background_job(
        sync_only=False, prefix=prefix, only_file=fname, job_meta=meta,
        reserved=True,
    )
    if job_id is None:
        _round_inbox_remove(fname)
        return 409, {"message": f"Не запущено: {busy}.", **meta}
    return 202, {
        "job_id": job_id,
        "message": f"Запущена задача #{job_id}: раунд {n}, {b}.",
        **meta,
    }


# --- Автоматические этапы раунда: OpenCode -> Google AI Mode -> следующий раунд ---
# Один фоновый job (mode="auto") проходит раунды последовательно:
#   1) если вердикта ещё нет — кладёт Промты гугл\<N>\<base>.txt в inbox,
#      запускает feed.ps1 -OnlyFile и раскладывает результат в Вердикт opencode\<N>;
#   2) берёт .google.txt (промт для Google AI Mode) и получает ответ через CDP;
#   3) сохраняет ответ в Промты гугл\<N+1>\<N+1>.txt;
#   4) при maxRounds > 1 повторяет шаги 1–3 уже для следующего раунда.
# Внешние «Анализ ИИ чатов» не выдумываются: для них нет настроенных провайдеров.
ROUND_AUTO_MAX_ROUNDS = 20
ROUND_GOOGLE_QUESTION_MAX = 4000


def _parse_max_rounds(raw) -> int:
    if isinstance(raw, bool):
        raise ValueError("maxRounds должен быть целым числом")
    try:
        n = int(raw if raw not in (None, "") else 1)
    except (TypeError, ValueError):
        raise ValueError("maxRounds должен быть целым числом")
    if n < 1 or n > ROUND_AUTO_MAX_ROUNDS:
        raise ValueError(f"maxRounds должен быть от 1 до {ROUND_AUTO_MAX_ROUNDS}")
    return n


def start_round_auto(project, date_key, round_no, base, max_rounds=1):
    """Запустить автоматические этапы раунда в фоновой задаче (202/409)."""
    n = parse_round_no(round_no)
    b = sanitize_base(base, n)
    if not b:
        raise ValueError("Укажите имя файла раунда")
    mr = _parse_max_rounds(max_rounds)
    if n + mr > 999999:
        raise ValueError("Номер следующего раунда вне диапазона")
    proj_dir = resolve_project_dir(project, date_key)
    dk = project_date_key(proj_dir)
    # Проверяем стартовый промт до постановки в очередь: иначе 202 без данных.
    _round_prompt_content(proj_dir, n, b)
    meta = {
        "project": proj_dir.name, "dateKey": dk, "round": n, "base": b,
        "maxRounds": mr,
    }
    prefix = (f"Авто-этапы {proj_dir.name}: раунд {n} ({b}), "
              f"раундов: {mr}\n")
    job_id, busy = start_background_job(
        sync_only=False, prefix=prefix, only_file="", job_meta=meta, mode="auto",
    )
    if job_id is None:
        return 409, {"message": f"Не запущено: {busy}.", **meta}
    return 202, {
        "job_id": job_id,
        "message": f"Запущена задача #{job_id}: авто-этапы раунда {n} ({b}), раундов: {mr}.",
        **meta,
    }


def _auto_round_google_turn(prompt: str, round_no: int):
    """Ход Google AI Mode для .google.txt с логом в DIALOG_LOG_DIR."""
    started = time.monotonic()
    cdp_env = dialog_google_cdp_target()
    agent = "chrome-cdp"
    model = cdp_env
    out = ""
    err = ""
    exit_code = None
    error_msg = ""
    try:
        if not ROOT.is_dir():
            error_msg = f"Каталог очереди не найден: {ROOT}"
            return False, "", error_msg
        ok, text, err_text = dialog_google_cdp_turn(
            prompt, timeout=DIALOG_TURN_TIMEOUT,
            question_max=ROUND_GOOGLE_QUESTION_MAX, truncate_question=False,
        )
        if ok:
            exit_code = 0
            out = text
            return True, text, ""
        exit_code = "cdp_error"
        err = err_text
        error_msg = err_text
        return False, "", error_msg
    finally:
        write_dialog_log(
            round_no, "google", agent, model, time.monotonic() - started,
            exit_code, prompt, out, err, error_msg,
        )


def _feed_output_ok(output: str) -> bool:
    text = str(output or "").lstrip()
    return text == "exit=0" or text.startswith("exit=0\n") or text.startswith("exit=0\r\n")


def _run_auto_job(entry):
    """Выполнить автоматические этапы раундов; вернуть (текст, снимок)."""
    meta = entry["meta"]
    project = str(meta.get("project") or "")
    dk = str(meta.get("dateKey") or "")
    start_round = int(meta.get("round") or 1)
    start_base = str(meta.get("base") or start_round)
    max_rounds = int(meta.get("maxRounds") or 1)
    lines = [str(entry.get("prefix") or "").strip()]
    summary = {
        "ok": False,
        "project": project,
        "dateKey": dk,
        "startRound": start_round,
        "startBase": start_base,
        "maxRounds": max_rounds,
        "endRound": start_round,
        "endBase": start_base,
        "processed": [],
        "nextRound": None,
        "nextBase": "",
        "nextPromptPath": "",
        "stopReason": "",
    }
    last_res = None
    cur_round = start_round
    cur_base = start_base
    try:
        proj_dir = resolve_project_dir(project, dk)
        dk = project_date_key(proj_dir)
        summary["dateKey"] = dk
        for step in range(max_rounds):
            cur_round = start_round + step
            cur_base = start_base if step == 0 else str(cur_round)
            summary["endRound"] = cur_round
            summary["endBase"] = cur_base
            # Если файла раунда нет — это ошибка, а не молчаливый пропуск.
            _ = _round_prompt_content(proj_dir, cur_round, cur_base)
            res = round_result(project, dk, cur_round, cur_base)
            started_oc = False
            input_sha = _round_input_sha256(proj_dir, cur_round, cur_base)
            sha_file = _round_sha_path(proj_dir, cur_round, cur_base)
            saved_sha = (read_text(sha_file) or "").strip().lower() if sha_file.is_file() else ""
            need_opencode = (not res.get("verdict")) or (saved_sha != input_sha)
            if need_opencode:
                lines.append(f"Раунд {cur_round} ({cur_base}): запуск OpenCode...")
                content = _round_prompt_content(proj_dir, cur_round, cur_base)
                fname = _round_inbox_add(proj_dir, dk, cur_round, cur_base, content)
                feed_out = run_feed(sync_only=False, only_file=fname)
                lines.append(feed_out)
                sync_archive_from_queue()
                started_oc = True
                res = round_result(project, dk, cur_round, cur_base)
                if not _feed_output_ok(feed_out):
                    raise RuntimeError(
                        f"OpenCode не завершил раунд {cur_round}: {first_line(feed_out) or 'нет вывода'}"
                    )
                if res.get("verdict"):
                    with SAVE_LOCK:
                        sha_file.parent.mkdir(parents=True, exist_ok=True)
                        atomic_write(sha_file, input_sha + "\n")
            else:
                lines.append(
                    f"Раунд {cur_round} ({cur_base}): вердикт актуален по SHA-256 — OpenCode пропущен."
                )
            last_res = res
            verdict = str(res.get("verdict") or "").strip()
            if not verdict:
                raise RuntimeError(f"Раунд {cur_round}: вердикт OpenCode не найден")
            head = verdict_first_line(verdict)
            proc = {
                "round": cur_round,
                "base": cur_base,
                "opencodeStarted": started_oc,
                "verdictShort": res.get("verdict_short") or first_line(verdict),
                "verdictPath": res.get("verdict_path") or "",
                "googlePromptPath": res.get("google_prompt_path") or "",
                "googleCalled": False,
            }
            summary["processed"].append(proc)
            lines.append(f"Раунд {cur_round}: вердикт — {proc['verdictShort'] or '—'}")
            if head.startswith(("ПРИНЯТЬ", "ОТКЛОНИТЬ", "ACCEPT", "REJECT")):
                summary["stopReason"] = (
                    f"раунд {cur_round}: вердикт {first_line(verdict)} — "
                    "Google-раунд не требуется"
                )
                lines.append(summary["stopReason"])
                summary["ok"] = True
                break
            google_prompt = str(res.get("google_prompt") or "").strip()
            if not google_prompt or google_prompt in ("-", "—", "–", "->"):
                if head.startswith(("УТОЧНИТЬ", "CLARIFY")):
                    raise RuntimeError(
                        f"Раунд {cur_round}: OpenCode не создал промт Google "
                        "(нет .google.txt или он пуст)"
                    )
                summary["stopReason"] = (
                    f"раунд {cur_round}: промт Google пуст — следующий раунд не создан"
                )
                lines.append(summary["stopReason"])
                summary["ok"] = True
                break
            lines.append(
                f"Раунд {cur_round}: отправка промта Google в AI Mode (CDP, "
                f"{len(google_prompt)} симв.)..."
            )
            ok_g, answer, err_g = _auto_round_google_turn(google_prompt, cur_round)
            if not ok_g:
                raise RuntimeError(f"Раунд {cur_round}: Google AI Mode — {err_g}")
            proc["googleCalled"] = True
            lines.append(f"Раунд {cur_round}: ответ Google получен ({len(answer)} симв.)")
            next_n = cur_round + 1
            next_base = str(next_n)
            code_save, info_save = save_round_prompt(
                project, dk, next_n, next_base, answer, run=False,
            )
            if code_save != 200:
                raise RuntimeError(
                    f"Раунд {cur_round}: не удалось сохранить следующий раунд: "
                    f"{info_save.get('message') or code_save}"
                )
            proc["nextRound"] = next_n
            proc["nextBase"] = next_base
            proc["nextPromptPath"] = info_save.get("path", "")
            summary["nextRound"] = next_n
            summary["nextBase"] = next_base
            summary["nextPromptPath"] = info_save.get("path", "")
            lines.append(
                f"Раунд {cur_round}: ответ Google сохранён в следующий раунд — "
                f"{info_save.get('path', '')}"
            )
            if step + 1 >= max_rounds:
                summary["stopReason"] = (
                    f"достигнут лимит раундов ({max_rounds}); "
                    f"сохранён промт раунда {next_n}"
                )
                lines.append(summary["stopReason"])
                summary["ok"] = True
                break
    except Exception as exc:  # noqa: BLE001 - задача должна завершиться с понятным итогом
        summary["ok"] = False
        summary["error"] = str(exc)
        summary["stopReason"] = str(exc)
        lines.append(f"Ошибка: {exc}")
        if last_res is None:
            try:
                last_res = round_result(project, dk, cur_round, cur_base)
            except (OSError, ValueError, TypeError):
                last_res = None
    if not summary["stopReason"]:
        summary["stopReason"] = "этапы завершены"
        summary["ok"] = True
    lines.append(f"Итог авто-этапов: {'готово' if summary['ok'] else 'ошибка'} — {summary['stopReason']}")
    if last_res is None:
        result = {
            "project": project, "dateKey": dk, "round": cur_round, "base": cur_base,
            "status": "", "verdict_path": "", "verdict": "", "verdict_short": "",
            "google_prompt_path": "", "google_prompt": "", "log_path": "",
        }
    else:
        result = dict(last_res)
    result["auto"] = summary
    return "\n".join(lines).strip(), result


def start_next_round(project, date_key, from_round, text, run=False, overwrite=False):
    proj_dir = resolve_project_dir(project, date_key)
    dk = project_date_key(proj_dir)
    if str(from_round or "").strip():
        next_n = parse_round_no(from_round) + 1
    else:
        rounds = set()
        for sub in ("Промты гугл", "Вердикт opencode"):
            folder = proj_dir / sub
            if folder.is_dir():
                for child in folder.iterdir():
                    if child.is_dir() and child.name.isdigit():
                        rounds.add(int(child.name))
        next_n = max(rounds, default=0) + 1
    return save_round_prompt(
        proj_dir.name, dk, next_n, str(next_n), text, run, overwrite=overwrite
    )


# --- Диалог «Режим ИИ Google <-> deepseek <-> mimo» без txt-файлов ---
#
# Оркестратор держит историю разговора в памяти процесса ui.py: ни одного
# файла раунда, ни inbox\, ни state.tsv. Каждый ход — промежуточный вызов
# `opencode run --agent <agent> --model <model> --file <tmp> "<инструкция>"`:
# промт пишется во временный .prompt-файл в %TEMP% и удаляется в finally,
# поэтому спецсимволы (%VAR%, кавычки) и лимит длины командной строки Windows
# не действуют на текст участников (P4.030).
# Порядок по умолчанию google -> deepseek -> mimo -> ...; стоп по строке
# ===STATUS=== ПРИНЯТЬ от модели, по лимиту ходов или по ручной остановке.
# Сбой хода google пропускается (P4.024), роли участников различаются (P4.023).

DIALOG_LOCK = threading.Lock()
DIALOG_PROC_LOCK = threading.Lock()
# P4.020: активный дочерний процесс хода — stop_dialog() завершает его дерево.
DIALOG_ACTIVE = {"proc": None, "who": "", "turn": 0}
DIALOG_AGENTS = {
    "google": "google-ai",
    "deepseek": "queue-readonly",
    "mimo": "queue-readonly",
    "ollama": "queue-readonly",
}
# DIALOG_ORDER/DIALOG_MODELS объявлены выше HTML_ARCHIVE (placeholder-поля UI).
# P4.028: локальный запасной участник ollama не входит в DIALOG_ORDER и
# подключается только при явном указании в order (UI/API/CLI).
DIALOG_LABELS = {
    "google": "Режим ИИ Google",
    "deepseek": "deepseek flash",
    "mimo": "MiMo",
    "ollama": "ollama (локально)",
}
DIALOG_DEFAULT_TURNS = 9
DIALOG_TURN_TIMEOUT = 420
# P4.020: общий дедлайн диалога, с (0 отключает); env — для настройки/тестов.
DIALOG_TOTAL_TIMEOUT = 1800
DIALOG_TOTAL_TIMEOUT_ENV = "DIALOG_TOTAL_TIMEOUT"
DIALOG_MAX_QUESTION = 20000
# P4.021: допустимый вид переопределённой модели (opencode/..., ollama/...:tag).
DIALOG_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}$")
# P4.025: потолки необязательного контекста проекта в промте диалога.
DIALOG_CONTEXT_MAX_CHARS = 4000
DIALOG_CONTEXT_MAX_FILES = 200
DIALOG_CONTEXT_SKIP_DIRS = {
    ".git", "__pycache__", "inbox", "done", "failed", "prompts", "verdicts",
    "logs", "quarantine", "node_modules", "Анализ", "Анализ ИИ чатов",
    "Вход", "Вердикт opencode", "Вердикты opencode",
}

# Роли участников (P4.023): не одинаковый промт, а функции в совещании.
# P4.036: инструкции — компактный английский, ответ — по-русски.
DIALOG_ROLES = {
    "google": (
        "You are the documentation and facts channel (Google AI Mode). "
        "Give verifiable facts, primary sources, and working tools on the topic. One message."
    ),
    "deepseek": (
        "You are the implementer (deepseek flash). Propose a concrete technical solution, "
        "commands, or an edit outline based on the facts above. "
        "End with exactly one line of the form `===STATUS=== ПРИНЯТЬ` if the plan is ready and agreed, "
        "otherwise `===STATUS=== ПРОДОЛЖИТЬ`."
    ),
    "mimo": (
        "You are the reviewer without file-edit rights (MiMo). Check the implementer's proposal "
        "for weaknesses, risks, unnecessary complexity, and gaps; return a short list of remarks. "
        "End with exactly one line of the form `===STATUS=== ПРИНЯТЬ` if no remarks remain, "
        "otherwise `===STATUS=== ПРОДОЛЖИТЬ`."
    ),
    "ollama": (
        "You are the local fallback participant (Ollama, offline). Give a short independent "
        "remark or alternative based on the topic, and check the reasoning above for gaps. "
        "End with exactly one line of the form `===STATUS=== ПРИНЯТЬ` if you agree, "
        "otherwise `===STATUS=== ПРОДОЛЖИТЬ`."
    ),
}
# Единственная строка, которая уходит в командную строку вместо промта (P4.030).
DIALOG_FILE_INSTRUCTION = "Выполни инструкцию из прикреплённого файла."
DIALOG_TMP_PREFIX = "ai-queue-dialog-"

# Лимиты истории в промте (P4.026): последние N ходов целиком (с потолком по
# длине), более ранние — одной строкой на ход. Иначе каждый ход несёт всю
# историю и расход токенов растёт квадратично.
DIALOG_MAX_HISTORY_TURNS = 4
DIALOG_MAX_ENTRY_CHARS = 4000
DIALOG_OLDER_LINE_CHARS = 240

# Лог каждого хода (P4.029). Вне ROOT, чтобы сценарий «диалог не создаёт
# файлы в корне» оставался верным; каталог задаётся DIALOG_LOG_DIR.
DIALOG_LOG_DIR_ENV = "DIALOG_LOG_DIR"
# P4.015: лимит количества *.log в каталоге логов диалога; старые сверх
# лимита удаляются после записи нового лога. 0 отключает ротацию.
DIALOG_LOG_MAX_FILES_ENV = "DIALOG_LOG_MAX_FILES"
DIALOG_LOG_MAX_FILES = 200
# Ход google напрямую через Chrome DevTools Protocol (внешний Chrome,
# запущенный с --remote-debugging-port). Пусто — прежний вызов
# `opencode run --agent google-ai`; задан loopback-URL — Python сам открывает
# Google AI Mode в Chrome и читает ответ (без квоты и без tool calling).
DIALOG_GOOGLE_CDP_ENV = "DIALOG_GOOGLE_CDP_URL"
DIALOG_GOOGLE_SEARCH_BASE_ENV = "DIALOG_GOOGLE_SEARCH_BASE"
DIALOG_GOOGLE_SEARCH_BASE_DEFAULT = "https://www.google.com/search"
DIALOG_GOOGLE_QUESTION_MAX = 1000
# Живой Chrome 159 (26.12.2026): шапка/меню Google стабилизируются в body
# раньше самого ответа, поэтому готовность хода CDP определяет по непустому
# тексту контейнера ответа AI Mode, а не по всему body.innerText.
DIALOG_GOOGLE_ANSWER_SELECTOR = "#aim-chrome-initial-inline-async-container"
# Живой Chrome 159 (28.12.2026): во время потоковой генерации AI Mode между
# вводной строкой и остальным ответом бывает пауза до ~2 с; порог 1 с
# возвращал только вступление. Ждём стабильность очищенного текста 3 с.
DIALOG_GOOGLE_STABLE_SEC = 3.0
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

DIALOG = {
    "running": False,
    "stop": False,
    "question": "",
    "order": list(DIALOG_ORDER),
    "models": {},
    "include_context": False,
    "context": "",
    "max_turns": DIALOG_DEFAULT_TURNS,
    "turn": 0,
    "history": [],
    "stop_reason": "",
    "started_at": "",
    "finished_at": "",
}


def resolve_opencode():
    """Тот же порядок поиска, что Resolve-Opencode в feed.ps1."""
    exe = shutil.which("opencode")
    if exe:
        return exe
    base = os.environ.get("LOCALAPPDATA") or ""
    if base:
        cand = Path(base) / "Programs" / "ai.opencode.desktop" / "opencode-cli.exe"
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            pass
    return None


def dialog_log_dir() -> Path:
    """Каталог логов ходов диалога: DIALOG_LOG_DIR, иначе %TEMP% (вне ROOT)."""
    raw = (os.environ.get(DIALOG_LOG_DIR_ENV) or "").strip()
    if raw:
        return Path(raw)
    return Path(tempfile.gettempdir()) / "ai-queue-dialog-logs"


def dialog_log_max_files() -> int:
    """Лимит файлов в каталоге логов диалога (P4.015)."""
    raw = (os.environ.get(DIALOG_LOG_MAX_FILES_ENV) or "").strip()
    if not raw:
        return DIALOG_LOG_MAX_FILES
    try:
        return max(0, int(raw))
    except ValueError:
        return DIALOG_LOG_MAX_FILES


def prune_dialog_logs(log_dir: Path, max_files: int) -> None:
    """Оставить в log_dir не больше max_files *.log, удаляя самые старые."""
    if max_files <= 0:
        return
    try:
        files = sorted(
            (p for p in log_dir.glob("*.log") if p.is_file()),
            key=lambda p: (p.stat().st_mtime, p.name),
        )
    except OSError:
        return
    for old in files[:-max_files]:
        try:
            old.unlink()
        except OSError:
            pass


def write_dialog_log(turn_no, who, agent, model, duration_s, exit_code,
                     prompt, stdout, stderr, error) -> str:
    """Лог одного хода (P4.029). Ошибка записи не должна ломать сам ход."""
    try:
        log_dir = dialog_log_dir()
        log_dir.mkdir(parents=True, exist_ok=True)
        # Миллисекунды: два вызова dialog_turn(..., turn_no=0) в одну секунду
        # не должны перезаписывать логи друг друга.
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S_%f")[:-3]
        path = log_dir / f"{stamp}__{os.getpid()}_t{int(turn_no):02d}_{who}.log"
        content = (
            f"turn: {turn_no}\n"
            f"who: {who}\n"
            f"agent: {agent}\n"
            f"model: {model}\n"
            f"duration_s: {float(duration_s):.2f}\n"
            f"exit_code: {exit_code}\n"
            f"error: {error}\n"
            f"--- prompt ---\n{prompt}\n"
            f"--- output ---\n{stdout}\n"
            f"--- stderr ---\n{stderr}\n"
        )
        atomic_write(path, content)
        prune_dialog_logs(log_dir, dialog_log_max_files())
        return str(path)
    except Exception:
        # Логирование — побочный эффект: его сбой не должен ронять диалог.
        return ""


def dialog_is_running() -> bool:
    with DIALOG_LOCK:
        return bool(DIALOG["running"])


def dialog_total_timeout() -> float:
    raw = (os.environ.get(DIALOG_TOTAL_TIMEOUT_ENV) or "").strip()
    if raw:
        try:
            val = float(raw)
            if val >= 0:
                return val
        except ValueError:
            pass
    return float(DIALOG_TOTAL_TIMEOUT)


def dialog_stop_requested() -> bool:
    with DIALOG_LOCK:
        return bool(DIALOG["stop"])


def dialog_kill_active() -> bool:
    """P4.020: завершить дерево активного хода (opencode.cmd -> opencode)."""
    with DIALOG_PROC_LOCK:
        proc = DIALOG_ACTIVE.get("proc")
    if proc is None or proc.poll() is not None:
        return False
    try:
        subprocess.run(
            ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
            capture_output=True,
        )
    except OSError:
        return False
    return True


def dialog_project_context() -> str:
    """P4.025: снимок проекта для промта диалога — список файлов ROOT без
    runtime-каталогов и git status --short, если ROOT — git-репозиторий.
    Только чтение: файлы не изменяются и в корне ничего не создаётся."""
    files = []
    try:
        for dirpath, dirnames, filenames in os.walk(ROOT):
            dirnames[:] = sorted(
                d for d in dirnames if d not in DIALOG_CONTEXT_SKIP_DIRS
            )
            for fn in sorted(filenames):
                if fn.endswith((".tmp", ".pyc")) or fn == "feed.lock":
                    continue
                p = Path(dirpath) / fn
                try:
                    files.append(p.relative_to(ROOT).as_posix())
                except ValueError:
                    continue
                if len(files) >= DIALOG_CONTEXT_MAX_FILES:
                    files.append("…[список файлов обрезан]")
                    break
            if len(files) > DIALOG_CONTEXT_MAX_FILES:
                break
    except OSError:
        pass
    parts = ["Файлы (относительно корня очереди):"]
    if files:
        parts.extend("- " + f for f in files)
    else:
        parts.append("- (нет доступных файлов)")
    if (ROOT / ".git").exists():
        try:
            res = subprocess.run(
                ["git", "-C", str(ROOT), "--no-optional-locks", "status", "--short"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=5,
            )
            status = (res.stdout or "").strip() if res.returncode == 0 else ""
            parts.append("git status --short:")
            parts.append(status if status else "(чисто или пусто)")
        except (OSError, subprocess.SubprocessError):
            parts.append("git status --short: недоступен")
    text = "\n".join(parts)
    if len(text) > DIALOG_CONTEXT_MAX_CHARS:
        text = text[:DIALOG_CONTEXT_MAX_CHARS] + "\n…[обрезано]"
    return text


# P4.018: служебные строки ответа google-ai (предупреждения о коде, мусор
# browse/browser и обрывки логов) удаляются из текста хода.
DIALOG_GOOGLE_JUNK_RES = (
    re.compile(r"Используйте код с осторожностью", re.IGNORECASE),
    re.compile(r"Use code with caution", re.IGNORECASE),
    re.compile(r"^\s*Ответ в режиме ИИ,\s*исходный запрос\s*:", re.IGNORECASE),
    re.compile(r"^\s*\[(?:Начало|Конец) выделения\]\s*$", re.IGNORECASE),
    re.compile(r"^\s*\[(?:browse|browser|tools?\.browse|tool|mcp)[^\]]*\]", re.IGNORECASE),
    re.compile(r"^\s*(?:tools?\.)?(?:browse|browser|tool|mcp)\s*[:>]", re.IGNORECASE),
    re.compile(r"^\s*(?:tools?\.)?(?:browse|browser)(?:\.[A-Za-z_][\w.]*)+", re.IGNORECASE),
    re.compile(r"^\s*\[\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?[^\]]*\]"),
    re.compile(r"^\s*\[\d{1,2}:\d{2}:\d{2}\]"),
    re.compile(r"^\s*\d{1,3}(?:\.\d{1,3}){3}\s+-\s+-\s+\[[^\]]+\]\s+\""),
)
DIALOG_GOOGLE_SOURCES_RE = re.compile(r"^\s*(?:Источники|Sources)\s*:?\s*$", re.IGNORECASE)


def dialog_clean_text(who: str, text: str) -> str:
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    if who != "google":
        return raw.strip()
    kept = []
    for line in raw.split("\n"):
        if any(rx.search(line) for rx in DIALOG_GOOGLE_JUNK_RES):
            continue
        if DIALOG_GOOGLE_SOURCES_RE.match(line) and any(x.strip() for x in kept):
            break
        kept.append(line.rstrip())
    cleaned = "\n".join(kept)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def _host_is_google(host: str) -> bool:
    host = (host or "").lower()
    return host == "www.google.com" or host.endswith(".google.com")


def dialog_cdp_base_ok(url):
    """Проверить CDP-адрес Chrome: только http://127.0.0.1:<port> или
    http://localhost:<port>. Возвращает (ok, нормализованный_база, ошибка)."""
    raw = str(url or "").strip()
    if not raw:
        return False, "", "CDP URL не задан"
    try:
        parts = urlsplit(raw)
        port = parts.port
    except ValueError:
        return False, "", f"Некорректный CDP URL: {raw[:80]!r}"
    if parts.scheme.lower() != "http":
        return False, "", "CDP URL разрешён только по http://127.0.0.1:<port> или http://localhost:<port>"
    host = (parts.hostname or "").lower()
    if host not in ("127.0.0.1", "localhost"):
        return False, "", "CDP URL разрешён только на loopback (127.0.0.1 или localhost), а не на внешний хост"
    if port is None:
        return False, "", "CDP URL должен явно указывать порт (например, http://127.0.0.1:9222)"
    if parts.username or parts.password or parts.query or parts.fragment or parts.path not in ("", "/"):
        return False, "", "CDP URL должен быть без пути, query, fragment и учётных данных"
    return True, f"http://{host}:{port}", ""


def dialog_google_cdp_target() -> str:
    """База CDP для хода google, если задан DIALOG_GOOGLE_CDP_URL, иначе ''.
    Невалидный URL возвращается как есть — его отклонит dialog_google_cdp_turn
    с понятной ошибкой до сетевого запроса (лог при этом всё равно chrome-cdp)."""
    raw = (os.environ.get(DIALOG_GOOGLE_CDP_ENV) or "").strip()
    if not raw:
        return ""
    ok, norm, _err = dialog_cdp_base_ok(raw)
    return norm if ok else raw


def dialog_google_search_base() -> str:
    raw = (os.environ.get(DIALOG_GOOGLE_SEARCH_BASE_ENV) or "").strip()
    base = raw or DIALOG_GOOGLE_SEARCH_BASE_DEFAULT
    return base.rstrip("/")


def _dialog_google_max_len(max_len=None) -> int:
    if max_len is None:
        return DIALOG_GOOGLE_QUESTION_MAX
    try:
        value = int(max_len)
    except (TypeError, ValueError):
        return DIALOG_GOOGLE_QUESTION_MAX
    return max(1, value)


def dialog_google_target_url(question, max_len=None, truncate=True) -> str:
    """Целевой URL Google AI Mode: только текст темы, без содержимого файлов
    и базы знаний. Для диалога по умолчанию <= 1000 символов (как раньше);
    авто-этапам раунда разрешён явный max_len без молчаливой обрезки."""
    limit = _dialog_google_max_len(max_len)
    q = str(question or "").strip()
    if len(q) > limit:
        if truncate:
            q = q[:limit]
        else:
            raise ValueError(f"Вопрос длиннее {limit} символов")
    if not q:
        raise ValueError("Пустой вопрос")
    return dialog_google_search_base() + "?q=" + quote(q, safe="") + "&udm=50"


def dialog_google_url_ok(url, max_len=None):
    """Проверка целевого URL Google AI Mode. -> (ok, ошибка).
    При стандартной базе разрешены только https://www.google.com/* и
    https://*.google.com/*; file://, chrome:// и чужие домены запрещены."""
    raw = str(url or "").strip()
    try:
        parts = urlsplit(raw)
    except ValueError:
        return False, "некорректный URL"
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return False, "разрешены только http(s), запрещены file://, chrome:// и другие схемы"
    host = (parts.hostname or "").lower()
    if not host:
        return False, "URL без хоста"
    base = dialog_google_search_base()
    try:
        bparts = urlsplit(base)
        bport = bparts.port
    except ValueError:
        return False, "некорректная база поиска"
    bhost = (bparts.hostname or "").lower()
    if _host_is_google(bhost):
        if scheme != "https" or not _host_is_google(host):
            return False, "при стандартной базе разрешены только https://www.google.com/* и https://*.google.com/*"
    else:
        if bhost not in ("127.0.0.1", "localhost"):
            return False, "переопределение базы поиска разрешено только для loopback (mock-тест)"
        if scheme not in ("http", "https") or host != bhost or parts.port != bport:
            return False, "целевой URL не совпадает с локальной базой поиска"
        bpath = bparts.path.rstrip("/")
        if bpath and not (parts.path == bpath or parts.path.startswith(bpath + "/")):
            return False, "путь URL не совпадает с локальной базой поиска"
    q = parse_qs(parts.query).get("q", [""])[0]
    if not q.strip():
        return False, "в URL отсутствует вопрос q"
    limit = _dialog_google_max_len(max_len)
    if len(q) > limit:
        return False, f"вопрос в q длиннее {limit} символов"
    return True, ""


def _ws_read_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("WebSocket закрыт")
        buf += chunk
    return buf


def _ws_send_frame(sock, payload: bytes, opcode: int = 1):
    """Клиентский кадр RFC 6455: всегда с маской (требование клиента)."""
    mask = os.urandom(4)
    n = len(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    if n < 126:
        header.append(0x80 | n)
    elif n < 65536:
        header.append(0x80 | 126)
        header += struct.pack(">H", n)
    else:
        header.append(0x80 | 127)
        header += struct.pack(">Q", n)
    header += mask
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    sock.sendall(bytes(header) + masked)


def _ws_read_frame(sock):
    b1, b2 = _ws_read_exact(sock, 2)
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    ln = b2 & 0x7F
    if ln == 126:
        ln = struct.unpack(">H", _ws_read_exact(sock, 2))[0]
    elif ln == 127:
        ln = struct.unpack(">Q", _ws_read_exact(sock, 8))[0]
    mask = _ws_read_exact(sock, 4) if masked else b""
    data = _ws_read_exact(sock, ln) if ln else b""
    if masked:
        data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
    return fin, opcode, data


def _ws_url_ok(ws_url: str) -> bool:
    try:
        p = urlsplit(str(ws_url or ""))
        port = p.port
    except ValueError:
        return False
    return (p.scheme.lower() == "ws"
            and (p.hostname or "").lower() in ("127.0.0.1", "localhost")
            and port is not None)


def _ws_connect(ws_url: str, timeout: float):
    """Минимальный RFC 6455 клиент: TCP + handshake с Sec-WebSocket-Accept."""
    p = urlsplit(ws_url)
    host = p.hostname
    port = p.port
    path = p.path or "/"
    if p.query:
        path += "?" + p.query
    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        sock.sendall(req.encode("latin-1"))
        raw = b""
        while b"\r\n\r\n" not in raw:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("Chrome CDP закрыл WebSocket при handshake")
            raw += chunk
            if len(raw) > 65536:
                raise ConnectionError("слишком большой ответ handshake Chrome CDP")
        head = raw.split(b"\r\n\r\n", 1)[0].decode("latin-1", errors="replace")
        lines = head.split("\r\n")
        if not lines or " 101 " not in (" " + lines[0] + " "):
            raise ConnectionError("Chrome CDP не подтвердил WebSocket: " + (lines[0] if lines else ""))
        hdrs = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                hdrs[k.strip().lower()] = v.strip()
        expected = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if hdrs.get("sec-websocket-accept") != expected:
            raise ConnectionError("Chrome CDP: неверный Sec-WebSocket-Accept")
        return sock
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


def _ws_recv_text(sock, deadline):
    """Собрать одно текстовое сообщение (с fragment/ping/pong) до deadline."""
    parts = []
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        sock.settimeout(max(0.05, remaining))
        try:
            fin, opcode, data = _ws_read_frame(sock)
        except socket.timeout:
            return None
        if opcode == 8:
            raise ConnectionError("Chrome CDP закрыл WebSocket")
        if opcode == 9:
            _ws_send_frame(sock, data, 10)
            continue
        if opcode == 10:
            continue
        if opcode in (1, 2, 0):
            parts.append(data)
            if fin:
                return b"".join(parts).decode("utf-8", errors="replace")


def _cdp_http(url: str, method: str = "GET", timeout: float = 10.0):
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read(1024 * 1024)


def _cdp_wait_response(sock, req_id, deadline):
    while True:
        msg = _ws_recv_text(sock, deadline)
        if msg is None:
            return None
        try:
            obj = json.loads(msg)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("id") == req_id:
            return obj


def dialog_google_cdp_turn(question, timeout, question_max=None, truncate_question=True):
    """Ход google через Chrome DevTools Protocol (stdlib, без зависимостей).
    -> (ok, text, error). Вкладка всегда закрывается в finally."""
    limit = float(timeout) if timeout else float(DIALOG_TURN_TIMEOUT)
    deadline = time.monotonic() + max(1.0, limit)
    raw_base = (os.environ.get(DIALOG_GOOGLE_CDP_ENV) or "").strip()
    ok_base, cdp_base, base_err = dialog_cdp_base_ok(raw_base)
    if not ok_base:
        return False, "", base_err
    try:
        target_url = dialog_google_target_url(
            question, max_len=question_max, truncate=truncate_question,
        )
    except ValueError as exc:
        return False, "", str(exc)
    ok_url, url_err = dialog_google_url_ok(target_url, max_len=question_max)
    if not ok_url:
        return False, "", "Недопустимый URL Google AI Mode: " + url_err
    tab_id = ""
    ws = None
    try:
        new_path = "/json/new?" + quote(target_url, safe="")
        remaining = max(1.0, deadline - time.monotonic())
        try:
            status, body = _cdp_http(cdp_base + new_path, method="PUT",
                                     timeout=min(10.0, remaining))
        except (OSError, urllib.error.URLError):
            # Старые версии Chrome принимают только GET /json/new?...
            status, body = _cdp_http(cdp_base + new_path, method="GET",
                                     timeout=min(10.0, remaining))
        if status != 200:
            return False, "", f"Chrome CDP /json/new вернул HTTP {status}"
        try:
            info = json.loads(body.decode("utf-8", errors="replace"))
        except ValueError:
            return False, "", "Chrome CDP /json/new вернул не JSON"
        if not isinstance(info, dict):
            return False, "", "Chrome CDP /json/new вернул не объект"
        tab_id = str(info.get("id") or "")
        ws_url = str(info.get("webSocketDebuggerUrl") or "")
        if not tab_id or not _ws_url_ok(ws_url):
            return False, "", "Chrome CDP /json/new не вернул loopback webSocketDebuggerUrl"
        remaining = max(1.0, deadline - time.monotonic())
        ws = _ws_connect(ws_url, min(10.0, remaining))
        req_id = 0
        stable_text = None
        stable_at = 0.0
        # AQ-031/AQ-033: служебные элементы выдачи убираем на уровне DOM, а не
        # регуляркой по тексту ответа: содержательная строка «Ещё 2» в ответе
        # должна сохраняться. Убираем только элементы интерфейса:
        #   - «Ещё N»/«More N» — aria-hidden-подпись кнопки сворачивания
        #     (в том числе с вложенными тегами внутри);
        #   - «Показать все»/«Свернуть»/«Show all»/«Collapse» — кнопки
        #     панели источников (включая role="button");
        #   - панель карточек источников (.eFSEae / ul.hJYS7c).
        # После чтения innerText узлы возвращаются на прежние места с учётом
        # соседних удалённых узлов, чтобы порядок DOM не менялся.
        eval_expr = (
            "(() => {"
            " const el = document.querySelector("
            + json.dumps(DIALOG_GOOGLE_ANSWER_SELECTOR) + ");"
            " let answer = el ? el.innerText : '';"
            " if (el) {"
            "  const cand = [];"
            "  for (const n of el.querySelectorAll('.eFSEae, ul.hJYS7c')) cand.push(n);"
            "  for (const n of el.querySelectorAll('button,[role=\"button\"]')) {"
            "   const bt = (n.innerText || n.textContent || '').replace(/\\s+/g, ' ').trim();"
            "   if (/^(Показать все|Свернуть|Show all|Collapse)$/i.test(bt)) cand.push(n);"
            "  }"
            "  for (const n of el.querySelectorAll('[aria-hidden=\"true\"]')) {"
            "   const t = (n.innerText || n.textContent || '').replace(/\\s+/g, ' ').trim();"
            "   if (/^(Ещё|More)\\s+\\d+$/i.test(t)) cand.push(n);"
            "  }"
            "  const nodes = cand.filter((n, i) =>"
            "    cand.indexOf(n) === i && !cand.some((m) => m !== n && m.contains(n)));"
            "  if (nodes.length) {"
            "   const saved = nodes.map(n => [n, n.parentNode, n.nextSibling]);"
            "   const removed = new Set(nodes);"
            "   for (const [n] of saved) { if (n.parentNode) n.parentNode.removeChild(n); }"
            "   try { answer = el.innerText; }"
            "   finally {"
            "    const placed = new Set();"
            "    const restore = (entry) => {"
            "     if (placed.has(entry[0])) return;"
            "     placed.add(entry[0]);"
            "     const [n, p, next] = entry;"
            "     if (!p) return;"
            "     if (next && removed.has(next)) {"
            "      const ne = saved.find(x => x[0] === next);"
            "      if (ne) restore(ne);"
            "     }"
            "     p.insertBefore(n, next && next.parentNode === p ? next : null);"
            "    };"
            "    for (const entry of saved) restore(entry);"
            "   }"
            "  }"
            " }"
            " return {url: location.href,"
            " text: document.body ? document.body.innerText : '',"
            " answer: answer};"
            "})()"
        )
        while True:
            if dialog_stop_requested():
                return False, "", "остановлено вручную"
            if time.monotonic() >= deadline:
                return False, "", f"ход Режим ИИ Google (Chrome CDP) не завершился за {limit:g} с"
            req_id += 1
            payload = json.dumps({
                "id": req_id, "method": "Runtime.evaluate",
                "params": {"expression": eval_expr, "returnByValue": True},
            }).encode("utf-8")
            _ws_send_frame(ws, payload)
            resp = _cdp_wait_response(ws, req_id, deadline)
            if resp is None:
                return False, "", f"ход Режим ИИ Google (Chrome CDP) не завершился за {limit:g} с"
            if resp.get("error"):
                return False, "", "Chrome CDP Runtime.evaluate: " + str(resp.get("error"))[:200]
            val = ((resp.get("result") or {}).get("result") or {}).get("value")
            if not isinstance(val, dict):
                val = {}
            page_url = str(val.get("url") or "")
            raw_text = str(val.get("text") or "")
            # Ответ — из контейнера AI Mode; body.innerText используется только
            # для капчи/согласия и как fallback, если поля answer нет (старый mock).
            if "answer" in val:
                answer_text = str(val.get("answer") or "")
            else:
                answer_text = raw_text
            low_url = page_url.lower()
            low_text = raw_text.lower()
            if ("/sorry/" in low_url or "unusual traffic" in low_text
                    or "recaptcha" in low_text or "before you continue" in low_text
                    or "прежде чем перейти" in low_text):
                return False, "", "Google запросил капчу или подтверждение согласия"
            now = time.monotonic()
            cleaned_candidate = dialog_clean_text("google", answer_text)
            if len(cleaned_candidate) >= 20:
                # Замеры с интервалом >= DIALOG_GOOGLE_STABLE_SEC совпадают;
                # порог считается по очищенному тексту, чтобы эхо-шапка
                # запроса и пауза стриминга не засчитались за ответ.
                if (stable_text is not None and cleaned_candidate == stable_text
                        and now - stable_at >= DIALOG_GOOGLE_STABLE_SEC):
                    return True, cleaned_candidate, ""
                if stable_text is None or cleaned_candidate != stable_text:
                    stable_text = cleaned_candidate
                    stable_at = now
            else:
                stable_text = None
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False, "", f"ход Режим ИИ Google (Chrome CDP) не завершился за {limit:g} с"
            time.sleep(min(0.5, remaining))
    except (OSError, ValueError, ConnectionError) as exc:
        return False, "", f"Chrome CDP: {exc}"
    finally:
        if ws is not None:
            try:
                ws.close()
            except OSError:
                pass
        if tab_id:
            try:
                _cdp_http(cdp_base + "/json/close/" + quote(tab_id, safe=""),
                          method="GET", timeout=3.0)
            except Exception:
                pass


def dialog_prompt(who: str, question: str, history,
                  context_text: str = "") -> str:
    # P4.036: вводная и роли — компактный английский, ответ и заголовки — русские.
    # P4.034: короткий блок правил достоверности; P4.025: необязательный
    # контекст проекта (список файлов / git status) при includeContext.
    lines = [
        "Always write the response content in Russian.",
        "You take part in a meeting of three AIs on the topic below. "
        "Stay on topic and do not repeat what has already been said.",
        "",
        "Тема: " + str(question),
        "",
    ]
    if context_text:
        lines += [
            "Контекст проекта (снимок на старте диалога; только для сведения, "
            "не выдумывай пути и статусы):",
            str(context_text),
            "",
        ]
    lines += [
        "Reliability rules: do not invent facts, file paths, commands, or statuses. "
        "Mark unverified statements as «не проверено» and guesses as «теория»; "
        "do not claim a knowledge-base search if it was not run "
        "(«поиск по базе не вызывался»).",
        "",
    ]
    items = list(history or [])
    older = items[:-DIALOG_MAX_HISTORY_TURNS] if len(items) > DIALOG_MAX_HISTORY_TURNS else []
    recent = items[-DIALOG_MAX_HISTORY_TURNS:]

    if older:
        lines.append("Краткая сводка ранних ходов:")
        for h in older:
            label = h.get("label") or h.get("who")
            if h.get("ok"):
                summary = first_line(h.get("text") or "")[:DIALOG_OLDER_LINE_CHARS]
            else:
                summary = f"[пропущен: {h.get('error') or 'ошибка'}]"[:DIALOG_OLDER_LINE_CHARS]
            lines.append(f"- Ход {h.get('n')} ({label}): {summary}")
        lines.append("")

    for h in recent:
        label = h.get("label") or h.get("who")
        lines.append(f"--- Ход {h.get('n')}: {label} ---")
        if h.get("ok"):
            text = str(h.get("text") or "")
            if len(text) > DIALOG_MAX_ENTRY_CHARS:
                text = text[:DIALOG_MAX_ENTRY_CHARS] + "\n…[обрезано]"
            lines.append(text)
        else:
            lines.append(f"[пропущен из-за ошибки: {h.get('error') or 'неизвестно'}]")
        lines.append("")

    role = DIALOG_ROLES.get(who)
    if role:
        lines.append(role)
    else:
        label = DIALOG_LABELS.get(who, who)
        lines.append(
            f"You are {label}. Comment on what was said last and propose the next step. "
            "End with exactly one line of the form `===STATUS=== ПРИНЯТЬ` if the discussion "
            "has reached an agreed outcome, otherwise `===STATUS=== ПРОДОЛЖИТЬ`."
        )
    return "\n".join(lines)


def dialog_status_token(text) -> str:
    """Первый токен после маркера ===STATUS=== (без оформления), либо пусто."""
    m = re.search(r"===STATUS===\s*(\S+)", str(text or ""), re.IGNORECASE)
    if not m:
        return ""
    return m.group(1).upper().lstrip("*_`# ")


def dialog_status_accepts(text) -> bool:
    token = dialog_status_token(text)
    return token.startswith("ПРИНЯТЬ") or token.startswith("ACCEPT")


def dialog_google_cdp_query(question: str, history, max_len: int = DIALOG_GOOGLE_QUESTION_MAX):
    """Текст запроса для CDP-хода google: вопрос + краткая сводка последних
    успешных ходов (без файлов и контекста проекта). При усечении возвращает
    явную пометку для ошибки и лога хода."""
    parts = [str(question or "").strip()]
    recent_ok = [h for h in (history or []) if h.get("ok")][-2:]
    if recent_ok:
        snippets = []
        for h in recent_ok:
            label = h.get("label") or h.get("who") or ""
            line = first_line(h.get("text") or "")[:180]
            if line:
                snippets.append(f"{label}: {line}")
        if snippets:
            parts.append("Контекст: " + "; ".join(snippets))
    full = "\n".join(p for p in parts if p).strip()
    note = ""
    if len(full) > max_len:
        full = full[:max_len]
        note = f"[усечено до {max_len} симв. для URL Google AI Mode]"
    return full, note


def dialog_turn(who: str, question: str, history, timeout=None, turn_no=0,
                model=None, context_text: str = ""):
    """Один ход: вернёт (ok, text, error). Промт уходит через --file из %TEMP%."""
    limit = float(timeout) if timeout else float(DIALOG_TURN_TIMEOUT)
    prompt = dialog_prompt(who, question, history, context_text=context_text)
    agent = DIALOG_AGENTS[who]
    model = model or DIALOG_MODELS[who]
    started = time.monotonic()
    proc = None
    exit_code = None
    out = ""
    err = ""
    error_msg = ""
    tmp_path = ""
    cdp_env = dialog_google_cdp_target() if who == "google" else ""
    if cdp_env:
        # Ход google напрямую через Chrome DevTools Protocol: без opencode,
        # без tool calling, без .prompt/.txt-файлов и без записи в ROOT.
        # Штатный finally-лог хода сохраняется (agent=chrome-cdp).
        agent = "chrome-cdp"
        model = cdp_env
        cdp_query, trunc_note = dialog_google_cdp_query(
            question, history, max_len=DIALOG_GOOGLE_QUESTION_MAX,
        )
        prompt = cdp_query + (("\n" + trunc_note) if trunc_note else "")
        trunc_suffix = (" " + trunc_note) if trunc_note else ""
        error_msg = trunc_note
        try:
            if dialog_stop_requested():
                error_msg = ("остановлено вручную" + trunc_suffix).strip()
                return False, "", error_msg
            ok_cdp, text_cdp, err_cdp = dialog_google_cdp_turn(
                cdp_query, timeout=limit)
            if ok_cdp:
                exit_code = 0
                out = text_cdp
                return True, text_cdp, trunc_note
            exit_code = "cdp_error"
            err = err_cdp
            error_msg = (err_cdp + trunc_suffix).strip()
            return False, "", error_msg
        finally:
            write_dialog_log(
                turn_no, who, agent, model, time.monotonic() - started,
                exit_code, prompt, out, err, error_msg,
            )
    try:
        # P4.020: стоп мог прийти между проверкой в worker и стартом хода.
        if dialog_stop_requested():
            error_msg = "остановлено вручную"
            return False, "", error_msg
        if not ROOT.is_dir():
            error_msg = f"Каталог очереди не найден: {ROOT}"
            return False, "", error_msg
        # Всё тело — внутри try: любой исход хода (нет opencode, OSError,
        # таймаут, ненулевой exit) должен попасть в лог (P4.029).
        exe = resolve_opencode()
        if not exe:
            error_msg = "opencode не найден: ни в PATH, ни в LOCALAPPDATA"
            return False, "", error_msg
        # Дескриптор закрывается до старта дочернего процесса: на Windows
        # открытый файл мешает чтению.
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", suffix=".prompt",
            prefix=DIALOG_TMP_PREFIX, delete=False,
        ) as tf:
            tf.write(prompt)
            tmp_path = tf.name
        cmd = [
            exe, "run", "--agent", agent, "--model", model,
            "--file", tmp_path, DIALOG_FILE_INSTRUCTION,
        ]
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace", cwd=str(ROOT),
            )
        except OSError as exc:
            error_msg = f"не удалось запустить opencode: {exc}"
            return False, "", error_msg
        # P4.020: регистрируем процесс до communicate, чтобы stop_dialog()
        # мог завершить его дерево; гонку Popen/stop закрывает повторная
        # проверка флага ниже.
        with DIALOG_PROC_LOCK:
            DIALOG_ACTIVE.update({
                "proc": proc, "who": who, "turn": int(turn_no or 0),
            })
        if dialog_stop_requested():
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True)
        try:
            out, err = proc.communicate(timeout=limit)
            exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            # Как в run_feed: одного powershell/pid недостаточно, opencode живёт дальше.
            exit_code = "timeout"
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
            try:
                # Частичный вывод до убийства — он и нужен в логе при таймауте.
                out, err = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    out, err = proc.communicate(timeout=5)
                except Exception:
                    pass
            out = (out or "").strip()
            err = (err or "").strip()
            error_msg = f"ход {DIALOG_LABELS.get(who, who)} не завершился за {limit:g} с"
            return False, "", error_msg
        out = (out or "").strip()
        err = (err or "").strip()
        if proc.returncode != 0:
            if dialog_stop_requested():
                error_msg = "остановлено вручную"
            else:
                error_msg = err or f"opencode exit={proc.returncode}"
            return False, out, error_msg
        if not out:
            error_msg = err or "пустой ответ opencode"
            return False, "", error_msg
        cleaned = dialog_clean_text(who, out)
        if not cleaned:
            error_msg = "пустой ответ opencode после очистки служебных строк"
            return False, "", error_msg
        return True, cleaned, ""
    finally:
        if proc is not None:
            with DIALOG_PROC_LOCK:
                if DIALOG_ACTIVE.get("proc") is proc:
                    DIALOG_ACTIVE.update({"proc": None, "who": "", "turn": 0})
        # Лог хода (P4.029): агент, модель, длительность, exit code, промт,
        # полный вывод и ошибка — в DIALOG_LOG_DIR, минуя корень очереди.
        write_dialog_log(
            turn_no, who, agent, model, time.monotonic() - started,
            exit_code, prompt, out, err, error_msg,
        )
        # Временный файл живёт ровно один ход и не попадает в корень очереди.
        if tmp_path:
            try:
                Path(tmp_path).unlink(missing_ok=True)
            except OSError:
                pass


def dialog_state(since=None):
    """Состояние диалога. since=None — полная история; since=N — только ходы
    с индекса N (P4.031) с пометкой partial/reset для клиента."""
    with DIALOG_LOCK:
        full = list(DIALOG["history"])
        total = len(full)
        partial = False
        reset = False
        if since is None:
            start = 0
        else:
            try:
                start = int(since)
            except (TypeError, ValueError):
                start = 0
            if start < 0:
                start = 0
            if start > total:
                start = 0
                reset = True
            else:
                partial = True
        return {
            "running": DIALOG["running"],
            "question": DIALOG["question"],
            "order": list(DIALOG["order"]),
            "labels": [DIALOG_LABELS.get(x, x) for x in DIALOG["order"]],
            "models": [
                DIALOG["models"].get(x) or DIALOG_MODELS.get(x, "")
                for x in DIALOG["order"]
            ],
            "include_context": bool(DIALOG["include_context"]),
            "max_turns": DIALOG["max_turns"],
            "turn": DIALOG["turn"],
            "history": full[start:],
            "history_total": total,
            "since": start,
            "partial": partial,
            "reset": reset,
            "stop_reason": DIALOG["stop_reason"],
            "started_at": DIALOG["started_at"],
            "finished_at": DIALOG["finished_at"],
        }


def dialog_worker():
    with DIALOG_LOCK:
        question = DIALOG["question"]
        order = list(DIALOG["order"])
        max_turns = int(DIALOG["max_turns"])
        models = dict(DIALOG["models"])
        include_ctx = bool(DIALOG["include_context"])
        context_text = DIALOG["context"] if include_ctx else ""
    total = dialog_total_timeout()
    deadline = time.monotonic() + total if total > 0 else None
    history = []
    stop_reason = ""
    try:
        while True:
            with DIALOG_LOCK:
                if DIALOG["stop"]:
                    stop_reason = "остановлено вручную"
                    break
                if DIALOG["turn"] >= max_turns:
                    stop_reason = f"достигнут лимит ходов ({max_turns})"
                    break
                idx = DIALOG["turn"]
                who = order[idx % len(order)]
            turn_timeout = DIALOG_TURN_TIMEOUT
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    stop_reason = f"достигнут общий дедлайн диалога ({total:g} с)"
                    break
                turn_timeout = min(DIALOG_TURN_TIMEOUT, max(1.0, remaining))
            model = models.get(who) or DIALOG_MODELS.get(who, "")
            cdp_target = dialog_google_cdp_target() if who == "google" else ""
            ok, text, err = dialog_turn(
                who, question, history, timeout=turn_timeout, turn_no=idx + 1,
                model=model, context_text=context_text,
            )
            token = dialog_status_token(text) if ok and who != "google" else ""
            entry = {
                "n": idx + 1,
                "who": who,
                "label": DIALOG_LABELS.get(who, who),
                "agent": ("chrome-cdp" if cdp_target else DIALOG_AGENTS.get(who, "")),
                "model": (cdp_target or model),
                "ok": ok,
                "skipped": bool(not ok and who == "google"),
                "text": text,
                "error": err,
                "status": token,
                # P4.018: deepseek/mimo/ollama обязаны вернуть ===STATUS===.
                "status_missing": bool(ok and who != "google" and not token),
            }
            with DIALOG_LOCK:
                DIALOG["history"].append(entry)
                DIALOG["turn"] = idx + 1
                stop_now = bool(DIALOG["stop"])
            if stop_now:
                stop_reason = "остановлено вручную"
                break
            if not ok and deadline is not None and time.monotonic() >= deadline:
                stop_reason = f"достигнут общий дедлайн диалога ({total:g} с)"
                break
            if not ok:
                # Сбой google-ai (капча, вёрстка, таймаут) не роняет совещание:
                # фиксируем пропуск и передаём ход deepseek / mimo (P4.024).
                if who == "google" and any(x != "google" for x in order):
                    history.append(entry)
                    continue
                stop_reason = f"ход {idx + 1} ({entry['label']}) не выполнен: {err}"
                break
            history.append(entry)
            if who != "google" and dialog_status_accepts(text):
                stop_reason = f"согласие: {entry['label']} дал {dialog_status_token(text)}"
                break
    finally:
        if not stop_reason:
            stop_reason = "ходы исчерпаны"
        with DIALOG_LOCK:
            DIALOG["running"] = False
            DIALOG["stop"] = False
            DIALOG["stop_reason"] = stop_reason
            DIALOG["finished_at"] = datetime.now().isoformat(timespec="seconds")


def start_dialog(question, max_turns=None, order=None, models=None,
                 include_context=False):
    q = str(question or "").strip()
    if not q:
        raise ValueError("Пустой вопрос")
    if len(q) > DIALOG_MAX_QUESTION:
        raise ValueError(f"Вопрос длиннее {DIALOG_MAX_QUESTION} символов")
    try:
        mt = int(max_turns) if max_turns not in (None, "") else DIALOG_DEFAULT_TURNS
    except (TypeError, ValueError):
        raise ValueError("max_turns должен быть целым числом")
    if mt < 1 or mt > 100:
        raise ValueError("max_turns должен быть от 1 до 100")
    if order:
        seq = [str(x).strip().lower() for x in order if str(x or "").strip()]
        if not seq:
            raise ValueError("Пустой порядок ходов")
        bad = [x for x in seq if x not in DIALOG_LABELS]
        if bad:
            raise ValueError("Неизвестные участники: " + ", ".join(bad))
    else:
        seq = list(DIALOG_ORDER)
    # P4.021: переопределение моделей по участникам (в т.ч. ollama).
    model_over = {}
    if models is not None:
        if not isinstance(models, dict):
            raise ValueError("models должен быть объектом вида {участник: модель}")
        for raw_who, raw_model in models.items():
            who_m = str(raw_who or "").strip().lower()
            if not who_m:
                raise ValueError("Пустой участник в models")
            if who_m not in DIALOG_LABELS:
                raise ValueError(f"Неизвестный участник в models: {who_m}")
            if not isinstance(raw_model, str):
                raise ValueError(f"Модель для {who_m} должна быть строкой")
            val = raw_model.strip()
            if not val:
                raise ValueError(f"Пустая модель для {who_m}")
            if not DIALOG_MODEL_RE.match(val):
                raise ValueError(f"Некорректная модель для {who_m}: {val[:60]!r}")
            model_over[who_m] = val
    # P4.025: снимок проекта собирается один раз на старте диалога.
    context_text = dialog_project_context() if include_context else ""
    # P4.019: диалог и фоновые задачи очереди ui.py взаимно исключаются;
    # порядок локов JOB_LOCK -> DIALOG_LOCK одинаков с start_background_job.
    with JOB_LOCK:
        with DIALOG_LOCK:
            if CURRENT_JOB["running"] or JOB_QUEUE or JOB_RESERVED:
                return 409, {
                    "message": "Идёт задача очереди — диалог не запускается одновременно с ней.",
                }
            if DIALOG["running"]:
                return 409, {"message": "Диалог уже идёт."}
            DIALOG.update({
                "running": True,
                "stop": False,
                "question": q,
                "order": seq,
                "models": model_over,
                "include_context": bool(include_context),
                "context": context_text,
                "max_turns": mt,
                "turn": 0,
                "history": [],
                "stop_reason": "",
                "started_at": datetime.now().isoformat(timespec="seconds"),
                "finished_at": "",
            })
    threading.Thread(target=dialog_worker, daemon=True).start()
    return 202, {
        "message": f"Диалог запущен: {len(seq)} участников, до {mt} ходов.",
        **dialog_state(),
    }


def stop_dialog():
    with DIALOG_LOCK:
        if not DIALOG["running"]:
            return 409, {"message": "Диалог не запущен."}
        DIALOG["stop"] = True
    # P4.020: прерываем активный ход вместе с деревом процессов.
    killed = dialog_kill_active()
    # dialog_state() берёт ту же лок — выносим за блок, иначе взаимоблокировка.
    msg = ("Остановка диалога: текущий ход прерван." if killed
           else "Остановка диалога после текущего шага.")
    return 202, {"message": msg, **dialog_state()}


def read_state():
    if not STATE.exists():
        return []
    # feed.ps1 заменяет state.tsv через Move-Item: открытие в момент замены
    # может дать sharing violation — повторяем, а не роняем запрос.
    for attempt in range(10):
        try:
            with STATE.open("r", encoding="utf-8", newline="") as f:
                # QUOTE_NONE (P4.003): двойная кавычка в verdict_short — обычный
                # символ, а не обрамление поля: иначе csv-парсер склеивает
                # соседние строки state.tsv.
                return list(csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE))
        except OSError:
            if attempt == 9:
                raise
            time.sleep(0.1)


def read_text(path: Path):
    try:
        return path.read_text(encoding="utf-8-sig", errors="replace").strip()
    except OSError:
        return None


def resolve_allowed_file(raw_path: str):
    if not raw_path:
        return None
    p = Path(raw_path)
    if not p.is_absolute():
        p = ROOT / p
    resolved = p.resolve()
    if resolved.parent in ALLOWED_DIRS and resolved.is_file():
        return resolved
    return None


def iter_project_dirs():
    if not ARCHIVE.is_dir():
        return
    for date_dir in sorted(ARCHIVE.iterdir(), key=lambda p: archive_date_sort_key(p.name) if p.is_dir() else datetime.min):
        if not date_dir.is_dir() or not DATE_KEY_RE.match(date_dir.name):
            continue
        projects_dir = date_dir / "Проекты"
        if not projects_dir.is_dir():
            continue
        for proj in sorted(projects_dir.iterdir(), key=lambda p: p.name.lower()):
            if proj.is_dir():
                yield date_dir.name, proj


def first_line(text: str) -> str:
    for line in str(text or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def verdict_first_line(text: str) -> str:
    """P4.008: нормализованная первая строка вердикта для карантина.

    Правило: из текста убираются BOM (U+FEFF), у первой непустой строки
    снимаются пробелы по краям, регистр приводится к верхнему
    («Принять», « принять » → «ПРИНЯТЬ»). В карантин экспортируются только
    вердикты, у которых эта строка начинается с «ПРИНЯТЬ».
    """
    return first_line(str(text or "").replace("\ufeff", "")).upper()


def nonempty_file(path: Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def archive_payload(light=False, only_project=None, only_date=None):
    """Строки архива.

    light=True — облегчённый ответ для таблицы: только первые строки вердиктов,
    без полных текстов входа, вердиктов, промтов и анализов (JSON на большом
    архиве иначе раздувается). Полные тексты отдаёт /api/archive/detail.
    only_project/only_date — ограничить сканирование одним проектом (detail).
    """
    state_by_file = {}
    for row in read_state():
        name = (row.get("file") or "").strip()
        if name:
            state_by_file[name] = row

    projects = set()
    dates = set()
    rows = []

    for date_key, proj_dir in iter_project_dirs():
        project = proj_dir.name
        if only_date and date_key != only_date:
            continue
        if only_project and project != only_project:
            continue
        projects.add(project)
        dates.add(date_key)
        input_dir = proj_dir / "Вход"
        prompt_dir = proj_dir / "Промты гугл"
        oc_root = proj_dir / "Вердикт opencode"
        chat_root = proj_dir / "Анализ ИИ чатов"

        def model_entries(base, round_no=None, light=False):
            models = {}
            for key, _label, folder in MODELS:
                mf = None
                candidates = []
                if round_no is not None:
                    candidates.append(chat_root / folder / str(round_no) / (base + ".txt"))
                candidates.append(chat_root / folder / (base + ".txt"))
                for cand in candidates:
                    try:
                        if cand.is_file() and cand.stat().st_size > 0:
                            mf = cand
                            break
                    except OSError:
                        continue
                mtext = read_text(mf) if mf else None
                if mtext is None:
                    models[key] = None
                elif light:
                    models[key] = {"verdict": first_line(mtext)}
                else:
                    models[key] = {"verdict": first_line(mtext), "text": mtext}
            return models

        # --- плоская схема: Вход\<base>.txt + Промты гугл\<base>.google.txt ---
        flat_bases = set()
        if input_dir.is_dir():
            for f in input_dir.glob("*.txt"):
                try:
                    if f.is_file() and f.stat().st_size > 0:
                        flat_bases.add(f.stem)
                except OSError:
                    continue
        if prompt_dir.is_dir():
            for f in prompt_dir.iterdir():
                try:
                    if not f.is_file() or f.stat().st_size == 0:
                        continue
                except OSError:
                    continue
                if f.name.endswith(".google.txt"):
                    flat_bases.add(f.name[:-len(".google.txt")])
                elif f.name.endswith(".txt"):
                    flat_bases.add(f.stem)

        for base in sorted(flat_bases):
            input_path = input_dir / (base + ".txt")
            input_exists = nonempty_file(input_path)
            input_text = read_text(input_path) if (not light and input_path.is_file()) else None

            opencode = []
            if oc_root.is_dir():
                n_dirs = sorted(
                    (d for d in oc_root.iterdir() if d.is_dir() and d.name.isdigit()),
                    key=lambda d: int(d.name),
                )
                for n_dir in n_dirs:
                    vf = n_dir / (base + ".verdict.txt")
                    if not (vf.is_file() and vf.stat().st_size > 0):
                        continue
                    vtext = read_text(vf) or ""
                    if not vtext:
                        continue
                    log_path = n_dir / (base + ".log")
                    if not log_path.is_file():
                        log_path = None
                        for lf in sorted(n_dir.glob("*.log")):
                            if lf.name.endswith("__" + base + ".log"):
                                log_path = lf
                                break
                    entry = {
                        "n": int(n_dir.name),
                        "verdict": first_line(vtext),
                        "log": rel_path(log_path) if log_path else "",
                    }
                    if not light:
                        entry["text"] = vtext
                    opencode.append(entry)

            prompt_file = prompt_dir / (base + ".google.txt")
            if not prompt_file.is_file():
                prompt_file = prompt_dir / (base + ".txt")
            prompt_text = read_text(prompt_file) if prompt_file.is_file() and prompt_file.stat().st_size > 0 else None
            if light:
                prompt = {"exists": prompt_text is not None}
            else:
                prompt = {"exists": prompt_text is not None, "text": prompt_text or ""}
            models = model_entries(base, light=light)

            state_row = state_by_file.get(base + ".txt")
            if state_row:
                status = state_row.get("status") or ""
                date_display = (state_row.get("updated_at") or "").replace("T", " ")
                try:
                    dt = datetime.strptime(date_display, "%Y-%m-%d %H:%M:%S")
                    date_display = dt.strftime("%d.%m.%Y %H:%M")
                except ValueError:
                    date_display = date_display or date_label(date_key)
            else:
                status = "скормил" if opencode else "в архиве"
                candidates = [p for p in [input_path, prompt_file] if p.is_file()]
                if candidates:
                    try:
                        dt = datetime.fromtimestamp(min(p.stat().st_mtime for p in candidates))
                        date_display = dt.strftime("%d.%m.%Y %H:%M")
                    except OSError:
                        date_display = date_label(date_key)
                else:
                    date_display = date_label(date_key)

            rows.append({
                "dateKey": date_key,
                "date": date_display,
                "project": project,
                "base": base,
                "round": None,
                "status": status,
                "input": input_text,
                "inputExists": input_exists,
                "opencode": opencode,
                "prompt": prompt,
                "models": models,
            })

        # --- вложенные раунды: Промты гугл\<N>\<base>.txt ---
        nested = {}
        if prompt_dir.is_dir():
            for d in prompt_dir.iterdir():
                if not d.is_dir() or not d.name.isdigit():
                    continue
                n = int(d.name)
                for f in d.glob("*.txt"):
                    try:
                        if not f.is_file() or f.stat().st_size == 0:
                            continue
                    except OSError:
                        continue
                    if f.name.endswith(".google.txt"):
                        continue
                    nested.setdefault(n, set()).add(f.stem)
        if oc_root.is_dir():
            for d in oc_root.iterdir():
                if not d.is_dir() or not d.name.isdigit():
                    continue
                n = int(d.name)
                for f in d.iterdir():
                    try:
                        if not f.is_file() or f.stat().st_size == 0:
                            continue
                    except OSError:
                        continue
                    if f.name.endswith(".verdict.txt"):
                        base = f.name[:-len(".verdict.txt")]
                    elif f.name.endswith(".txt") and not f.name.endswith(".google.txt"):
                        base = f.stem
                    else:
                        continue
                    if base in flat_bases:
                        continue
                    nested.setdefault(n, set()).add(base)

        for n in sorted(nested):
            base_order = sorted(
                nested[n],
                key=lambda s: (not s.isdigit(), int(s) if s.isdigit() else 0, s.lower()),
            )
            for base in base_order:
                pfile = prompt_dir / str(n) / (base + ".txt")
                input_exists = nonempty_file(pfile)
                input_text = read_text(pfile) if (not light and pfile.is_file()) else None
                vf, pf, lf = round_artifact_paths(proj_dir, n, base)
                vtext = read_text(vf) if vf else None
                ptext = read_text(pf) if pf else None
                opencode = []
                if vtext:
                    entry = {
                        "n": n,
                        "verdict": first_line(vtext),
                        "log": rel_path(lf) if lf else "",
                    }
                    if not light:
                        entry["text"] = vtext
                    opencode.append(entry)
                if light:
                    prompt = {"exists": bool(ptext)}
                else:
                    prompt = {"exists": bool(ptext), "text": ptext or ""}
                models = model_entries(base, n, light=light)
                status = "скормил" if opencode else "ждёт Opencode"
                mtimes = []
                for fp in (pfile, vf, pf, lf):
                    if fp and fp.exists():
                        try:
                            mtimes.append(fp.stat().st_mtime)
                        except OSError:
                            pass
                if mtimes:
                    date_display = datetime.fromtimestamp(max(mtimes)).strftime("%d.%m.%Y %H:%M")
                else:
                    date_display = date_label(date_key)
                rows.append({
                    "dateKey": date_key,
                    "date": date_display,
                    "project": project,
                    "base": base,
                    "round": n,
                    "status": status,
                    "input": input_text,
                    "inputExists": input_exists,
                    "opencode": opencode,
                    "prompt": prompt,
                    "models": models,
                })

    def row_sort_key(row):
        base = row["base"]
        bkey = (0, int(base)) if base.isdigit() else (1, base.lower())
        return (
            archive_date_sort_key(row["dateKey"]),
            row["project"].lower(),
            row["round"] or 0,
            bkey,
        )

    rows.sort(key=row_sort_key, reverse=True)
    date_list = [
        {"key": key, "label": date_label(key)}
        for key in sorted(dates, key=archive_date_sort_key, reverse=True)
    ]
    return {
        "projects": sorted(projects, key=str.lower),
        "dates": date_list,
        "rows": rows,
    }


def place_verdict(proj_dir: Path, base: str, verdict_text: str) -> int:
    oc_root = proj_dir / "Вердикт opencode"
    existing = {}
    if oc_root.is_dir():
        for d in oc_root.iterdir():
            if d.is_dir() and d.name.isdigit():
                vf = d / (base + ".verdict.txt")
                if vf.is_file():
                    existing[int(d.name)] = (read_text(vf) or "")
    normalized = verdict_text.strip()
    for n, text in existing.items():
        if text.strip() == normalized:
            return n
    n = max(existing) + 1 if existing else 1
    target_dir = oc_root / str(n)
    target_dir.mkdir(parents=True, exist_ok=True)
    atomic_write(target_dir / (base + ".verdict.txt"), normalized + "\n")
    return n


def _sync_archive_from_queue():
    rows = read_state()
    if not rows:
        return
    by_file = {(r.get("file") or "").strip(): r for r in rows if (r.get("file") or "").strip()}
    for _date_key, proj_dir in iter_project_dirs():
        input_dir = proj_dir / "Вход"
        if not input_dir.is_dir():
            continue
        for f in sorted(input_dir.glob("*.txt")):
            row = by_file.get(f.name)
            if not row:
                continue
            verdict_src = row.get("verdict_file") or ""
            verdict_n = None
            if verdict_src:
                src = ROOT / verdict_src
                if src.is_file():
                    vtext = read_text(src)
                    if vtext:
                        verdict_n = place_verdict(proj_dir, f.stem, vtext)
            prompt_src = row.get("google_prompt_file") or ""
            if prompt_src:
                src = ROOT / prompt_src
                if src.is_file():
                    ptext = read_text(src)
                    if ptext:
                        pdir = proj_dir / "Промты гугл"
                        pdir.mkdir(parents=True, exist_ok=True)
                        target = pdir / (f.stem + ".google.txt")
                        if not target.is_file() or (read_text(target) or "") != ptext:
                            atomic_write(target, ptext + "\n")
            log_src = row.get("log") or ""
            if log_src and verdict_n is not None:
                src = ROOT / log_src
                if src.is_file():
                    ldir = proj_dir / "Вердикт opencode" / str(verdict_n)
                    ldir.mkdir(parents=True, exist_ok=True)
                    target = ldir / (f.stem + ".log")
                    try:
                        atomic_write(target, src.read_text(encoding="utf-8-sig", errors="replace"))
                    except OSError:
                        pass

    qmap = read_queue_map()
    if qmap:
        changed = False
        for fname, meta in list(qmap.items()):
            if not isinstance(meta, dict) or not str(meta.get("round") or "").isdigit():
                qmap.pop(fname, None)
                changed = True
                continue
            row = by_file.get(fname)
            if not row:
                continue
            status = (row.get("status") or "").strip()
            if status in ("", "не скормил"):
                continue
            try:
                proj_dir = resolve_project_dir(str(meta.get("project") or ""), meta.get("dateKey"))
                n = int(meta.get("round"))
                base = sanitize_base(meta.get("base"), n)
                if not base:
                    raise ValueError("пустое имя файла раунда")
                out_dir = proj_dir / "Вердикт opencode" / str(n)
                if status == "скормил":
                    verdict_src = row.get("verdict_file") or ""
                    if verdict_src:
                        vf = ROOT / verdict_src
                        vtext = read_text(vf) if vf.is_file() else None
                        if vtext:
                            out_dir.mkdir(parents=True, exist_ok=True)
                            atomic_write(out_dir / (base + ".verdict.txt"), vtext + "\n")
                    prompt_src = row.get("google_prompt_file") or ""
                    if prompt_src:
                        pf = ROOT / prompt_src
                        ptext = read_text(pf) if pf.is_file() else None
                        if ptext:
                            out_dir.mkdir(parents=True, exist_ok=True)
                            atomic_write(out_dir / (base + ".google.txt"), ptext + "\n")
                log_src = row.get("log") or ""
                if log_src:
                    lf = ROOT / log_src
                    if lf.is_file():
                        out_dir.mkdir(parents=True, exist_ok=True)
                        atomic_write(out_dir / (base + ".log"), lf.read_text(encoding="utf-8-sig", errors="replace"))
            except (OSError, ValueError, TypeError):
                pass
            qmap.pop(fname, None)
            changed = True
        if changed:
            write_queue_map(qmap)


def sync_archive_from_queue():
    with SAVE_LOCK:
        _sync_archive_from_queue()


def save_archive(project: str, slug: str, text: str, run: bool):
    project = sanitize_project(project)
    if not project:
        raise ValueError("Пустой проект")
    content = text.strip()
    if not content:
        raise ValueError("Пустой текст")
    date_key = datetime.now().strftime("%d%m%y")
    # AQ-037: при run=True слот резервируется до записи в inbox; при отказе
    # архивная копия сохраняется, а inbox-копия вообще не создаётся.
    reserved, busy = (reserve_background_job() if run else (False, ""))
    try:
        with SAVE_LOCK:
            fname = next_filename(slug)
            base_dir = ARCHIVE / date_key / "Проекты" / project / "Вход"
            base_dir.mkdir(parents=True, exist_ok=True)
            target = base_dir / fname
            atomic_write(target, content + "\n")
            if not run or reserved:
                INBOX.mkdir(parents=True, exist_ok=True)
                atomic_write(INBOX / fname, content + "\n")
    except Exception:
        if run and reserved:
            release_job_reservation()
        raise
    prefix = f"Создан Анализ\\{date_key}\\Проекты\\{project}\\Вход\\{fname}\n"
    if run:
        if not reserved:
            return 409, {"message": (prefix + f"Не запущено: {busy}: файл сохранён в архиве, копия в inbox не создана; запустите позже.").strip()}
        job_id, busy = start_background_job(
            sync_only=False, prefix=prefix, only_file=fname, reserved=True,
        )
        if job_id is None:
            # Непредвиденный отказ после резервации (например, изменился
            # лимит): копию inbox убираем, архивная копия в Вход\ остаётся.
            with SAVE_LOCK:
                try:
                    (INBOX / fname).unlink()
                except OSError:
                    pass
            return 409, {"message": (prefix + f"Не запущено: {busy}: файл сохранён в архиве, копия из inbox убрана; запустите позже.").strip()}
        return 202, {"job_id": job_id, "message": f"{prefix}Запущена задача #{job_id}."}
    msg = prefix + run_feed(sync_only=True) + "\n"
    return 200, {"message": msg.strip()}


def _latest_flat_verdict(proj_dir: Path, base: str):
    oc_root = proj_dir / "Вердикт opencode"
    if not oc_root.is_dir():
        return None
    dirs = []
    try:
        for d in oc_root.iterdir():
            if d.is_dir() and d.name.isdigit():
                dirs.append((int(d.name), d))
    except OSError:
        return None
    for _n, d in sorted(dirs, reverse=True):
        vf = d / (base + ".verdict.txt")
        try:
            if vf.is_file() and vf.stat().st_size > 0:
                return vf
        except OSError:
            continue
    return None


def export_quarantine(project, date_key, round_no, base, confirmed: bool):
    if not confirmed:
        raise ValueError("Требуется явное подтверждение: confirm=true")
    proj_dir = resolve_project_dir(project, date_key)
    dk = project_date_key(proj_dir)
    if round_no is None or str(round_no).strip() == "":
        n = None
        b = sanitize_base(base)
        if not b:
            raise ValueError("Укажите имя файла (base)")
        verdict_file = _latest_flat_verdict(proj_dir, b)
        input_path = proj_dir / "Вход" / (b + ".txt")
    else:
        n = parse_round_no(round_no)
        b = sanitize_base(base, n)
        if not b:
            raise ValueError("Укажите имя файла раунда")
        verdict_file, _pf, _lf = round_artifact_paths(proj_dir, n, b)
        input_path = proj_dir / "Промты гугл" / str(n) / (b + ".txt")
    if not verdict_file:
        raise ValueError("Вердикт не найден")
    verdict_text = read_text(verdict_file) or ""
    verdict_head = verdict_first_line(verdict_text)
    if not verdict_head.startswith("ПРИНЯТЬ"):
        raise ValueError("В карантин экспортируются только итоги ПРИНЯТЬ")
    try:
        input_bytes = input_path.read_bytes()
    except OSError:
        raise ValueError(f"Не найден вход раунда: {rel_path(input_path)}")
    sha = hashlib.sha256(input_bytes).hexdigest()
    target = QUARANTINE / (sha + ".md")
    rel_card = rel_path(target)
    info = {
        "sha256": sha,
        "card": rel_card,
        "verdict_path": rel_path(verdict_file),
        "project": proj_dir.name,
        "dateKey": dk,
        "round": n,
        "base": b,
    }
    with SAVE_LOCK:
        if target.exists():
            return 409, {"message": f"Дубль по SHA-256 уже в карантине: {rel_card}", **info}
        QUARANTINE.mkdir(parents=True, exist_ok=True)
        rel_link = os.path.relpath(verdict_file, target.parent).replace(os.sep, "/")
        round_field = str(n) if n is not None else "плоская схема"
        card = (
            f"# Карантин — {proj_dir.name} — {verdict_head}\n\n"
            f"- Дата: {date_label(dk)}\n"
            f"- Проект: {proj_dir.name}\n"
            f"- Раунд: {round_field}\n"
            f"- Файл: {b}.txt\n"
            f"- SHA-256 входа: {sha}\n"
            f"- Вердикт: {rel_path(verdict_file)}\n"
            f"- Ссылка на вердикт: [открыть](<{rel_link}>)\n"
            f"- Вход: {rel_path(input_path)}\n"
        )
        tmp = target.with_name(target.name + f".{os.getpid()}.tmp")
        tmp.write_text(card, encoding="utf-8", newline="\n")
        tmp.replace(target)
    return 200, {
        "message": f"Карточка карантина создана: {rel_card}",
        **info,
    }


def health_payload() -> dict:
    cdp_raw = (os.environ.get(DIALOG_GOOGLE_CDP_ENV) or "").strip()
    cdp_ok, cdp_base, cdp_err = dialog_cdp_base_ok(cdp_raw) if cdp_raw else (False, "", "не задан")
    cdp_alive = False
    if cdp_ok:
        try:
            st, _body = _cdp_http(cdp_base + "/json/version", method="GET", timeout=1.5)
            cdp_alive = (st == 200)
        except (OSError, urllib.error.URLError):
            cdp_alive = False
    # AQ-038: снимок задачи и dialog_running берутся под одним JOB_LOCK
    # (иерархия JOB_LOCK -> DIALOG_LOCK), чтобы пара не была противоречивой.
    with JOB_LOCK:
        job_running = bool(CURRENT_JOB["running"])
        job_queued = len(JOB_QUEUE)
        dialog_running = dialog_is_running()
    return {
        "opencode": bool(resolve_opencode()),
        "agentPrompt": (ROOT / "agent-prompt.txt").is_file(),
        "cdpConfigured": cdp_ok,
        "cdpReachable": cdp_alive,
        "cdpUrl": cdp_base if cdp_ok else "",
        "cdpError": "" if cdp_alive else cdp_err,
        "jobRunning": job_running,
        "jobQueued": job_queued,
        "dialogRunning": dialog_running,
    }


class Handler(BaseHTTPRequestHandler):
    def end_headers(self):
        # P4.005: заголовки безопасности добавляются к каждому ответу
        # (JSON, HTML, ошибки/404), в том числе к send_error.
        for name, value in SECURITY_HEADERS:
            self.send_header(name, value)
        super().end_headers()

    def _send_json(self, code: int, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, text: str):
        body = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _host_ok(self):
        # DNS-rebinding: чужой домен, указывающий на 127.0.0.1, шлёт свой Host.
        host = (self.headers.get("Host") or "").strip()
        return not host or host in allowed_hosts()

    def do_GET(self):
        if not self._host_ok():
            self._send_json(403, {"message": "Недопустимый Host"})
            return
        try:
            self._route_get()
        except Exception as exc:  # noqa: BLE001 - JSON-ошибка вместо обрыва соединения
            try:
                self._send_json(500, {"message": f"Внутренняя ошибка: {exc}"})
            except OSError:
                pass

    def _route_get(self):
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/archive"):
            self._send_html(HTML_ARCHIVE)
        elif parsed.path == "/queue":
            self._send_html(HTML_QUEUE)
        elif parsed.path == "/api/state":
            self._send_json(200, read_state())
        elif parsed.path == "/api/health":
            self._send_json(200, health_payload())
        elif parsed.path == "/api/archive":
            qs = parse_qs(parsed.query)

            def qone(name):
                return (qs.get(name) or [""])[0]

            light = qone("light").lower() in ("1", "true", "yes")
            page_raw, size_raw = qone("page"), qone("pageSize")
            paginated = bool(page_raw or size_raw)
            try:
                page = int(page_raw) if page_raw else 1
                page_size = int(size_raw) if size_raw else 100
            except ValueError:
                self._send_json(400, {"message": "page и pageSize должны быть целыми"})
                return
            if page < 1 or not 1 <= page_size <= 1000:
                self._send_json(400, {"message": "нужно page >= 1 и 1 <= pageSize <= 1000"})
                return
            payload = archive_payload(light=light)
            if paginated:
                total = len(payload["rows"])
                start = (page - 1) * page_size
                payload = {
                    **payload,
                    "rows": payload["rows"][start:start + page_size],
                    "page": page,
                    "pageSize": page_size,
                    "total": total,
                }
            self._send_json(200, payload)
        elif parsed.path == "/api/archive/detail":
            qs = parse_qs(parsed.query)

            def qparam(name):
                return (qs.get(name) or [""])[0]

            project, date_key = qparam("project"), qparam("dateKey")
            base, round_raw = qparam("base"), qparam("round")
            if not project or not base:
                self._send_json(400, {"message": "Нужны project и base"})
                return
            if round_raw:
                try:
                    round_no = int(round_raw)
                except ValueError:
                    self._send_json(400, {"message": "round должен быть целым"})
                    return
            else:
                round_no = None
            payload = archive_payload(only_project=project, only_date=date_key or None)
            for row in payload["rows"]:
                if row["base"] == base and row["round"] == round_no:
                    self._send_json(200, {"row": row})
                    return
            self._send_json(404, {"message": "Строка архива не найдена"})
        elif parsed.path == "/api/job":
            # P4.032/AQ-038: состояние диалога читается под тем же JOB_LOCK,
            # что и снимок задачи (порядок JOB_LOCK -> DIALOG_LOCK).
            with JOB_LOCK:
                job = dict(CURRENT_JOB)
                job["queued"] = len(JOB_QUEUE)
                job["dialog_running"] = dialog_is_running()
            self._send_json(200, job)
        elif parsed.path == "/api/dialog":
            raw_since = (parse_qs(parsed.query).get("since") or [""])[0].strip()
            if raw_since == "":
                self._send_json(200, dialog_state())
                return
            try:
                since_n = int(raw_since)
            except ValueError:
                self._send_json(400, {"message": "since должен быть целым неотрицательным"})
                return
            if since_n < 0:
                self._send_json(400, {"message": "since должен быть неотрицательным"})
                return
            # P4.031: since=N — только ходы с индекса N (клиент дописывает их сам).
            self._send_json(200, dialog_state(since=since_n))
        elif parsed.path == "/api/file":
            raw = (parse_qs(parsed.query).get("path") or [""])[0]
            target = resolve_allowed_file(raw)
            if not target:
                self._send_json(404, {"message": "Файл не найден или вне рабочих папок очереди"})
                return
            self._send_json(200, {"content": target.read_text(encoding="utf-8", errors="replace")})
        else:
            self._send_json(404, {"message": "not found"})

    def do_POST(self):
        if not self._host_ok():
            self._send_json(403, {"message": "Недопустимый Host"})
            return
        try:
            self._route_post()
        except Exception as exc:  # noqa: BLE001 - JSON-ошибка вместо обрыва соединения
            try:
                self._send_json(500, {"message": f"Внутренняя ошибка: {exc}"})
            except OSError:
                pass

    def _route_post(self):
        # P4.005: межсайтовые POST (Fetch Metadata браузера) отклоняются;
        # same-origin UI и не-браузерные клиенты без заголовка допускаются.
        fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if fetch_site and fetch_site not in ("same-origin", "none"):
            self._send_json(403, {"message": "Недопустимый Sec-Fetch-Site"})
            return
        origin = (self.headers.get("Origin") or "").strip().rstrip("/")
        if origin and origin not in allowed_origins():
            self._send_json(403, {"message": "Недопустимый Origin"})
            return
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._send_json(415, {"message": "Ожидается Content-Type: application/json"})
            return
        # P4.005: chunked-тело и POST без Content-Length не читаются как 0
        # (иначе запрос с телом молча трактовался бы как пустой) — 411.
        if (self.headers.get("Transfer-Encoding") or "").strip():
            self._send_json(411, {"message": "Требуется Content-Length: Transfer-Encoding не поддерживается"})
            return
        cl_raw = self.headers.get("Content-Length")
        if cl_raw is None:
            self._send_json(411, {"message": "Требуется Content-Length"})
            return
        try:
            length = int(cl_raw)
        except ValueError:
            self._send_json(400, {"message": "Некорректный Content-Length"})
            return
        if length < 0:
            self._send_json(400, {"message": "Некорректный Content-Length"})
            return
        if length > MAX_BODY_BYTES:
            self._send_json(413, {"message": f"Тело запроса превышает {MAX_BODY_BYTES} байт"})
            return
        try:
            payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
            if not isinstance(payload, dict):
                raise ValueError("ожидается JSON-объект")
        except (ValueError, UnicodeDecodeError) as exc:
            self._send_json(400, {"message": f"Некорректный JSON: {exc}"})
            return
        path = urlparse(self.path).path
        if path in ("/api/archive/save", "/api/save"):
            text = payload.get("text")
            if not isinstance(text, str) or not text.strip():
                self._send_json(400, {"message": "Пустой текст"})
                return
            if path == "/api/archive/save" or payload.get("project"):
                try:
                    code, result = save_archive(
                        str(payload.get("project") or ""),
                        str(payload.get("slug") or ""),
                        text,
                        bool(payload.get("run")),
                    )
                except ValueError as exc:
                    self._send_json(400, {"message": str(exc)})
                    return
                self._send_json(code, result)
            else:
                run_flag = bool(payload.get("run"))
                # AQ-037: слот резервируется до записи в inbox и для /api/save.
                reserved, busy = (reserve_background_job() if run_flag else (False, ""))
                if run_flag and not reserved:
                    self._send_json(409, {"message": f"Не запущено: {busy}."})
                    return
                try:
                    with SAVE_LOCK:
                        INBOX.mkdir(parents=True, exist_ok=True)
                        fname = next_filename(str(payload.get("slug") or ""))
                        atomic_write(INBOX / fname, text.strip() + "\n")
                except Exception:
                    if run_flag and reserved:
                        release_job_reservation()
                    raise
                prefix = f"Создан inbox\\{fname}\n"
                if run_flag:
                    job_id, busy = start_background_job(
                        sync_only=False, prefix=prefix, reserved=True,
                    )
                    if job_id is None:
                        with SAVE_LOCK:
                            try:
                                (INBOX / fname).unlink()
                            except OSError:
                                pass
                        self._send_json(409, {"message": (prefix + f"Не запущено: {busy}.").strip()})
                        return
                    self._send_json(202, {
                        "job_id": job_id,
                        "message": f"{prefix}Запущена задача #{job_id}.",
                    })
                else:
                    msg = (prefix + run_feed(sync_only=True) + "\n").strip()
                    self._send_json(200, {"message": msg})
        elif path == "/api/round/prompt":
            text = payload.get("text")
            if not isinstance(text, str) or not text.strip():
                self._send_json(400, {"message": "Пустой текст"})
                return
            try:
                code, result = save_round_prompt(
                    str(payload.get("project") or ""),
                    payload.get("dateKey"),
                    payload.get("round"),
                    payload.get("base") or payload.get("round"),
                    text,
                    bool(payload.get("run")),
                    bool(payload.get("overwrite")),
                )
            except ValueError as exc:
                self._send_json(400, {"message": str(exc)})
                return
            self._send_json(code, result)
        elif path == "/api/round/analysis":
            text = payload.get("text")
            if not isinstance(text, str) or not text.strip():
                self._send_json(400, {"message": "Пустой текст"})
                return
            try:
                code, result = save_round_analysis(
                    str(payload.get("project") or ""),
                    payload.get("dateKey"),
                    payload.get("round"),
                    payload.get("base"),
                    payload.get("model"),
                    text,
                    bool(payload.get("overwrite")),
                )
            except ValueError as exc:
                self._send_json(400, {"message": str(exc)})
                return
            self._send_json(code, result)
        elif path == "/api/round/run":
            try:
                code, result = start_round_run(
                    str(payload.get("project") or ""),
                    payload.get("dateKey"),
                    payload.get("round"),
                    payload.get("base") or payload.get("round"),
                )
            except ValueError as exc:
                self._send_json(400, {"message": str(exc)})
                return
            self._send_json(code, result)
        elif path == "/api/round/next":
            text = payload.get("text")
            if not isinstance(text, str) or not text.strip():
                self._send_json(400, {"message": "Пустой текст"})
                return
            try:
                code, result = start_next_round(
                    str(payload.get("project") or ""),
                    payload.get("dateKey"),
                    payload.get("fromRound"),
                    text,
                    bool(payload.get("run")),
                    bool(payload.get("overwrite")),
                )
            except ValueError as exc:
                self._send_json(400, {"message": str(exc)})
                return
            self._send_json(code, result)
        elif path == "/api/round/auto":
            try:
                max_rounds = payload.get("maxRounds")
                if max_rounds is None:
                    max_rounds = payload.get("rounds", 1)
                code, result = start_round_auto(
                    str(payload.get("project") or ""),
                    payload.get("dateKey"),
                    payload.get("round"),
                    payload.get("base") or payload.get("round"),
                    max_rounds,
                )
            except ValueError as exc:
                self._send_json(400, {"message": str(exc)})
                return
            self._send_json(code, result)
        elif path == "/api/quarantine/export":
            if payload.get("confirm") is not True:
                self._send_json(400, {"message": "Требуется явное подтверждение: confirm=true"})
                return
            try:
                code, result = export_quarantine(
                    str(payload.get("project") or ""),
                    payload.get("dateKey"),
                    payload.get("round"),
                    payload.get("base"),
                    True,
                )
            except ValueError as exc:
                self._send_json(400, {"message": str(exc)})
                return
            self._send_json(code, result)
        elif path == "/api/dialog/start":
            try:
                code, result = start_dialog(
                    payload.get("question"),
                    payload.get("maxTurns"),
                    payload.get("order"),
                    payload.get("models"),
                    bool(payload.get("includeContext")),
                )
            except ValueError as exc:
                self._send_json(400, {"message": str(exc)})
                return
            self._send_json(code, result)
        elif path == "/api/dialog/stop":
            code, result = stop_dialog()
            self._send_json(code, result)
        elif path == "/api/run":
            job_id, busy = start_background_job(sync_only=False)
            if job_id is None:
                self._send_json(409, {"message": f"Не запущено: {busy}."})
                return
            self._send_json(202, {"job_id": job_id, "message": f"Запущена задача #{job_id}."})
        else:
            self._send_json(404, {"message": "not found"})


if __name__ == "__main__":
    webbrowser.open(f"http://{HOST}:{PORT}")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
