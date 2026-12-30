# Makes this machine a vcts-cci Windows worker: a local account without administrator rights, reachable over ssh with one
# key only, and a job folder it owns. Needs OpenSSH Server and Git for Windows already installed. In an elevated PowerShell:
#   powershell -ExecutionPolicy Bypass -File windows-worker.ps1 -PublicKey "ssh-ed25519 AAAA... cci-controller"
# Undo everything it did: windows-worker.ps1 -Remove
# Changes to sshd_config sit between two marker lines, are checked with sshd -t before sshd restarts, and a backup is kept.
param([string]$PublicKey, [string]$User = "cci", [string]$Root = "C:\cci", [switch]$Remove)
$ErrorActionPreference = "Stop"
$begin, $end = "# vcts-cci worker begin", "# vcts-cci worker end"

function Set-WorkerConfig([string]$text, [string]$user, [bool]$remove) {
    # drop what an earlier run added, then add it again: AllowUsers before the first Match (it is global), Match at the end
    $text = [regex]::Replace($text, "(?ms)^$begin\r?\n.*?^$end\r?\n?", "")
    if ($remove) { return $text }
    $nl = if ($text -match "`r`n") { "`r`n" } else { "`n" }
    $global = ""
    if ($text -match "(?m)^\s*AllowUsers\s") { $global = "$begin${nl}AllowUsers $user$nl$end$nl" }
    $match = "$begin${nl}Match User $user$nl       AuthorizedKeysFile __PROGRAMDATA__/ssh/${user}_authorized_keys$nl" +
             "       PasswordAuthentication no$nl       AllowTcpForwarding no$nl       AllowAgentForwarding no$nl       PermitTTY no$nl$end$nl"
    $m = [regex]::Match($text, "(?m)^\s*Match\s")
    if ($global -and $m.Success) { $text = $text.Insert($m.Index, $global) } elseif ($global) { $text += $global }
    if (-not $text.EndsWith($nl)) { $text += $nl }
    return $text + $match
}

if ($MyInvocation.InvocationName -eq ".") { return }   # dot-sourced: only define the function, for testing
$sshd = "$env:SystemRoot\System32\OpenSSH\sshd.exe"
$cfg = "$env:ProgramData\ssh\sshd_config"
$keys = "$env:ProgramData\ssh\${User}_authorized_keys"
if (-not ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw "run this in an elevated PowerShell"
}
if (-not $Remove -and $PublicKey -notmatch '^ssh-ed25519 [A-Za-z0-9+/]+=* ?[^\r\n]*$') { throw "-PublicKey must be one ssh-ed25519 line" }

$old = [IO.File]::ReadAllText($cfg)
$new = Set-WorkerConfig $old $User $Remove.IsPresent
Copy-Item $cfg "$cfg.before-vcts-cci" -Force
[IO.File]::WriteAllText($cfg, $new)
& $sshd -t
if ($LASTEXITCODE) { [IO.File]::WriteAllText($cfg, $old); throw "sshd -t rejected the change; sshd_config is back as it was" }

if ($Remove) {
    Remove-Item $keys -Force -ErrorAction SilentlyContinue
    if (Get-LocalUser $User -ErrorAction SilentlyContinue) { Remove-LocalUser $User }
    Remove-Item $Root -Recurse -Force -ErrorAction SilentlyContinue
    Restart-Service sshd
    "Removed. The account's profile folder under C:\Users stays; delete it in System, Advanced, User Profiles."
    return
}
if (-not (Get-LocalUser $User -ErrorAction SilentlyContinue)) {
    # a long random password nobody keeps: sshd accepts only the key for this account
    $bytes = New-Object byte[] 32; [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $pw = ConvertTo-SecureString ([Convert]::ToBase64String($bytes) + "aA1!") -AsPlainText -Force
    New-LocalUser $User -Password $pw -PasswordNeverExpires -UserMayNotChangePassword -Description "vcts-cci worker (ssh key only)" | Out-Null
}
if (-not (Get-LocalGroupMember -SID S-1-5-32-545 -Member $User -ErrorAction SilentlyContinue)) { Add-LocalGroupMember -SID S-1-5-32-545 -Member $User }
if (Get-LocalGroupMember -SID S-1-5-32-544 -Member $User -ErrorAction SilentlyContinue) { throw "$User is an administrator; use an account without those rights" }
New-Item -ItemType Directory -Force $Root | Out-Null
icacls $Root /inheritance:r /grant:r "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F" "${User}:(OI)(CI)F" | Out-Null
[IO.File]::WriteAllText($keys, "$PublicKey`n")
icacls $keys /inheritance:r /grant:r "*S-1-5-18:F" "*S-1-5-32-544:F" "${User}:R" | Out-Null
Restart-Service sshd
"Worker account '$User' ready, jobs in $Root. On the controller, add a [worker.NAME] with os = ""windows"" (docs/operations.md)."
