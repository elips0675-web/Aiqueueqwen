[CmdletBinding()]
param(
    [string]$Root = 'D:\ai-queue',
    [switch]$SyncOnly,
    [string]$OnlyFile = '',
    [string]$Agent = 'queue-readonly',
    [string]$Model = 'opencode/deepseek-v4.1-flash-free',
    [int]$LockWaitSeconds = 30,
    [int]$StateMaxRows = 500,
    [int]$LogMaxFiles = 200
)

$ErrorActionPreference = 'Stop'
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
try { [Console]::OutputEncoding = $utf8NoBom } catch { }
$OutputEncoding = $utf8NoBom

# Windows PowerShell 5.1 не грузит модули PowerShell 7: при запуске скрипта из
# окружения pwsh (или из процесса, унаследовавшего его env) в PSModulePath
# оказываются ...\Documents\PowerShell\Modules, ...\Program Files\PowerShell\Modules
# и пакетная папка windowsapps — и Microsoft.PowerShell.Utility не находится:
# Get-FileHash, Get-Date, Import-Csv падают с CommandNotFoundException.
# Оставляем в пути только каталоги Windows PowerShell (без cmdlets в самом
# фиксе: в сломанном окружении они ещё не загрузятся).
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

$Columns = @('sha256', 'status', 'updated_at', 'file', 'verdict_short', 'verdict_file', 'google_prompt_file', 'log')
$Dirs = @('inbox', 'done', 'failed', 'verdicts', 'prompts', 'logs')

function Write-Utf8File {
    param([string]$Path, [string]$Text)
    [System.IO.File]::WriteAllText($Path, $Text, $utf8NoBom)
}

function ConvertTo-Cell {
    param([AllowNull()][string]$Value)
    if ($null -eq $Value) { return '' }
    return (($Value -replace "[\t\r\n]+", ' ').Trim())
}

function Get-Timestamp {
    return (Get-Date).ToString('yyyy-MM-ddTHH:mm:ss')
}

function Get-Sha256 {
    param([string]$Path)
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
}

function Enter-QueueLock {
    param([string]$LockPath, [int]$WaitSeconds)
    $deadline = (Get-Date).AddSeconds([Math]::Max(0, $WaitSeconds))
    while ($true) {
        try {
            return [System.IO.File]::Open(
                $LockPath,
                [System.IO.FileMode]::OpenOrCreate,
                [System.IO.FileAccess]::ReadWrite,
                [System.IO.FileShare]::None
            )
        } catch [System.IO.IOException] {
            if ((Get-Date) -ge $deadline) { return $null }
            Start-Sleep -Milliseconds 250
        }
    }
}

function Read-State {
    param([string]$Path)
    $list = New-Object System.Collections.ArrayList
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) { return ,$list }
    $lines = [System.IO.File]::ReadAllLines($Path, [System.Text.Encoding]::UTF8)
    $header = ($Columns -join "`t")
    foreach ($line in $lines) {
        if ([string]::IsNullOrWhiteSpace($line)) { continue }
        if ($line -eq $header) { continue }
        $parts = $line -split "`t"
        $vals = @()
        for ($i = 0; $i -lt 8; $i++) {
            if ($i -lt $parts.Count) { $vals += [string]$parts[$i] } else { $vals += '' }
        }
        if ($parts.Count -gt 8) { $vals[7] = (($parts[7..($parts.Count - 1)]) -join ' ') }
        $obj = [pscustomobject]@{
            sha256             = $vals[0]
            status             = $vals[1]
            updated_at         = $vals[2]
            file               = $vals[3]
            verdict_short      = $vals[4]
            verdict_file       = $vals[5]
            google_prompt_file = $vals[6]
            log                = $vals[7]
        }
        [void]$list.Add($obj)
    }
    return ,$list
}

