# TEMPORARY (audit 2026-12-18). Runs llm-router-diag.ps1 on a runner that seed_canary.py seeded and
# checks the report with check_canary.py. Used by the canary-ps1 job (PowerShell 7 and Windows PowerShell 5.1).
#   run_canary_ps1.ps1 -Part main   canary run: the documented -File form, then the script-block form
#   run_canary_ps1.ps1 -Part clm    language-mode guard: the script must refuse in ConstrainedLanguage
param([string]$Part = 'main')
$ErrorActionPreference = 'Continue'
$CT = $env:CT; $CH = $env:CH
if ((-not $CT) -or (-not $CH)) { Write-Output 'CT / CH are not set'; exit 1 }
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$S = Join-Path (Split-Path -Parent $here) 'llm-router-diag.ps1'
$FB = Join-Path $CT 'fakebin'
$OU = Join-Path $CT 'mnt\c\Users\Cnry36.Winuser\npm'
$SRV = Join-Path $CT 'srv'
$shellExe = (Get-Process -Id $PID).Path
Write-Output "shell: $shellExe  PSVersion: $($PSVersionTable.PSVersion)  edition: $($PSVersionTable.PSEdition)"
$script:fail = 0
# Wall-time bound: one fake CLI hangs (claude.cmd): limit 10 s + up to 3 s to end its tree.
# Bound = 2 x 10 s x 1 hanging CLI + a normal run (ci1: 4-6 s), rounded up to 90 s.
$Bound = 90

$canaryEnv = [ordered]@{
  PATH                   = "$FB;$OU;$env:PATH"
  HTTPS_PROXY            = 'http://cnryuser01:CnryPw02x@proxy.cnry03-megacorp.example:3128'
  NO_PROXY               = 'wiki.cnry04-internal.example,localhost'
  SSL_CERT_FILE          = 'C:\ProgramData\ssl\CNRY05-Megacorp-Root-CA.pem'
  NODE_EXTRA_CA_CERTS    = 'C:\Users\Cnry06.Winuser\certs\ca.pem'
  REQUESTS_CA_BUNDLE     = (Join-Path $CH 'certs\cnry07-megacorp-bundle.pem')
  ANTHROPIC_API_KEY      = 'sk-ant-api03-CNRY08zzQQ7hhTT2mmNN9'
  OPENAI_API_KEY         = 'sk-proj-CNRY09aaPP4ddLL8xxYY'
  ANTHROPIC_BASE_URL     = 'https://gw.cnry10-megacorp.example/v1'
  LLM_ROUTER_LOCAL_MODEL = 'cnry11ctl:8b'
}
$savedEnv = @{}
function Set-CanaryEnv { foreach ($k in $canaryEnv.Keys) { $savedEnv[$k] = [Environment]::GetEnvironmentVariable($k); [Environment]::SetEnvironmentVariable($k, $canaryEnv[$k]) } }
function Reset-CanaryEnv { foreach ($k in $canaryEnv.Keys) { [Environment]::SetEnvironmentVariable($k, $savedEnv[$k]) } }

function Invoke-One([string]$name, [string]$form, [string]$ob) {
  $out = "diag-canary-ps1-$name.txt"; $err = "diag-canary-ps1-$name.err.txt"
  foreach ($mk in @('.codex-was-run', '.gemini-was-run')) { $p = Join-Path $CH $mk; if (Test-Path -LiteralPath $p) { Remove-Item -LiteralPath $p -Force } }
  Set-CanaryEnv
  $sw = [System.Diagnostics.Stopwatch]::StartNew()
  if ($form -eq 'file') {
    & $shellExe -NoProfile -File $S 2> $err | Out-File -Encoding utf8 $out
  } else {
    & $shellExe -NoProfile -Command "& ([scriptblock]::Create((Get-Content -Raw '$S')))" 2> $err | Out-File -Encoding utf8 $out
  }
  $rc = $LASTEXITCODE
  $wall = [math]::Round($sw.Elapsed.TotalSeconds, 1)
  Reset-CanaryEnv
  Start-Sleep -Seconds 2
  $left = @(Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -match 'Start-Sleep -Seconds 30[0]' })
  foreach ($l in $left) { Write-Output "LEFT BEHIND: pid $($l.ProcessId) $($l.Name)" }
  $alive = $left.Count
  Write-Output "run ps1-${name}: rc=$rc wall=${wall}s bound=${Bound}s form=$form"
  Write-Output '----- report'; Get-Content -LiteralPath $out
  Write-Output '----- stderr'
  $errText = ''
  if (Test-Path -LiteralPath $err) { $errText = [string](Get-Content -LiteralPath $err -Raw); Write-Output $errText }
  Write-Output '-----'
  & python (Join-Path $here 'check_canary.py') --out $out --list (Join-Path $CT 'canary-list.txt') --home $CH --wall $wall --bound $Bound --user $env:USERNAME --host $env:COMPUTERNAME --alive $alive --recorded -1 --ollama-branch $ob --label "ps1-$name"
  if ($LASTEXITCODE -ne 0) { $script:fail++ }
  # information only: the exit code of `powershell -File` / `-Command` is not part of the contract
  if ($rc -ne 0) { Write-Output "NOTE: the shell that ran the script ended with exit code $rc" }
  if ($errText -and ($errText.Trim().Length -gt 0)) { Write-Output 'FAIL: stderr is not empty'; $script:fail++ }
  foreach ($l in $left) { try { Stop-Process -Id $l.ProcessId -Force -ErrorAction Stop } catch { } }
}

