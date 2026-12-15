param(
    [string]$Alias = "mobile",
    [string]$WorkspacesDir = (Join-Path $PSScriptRoot "..\workspaces")
)

# Inicia o servidor Expo no workspace do bot; o Expo Go recarrega a cada arquivo salvo pelo Copilot.
$ErrorActionPreference = "Stop"
$workspace = Join-Path $WorkspacesDir $Alias
if (-not (Test-Path (Join-Path $workspace "package.json"))) {
    throw "Workspace '$workspace' não encontrado. Use /projeto $Alias e /branch_create <nome> no Telegram primeiro."
}

$nodeDir = "C:\Program Files\nodejs"
if ((Test-Path $nodeDir) -and ($env:Path -notlike "*$nodeDir*")) {
    $env:Path = "$nodeDir;$env:Path"
}

Set-Location $workspace
if (-not (Test-Path "node_modules")) {
    npm.cmd install
}
npx.cmd expo start --tunnel