function Write-State {
    param([string]$Path, $Rows)
    # Ротация (P3.011): при превышении StateMaxRows старые строки (шапка
    # списка — порядок записи хронологический) уходят в state-archive.tsv.
    # История не теряется, state.tsv остаётся небольшим; дедупликация по
    # SHA-256 смотрит и в архив (см. $archiveRows). Если архив записать
    # не удалось, строки остаются в state.tsv — без потерь.
    if ($StateMaxRows -gt 0 -and $Rows.Count -gt $StateMaxRows) {
        $dropCount = $Rows.Count - $StateMaxRows
        $archivePath = [System.IO.Path]::Combine(
            [System.IO.Path]::GetDirectoryName($Path), 'state-archive.tsv')
        $archLines = New-Object System.Collections.Generic.List[string]
        if (-not (Test-Path -LiteralPath $archivePath -PathType Leaf)) {
            $archLines.Add(($Columns -join "`t"))
        }
        for ($i = 0; $i -lt $dropCount; $i++) {
            $r = $Rows[$i]
            $cells = @(
                $r.sha256, $r.status, $r.updated_at, $r.file,
                $r.verdict_short, $r.verdict_file, $r.google_prompt_file, $r.log
            ) | ForEach-Object { ConvertTo-Cell $_ }
            $archLines.Add(($cells -join "`t"))
        }
        $archived = $false
        try {
            [System.IO.File]::AppendAllLines($archivePath, $archLines, $utf8NoBom)
            $archived = $true
        } catch {
            $archived = $false
        }
        if ($archived) {
            for ($i = 0; $i -lt $dropCount; $i++) { $Rows.RemoveAt(0) }
        }
    }
    $lines = New-Object System.Collections.Generic.List[string]
    $lines.Add(($Columns -join "`t"))
    foreach ($r in $Rows) {
        $cells = @(
            $r.sha256, $r.status, $r.updated_at, $r.file,
            $r.verdict_short, $r.verdict_file, $r.google_prompt_file, $r.log
        ) | ForEach-Object { ConvertTo-Cell $_ }
        $lines.Add(($cells -join "`t"))
    }
    $tmp = "$Path.$PID.tmp"
    $backup = "$Path.$PID.bak"
    try {
        if (Test-Path -LiteralPath $backup) {
            Remove-Item -LiteralPath $backup -Force -ErrorAction SilentlyContinue
        }
        [System.IO.File]::WriteAllLines($tmp, $lines.ToArray(), $utf8NoBom)
        # P4.009: [System.IO.File]::Replace вместо Move-Item -Force — атомарная
        # замена существующего файла; при первом создании (файла ещё нет) —
        # fallback на Move-Item. Резервная копия $backup нужна, потому что
        # Windows PowerShell 5.1 не передаёт $null в строковый аргумент Replace;
        # после успешной замены она удаляется. ui.py может держать state.tsv
        # открытым на чтение без FILE_SHARE_DELETE: повторяем до 10 попыток
        # по 150 мс при sharing violation.
        $attempt = 0
        while ($true) {
            $attempt++
            try {
                if ([System.IO.File]::Exists($Path)) {
                    [System.IO.File]::Replace($tmp, $Path, $backup)
                } else {
                    Move-Item -LiteralPath $tmp -Destination $Path -Force
                }
                break
            } catch {
                if ($attempt -ge 10) { throw }
                Start-Sleep -Milliseconds 150
            }
        }
    } finally {
        if (Test-Path -LiteralPath $tmp) {
            Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
        }
        if (Test-Path -LiteralPath $backup) {
            Remove-Item -LiteralPath $backup -Force -ErrorAction SilentlyContinue
        }
    }
}

function New-StateRow {
    param([string]$Sha256, [string]$FileName)
    return [pscustomobject]@{
        sha256             = $Sha256
        status             = 'не скормил'
        updated_at         = (Get-Timestamp)
        file               = $FileName
        verdict_short      = ''
        verdict_file       = ''
        google_prompt_file = ''
        log                = ''
    }
}

function Move-ToDir {
    param([string]$Source, [string]$Dir)
    $base = [System.IO.Path]::GetFileNameWithoutExtension($Source)
    $ext = [System.IO.Path]::GetExtension($Source)
    $dest = Join-Path $Dir ($base + $ext)
    $i = 2
    while (Test-Path -LiteralPath $dest) {
        $dest = Join-Path $Dir ("{0}_{1}{2}" -f $base, $i, $ext)
        $i++
    }
    Move-Item -LiteralPath $Source -Destination $dest
    return $dest
}

function Get-UniqueFilePath {
    param([string]$Dir, [string]$BaseName, [string]$SuffixAndExt)
    $candidate = Join-Path $Dir ($BaseName + $SuffixAndExt)
    $i = 2
    while (Test-Path -LiteralPath $candidate) {
        $candidate = Join-Path $Dir ("{0}_{1}{2}" -f $BaseName, $i, $SuffixAndExt)
        $i++
    }
    return $candidate
}

function Get-RelativeToRoot {
    param([string]$RootAbs, [string]$FullPath)
    $prefix = $RootAbs.TrimEnd('\') + '\'
    if ($FullPath.StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase)) {
        return $FullPath.Substring($prefix.Length)
    }
    return $FullPath
}