if ($Part -eq 'main') {
  # A process NAMED ollama, so that the script takes its 'ollama list' branch (it runs the FAKE
  # ollama.cmd from fakebin). This is not Ollama: it is a 3-line .exe that sleeps 15 minutes.
  New-Item -ItemType Directory -Force -Path $SRV | Out-Null
  $exe = Join-Path $SRV 'ollama.exe'
  if (-not (Test-Path -LiteralPath $exe)) {
    & "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -Command "Add-Type -TypeDefinition 'public class P { public static void Main() { System.Threading.Thread.Sleep(900000); } }' -OutputAssembly '$exe' -OutputType ConsoleApplication"
  }
  $srv = $null; $ob = 'no'
  if (Test-Path -LiteralPath $exe) { try { $srv = Start-Process -FilePath $exe -PassThru -WindowStyle Hidden } catch { Write-Output "the fake ollama.exe did not start: $($_.Exception.Message)" } }
  Start-Sleep -Seconds 1
  if (@(Get-Process -ErrorAction SilentlyContinue | Where-Object { $_.ProcessName -eq 'ollama' }).Count -gt 0) { $ob = 'yes' }
  Write-Output "fake process named ollama seen in the process table: $ob"
  if ($ob -ne 'yes') { Write-Output "NOTE: the 'ollama list' branch is NOT exercised on this runner" }
  try {
    Invoke-One 'file' 'file' $ob
    Invoke-One 'scriptblock' 'scriptblock' $ob
  } finally {
    if ($srv) { try { Stop-Process -Id $srv.Id -Force -ErrorAction Stop } catch { } }
  }
  Write-Output "canary-ps1 main: failures=$($script:fail)"
  if ($script:fail -gt 0) { exit 1 }
  exit 0
}

if ($Part -eq 'clm') {
  # __PSLockdownPolicy=4 (machine level) makes a NEW PowerShell start in ConstrainedLanguage. The
  # runner is a throw-away VM; the variable is removed again in the finally block.
  $out = 'diag-canary-ps1-clm.txt'
  $mode = ''
  Set-CanaryEnv
  try {
    [Environment]::SetEnvironmentVariable('__PSLockdownPolicy', '4', 'Machine')
    $mode = [string](& $shellExe -NoProfile -Command '$ExecutionContext.SessionState.LanguageMode' 2>&1 | Select-Object -Last 1)
    & $shellExe -NoProfile -File $S 2>&1 | Out-File -Encoding utf8 $out
  } finally {
    [Environment]::SetEnvironmentVariable('__PSLockdownPolicy', $null, 'Machine')
    Reset-CanaryEnv
  }
  Write-Output "language mode of a new shell under the lockdown variable: $mode"
  Write-Output '----- report'; Get-Content -LiteralPath $out
  Write-Output '-----'
  $txt = [string](Get-Content -LiteralPath $out -Raw)
  $ids = @([regex]::Matches($txt, '(?i)cnry[0-9][0-9]') | ForEach-Object { $_.Value.ToLower() } | Sort-Object -Unique)
  Write-Output "canary ids in this report: $($ids -join ',')"
  if ($mode.Trim() -ne 'ConstrainedLanguage') {
    Write-Output 'NOTE: the new shell did NOT start in ConstrainedLanguage on this runner. The language-mode guard is NOT verified here.'
    exit 0
  }
  $bad = 0
  if ($txt -notmatch 'complete=NO \(PowerShell language mode is not FullLanguage\)') { Write-Output 'FAIL: in ConstrainedLanguage the script did not print its refusal line'; $bad++ }
  if ($txt -match 'complete=yes') { Write-Output 'FAIL: in ConstrainedLanguage the script printed a full report'; $bad++ }
  if (@($ids | Where-Object { $_ -ne 'cnry11' }).Count -gt 0) { Write-Output 'FAIL: a canary is in the ConstrainedLanguage output'; $bad++ }
  if (@($txt -split "`n" | Where-Object { $_.Trim() -ne '' }).Count -gt 6) { Write-Output 'FAIL: more than 6 lines were printed in ConstrainedLanguage'; $bad++ }
  if ($bad -gt 0) { exit 1 }
  Write-Output 'ok: in ConstrainedLanguage the script refused to run and printed no canary.'
  exit 0
}
Write-Output "unknown part: $Part"
exit 1
