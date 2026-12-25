"""Проверка: доходит ли до .cmd-скрипта сам текст промта, если в нём есть % и !."""
import pathlib
import subprocess
import tempfile

d = pathlib.Path(tempfile.mkdtemp(prefix="argc3-"))
cmd = d / "opencode.cmd"
cmd.write_text(
    "@echo off\r\n"
    "echo GOT6=[%6]\r\n"
    "exit /b 0\r\n",
    encoding="ascii",
)

cases = {
    "без спецсимволов": "обычный вопрос про opencode",
    "один процент": "вопрос: 100% готовности",
    "парный процент": "скидка 10% и 20% вместе",
    "процент-параметр": "вариант %PATH% не подходит",
    "восклицание": "не повторяй! и не отступай!",
    "кавычки": 'сравни "a" и "b"',
}

for name, prompt in cases.items():
    argv = [str(cmd), "run", "--agent", "google-ai", "--model", "m", prompt]
    p = subprocess.run(argv, capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    out = p.stdout.replace("\r\n", "\\n").strip()
    intact = out == f"GOT6=[{prompt}]"
    print(f"{'OK ' if intact else 'BAD'} {name:20} rc={p.returncode} out={out!r}")
    if not intact:
        print(f"         ожидалось: {('GOT6=[' + prompt + ']')!r}")
        if p.stderr:
            print(f"         stderr: {p.stderr!r}")