function Remove-FenceLines {
    param([string]$Text)
    # P4.004: снимаем только внешнюю обёртку — первая и последняя непустые
    # строки должны быть заборами ```...```. Внутренние блоки кода внутри
    # текста сохраняются (старая версия удаляла все строки-заборы подряд).
    $lines = @($Text -split "`r?`n")
    $first = -1
    $last = -1
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($lines[$i].Trim() -eq '') { continue }
        if ($first -lt 0) { $first = $i }
        $last = $i
    }
    if ($first -lt 0 -or $first -eq $last) { return ($Text.Trim()) }
    $openFence = $lines[$first] -match '^\s*```[A-Za-z0-9_+.-]*\s*$'
    $closeFence = $lines[$last] -match '^\s*```\s*$'
    if (-not ($openFence -and $closeFence)) { return ($Text.Trim()) }
    # P4.004: снимаем обёртку, только если она одна на весь ответ: если
    # открывающий забор закрывается раньше последней строки (например, ответ
    # начинается блоком ```text и заканчивается другим блоком ```json), первая
    # и последняя строки принадлежат разным блокам — не срезаем их.
    $depth = 1
    $singleWrap = $true
    for ($i = $first + 1; $i -lt $last; $i++) {
        $ln = $lines[$i]
        if ($ln -match '^\s*```\s*$') {
            $depth--
            if ($depth -le 0) { $singleWrap = $false; break }
        } elseif ($ln -match '^\s*```[A-Za-z0-9_+.-]*\s*$') {
            $depth++
        }
    }
    if (-not $singleWrap -or $depth -ne 1) { return ($Text.Trim()) }
    $kept = New-Object System.Collections.Generic.List[string]
    for ($i = 0; $i -lt $lines.Count; $i++) {
        if ($i -eq $first -or $i -eq $last) { continue }
        $kept.Add($lines[$i])
    }
    return (($kept -join "`n").Trim())
}

function Test-StableFile {
    # P4.002: пустой или меняющийся за 150 мс файл (размер/время записи)
    # пропускаем: архив 0-байт игнорирует, а очередь зовёт LLM впустую.
    param([System.IO.FileInfo]$File)
    try {
        $File.Refresh()
        if ($File.Length -eq 0) { return $false }
        $len = $File.Length
        $ticks = $File.LastWriteTimeUtc.Ticks
        Start-Sleep -Milliseconds 150
        $File.Refresh()
        if ($File.Length -eq 0) { return $false }
        return ($File.Length -eq $len -and $File.LastWriteTimeUtc.Ticks -eq $ticks)
    } catch {
        return $false
    }
}

function Remove-OldLogs {
    # P4.015: после записи нового лога удаляем самые старые *.log сверх
    # лимита. MaxFiles <= 0 отключает ротацию. Ошибки удаления не валят прогон.
    param([string]$Dir, [int]$MaxFiles)
    if ($MaxFiles -le 0) { return }
    if (-not (Test-Path -LiteralPath $Dir -PathType Container)) { return }
    $files = @(Get-ChildItem -LiteralPath $Dir -File -Filter '*.log' -ErrorAction SilentlyContinue |
        Sort-Object @{ Expression = { $_.LastWriteTimeUtc } }, @{ Expression = { $_.Name } })
    $excess = $files.Count - $MaxFiles
    for ($i = 0; $i -lt $excess; $i++) {
        try {
            Remove-Item -LiteralPath $files[$i].FullName -Force -ErrorAction Stop
        } catch { }
    }
}

function Resolve-Opencode {
    # P4.010: только исполняемый файл (.exe/.cmd/...), не функция/алиас:
    # у FunctionInfo/AliasInfo свойство Source пустое и команда не запустится.
    $c = Get-Command -Name 'opencode' -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($c) { return $c.Source }
    $candidate = Join-Path $env:LOCALAPPDATA 'Programs\ai.opencode.desktop\opencode-cli.exe'
    if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
    return $null
}

# --- Подготовка каталогов и state.tsv ---

if (-not (Test-Path -LiteralPath $Root -PathType Container)) {
    New-Item -ItemType Directory -Path $Root -Force | Out-Null
}
$rootFull = (Resolve-Path -LiteralPath $Root).Path
$lockPath = Join-Path $rootFull 'feed.lock'
$lockStream = Enter-QueueLock -LockPath $lockPath -WaitSeconds $LockWaitSeconds
if ($null -eq $lockStream) {
    [Console]::Error.WriteLine("Очередь занята другим процессом feed.ps1 ($lockPath).")
    exit 75
}

