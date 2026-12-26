$ErrorActionPreference = 'Stop'

# Windows PowerShell 5.1 не грузит модули PowerShell 7: из окружения pwsh в
# PSModulePath попадают каталоги модулей PS7, и Get-FileHash/Import-Csv
# (Microsoft.PowerShell.Utility) не находятся. Оставляем только Windows PowerShell
# (без cmdlets в самом фиксе: в сломанном окружении они ещё не загрузятся).
$docs = [Environment]::GetFolderPath('MyDocuments')
$wsKeep = @()
foreach ($p in ($env:PSModulePath -split ';')) {
    if (-not $p) { continue }
    if ($p -match '(?i)\\Documents\\PowerShell\\Modules$') { continue }
    if ($p -match '(?i)\\Program Files\\PowerShell\\Modules$') { continue }
    if ($p -match '(?i)windowsapps\\microsoft\.powershell') { continue }
    $wsKeep += $p
}
$wsKeep += ($docs + '\WindowsPowerShell\Modules')
$wsKeep += ($env:ProgramFiles + '\WindowsPowerShell\Modules')
$wsKeep += ($env:SystemRoot + '\system32\WindowsPowerShell\v1.0\Modules')
$wsSeen = @{}
$wsUnique = @()
foreach ($p in $wsKeep) {
    if (-not $wsSeen.ContainsKey($p)) { $wsSeen[$p] = $true; $wsUnique += $p }
}
$env:PSModulePath = ($wsUnique -join ';')

$feedPath = Join-Path $PSScriptRoot 'feed.ps1'
if (-not (Test-Path -LiteralPath $feedPath -PathType Leaf)) {
    throw "Не найден feed.ps1: $feedPath"
}

$tokens = $null
$parseErrors = $null
[void][System.Management.Automation.Language.Parser]::ParseFile($feedPath, [ref]$tokens, [ref]$parseErrors)
if ($parseErrors -and $parseErrors.Count -gt 0) {
    throw ("Синтаксические ошибки в feed.ps1: " + $parseErrors[0].Message)
}

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$tmpRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("ai-queue-test-" + [guid]::NewGuid().ToString('N'))
$fakeBin = Join-Path $tmpRoot 'bin'
$psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$oldPath = $env:PATH
$oldMode = $env:FAKE_OPENCODE_MODE
$script:lockStream = $null

function Invoke-Feed {
    param([string[]]$FeedArgs = @())
    $all = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $feedPath, '-Root', $tmpRoot) + $FeedArgs
    $oldEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = & $psExe @all 2>&1 | Out-String
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $oldEap
    }
    return [pscustomobject]@{ Code = $code; Output = $output }
}

function Get-StateRows {
    $statePath = Join-Path $tmpRoot 'state.tsv'
    if (-not (Test-Path -LiteralPath $statePath -PathType Leaf)) { return ,@() }
    return ,@(Import-Csv -LiteralPath $statePath -Delimiter "`t" -Encoding UTF8)
}

function Assert-True {
    param([bool]$Condition, [string]$Message)
    if (-not $Condition) { throw $Message }
}

