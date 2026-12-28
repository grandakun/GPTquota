param([switch]$StartAtLogin, [switch]$PanelOnly, [switch]$Uninstall)
$ErrorActionPreference = 'Stop'
$homeDir = Join-Path $env:LOCALAPPDATA 'CodexUsageGuard'
$root = Join-Path $homeDir 'market'
$plugin = Join-Path $root 'plugins\usage-guard'
$market = '.agents\plugins\marketplace.json'
$startup = Join-Path ([Environment]::GetFolderPath('Startup')) 'Codex Usage Guard.lnk'
function Find-CodexCli {
    # Explorer does not inherit the desktop app's private PATH.
    if (Get-Command Get-AppxPackage -ErrorAction SilentlyContinue) {
        foreach ($pkg in (Get-AppxPackage -Name 'OpenAI.Codex' -ErrorAction SilentlyContinue)) {
            if (!$pkg.InstallLocation) { continue }
            $file = Join-Path $pkg.InstallLocation 'app\resources\codex.exe'
            if (Test-Path -LiteralPath $file -PathType Leaf) { return $file }
        }
    }
    foreach ($exe in (Get-Command codex.exe -All -CommandType Application -ErrorAction SilentlyContinue)) {
        if (Test-Path -LiteralPath $exe.Source -PathType Leaf) { return $exe.Source }
    }
    # The npm shim is a batch file. Pass the native executable to pythonw.
    $arch = if ($env:PROCESSOR_ARCHITECTURE -eq 'ARM64') { 'arm64' } else { 'x64' }
    $target = if ($arch -eq 'arm64') { 'aarch64' } else { 'x86_64' }
    foreach ($shim in (Get-Command codex.cmd -All -CommandType Application -ErrorAction SilentlyContinue)) {
        $base = Join-Path (Split-Path -Parent $shim.Source) 'node_modules\@openai\codex'
        foreach ($dir in @((Join-Path $base "node_modules\@openai\codex-win32-$arch"), $base)) {
            $file = Join-Path $dir "vendor\$target-pc-windows-msvc\bin\codex.exe"
            if (Test-Path -LiteralPath $file -PathType Leaf) { return $file }
        }
    }
}
$codex = Find-CodexCli
if (!$codex) { throw 'Codex CLI not found. Checked OpenAI.Codex, PATH and the npm installation.' }
Write-Output "Using Codex CLI: $codex"
if ($StartAtLogin -and $PanelOnly) {throw 'Choose either StartAtLogin or PanelOnly.'}
if (Test-Path -LiteralPath $root) {
    $previous = Get-Content -Encoding UTF8 -Raw -LiteralPath (Join-Path $root $market) | ConvertFrom-Json
    if ($previous.name -ne 'local-usage-guard') { throw 'Unexpected marketplace directory.' }
    $null = New-Item -ItemType File -Path (Join-Path $homeDir 'stop') -Force
    $lock = Join-Path $homeDir 'watch.lock'
    if (Test-Path -LiteralPath $lock) {
        for ($i=0; $i -lt 45; $i++) {
            try {
                $stream = [IO.File]::Open($lock,'Open','ReadWrite','None')
                $stream.Dispose()
                break
            } catch [IO.IOException] { Start-Sleep -Seconds 1 }
        }
        if ($i -eq 45) { throw 'Monitor is still busy. Retry in a minute.' }
    }
}
if ($Uninstall) {
    if (Test-Path -LiteralPath $startup) { Remove-Item -LiteralPath $startup }
    & $codex plugin remove 'usage-guard@local-usage-guard'
    if ($LASTEXITCODE) { throw 'Could not uninstall plugin.' }
    & $codex plugin marketplace remove 'local-usage-guard'
    if ($LASTEXITCODE) { throw 'Could not remove marketplace.' }
    Write-Output "Unregistered. Local files and alert history retained in $homeDir"
    exit 0
}
$python = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
& $python -I -B -c 'import sqlite3, sys; sys.exit(sys.version_info < (3, 11))'
if ($LASTEXITCODE) { throw 'Python 3.11+ with SQLite is required.' }
$pythonw = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
if (!$PanelOnly -and !(Test-Path -LiteralPath $pythonw)) {throw 'pythonw.exe not found.'}
$null = New-Item -ItemType Directory -Force -Path (Split-Path -Parent (Join-Path $root $market))
$null = New-Item -ItemType Directory -Force -Path (Join-Path $plugin '.codex-plugin')
Copy-Item -LiteralPath (Join-Path $PSScriptRoot $market) -Destination (Join-Path $root $market) -Force
foreach ($file in @('.codex-plugin\plugin.json','guard.py','monitor.py','weekly.py','panel.html','server.py')) {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot "plugins\usage-guard\$file") -Destination (Join-Path $plugin $file) -Force
}
$config = Get-Content -Raw -Encoding UTF8 -LiteralPath (Join-Path $PSScriptRoot 'plugins\usage-guard\.mcp.json') | ConvertFrom-Json
$server = $config.mcpServers.'usage-guard'
$server.command = $python
$server.args = @('-I','-B','-X','utf8',(Join-Path $plugin 'server.py'))
$server | Add-Member -NotePropertyName env -NotePropertyValue @{GUARD_CODEX=$codex}
[IO.File]::WriteAllText((Join-Path $plugin '.mcp.json'), ($config | ConvertTo-Json -Depth 8), [Text.UTF8Encoding]::new($false))
& $codex plugin marketplace add $root --json
if ($LASTEXITCODE) { throw 'Could not register local marketplace.' }
& $codex plugin add 'usage-guard@local-usage-guard' --json
if ($LASTEXITCODE) { throw 'Could not install plugin.' }
if ($PanelOnly) {
    if (Test-Path -LiteralPath $startup) { Remove-Item -LiteralPath $startup }
} else {
    $arguments = '-I -B -X utf8 "' + (Join-Path $plugin 'monitor.py') + '" "' + $codex + '"'
    if ($StartAtLogin -or (Test-Path -LiteralPath $startup)) {
        $link = (New-Object -ComObject WScript.Shell).CreateShortcut($startup)
        $link.TargetPath = $pythonw
        $link.Arguments = $arguments
        $link.WorkingDirectory = $homeDir
        $link.Save()
    }
    Start-Process -FilePath $pythonw -ArgumentList $arguments -WorkingDirectory $homeDir -WindowStyle Hidden
}
Write-Output 'Open Codex Usage Guard in Codex. Restart Codex if needed.'