try {
foreach ($name in $Dirs) {
    $dirPath = Join-Path $rootFull $name
    if (-not (Test-Path -LiteralPath $dirPath -PathType Container)) {
        New-Item -ItemType Directory -Path $dirPath -Force | Out-Null
    }
}

$inboxDir = Join-Path $rootFull 'inbox'
$doneDir = Join-Path $rootFull 'done'
$failedDir = Join-Path $rootFull 'failed'
$verdictsDir = Join-Path $rootFull 'verdicts'
$promptsDir = Join-Path $rootFull 'prompts'
$logsDir = Join-Path $rootFull 'logs'
$statePath = Join-Path $rootFull 'state.tsv'
$archivePath = Join-Path $rootFull 'state-archive.tsv'
$promptPath = Join-Path $rootFull 'agent-prompt.txt'

$rows = Read-State $statePath
# Вытесненные ротацией строки: участвуют только в дедупликации по SHA-256,
# в state.tsv не возвращаются.
$archiveRows = Read-State $archivePath
if (-not (Test-Path -LiteralPath $statePath -PathType Leaf) -or (Get-Item -LiteralPath $statePath).Length -eq 0) {
    Write-State $statePath $rows
}

$inboxFiles = @(Get-ChildItem -LiteralPath $inboxDir -File -Filter '*.txt' -ErrorAction SilentlyContinue | Sort-Object Name)
if ($OnlyFile -ne '') {
    $onlyName = [System.IO.Path]::GetFileName($OnlyFile)
    $inboxFiles = @($inboxFiles | Where-Object { $_.Name -eq $onlyName })
}

if ($SyncOnly) {
    foreach ($f in $inboxFiles) {
        if (-not (Test-StableFile $f)) { continue }
        $sha = Get-Sha256 $f.FullName
        $doneRow = $rows | Where-Object { $_.sha256 -eq $sha -and $_.status -eq 'скормил' } | Select-Object -First 1
        if (-not $doneRow) {
            $doneRow = $archiveRows | Where-Object { $_.sha256 -eq $sha -and $_.status -eq 'скормил' } | Select-Object -First 1
        }
        if ($doneRow) {
            $dupRow = New-StateRow $sha $f.Name
            $dupRow.status = 'скормил'
            $dupRow.updated_at = Get-Timestamp
            $dupRow.verdict_short = $doneRow.verdict_short
            $dupRow.verdict_file = $doneRow.verdict_file
            $dupRow.google_prompt_file = $doneRow.google_prompt_file
            $dupRow.log = $doneRow.log
            [void]$rows.Add($dupRow)
            Write-State $statePath $rows
            [void](Move-ToDir $f.FullName $doneDir)
            continue
        }
        $known = $rows | Where-Object { $_.sha256 -eq $sha } | Select-Object -First 1
        if (-not $known) {
            $row = New-StateRow $sha $f.Name
            [void]$rows.Add($row)
        } else {
            $known.file = $f.Name
            $known.updated_at = Get-Timestamp
        }
    }
    Write-State $statePath $rows
    return
}

$promptText = $null
if (Test-Path -LiteralPath $promptPath -PathType Leaf) {
    $promptText = [System.IO.File]::ReadAllText($promptPath, [System.Text.Encoding]::UTF8)
}

# P4.001: обработка одного файла вынесена в функцию, чтобы сбой (залочка,
# битые метаданные, отказ файловой системы) не обрывал прогон остальных
# файлов inbox\: catch в главном цикле пишет лог и статус ошибка(1),
# пытается увести файл в failed\ и петля продолжает работу.
function Invoke-InboxFile {
    param([System.IO.FileInfo]$f)

    $sha = Get-Sha256 $f.FullName

    # Дедупликация: уже успешно разобранный файл переносим в done\ и
    # добавляем строку-ссылку на существующие вердикт/промт/лог (без нового вызова).
    $doneRow = $rows | Where-Object { $_.sha256 -eq $sha -and $_.status -eq 'скормил' } | Select-Object -First 1
    if (-not $doneRow) {
        $doneRow = $archiveRows | Where-Object { $_.sha256 -eq $sha -and $_.status -eq 'скормил' } | Select-Object -First 1
    }
    if ($doneRow) {
        $dupRow = New-StateRow $sha $f.Name
        $dupRow.status = 'скормил'
        $dupRow.updated_at = Get-Timestamp
        $dupRow.verdict_short = $doneRow.verdict_short
        $dupRow.verdict_file = $doneRow.verdict_file
        $dupRow.google_prompt_file = $doneRow.google_prompt_file
        $dupRow.log = $doneRow.log
        [void]$rows.Add($dupRow)
        # P4.009: состояние фиксируется до переноса файла в done\.
        Write-State $statePath $rows
        [void](Move-ToDir $f.FullName $doneDir)
        return
    }

    $row = $rows | Where-Object { $_.sha256 -eq $sha } | Select-Object -First 1
    if (-not $row) {
        $row = New-StateRow $sha $f.Name
        [void]$rows.Add($row)
    } else {
        $row.file = $f.Name
        $row.updated_at = Get-Timestamp
    }
    Write-State $statePath $rows

    $base = [System.IO.Path]::GetFileNameWithoutExtension($f.Name)
    $stamp = Get-Date -Format 'yyyy-MM-dd_HH-mm-ss'
    $logPath = Get-UniqueFilePath $logsDir ($stamp + '__' + $base) '.log'

    if ($null -eq $promptText) {
        $raw = "Не найден системный промт: $promptPath"
        Write-Utf8File $logPath ("file: $($f.Name)`r`nstarted: $(Get-Timestamp)`r`n--- error ---`r`n$raw`r`n")
        Remove-OldLogs -Dir $logsDir -MaxFiles $LogMaxFiles
        $row.status = 'ошибка(2)'
        $row.updated_at = Get-Timestamp
        $row.verdict_short = ''
        $row.verdict_file = ''
        $row.google_prompt_file = ''
        $row.log = Get-RelativeToRoot $rootFull $logPath
        Write-State $statePath $rows
        [void](Move-ToDir $f.FullName $failedDir)
        return
    }

    $exe = Resolve-Opencode
    if (-not $exe) {
        $raw = "Не найден CLI opencode (ни в PATH, ни в $env:LOCALAPPDATA\Programs\ai.opencode.desktop\opencode-cli.exe)"
        Write-Utf8File $logPath ("file: $($f.Name)`r`nstarted: $(Get-Timestamp)`r`n--- error ---`r`n$raw`r`n")
        Remove-OldLogs -Dir $logsDir -MaxFiles $LogMaxFiles
        $row.status = 'ошибка(127)'
        $row.updated_at = Get-Timestamp
        $row.verdict_short = ''
        $row.verdict_file = ''
        $row.google_prompt_file = ''
        $row.log = Get-RelativeToRoot $rootFull $logPath
        Write-State $statePath $rows
        [void](Move-ToDir $f.FullName $failedDir)
        return
    }

    $fileHeader = $promptText.TrimEnd() + "`n`n=== ВХОДНОЙ ФАЙЛ: " + $f.Name + " ==="

    # --auto не передаём: агент queue-readonly из D:\ai-queue\opencode.jsonc
    # запрещает edit/shell/write, поэтому подтверждения не требуются.
    # Вход всегда через --file: по `run --help` файл прикрепляется к сообщению,
    # agent-prompt.txt остаётся текстом сообщения (маркеры сохраняются).
    # Это снимает лимит командной строки Windows и риск cmd-метасимволов
    # недоверенного текста, если opencode резолвится в .cmd-шим (PS 5.1).
    $runArgs = @('run', '--agent', $Agent, '--model', $Model, '--file', $f.FullName, $fileHeader)
    $inputMode = 'file'

    $started = Get-Timestamp
    $oldEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    Push-Location -LiteralPath $rootFull
    try {
        $rawLines = & $exe @runArgs 2>&1 | ForEach-Object {
            if ($_ -is [System.Management.Automation.ErrorRecord]) { $_.ToString() } else { [string]$_ }
        }
        $code = $LASTEXITCODE
        $raw = ($rawLines -join "`r`n")
    } catch {
        $raw = 'Ошибка запуска opencode: ' + $_.Exception.Message
        $code = 1
    } finally {
        Pop-Location
        $ErrorActionPreference = $oldEap
    }

    Write-Utf8File $logPath ("file: $($f.Name)`r`nstarted: $started`r`nagent: $Agent`r`nmodel: $Model`r`ninput_mode: $inputMode`r`nexit_code: $code`r`n--- output ---`r`n$raw`r`n")
    Remove-OldLogs -Dir $logsDir -MaxFiles $LogMaxFiles

    $row.log = Get-RelativeToRoot $rootFull $logPath
    $row.updated_at = Get-Timestamp
    $row.verdict_short = ''
    $row.verdict_file = ''
    $row.google_prompt_file = ''

    if ($code -ne 0) {
        $row.status = "ошибка($code)"
        Write-State $statePath $rows
        [void](Move-ToDir $f.FullName $failedDir)
        return
    }

    $clean = Remove-FenceLines $raw
    $pattern = '(?ms)^===VERDICT===[ \t]*\r?$\r?\n(.*?)^===GOOGLE_PROMPT===[ \t]*\r?$\r?\n(.*?)^===END===[ \t]*\r?$'
    $match = [regex]::Match($clean, $pattern)
    if (-not $match.Success) {
        $row.status = 'НЕТ_МАРКЕРОВ'
        Write-State $statePath $rows
        [void](Move-ToDir $f.FullName $failedDir)
        return
    }

    $verdictBlock = $match.Groups[1].Value.Trim()
    $googleBlock = $match.Groups[2].Value.Trim()

    $shortLine = $verdictBlock -split "`r?`n" | Where-Object { $_.Trim() -ne '' } | Select-Object -First 1
    if ($null -eq $shortLine) { $shortLine = '' }
    $row.verdict_short = ConvertTo-Cell $shortLine

    $verdictPath = Get-UniqueFilePath $verdictsDir $base '.verdict.txt'
    $verdictText = $verdictBlock + "`r`n"
    Write-Utf8File $verdictPath $verdictText
    $row.verdict_file = Get-RelativeToRoot $rootFull $verdictPath

    if ($googleBlock -ne '' -and $googleBlock -ne '-' -and $googleBlock -ne '->') {
        $promptOut = Get-UniqueFilePath $promptsDir $base '.google.txt'
        $promptOutText = $googleBlock + "`r`n"
        Write-Utf8File $promptOut $promptOutText
        $row.google_prompt_file = Get-RelativeToRoot $rootFull $promptOut
    } else {
        $row.google_prompt_file = ''
    }

    $row.status = 'скормил'
    $row.updated_at = Get-Timestamp
    # P4.009: сначала фиксируем успех в state.tsv, затем переносим вход в done\.
    Write-State $statePath $rows
    [void](Move-ToDir $f.FullName $doneDir)
}

foreach ($f in $inboxFiles) {
    # P4.001: сбой одного файла не обрывает прогон остальных inbox\.
    try {
        if (-not (Test-StableFile $f)) { continue }
        Invoke-InboxFile $f
    } catch {
        $failMsg = 'Сбой обработки файла: ' + $_.Exception.Message
        try {
            $failBase = [System.IO.Path]::GetFileNameWithoutExtension($f.Name)
            $failStamp = Get-Date -Format 'yyyy-MM-dd_HH-mm-ss'
            $failLog = Get-UniqueFilePath $logsDir ($failStamp + '__' + $failBase) '.log'
            Write-Utf8File $failLog ("file: $($f.Name)`r`nstarted: $(Get-Timestamp)`r`n--- error ---`r`n$failMsg`r`n")
            Remove-OldLogs -Dir $logsDir -MaxFiles $LogMaxFiles
            $failSha = $null
            try { $failSha = Get-Sha256 $f.FullName } catch { $failSha = $null }
            $failRow = $null
            if ($null -ne $failSha) {
                $failRow = $rows | Where-Object { $_.sha256 -eq $failSha } | Select-Object -First 1
            }
            if ($null -eq $failRow) {
                $failRow = New-StateRow $failSha $f.Name
                [void]$rows.Add($failRow)
            } else {
                $failRow.file = $f.Name
            }
            $failRow.status = 'ошибка(1)'
            $failRow.updated_at = Get-Timestamp
            $failRow.verdict_short = ''
            $failRow.verdict_file = ''
            $failRow.google_prompt_file = ''
            $failRow.log = Get-RelativeToRoot $rootFull $failLog
            try {
                [void](Move-ToDir $f.FullName $failedDir)
            } catch { }
            Write-State $statePath $rows
        } catch {
            # Последний рубеж: и ошибка записи состояния не должна ронять прогон.
            [Console]::Error.WriteLine("Сбой обработки $($f.Name): " + $_.Exception.Message)
        }
        continue
    }
}
} finally {
    if ($null -ne $lockStream) {
        $lockStream.Dispose()
    }
}
