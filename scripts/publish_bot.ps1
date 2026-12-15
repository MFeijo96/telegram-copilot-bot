param(
    [Parameter(Mandatory = $true)]
    [ValidateRange(1, 2147483647)]
    [int]$BotProcessId,

    [Parameter(Mandatory = $true)]
    [ValidatePattern('^[a-f0-9]{40,64}$')]
    [string]$TargetCommit,

    [Parameter(Mandatory = $true)]
    [string]$PythonExecutable
)

$ErrorActionPreference = 'Stop'
$repositoryRoot = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$dataDirectory = Join-Path $repositoryRoot '.data'
$logPath = Join-Path $dataDirectory 'publish_bot.log'
New-Item -ItemType Directory -Force -Path $dataDirectory | Out-Null

function Write-PublishLog([string]$Message) {
    Add-Content -Path $logPath -Value "$(Get-Date -Format o) $Message" -Encoding UTF8
}

try {
    Write-PublishLog 'Waiting for the current bot process to stop.'
    $deadline = (Get-Date).AddSeconds(60)
    while (Get-Process -Id $BotProcessId -ErrorAction SilentlyContinue) {
        if ((Get-Date) -ge $deadline) {
            throw 'The current bot process did not stop in time.'
        }
        Start-Sleep -Seconds 1
    }

    $status = & git -C $repositoryRoot status --porcelain --untracked-files=normal
    if ($LASTEXITCODE -ne 0 -or $status) {
        throw 'The bot repository is not clean.'
    }

    $defaultRef = & git -C $repositoryRoot symbolic-ref --quiet --short refs/remotes/origin/HEAD
    if ($LASTEXITCODE -ne 0 -or -not $defaultRef.StartsWith('origin/')) {
        throw 'The default remote branch could not be determined.'
    }
    $defaultBranch = $defaultRef.Substring('origin/'.Length)
    $currentBranch = & git -C $repositoryRoot branch --show-current
    if ($LASTEXITCODE -ne 0 -or $currentBranch -ne $defaultBranch) {
        throw 'The local branch no longer matches the default branch.'
    }

    & git -C $repositoryRoot merge --ff-only $TargetCommit
    if ($LASTEXITCODE -ne 0) {
        throw 'The fetched update could not be fast-forwarded.'
    }
    $head = & git -C $repositoryRoot rev-parse HEAD
    if ($LASTEXITCODE -ne 0 -or $head -ne $TargetCommit) {
        throw 'The updated commit does not match the requested commit.'
    }

    $toolPaths = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\GitHub CLI\bin'),
        (Join-Path $env:ProgramFiles 'GitHub CLI'),
        (Join-Path $env:LOCALAPPDATA 'GitHubCopilotCLI')
    )
    $nodeRoot = Join-Path $env:LOCALAPPDATA 'Programs\nodejs'
    if (Test-Path $nodeRoot) {
        $nodeExecutable = Get-ChildItem -Path $nodeRoot -Filter node.exe -File -Recurse |
            Select-Object -First 1
        if ($nodeExecutable) {
            $toolPaths += $nodeExecutable.DirectoryName
        }
    }
    $existingToolPaths = $toolPaths | Where-Object { Test-Path $_ }
    if ($existingToolPaths) {
        $env:PATH = (($existingToolPaths -join ';') + ';' + $env:PATH)
    }
    $env:PYTHONPATH = Join-Path $repositoryRoot 'src'
    Set-Location $repositoryRoot

    Write-PublishLog "Starting bot at commit $TargetCommit."
    $code = 'import runpy,socket; original=socket.getaddrinfo; socket.getaddrinfo=lambda host,port,family=0,type=0,proto=0,flags=0: original(host,port,socket.AF_INET if isinstance(host,(str,bytes)) and host.lower() in ("api.telegram.org",b"api.telegram.org") else family,type,proto,flags); runpy.run_module("telegram_copilot_bot.main",run_name="__main__")'
    & $PythonExecutable -c $code >> $logPath 2>&1
    Write-PublishLog "Bot process exited with code $LASTEXITCODE."
}
catch {
    Write-PublishLog 'Automatic restart failed. Check the repository state and local publish_bot.log.'
    exit 1
}