$fakeCmd = @'
@echo off
if "%FAKE_OPENCODE_MODE%"=="fail" (
  echo fake opencode failure 1>&2
  exit /b 1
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
if "%FAKE_OPENCODE_MODE%"=="prompt-inner" (
  echo Quote: ===VERDICT=== and ===GOOGLE_PROMPT=== and ===END=== on one line
  echo ```text
  echo ===VERDICT===
  echo ACCEPT - verdict with block
  echo ```python
  echo x = 1
  echo ```
  echo ===GOOGLE_PROMPT===
  echo -
  echo ===END===
  echo ```
  exit /b 0
)
if "%FAKE_OPENCODE_MODE%"=="nomarkers" (
  echo no markers here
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
'@

try {
    New-Item -ItemType Directory -Path (Join-Path $tmpRoot 'inbox') -Force | Out-Null
    New-Item -ItemType Directory -Path $fakeBin -Force | Out-Null
    $env:PATH = "$fakeBin;$oldPath"
    $env:FAKE_OPENCODE_MODE = ''
    [System.IO.File]::WriteAllText((Join-Path $tmpRoot 'agent-prompt.txt'), "Тестовый системный промт`n", $utf8NoBom)
    [System.IO.File]::WriteAllText((Join-Path $fakeBin 'opencode.cmd'), $fakeCmd, [System.Text.Encoding]::ASCII)

    # 1. -SyncOnly регистрирует строку и не двигает файл
    $sampleText = "Тестовый входной текст`n"
    [System.IO.File]::WriteAllText((Join-Path $tmpRoot 'inbox\sample.txt'), $sampleText, $utf8NoBom)
    $r = Invoke-Feed -FeedArgs @('-SyncOnly')
    Assert-True ($r.Code -eq 0) ("-SyncOnly: exit=" + $r.Code + " " + $r.Output)
    $state = Get-StateRows
    Assert-True ($state.Count -eq 1 -and $state[0].status -eq 'не скормил') "-SyncOnly: ожидался статус 'не скормил'."
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'inbox\sample.txt')) "-SyncOnly: файл не должен уходить из inbox."

    # 2. Полный прогон: markdown-обёртка, маркеры, вердикт, '-' вместо промта
    $r = Invoke-Feed
    Assert-True ($r.Code -eq 0) ("полный прогон: exit=" + $r.Code + " " + $r.Output)
    $state = Get-StateRows
    Assert-True ($state.Count -eq 1 -and $state[0].status -eq 'скормил') "ожидался статус 'скормил'."
    Assert-True ($state[0].verdict_short -eq 'ACCEPT - test verdict') ("verdict_short: " + $state[0].verdict_short)
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'done\sample.txt')) "sample.txt не перенесён в done\."
    $verdictPath = Join-Path $tmpRoot 'verdicts\sample.verdict.txt'
    Assert-True (Test-Path -LiteralPath $verdictPath) "не создан verdicts\sample.verdict.txt."
    $verdictText = [System.IO.File]::ReadAllText($verdictPath, $utf8NoBom)
    Assert-True ($verdictText -match 'ACCEPT - test verdict') "в вердикте нет ожидаемой строки."
    Assert-True (-not (Test-Path -LiteralPath (Join-Path $tmpRoot 'prompts\sample.google.txt'))) "при '-' промт создавать нельзя."
    $logFile = Get-ChildItem -LiteralPath (Join-Path $tmpRoot 'logs') -Filter '*.log' | Select-Object -First 1
    Assert-True ($null -ne $logFile) "лог не создан."
    $logText = [System.IO.File]::ReadAllText($logFile.FullName, $utf8NoBom)
    Assert-True ($logText -match 'input_mode: file') "ожидался input_mode: file (вход всегда через --file)."

    # 3. Дубликат по SHA-256: ссылка на существующие файлы без вызова LLM
    $env:FAKE_OPENCODE_MODE = 'fail'
    [System.IO.File]::WriteAllText((Join-Path $tmpRoot 'inbox\dup.txt'), $sampleText, $utf8NoBom)
    $r = Invoke-Feed
    Assert-True ($r.Code -eq 0) ("прогон дубликата: exit=" + $r.Code + " " + $r.Output)
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'done\dup.txt')) "дубликат не перенесён в done\."
    Assert-True (-not (Test-Path -LiteralPath (Join-Path $tmpRoot 'failed\dup.txt'))) "дубликат не должен уходить в failed\."
    $state = Get-StateRows
    Assert-True ($state.Count -eq 2) "дубликат должен добавлять строку-ссылку в state.tsv."
    $dupRow = $state | Where-Object { $_.file -eq 'dup.txt' } | Select-Object -First 1
    Assert-True ($null -ne $dupRow -and $dupRow.status -eq 'скормил') "строка dup.txt должна быть скормил."
    Assert-True ($dupRow.verdict_file -eq 'verdicts\sample.verdict.txt') ("дубль не ссылается на вердикт: " + $dupRow.verdict_file)
    Assert-True ($dupRow.verdict_short -eq 'ACCEPT - test verdict') "дубль не сохранил verdict_short."
    Assert-True ($dupRow.google_prompt_file -eq '') "у sample.txt не должно быть промта."
    Assert-True ($dupRow.log -match '^logs\\') ("дубль не сохранил ссылку на лог: " + $dupRow.log)
    $env:FAKE_OPENCODE_MODE = ''

    # 4. Непустой промт сохраняется в prompts\
    $env:FAKE_OPENCODE_MODE = 'prompt'
    [System.IO.File]::WriteAllText((Join-Path $tmpRoot 'inbox\prompted.txt'), "Другой текст для промта`n", $utf8NoBom)
    $r = Invoke-Feed
    Assert-True ($r.Code -eq 0) ("прогон с промтом: exit=" + $r.Code)
    $promptPath = Join-Path $tmpRoot 'prompts\prompted.google.txt'
    Assert-True (Test-Path -LiteralPath $promptPath) "не создан prompts\prompted.google.txt."
    $promptText = [System.IO.File]::ReadAllText($promptPath, $utf8NoBom)
    Assert-True ($promptText -match 'Ask google prompt text') "в промте нет ожидаемого текста."
    $state = Get-StateRows
    $promptRow = $state | Where-Object { $_.file -eq 'prompted.txt' } | Select-Object -First 1
    Assert-True ($null -ne $promptRow -and $promptRow.status -eq 'скормил' -and $promptRow.verdict_short -eq 'CLARIFY - test verdict') "строка prompted.txt неверна."

    # 5. Длинный вход тоже идёт через --file
    $env:FAKE_OPENCODE_MODE = ''
    $big = ('x' * 30000) + "`n"
    [System.IO.File]::WriteAllText((Join-Path $tmpRoot 'inbox\large.txt'), $big, $utf8NoBom)
    $r = Invoke-Feed
    Assert-True ($r.Code -eq 0) ("прогон --file: exit=" + $r.Code + " " + $r.Output)
    $state = Get-StateRows
    $largeRow = $state | Where-Object { $_.file -eq 'large.txt' } | Select-Object -First 1
    Assert-True ($null -ne $largeRow -and $largeRow.status -eq 'скормил') "large.txt не обработан."
    $largeLogText = [System.IO.File]::ReadAllText((Join-Path $tmpRoot $largeRow.log), $utf8NoBom)
    Assert-True ($largeLogText -match 'input_mode: file') "для длинного входа ожидался input_mode: file."

    # 5б. -OnlyFile и дубль в другом раунде: чужой файл не трогается, вердикт и промт наследуются
    $stateBefore = Get-StateRows
    $env:FAKE_OPENCODE_MODE = 'fail'
    $roundDupText = "Другой текст для промта`n"
    [System.IO.File]::WriteAllText((Join-Path $tmpRoot 'inbox\round2__2.txt'), $roundDupText, $utf8NoBom)
    $foreignText = "Чужой файл не для этого запуска`n"
    [System.IO.File]::WriteAllText((Join-Path $tmpRoot 'inbox\foreign.txt'), $foreignText, $utf8NoBom)
    $r = Invoke-Feed -FeedArgs @('-OnlyFile', 'round2__2.txt')
    Assert-True ($r.Code -eq 0) ("дубль другого раунда: exit=" + $r.Code + " " + $r.Output)
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'done\round2__2.txt')) "round2__2.txt не перенесён в done\."
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'inbox\foreign.txt')) "-OnlyFile обработал чужой файл inbox\."
    $state = Get-StateRows
    Assert-True ($state.Count -eq ($stateBefore.Count + 1)) ("ожидалась одна новая строка state.tsv, было " + $stateBefore.Count + ", стало " + $state.Count)
    $foreignRow = $state | Where-Object { $_.file -eq 'foreign.txt' } | Select-Object -First 1
    Assert-True ($null -eq $foreignRow) "чужой файл попал в state.tsv."
    $roundRow = $state | Where-Object { $_.file -eq 'round2__2.txt' } | Select-Object -First 1
    Assert-True ($null -ne $roundRow -and $roundRow.status -eq 'скормил') "round2__2.txt не скормил."
    Assert-True ($roundRow.verdict_file -eq $promptRow.verdict_file) "дубль раунда не унаследовал вердикт."
    Assert-True ($roundRow.google_prompt_file -eq 'prompts\prompted.google.txt') ("дубль раунда не унаследовал промт: " + $roundRow.google_prompt_file)
    Assert-True ($roundRow.log -eq $promptRow.log) "дубль раунда не унаследовал лог."
    Assert-True (-not (Test-Path -LiteralPath (Join-Path $tmpRoot 'verdicts\round2__2.verdict.txt'))) "дубль не должен вызывать LLM и плодить вердикт."
    Remove-Item -LiteralPath (Join-Path $tmpRoot 'inbox\foreign.txt') -Force
    $env:FAKE_OPENCODE_MODE = ''

    # 6. Повтор после ошибки: тот же хеш, статус ошибка -> row.file и updated_at обновляются
    $env:FAKE_OPENCODE_MODE = 'fail'
    $retryText = "Текст для повтора после ошибки`n"
    [System.IO.File]::WriteAllText((Join-Path $tmpRoot 'inbox\retry.txt'), $retryText, $utf8NoBom)
    $r = Invoke-Feed
    $state = Get-StateRows
    $retryRow = $state | Where-Object { $_.file -eq 'retry.txt' } | Select-Object -First 1
    Assert-True ($null -ne $retryRow -and $retryRow.status -eq 'ошибка(1)') "ожидался статус ошибка(1)."
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'failed\retry.txt')) "retry.txt не перенесён в failed\."
    Start-Sleep -Milliseconds 1100
    $env:FAKE_OPENCODE_MODE = ''
    [System.IO.File]::WriteAllText((Join-Path $tmpRoot 'inbox\retry2.txt'), $retryText, $utf8NoBom)
    $r = Invoke-Feed
    Assert-True ($r.Code -eq 0) ("повтор после ошибки: exit=" + $r.Code)
    $state = Get-StateRows
    $retryRow2 = $state | Where-Object { $_.sha256 -eq $retryRow.sha256 } | Select-Object -First 1
    Assert-True ($null -ne $retryRow2 -and $retryRow2.status -eq 'скормил') "повтор после ошибки не стал скормил."
    Assert-True ($retryRow2.file -eq 'retry2.txt') ("row.file не обновился: " + $retryRow2.file)
    Assert-True ($retryRow2.updated_at -ne $retryRow.updated_at) "row.updated_at не обновился."
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'done\retry2.txt')) "retry2.txt не перенесён в done\."

    # 7. Занятый lock: exit 75 и код возврата не ломается на Write-Error
    $lockPath = Join-Path $tmpRoot 'feed.lock'
    $script:lockStream = [System.IO.File]::Open(
        $lockPath,
        [System.IO.FileMode]::OpenOrCreate,
        [System.IO.FileAccess]::ReadWrite,
        [System.IO.FileShare]::None
    )
    try {
        $r = Invoke-Feed -FeedArgs @('-SyncOnly', '-LockWaitSeconds', '0')
        Assert-True ($r.Code -eq 75) ("при занятом lock ожидался exit 75, получено " + $r.Code)
    } finally {
        $script:lockStream.Dispose()
        $script:lockStream = $null
    }

    # 7б. state.tsv открыт читателем без FILE_SHARE_DELETE: Write-State повторяет
    # Move-Item и прогон завершается успешно после освобождения файла.
    $statePath = Join-Path $tmpRoot 'state.tsv'
    $holder = [System.IO.File]::Open(
        $statePath,
        [System.IO.FileMode]::Open,
        [System.IO.FileAccess]::Read,
        [System.IO.FileShare]::Read
    )
    try {
        [System.IO.File]::WriteAllText((Join-Path $tmpRoot 'inbox\locked-state.txt'), "Текст при занятом state.tsv`n", $utf8NoBom)
        $feedArgs = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $feedPath, '-Root', $tmpRoot, '-SyncOnly')
        $proc = Start-Process -FilePath $psExe -ArgumentList $feedArgs -PassThru -WindowStyle Hidden
        Start-Sleep -Milliseconds 700
        $holder.Dispose()
        $holder = $null
        $proc.WaitForExit()
        Assert-True ($proc.ExitCode -eq 0) ("занятый state.tsv: ожидался exit 0 после освобождения, получено " + $proc.ExitCode)
        $state = Get-StateRows
        $lockedRow = $state | Where-Object { $_.file -eq 'locked-state.txt' } | Select-Object -First 1
        Assert-True ($null -ne $lockedRow) "строка locked-state.txt не записана после retry."
    } finally {
        if ($null -ne $holder) { $holder.Dispose() }
    }

    # 7в. Ротация state.tsv -> state-archive.tsv и дедупликация по вытесненному
    # SHA-256 (P3.011). LLM не вызывается: при срабатывании дедупликации
    # файл уходит в done\ с кодом 0, а при отсутствии срабатывания фейк
    # вернул бы exit 1 и прогон упал бы.
    $env:FAKE_OPENCODE_MODE = 'fail'
    [System.IO.File]::WriteAllText((Join-Path $tmpRoot 'inbox\dup-archived.txt'), $sampleText, $utf8NoBom)
    $r = Invoke-Feed -FeedArgs @('-OnlyFile', 'dup-archived.txt', '-StateMaxRows', '2')
    Assert-True ($r.Code -eq 0) ("ротация state.tsv: exit=" + $r.Code + " " + $r.Output)
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'done\dup-archived.txt')) "дубль должен уйти в done\ без вызова LLM."
    $activeAfter = Get-StateRows
    Assert-True ($activeAfter.Count -eq 2) ("после -StateMaxRows 2 в state.tsv ожидалось 2 строки, получено " + $activeAfter.Count)
    $stateArchPath = Join-Path $tmpRoot 'state-archive.tsv'
    Assert-True (Test-Path -LiteralPath $stateArchPath -PathType Leaf) "не создан state-archive.tsv."
    $archAfter = @(Import-Csv -LiteralPath $stateArchPath -Delimiter "`t" -Encoding UTF8)
    Assert-True ($archAfter.Count -ge 1) "в state-archive.tsv должны попасть вытесненные строки."
    Assert-True ($null -ne ($archAfter | Where-Object { $_.file -eq 'sample.txt' })) "самая ранняя строка sample.txt должна быть в state-archive.tsv."
    $dupArchRow = $activeAfter | Where-Object { $_.file -eq 'dup-archived.txt' } | Select-Object -First 1
    Assert-True ($null -ne $dupArchRow -and $dupArchRow.verdict_file -eq 'verdicts\sample.verdict.txt') ("дубль не унаследовал вердикт: " + $dupArchRow.verdict_file)

    # 7г. Второй дубль того же текста: строки sample.txt в state.tsv уже нет
    # (вытеснена в 7в), поэтому срабатывает именно ветка $archiveRows.
    [System.IO.File]::WriteAllText((Join-Path $tmpRoot 'inbox\dup-archived-2.txt'), $sampleText, $utf8NoBom)
    $r = Invoke-Feed -FeedArgs @('-OnlyFile', 'dup-archived-2.txt', '-StateMaxRows', '2')
    Assert-True ($r.Code -eq 0) ("дедупликация по архиву: exit=" + $r.Code + " " + $r.Output)
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'done\dup-archived-2.txt')) "второй дубль должен уйти в done\ без вызова LLM."
    $activeAfter2 = Get-StateRows
    Assert-True ($activeAfter2.Count -eq 2) ("после второго прогона ожидалось 2 строки, получено " + $activeAfter2.Count)
    Assert-True ($null -eq ($activeAfter2 | Where-Object { $_.file -eq 'sample.txt' })) "вытесненная строка не должна вернуться в state.tsv."
    $dupArchRow2 = $activeAfter2 | Where-Object { $_.file -eq 'dup-archived-2.txt' } | Select-Object -First 1
    Assert-True ($null -ne $dupArchRow2 -and $dupArchRow2.status -eq 'скормил') "строка второго дубля не записана."
    Assert-True ($dupArchRow2.verdict_file -eq 'verdicts\sample.verdict.txt') ('дедупликация по $archiveRows не унаследовала вердикт: ' + $dupArchRow2.verdict_file)
    $env:FAKE_OPENCODE_MODE = ''

    # 7д. Пустой (0 байт) файл пропускается в -SyncOnly и в полном прогоне
    # (P4.002): без строки в state.tsv и без вызова LLM — mode=fail: если бы
    # LLM вызвался, статус был бы ошибка(1) с переносом в failed\, а файла
    # в inbox уже не было бы.
    [System.IO.File]::WriteAllBytes((Join-Path $tmpRoot 'inbox\empty.txt'), [byte[]]@())
    $env:FAKE_OPENCODE_MODE = 'fail'
    $r = Invoke-Feed -FeedArgs @('-SyncOnly')
    Assert-True ($r.Code -eq 0) ("SyncOnly с пустым файлом: exit=" + $r.Code + " " + $r.Output)
    $state = Get-StateRows
    Assert-True ($null -eq ($state | Where-Object { $_.file -eq 'empty.txt' })) "пустой файл не должен получить строку в -SyncOnly."
    $r = Invoke-Feed
    Assert-True ($r.Code -eq 0) ("полный прогон с пустым файлом: exit=" + $r.Code + " " + $r.Output)
    $state = Get-StateRows
    Assert-True ($null -eq ($state | Where-Object { $_.file -eq 'empty.txt' })) "пустой файл не должен получить строку в state.tsv."
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'inbox\empty.txt')) "пустой файл должен остаться в inbox."
    $env:FAKE_OPENCODE_MODE = ''

    # 7е. Привязка маркеров к началу строки и снятие только внешней обёртки
    # (P4.004): строка-цитата всех трёх маркеров одной строкой не должна
    # ломать разбор, внутренний блок ```python сохраняется в вердикте.
    $env:FAKE_OPENCODE_MODE = 'prompt-inner'
    [System.IO.File]::WriteAllText((Join-Path $tmpRoot 'inbox\inner.txt'), "Текст с внутренним блоком`n", $utf8NoBom)
    $r = Invoke-Feed -FeedArgs @('-OnlyFile', 'inner.txt')
    Assert-True ($r.Code -eq 0) ("внутренний блок: exit=" + $r.Code + " " + $r.Output)
    $state = Get-StateRows
    $innerRow = $state | Where-Object { $_.file -eq 'inner.txt' } | Select-Object -First 1
    Assert-True ($null -ne $innerRow -and $innerRow.status -eq 'скормил') "inner.txt должен получить статус скормил."
    Assert-True ($innerRow.verdict_short -eq 'ACCEPT - verdict with block') ("verdict_short: " + $innerRow.verdict_short)
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'done\inner.txt')) "inner.txt не перенесён в done\."
    $innerVerdict = [System.IO.File]::ReadAllText((Join-Path $tmpRoot 'verdicts\inner.verdict.txt'), $utf8NoBom)
    Assert-True ($innerVerdict -match '(?m)^```python\r?$') "внутренний блок кода должен сохраниться в вердикте."
    Assert-True ($innerVerdict -match 'x = 1') "содержимое внутреннего блока потеряно."
    Assert-True (-not ($innerVerdict -match 'Quote:')) "строка-цитата не должна попасть в вердикт."
    $env:FAKE_OPENCODE_MODE = ''

    # 7ж. Залоченный для записи файл: Move-Item падает, но прогон не
    # обрывается — файл получает ошибка(1) и отдельный лог сбоя, а следующий
    # нормальный файл обрабатывается (P4.001).
    [System.IO.File]::WriteAllText((Join-Path $tmpRoot 'inbox\normal.txt'), "Нормальный файл`n", $utf8NoBom)
    $lockedPath = Join-Path $tmpRoot 'inbox\locked.txt'
    [System.IO.File]::WriteAllText($lockedPath, "Залоченный файл`n", $utf8NoBom)
    $holder2 = [System.IO.File]::Open(
        $lockedPath,
        [System.IO.FileMode]::Open,
        [System.IO.FileAccess]::Read,
        [System.IO.FileShare]::ReadWrite
    )
    try {
        $env:FAKE_OPENCODE_MODE = 'prompt'
        $r = Invoke-Feed
        Assert-True ($r.Code -eq 0) ("залоченный файл: exit=" + $r.Code + " " + $r.Output)
    } finally {
        $holder2.Dispose()
    }
    $state = Get-StateRows
    $lockedRow = $state | Where-Object { $_.file -eq 'locked.txt' } | Select-Object -First 1
    Assert-True ($null -ne $lockedRow -and $lockedRow.status -eq 'ошибка(1)') ("залоченный файл: ожидался ошибка(1), получено " + $(if ($lockedRow) { $lockedRow.status } else { 'нет строки' }))
    $failLogFound = $false
    foreach ($lg in @(Get-ChildItem -LiteralPath (Join-Path $tmpRoot 'logs') -Filter '*.log')) {
        if ([System.IO.File]::ReadAllText($lg.FullName, $utf8NoBom) -match 'Сбой обработки файла') { $failLogFound = $true; break }
    }
    Assert-True $failLogFound "нет лога с 'Сбой обработки файла'."
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'inbox\locked.txt')) "залоченный файл должен остаться в inbox (move не удался)."
    $normalRow = $state | Where-Object { $_.file -eq 'normal.txt' } | Select-Object -First 1
    Assert-True ($null -ne $normalRow -and $normalRow.status -eq 'скормил') "нормальный файл должен обработаться после сбоя залоченного."
    $env:FAKE_OPENCODE_MODE = ''

    # 9а. P4.011: НЕТ_МАРКЕРОВ — успешный код без маркеров
    $env:FAKE_OPENCODE_MODE = 'nomarkers'
    [System.IO.File]::WriteAllText((Join-Path $tmpRoot 'inbox\nomarkers.txt'), "Текст без маркеров`n", $utf8NoBom)
    $r = Invoke-Feed -FeedArgs @('-OnlyFile', 'nomarkers.txt')
    Assert-True ($r.Code -eq 0) ("НЕТ_МАРКЕРОВ: exit=" + $r.Code + " " + $r.Output)
    $state = Get-StateRows
    $nomarkRow = $state | Where-Object { $_.file -eq 'nomarkers.txt' } | Select-Object -First 1
    Assert-True ($null -ne $nomarkRow -and $nomarkRow.status -eq 'НЕТ_МАРКЕРОВ') ("НЕТ_МАРКЕРОВ: статус " + $(if ($nomarkRow) { $nomarkRow.status } else { 'нет строки' }))
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'failed\nomarkers.txt')) "НЕТ_МАРКЕРОВ: файл не перенесён в failed\."
    Assert-True (-not (Test-Path -LiteralPath (Join-Path $tmpRoot 'verdicts\nomarkers.verdict.txt'))) "НЕТ_МАРКЕРОВ: вердикт не должен создаваться."
    Assert-True ($nomarkRow.log -match '^logs\\') "НЕТ_МАРКЕРОВ: в строке нет ссылки на лог."
    $nomarkLog = [System.IO.File]::ReadAllText((Join-Path $tmpRoot $nomarkRow.log), $utf8NoBom)
    Assert-True ($nomarkLog -match 'no markers here') "НЕТ_МАРКЕРОВ: в логе нет вывода вызова."
    $env:FAKE_OPENCODE_MODE = ''

    # 9б. P4.011: ошибка(2) — нет agent-prompt.txt (LLM не вызывается)
    $agentPromptPath = Join-Path $tmpRoot 'agent-prompt.txt'
    $agentPromptBak = Join-Path $tmpRoot 'agent-prompt.saved'
    [System.IO.File]::Copy($agentPromptPath, $agentPromptBak, $true)
    Remove-Item -LiteralPath $agentPromptPath -Force
    try {
        $env:FAKE_OPENCODE_MODE = 'fail'
        [System.IO.File]::WriteAllText((Join-Path $tmpRoot 'inbox\noprompt.txt'), "Файл без agent-prompt`n", $utf8NoBom)
        $r = Invoke-Feed -FeedArgs @('-OnlyFile', 'noprompt.txt')
        Assert-True ($r.Code -eq 0) ("ошибка(2): exit=" + $r.Code + " " + $r.Output)
    } finally {
        if (Test-Path -LiteralPath $agentPromptBak) {
            Move-Item -LiteralPath $agentPromptBak -Destination $agentPromptPath -Force
        }
        $env:FAKE_OPENCODE_MODE = ''
    }
    $state = Get-StateRows
    $nopromptRow = $state | Where-Object { $_.file -eq 'noprompt.txt' } | Select-Object -First 1
    Assert-True ($null -ne $nopromptRow -and $nopromptRow.status -eq 'ошибка(2)') ("ошибка(2): статус " + $(if ($nopromptRow) { $nopromptRow.status } else { 'нет строки' }))
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'failed\noprompt.txt')) "ошибка(2): файл не перенесён в failed\."
    $nopromptLog = [System.IO.File]::ReadAllText((Join-Path $tmpRoot $nopromptRow.log), $utf8NoBom)
    Assert-True ($nopromptLog -match 'Не найден системный промт') "ошибка(2): в логе нет причины."

    # 9в/9г. P4.011 + P4.010: нет CLI (ошибка(127)); функция opencode не
    # подменяет приложение — Resolve-Opencode берёт только Application.
    $oldPath2 = $env:PATH
    $oldLocal = $env:LOCALAPPDATA
    $emptyLocal = Join-Path $tmpRoot 'empty-localappdata'
    New-Item -ItemType Directory -Path $emptyLocal -Force | Out-Null
    try {
        $env:PATH = (Join-Path $env:SystemRoot 'System32') + ';' + $env:SystemRoot
        $env:LOCALAPPDATA = $emptyLocal
        $env:FAKE_OPENCODE_MODE = ''

        [System.IO.File]::WriteAllText((Join-Path $tmpRoot 'inbox\nocli.txt'), "Файл без CLI`n", $utf8NoBom)
        $r = Invoke-Feed -FeedArgs @('-OnlyFile', 'nocli.txt')
        Assert-True ($r.Code -eq 0) ("ошибка(127): exit=" + $r.Code + " " + $r.Output)
        $state = Get-StateRows
        $nocliRow = $state | Where-Object { $_.file -eq 'nocli.txt' } | Select-Object -First 1
        Assert-True ($null -ne $nocliRow -and $nocliRow.status -eq 'ошибка(127)') ("ошибка(127): статус " + $(if ($nocliRow) { $nocliRow.status } else { 'нет строки' }))
        Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'failed\nocli.txt')) "ошибка(127): файл не перенесён в failed\."
        $nocliLog = [System.IO.File]::ReadAllText((Join-Path $tmpRoot $nocliRow.log), $utf8NoBom)
        Assert-True ($nocliLog -match 'Не найден CLI opencode') "ошибка(127): в логе нет причины."

        [System.IO.File]::WriteAllText((Join-Path $tmpRoot 'inbox\func-opencode.txt'), "Файл с функцией opencode`n", $utf8NoBom)
        $cmdText = "function opencode { 'fake-function' }; & '" + $feedPath + "' -Root '" + $tmpRoot + "' -OnlyFile 'func-opencode.txt'"
        $oldEapCmd = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            $out = & $psExe -NoProfile -ExecutionPolicy Bypass -Command $cmdText 2>&1 | Out-String
            $code = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $oldEapCmd
        }
        Assert-True ($code -eq 0) ("функция opencode: exit=" + $code + " " + $out)
        $state = Get-StateRows
        $funcRow = $state | Where-Object { $_.file -eq 'func-opencode.txt' } | Select-Object -First 1
        Assert-True ($null -ne $funcRow -and $funcRow.status -eq 'ошибка(127)') ("функция opencode не отфильтрована (ожидался ошибка(127), получено " + $(if ($funcRow) { $funcRow.status } else { 'нет строки' }) + ").")
        Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'failed\func-opencode.txt')) "функция opencode: файл не перенесён в failed\."
        $funcLog = [System.IO.File]::ReadAllText((Join-Path $tmpRoot $funcRow.log), $utf8NoBom)
        Assert-True ($funcLog -match 'Не найден CLI opencode') "функция opencode: в логе нет причины."
    } finally {
        $env:PATH = $oldPath2
        $env:LOCALAPPDATA = $oldLocal
        $env:FAKE_OPENCODE_MODE = ''
    }

    # 9д. P4.011: коллизия имён — вердикт, промт и файл в done\ получают _2
    $env:FAKE_OPENCODE_MODE = 'prompt'
    $collisionIn = Join-Path $tmpRoot 'inbox\prompted.txt'
    [System.IO.File]::WriteAllText($collisionIn, "Другой текст для коллизии имён`n", $utf8NoBom)
    $collisionHash = (Get-FileHash -LiteralPath $collisionIn -Algorithm SHA256).Hash.ToLowerInvariant()
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'done\prompted.txt')) "коллизия: нет исходного done\prompted.txt."
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'verdicts\prompted.verdict.txt')) "коллизия: нет исходного вердикта."
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'prompts\prompted.google.txt')) "коллизия: нет исходного промта."
    $r = Invoke-Feed -FeedArgs @('-OnlyFile', 'prompted.txt')
    Assert-True ($r.Code -eq 0) ("коллизия _2: exit=" + $r.Code + " " + $r.Output)
    $state = Get-StateRows
    $collisionRow = $state | Where-Object { $_.sha256 -eq $collisionHash } | Select-Object -First 1
    Assert-True ($null -ne $collisionRow -and $collisionRow.status -eq 'скормил') "коллизия _2: строка не скормил."
    Assert-True ($collisionRow.verdict_file -eq 'verdicts\prompted_2.verdict.txt') ("коллизия: verdict_file " + $collisionRow.verdict_file)
    Assert-True ($collisionRow.google_prompt_file -eq 'prompts\prompted_2.google.txt') ("коллизия: google_prompt_file " + $collisionRow.google_prompt_file)
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'verdicts\prompted_2.verdict.txt')) "коллизия: не создан verdicts\prompted_2.verdict.txt."
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'prompts\prompted_2.google.txt')) "коллизия: не создан prompts\prompted_2.google.txt."
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'done\prompted_2.txt')) "коллизия: не создан done\prompted_2.txt."
    Assert-True (Test-Path -LiteralPath (Join-Path $tmpRoot 'done\prompted.txt')) "коллизия: перезаписан исходный done\prompted.txt."
    $env:FAKE_OPENCODE_MODE = ''

    # 9е. P4.011: файл с UTF-8 BOM обрабатывается, хеш считается по байтам с BOM
    $bomEnc = New-Object System.Text.UTF8Encoding -ArgumentList $true
    $bomIn = Join-Path $tmpRoot 'inbox\bom.txt'
    [System.IO.File]::WriteAllText($bomIn, "Текст с UTF-8 BOM`n", $bomEnc)
    $bomHash = (Get-FileHash -LiteralPath $bomIn -Algorithm SHA256).Hash.ToLowerInvariant()
    $bomBytesIn = [System.IO.File]::ReadAllBytes($bomIn)
    Assert-True ($bomBytesIn.Length -ge 3 -and $bomBytesIn[0] -eq 0xEF -and $bomBytesIn[1] -eq 0xBB -and $bomBytesIn[2] -eq 0xBF) "BOM: тестовый файл не начинается с BOM."
    $r = Invoke-Feed -FeedArgs @('-OnlyFile', 'bom.txt')
    Assert-True ($r.Code -eq 0) ("BOM: exit=" + $r.Code + " " + $r.Output)
    $state = Get-StateRows
    $bomRow = $state | Where-Object { $_.sha256 -eq $bomHash } | Select-Object -First 1
    Assert-True ($null -ne $bomRow -and $bomRow.status -eq 'скормил' -and $bomRow.file -eq 'bom.txt') "BOM: файл не обработан по SHA-256 с BOM."
    $bomDone = Join-Path $tmpRoot 'done\bom.txt'
    Assert-True (Test-Path -LiteralPath $bomDone) "BOM: файл не перенесён в done\."
    $bomBytesOut = [System.IO.File]::ReadAllBytes($bomDone)
    Assert-True ($bomBytesOut.Length -ge 3 -and $bomBytesOut[0] -eq 0xEF -and $bomBytesOut[1] -eq 0xBB -and $bomBytesOut[2] -eq 0xBF) "BOM: байты BOM потеряны при переносе."

    # 9ж. P4.011: -OnlyFile для несуществующего имени — exit 0, без изменений
    $stateBeforeMissing = Get-StateRows
    $r = Invoke-Feed -FeedArgs @('-OnlyFile', 'no-such-file.txt')
    Assert-True ($r.Code -eq 0) ("-OnlyFile несуществующего: exit=" + $r.Code + " " + $r.Output)
    $stateAfterMissing = Get-StateRows
    Assert-True ($stateAfterMissing.Count -eq $stateBeforeMissing.Count) "-OnlyFile несуществующего изменил state.tsv."
    Assert-True ($null -eq ($stateAfterMissing | Where-Object { $_.file -eq 'no-such-file.txt' })) "-OnlyFile несуществующего добавил строку."
    Assert-True (-not (Test-Path -LiteralPath (Join-Path $tmpRoot 'failed\no-such-file.txt'))) "-OnlyFile несуществующего создал файл в failed\."

    # 10. P4.015: ротация logs\ по -LogMaxFiles — старые *.log сверх лимита
    $logsDir = Join-Path $tmpRoot 'logs'
    Get-ChildItem -LiteralPath $logsDir -File -ErrorAction SilentlyContinue | Remove-Item -Force
    $oldLog1 = Join-Path $logsDir '2000-01-01_00-00-00__old1.log'
    $oldLog2 = Join-Path $logsDir '2000-01-02_00-00-00__old2.log'
    [System.IO.File]::WriteAllText($oldLog1, "old 1`n", $utf8NoBom)
    [System.IO.File]::WriteAllText($oldLog2, "old 2`n", $utf8NoBom)
    (Get-Item -LiteralPath $oldLog1).LastWriteTimeUtc = [datetime]'2000-01-01 00:00:00'
    (Get-Item -LiteralPath $oldLog2).LastWriteTimeUtc = [datetime]'2000-01-02 00:00:00'
    $env:FAKE_OPENCODE_MODE = ''
    [System.IO.File]::WriteAllText((Join-Path $tmpRoot 'inbox\rot.txt'), "Текст для ротации логов`n", $utf8NoBom)
    $r = Invoke-Feed -FeedArgs @('-OnlyFile', 'rot.txt', '-LogMaxFiles', '2')
    Assert-True ($r.Code -eq 0) ("ротация logs: exit=" + $r.Code + " " + $r.Output)
    $logsAfter = @(Get-ChildItem -LiteralPath $logsDir -File -Filter '*.log')
    Assert-True ($logsAfter.Count -eq 2) ("ротация logs: ожидалось 2 файла, осталось " + $logsAfter.Count)
    Assert-True (-not (Test-Path -LiteralPath $oldLog1)) "ротация logs: самый старый old1 не удалён."
    Assert-True (Test-Path -LiteralPath $oldLog2) "ротация logs: old2 удалён раньше времени."
    $rotLog = $logsAfter | Where-Object { $_.Name -match '__rot\.log$' } | Select-Object -First 1
    Assert-True ($null -ne $rotLog) "ротация logs: лог rot.txt не найден среди оставшихся."
    $state = Get-StateRows
    $rotRow = $state | Where-Object { $_.file -eq 'rot.txt' } | Select-Object -First 1
    Assert-True ($null -ne $rotRow -and $rotRow.status -eq 'скормил' -and $rotRow.log -eq ('logs\' + $rotLog.Name)) ("ротация logs: строка rot.txt не ссылается на оставшийся лог: " + $(if ($rotRow) { $rotRow.log } else { 'нет строки' }))

    # 10б. P4.004: внешняя обёртка снимается, только если она одна на весь
    # ответ; ответ из двух отдельных блоков кода (```text ... ``` и
    # ```json ... ```) не должен терять заборы, а одиночная обёртка — сниматься.
    $astAll = [System.Management.Automation.Language.Parser]::ParseFile($feedPath, [ref]$tokens, [ref]$parseErrors)
    $fnAst = $astAll.Find({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Remove-FenceLines' }, $true) | Select-Object -First 1
    Assert-True ($null -ne $fnAst) "Remove-FenceLines не найдена в feed.ps1."
    Invoke-Expression $fnAst.Extent.Text
    $twoBlocks = @('```text', 'первый блок', '```', 'середина', '```json', '{"ok": true}', '```') -join "`n"
    $resTwo = Remove-FenceLines $twoBlocks
    Assert-True ($resTwo -match '(?m)^```text\r?$' -and $resTwo -match '(?m)^```json\r?$' -and $resTwo -match '(?m)^```\r?$') ("Remove-FenceLines срезала заборы у двух отдельных блоков: " + $resTwo)
    Assert-True ($resTwo.Trim() -eq $twoBlocks.Trim()) "Remove-FenceLines изменила текст из двух отдельных блоков."
    $oneWrap = @('```text', '===VERDICT===', 'ACCEPT', '```') -join "`n"
    $resOne = Remove-FenceLines $oneWrap
    Assert-True ($resOne -notmatch '```' -and $resOne -match '===VERDICT===' -and $resOne -match 'ACCEPT') ("Remove-FenceLines не сняла одиночную внешнюю обёртку: " + $resOne)

    # 11. Временные файлы state.tsv.<PID>.tmp и .bak не остаются
    $tmpStateFiles = @(Get-ChildItem -LiteralPath $tmpRoot -File | Where-Object { $_.Name -match '^state\.tsv\.\d+\.(tmp|bak)$' })
    Assert-True ($tmpStateFiles.Count -eq 0) ("остались временные файлы state: " + ($tmpStateFiles.Name -join ', '))

    Write-Output "OK: test-feed.ps1 прошёл все проверки."
} finally {
    if ($null -ne $script:lockStream) {
        $script:lockStream.Dispose()
    }
    $env:PATH = $oldPath
    if ($null -eq $oldMode) {
        Remove-Item Env:FAKE_OPENCODE_MODE -ErrorAction SilentlyContinue
    } else {
        $env:FAKE_OPENCODE_MODE = $oldMode
    }
    if (Test-Path -LiteralPath $tmpRoot) {
        Remove-Item -LiteralPath $tmpRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}
